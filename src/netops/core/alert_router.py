"""告警路由：把状态跃迁事件转成「发给谁、发什么、发不发」的决定。

四件抑制手段都在这里（``docs/ARCHITECTURE.md`` 要求「抑制四件套」）：

1. **维护窗口**——窗口内只记事件不推送，事件标 ``suppressed``；
2. **依赖抑制**——上游目标故障时，下游目标的告警合并进同一条通知，
   避免一台核心交换机掉电刷出几十条接入告警；
3. **分组聚合**——``group_window_s`` 内同策略、同严重级别、同渠道的通知
   合并成一条（「3 台设备同时故障」），窗口到期由引擎调用 ``flush``；
4. **全局限流**——``rate_limit_per_min`` 滑动窗口，超出的通知降级为「延迟发送」
   （进队列、不丢弃），并记一条 ``rate_limited`` 事件。

本模块是**纯逻辑**：不碰数据库、不发网络请求、不看真实时钟（时间由参数传入），
所以可以用极小的测试覆盖所有抑制分支。引擎负责把 ``Decision`` 落库与投递。
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime

from netops.core.config import AppConfig, NotifyPolicy, QuietWindow
from netops.core.monitor_db import (
    STATE_DOWN,
    STATE_FLAPPING,
    STATE_SUSPECT,
    MonitorTarget,
    TargetState,
)
from netops.core.state_machine import is_bad, state_label

__all__ = [
    "Decision",
    "PendingNotification",
    "RouteContext",
    "RouterConfig",
    "SEVERITY_LABELS",
    "SEVERITY_ORDER",
    "build_body",
    "build_message",
    "build_title",
    "dependency_root_cause",
    "is_quiet_now",
    "severity_for",
    "should_remind",
    "target_policy",
]

_log = logging.getLogger(__name__)

#: 抑制原因（会写进 events.suppress_reason，UI 直接展示）。
SUPPRESS_NONE = ""
SUPPRESS_MAINTENANCE = "维护窗口"
SUPPRESS_DEPENDENCY = "上游故障抑制"
SUPPRESS_QUIET = "免打扰时段"
SUPPRESS_DISABLED = "目标已禁用"
SUPPRESS_NO_POLICY = "没有命中的告警策略"
SUPPRESS_NO_ROUTE = "策略未配置该严重级别"

#: 严重级别的展示顺序：越靠前越严重。
SEVERITY_ORDER = ("critical", "recovery", "warning", "info")

SEVERITY_LABELS: dict[str, str] = {
    "critical": "故障",
    "recovery": "恢复",
    "warning": "警告",
    "info": "提示",
}

#: 免打扰时段只压这两类；故障与恢复永远送达。
_QUIET_BLOCKED = {"warning", "info"}


@dataclass(frozen=True, slots=True)
class RouterConfig:
    """路由需要的全局参数（从 ``MonitorSettings`` 摘出来的，便于测试构造）。"""

    rate_limit_per_min: int = 30
    group_window_s: float = 15.0
    repeat_interval_s: float = 1800.0
    quiet_hours: tuple[str, ...] = ()

    @classmethod
    def from_config(cls, config: AppConfig) -> RouterConfig:
        monitor = config.monitor
        return cls(
            rate_limit_per_min=monitor.rate_limit_per_min,
            group_window_s=monitor.group_window_s,
            repeat_interval_s=monitor.repeat_interval_min * 60,
            quiet_hours=monitor.quiet_hours,
        )


@dataclass(frozen=True, slots=True)
class RouteContext:
    """一次路由的输入：目标 + 状态 + 事件时间。

    ``states`` 是引擎当前持有的全部状态快照，依赖抑制要顺着 ``depends_on`` 往上找
    最坏的上游状态；``now`` 用 Unix 秒（写库用），``wall`` 用于判断维护窗口/免打扰。
    """

    target: MonitorTarget
    state: TargetState
    from_state: str
    to_state: str
    severity: str
    now: float
    wall: datetime
    message: str = ""
    states: dict[int, TargetState] = field(default_factory=dict)
    targets: dict[int, MonitorTarget] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PendingNotification:
    """一条待投递通知（尚未落库）。"""

    channel_id: str
    severity: str
    title: str
    body: str
    target_ids: tuple[int, ...] = ()
    dedup_key: str = ""
    rule: str = ""

    def merged_with(self, other: PendingNotification) -> PendingNotification:
        """同渠道同严重级别的通知合并：标题取首个，正文按行拼接并去重。"""
        lines: list[str] = []
        for body in (self.body, other.body):
            for line in body.splitlines():
                if line and line not in lines:
                    lines.append(line)
        merged_targets = tuple(dict.fromkeys((*self.target_ids, *other.target_ids)))
        title = self.title
        count = len(merged_targets)
        if count > 1 and "台设备" not in title:
            title = f"{count} 台设备：{title}"
        return replace(
            self,
            title=title,
            body="\n".join(lines),
            target_ids=merged_targets,
            dedup_key=self.dedup_key or other.dedup_key,
        )


@dataclass(frozen=True, slots=True)
class Decision:
    """路由结论。``notifications`` 为空表示被抑制或没有渠道可发。"""

    notifications: tuple[PendingNotification, ...] = ()
    suppressed: bool = False
    reason: str = SUPPRESS_NONE
    record_event: bool = True
    root_cause_id: int | None = None
    event_severity: str = "info"
    event_message: str = ""

    @property
    def sends(self) -> bool:
        return bool(self.notifications)


# -- 文本渲染 -----------------------------------------------------------------


def severity_for(from_state: str, to_state: str) -> str:
    """状态跃迁 → 严重级别。与 ``StepResult.severity`` 保持一致的口径。"""
    if to_state == STATE_FLAPPING:
        return "warning"
    if is_bad(to_state):
        return "critical"
    if is_bad(from_state) and to_state not in (STATE_DOWN, STATE_FLAPPING):
        return "recovery"
    return "info"


def _endpoint(target: MonitorTarget) -> str:
    return target.endpoint


def build_title(*, target: MonitorTarget, severity: str) -> str:
    """通知标题：``[故障] 核心交换机 · 10.0.0.1（核心层）``。"""
    label = SEVERITY_LABELS.get(severity, severity)
    head = f"[{label}] {target.name} · {_endpoint(target)}"
    if target.group_name:
        head = f"{head}（{target.group_name}）"
    return head


def build_body(
    *, target: MonitorTarget, from_state: str, to_state: str, state: TargetState, severity: str
) -> str:
    """通知正文（纯文本，PushPlus 的 html 模板会把它包起来）。"""
    when = datetime.fromtimestamp(state.last_check_ts or state.updated_at or 0)
    lines = [f"状态：{state_label(from_state)} → {state_label(to_state)}"]
    if severity == "recovery":
        down_s = max(0.0, (state.last_check_ts or 0) - (state.since or 0))
        if from_state == STATE_SUSPECT:
            down_s = 0.0
        if down_s >= 60:
            lines.append(f"故障持续：{_duration_text(down_s)}")
    if state.last_latency_ms is not None:
        lines.append(f"延迟：{state.last_latency_ms:.1f} ms")
    if state.last_detail:
        lines.append(f"探测结果：{state.last_detail}")
    if target.remark:
        lines.append(f"备注：{target.remark}")
    lines.append(f"时间：{when:%Y-%m-%d %H:%M:%S}")
    return "\n".join(lines)


def build_message(
    *, target: MonitorTarget, from_state: str, to_state: str, state: TargetState, severity: str
) -> tuple[str, str]:
    """标题 + 正文，等价于分别调用 ``build_title`` / ``build_body``。"""
    return (
        build_title(target=target, severity=severity),
        build_body(
            target=target,
            from_state=from_state,
            to_state=to_state,
            state=state,
            severity=severity,
        ),
    )


def _duration_text(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    hours, rest = divmod(seconds, 3600)
    if hours < 24:
        return f"{hours} 小时 {rest // 60} 分钟"
    days, hours = divmod(hours, 24)
    return f"{days} 天 {hours} 小时"


# -- 时间窗口 -----------------------------------------------------------------


def is_quiet_now(policy: NotifyPolicy | None, wall: datetime, *, severity: str) -> bool:
    """当前是否处于免打扰时段。故障 / 恢复不受影响。"""
    if severity not in _QUIET_BLOCKED:
        return False
    if policy is not None:
        windows = policy.quiet_windows
        if windows:
            return any(window.covers(wall.hour * 60 + wall.minute) for window in windows)
    return False


def _global_quiet(windows: tuple[str, ...], wall: datetime) -> bool:
    minute = wall.hour * 60 + wall.minute
    return any(QuietWindow.parse(text).covers(minute) for text in windows)


def dependency_root_cause(ctx: RouteContext) -> int | None:
    """顺着 ``depends_on`` 找最上层正在故障的上游，返回其 id。

    只沿直接依赖递归，遇到环就用 ``visited`` 兜住（脏数据不能把引擎拖死）。
    """
    target = ctx.target
    if not target.depends_on:
        return None
    best: int | None = None
    visited: set[int] = {target.id}
    stack = list(target.depends_on)
    while stack:
        current_id = stack.pop()
        if current_id in visited:
            continue
        visited.add(current_id)
        upstream = ctx.targets.get(current_id)
        state = ctx.states.get(current_id)
        if (
            state is not None
            and is_bad(state.state)
            and (best is None or state.state == STATE_FLAPPING)
        ):
            best = current_id
        if upstream is not None:
            stack.extend(upstream.depends_on)
    return best


# -- 路由器 -------------------------------------------------------------------


class AlertRouter:
    """把跃迁事件转成通知；内部维护分组缓冲与限流窗口。

    ``route`` 的返回值里已经包含「要不要发、发到哪个渠道」。引擎调用 ``route``
    后把结果放进队列；``flush`` 在每个调度轮次末尾调用，把超过分组窗口的通知合并后给出。
    """

    def __init__(self, config: AppConfig, router_config: RouterConfig | None = None) -> None:
        self._config = config
        self._router = router_config or RouterConfig.from_config(config)
        self._buffer: list[tuple[float, PendingNotification]] = []
        self._rate_window: deque[float] = deque()
        self._rate_limited = 0

    # -- 配置 ---------------------------------------------------------------
    def update_config(self, config: AppConfig) -> None:
        """配置热更新：策略、渠道、限流参数都跟着换。"""
        self._config = config
        self._router = RouterConfig.from_config(config)

    @property
    def router_config(self) -> RouterConfig:
        """当前限流 / 分组 / 重提醒参数（引擎读它，避免摸私有属性）。"""
        return self._router

    @property
    def rate_limited_count(self) -> int:
        """被限流推迟的通知数（用于看板与测试断言）。"""
        return self._rate_limited

    # -- 路由 ---------------------------------------------------------------
    def route(self, ctx: RouteContext) -> Decision:
        """计算一次跃迁的通知决策。不修改状态，只读配置与依赖快照。"""
        target = ctx.target
        severity = ctx.severity or severity_for(ctx.from_state, ctx.to_state)
        title, body = build_message(
            target=target,
            from_state=ctx.from_state,
            to_state=ctx.to_state,
            state=ctx.state,
            severity=severity,
        )
        if ctx.message:
            body = ctx.message
        message = body

        if not target.enabled:
            return Decision(
                suppressed=True,
                reason=SUPPRESS_DISABLED,
                event_severity=severity,
                event_message=message,
            )

        window = self._config.active_maintenance(ctx.wall, name=target.name, address=target.address)
        if window is not None:
            return Decision(
                suppressed=True,
                reason=f"{SUPPRESS_MAINTENANCE}：{window.name}",
                event_severity=severity,
                event_message=message,
            )

        policy = target_policy(self._config, target)
        if policy is None:
            return Decision(
                suppressed=True,
                reason=SUPPRESS_NO_POLICY,
                event_severity=severity,
                event_message=message,
            )

        route = policy.route_for(severity)
        if route is None:
            # 抖动（warning）没有单独配路由时，退回用 critical 的渠道，避免漏报。
            fallback = policy.route_for("critical") if severity == "warning" else None
            if fallback is None:
                return Decision(
                    suppressed=True,
                    reason=f"{SUPPRESS_NO_ROUTE}：{severity}",
                    event_severity=severity,
                    event_message=message,
                )
            route = fallback
        if not route.channels:
            return Decision(
                suppressed=True,
                reason=f"{SUPPRESS_NO_ROUTE}：{severity}",
                event_severity=severity,
                event_message=message,
            )

        root_cause = dependency_root_cause(ctx)
        if root_cause is not None:
            root_name = (
                ctx.targets[root_cause].name if root_cause in ctx.targets else str(root_cause)
            )
            return Decision(
                suppressed=True,
                reason=f"{SUPPRESS_DEPENDENCY}：{root_name}",
                root_cause_id=root_cause,
                event_severity=severity,
                event_message=f"{message}\n上游 {root_name} 同时故障，本告警并入上游",
            )

        if _global_quiet(self._router.quiet_hours, ctx.wall) or is_quiet_now(
            policy, ctx.wall, severity=severity
        ):
            return Decision(
                suppressed=True,
                reason=SUPPRESS_QUIET,
                event_severity=severity,
                event_message=message,
            )

        notifications = tuple(
            PendingNotification(
                channel_id=channel_id,
                severity=severity,
                title=title,
                body=body,
                target_ids=(target.id,) if target.id else (),
                dedup_key=f"{target.id}:{severity}",
                rule=policy.name,
            )
            for channel_id in route.channels
            if _channel_enabled(self._config, channel_id)
        )
        if not notifications:
            return Decision(
                suppressed=True,
                reason="渠道未启用",
                event_severity=severity,
                event_message=message,
            )
        return Decision(notifications=notifications, event_severity=severity, event_message=message)

    # -- 分组缓冲与限流 ------------------------------------------------------
    def hold(self, notification: PendingNotification, *, now: float) -> None:
        """通知先进缓冲，等 ``flush`` 时与同窗口的通知合并。"""
        self._buffer.append((now, notification))

    def flush(self, *, now: float, force: bool = False) -> tuple[PendingNotification, ...]:
        """取出到期的通知并合并。

        ``force=True`` 用于进程退出前把缓冲全部吐出来。合并键是
        ``(渠道, 严重级别, 策略)``——同一渠道上同策略的 3 台设备故障合并成一条。
        """
        if not self._buffer:
            return ()
        window = self._router.group_window_s
        ready: list[tuple[float, PendingNotification]] = []
        remain: list[tuple[float, PendingNotification]] = []
        for held_at, item in self._buffer:
            if force or now - held_at >= window:
                ready.append((held_at, item))
            else:
                remain.append((held_at, item))
        self._buffer = remain
        if not ready:
            return ()

        merged: dict[tuple[str, str, str], PendingNotification] = {}
        for _, item in sorted(ready, key=lambda pair: pair[0]):
            key = (item.channel_id, item.severity, item.rule)
            existing = merged.get(key)
            merged[key] = existing.merged_with(item) if existing else item

        result: list[PendingNotification] = []
        for notification in merged.values():
            if self._allow(now):
                result.append(notification)
            else:
                self._rate_limited += 1
                # 限流不丢消息：退化成「延迟发送」，由引擎把它排到下一轮。
                result.append(replace(notification, dedup_key=f"{notification.dedup_key}:deferred"))
        return tuple(result)

    def _allow(self, now: float) -> bool:
        """滑动窗口限流：每分钟最多 ``rate_limit_per_min`` 条。"""
        limit = max(1, self._router.rate_limit_per_min)
        cutoff = now - 60.0
        while self._rate_window and self._rate_window[0] < cutoff:
            self._rate_window.popleft()
        if len(self._rate_window) >= limit:
            return False
        self._rate_window.append(now)
        return True


def target_policy(config: AppConfig, target: MonitorTarget) -> NotifyPolicy | None:
    """按标签 / 分组 / 目标名找策略；都没有时回退到第一个「全空匹配」的默认策略。"""
    policy = config.policy_for(tags=target.tags, group=target.group_name, name=target.name)
    if policy is not None:
        return policy
    for candidate in config.notify_policies:
        if not candidate.tags and not candidate.groups and not candidate.targets:
            return candidate
    return None


def _channel_enabled(config: AppConfig, channel_id: str) -> bool:
    channel = config.channel_by_id(channel_id)
    return bool(channel and channel.enabled)


def should_remind(
    state: TargetState, *, now: float, repeat_interval_s: float, severity: str
) -> bool:
    """持续故障的重提醒判定：仅在已通知过、且超过重提醒间隔时返回 ``True``。"""
    if severity not in ("critical", "warning") or repeat_interval_s <= 0:
        return False
    if state.last_notified_state not in (STATE_DOWN, STATE_FLAPPING, STATE_SUSPECT):
        return False
    if state.last_notified_ts is None:
        return False
    return now - state.last_notified_ts >= repeat_interval_s
