"""状态机：把连续的探测结果压成少量状态跃迁事件。

跃迁规则（与 ``docs/ARCHITECTURE.md`` 一致）::

    UNKNOWN ──成功──→ UP ──连续 N 次失败──→ SUSPECT ──再失败──→ DOWN
       ↑                                     │                    │
       │                                     └──成功（未达 N）──┘
       │                                                          │
       └──── 连续 M 次成功 ── RECOVERING ←───────────────────────┘

设计要点：

- **纯函数**：``step`` 不碰数据库、不看时钟，时间戳由调用方传入。
  这样休眠唤醒补偿、重放历史、单元测试都不需要 mock 时间。
- **只在跃迁时产出事件**：持续 DOWN 不重复生成 ``transition``，重提醒由
  ``alert_router`` 依据 ``last_notified_ts`` 判断，状态机不掺和通知逻辑。
- **抖动合并**：``flap_window_s`` 内进入 DOWN 达到 ``flap_threshold`` 次，
  状态转 ``FLAPPING``，事件消息合并成一条「链路抖动」，避免刷屏。
- ``SUSPECT`` 是「连续失败但还没到阈值」的中间态，UI 上显示为黄色，不告警。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from netops.core.monitor_db import (
    STATE_DOWN,
    STATE_FLAPPING,
    STATE_RECOVERING,
    STATE_SUSPECT,
    STATE_UNKNOWN,
    STATE_UP,
    TargetState,
)

__all__ = [
    "DEFAULT_FLAP_THRESHOLD",
    "STATE_COLORS",
    "STATE_LABELS",
    "STATE_ORDER",
    "StepResult",
    "is_bad",
    "state_color",
    "state_label",
    "step",
]

#: 抖动窗口内进入 DOWN 达到这个次数即判为 FLAPPING。
DEFAULT_FLAP_THRESHOLD = 3

STATE_ORDER = (
    STATE_UP,
    STATE_SUSPECT,
    STATE_DOWN,
    STATE_RECOVERING,
    STATE_FLAPPING,
    STATE_UNKNOWN,
)

STATE_LABELS: dict[str, str] = {
    STATE_UP: "正常",
    STATE_SUSPECT: "可疑",
    STATE_DOWN: "故障",
    STATE_RECOVERING: "恢复中",
    STATE_FLAPPING: "网络波动",
    STATE_UNKNOWN: "未探测",
}

#: 与 ``light.qss`` 里的状态色一致；UI 直接取，不在页面里硬编码颜色。
STATE_COLORS: dict[str, str] = {
    STATE_UP: "#16A34A",
    STATE_SUSPECT: "#D97706",
    STATE_DOWN: "#DC2626",
    STATE_RECOVERING: "#2563EB",
    STATE_FLAPPING: "#7C3AED",
    STATE_UNKNOWN: "#94A3B8",
}


def state_label(state: str) -> str:
    return STATE_LABELS.get(state, state)


def state_color(state: str) -> str:
    return STATE_COLORS.get(state, STATE_COLORS[STATE_UNKNOWN])


def is_bad(state: str) -> bool:
    """DOWN / FLAPPING 视为故障；SUSPECT 还未定论。"""
    return state in (STATE_DOWN, STATE_FLAPPING)


def _worse(a: str, b: str) -> str:
    """返回两者中更严重的状态，用于依赖抑制取「上游最坏状态」。"""
    rank = {
        STATE_UP: 0,
        STATE_UNKNOWN: 1,
        STATE_SUSPECT: 2,
        STATE_RECOVERING: 2,
        STATE_DOWN: 3,
        STATE_FLAPPING: 4,
    }
    return a if rank.get(a, 0) >= rank.get(b, 0) else b


@dataclass(frozen=True, slots=True)
class StepResult:
    """一次 ``step`` 的结果：新状态 + 是否跃迁 + 跃迁方向 + 是否修正了计时。

    ``transition`` 为 ``True`` 时才需要写事件、发通知；
    ``latency_ms`` 永远取本次探测值（失败时为 ``None``）。
    """

    state: TargetState
    transition: bool = False
    from_state: str = STATE_UNKNOWN
    to_state: str = STATE_UNKNOWN
    flap_merged: bool = False

    @property
    def severity(self) -> str:
        """通知用的严重级别：故障 critical，恢复 recovery，抖动 warning。"""
        if self.to_state == STATE_FLAPPING:
            return "warning"
        if is_bad(self.to_state):
            return "critical"
        if self.from_state in (STATE_DOWN, STATE_FLAPPING) and self.to_state in (
            STATE_UP,
            STATE_RECOVERING,
        ):
            return "recovery"
        return "info"


def step(
    state: TargetState,
    *,
    ok: bool,
    ts: float,
    latency_ms: float | None = None,
    detail: str = "",
    fail_threshold: int = 3,
    recover_threshold: int = 2,
    flap_window_s: float = 60.0,
    flap_threshold: int = DEFAULT_FLAP_THRESHOLD,
    repeat_reminder_s: float = 0.0,
) -> StepResult:
    """推进一次状态。

    ``ts`` 与 ``state.since`` 必须来自同一个时钟（Unix 秒）。若 ``ts < since``，
    说明系统时钟被回拨或刚从休眠恢复，这里把 ``since`` 重置为 ``ts`` 并
    不产生跃迁——否则 UI 会显示「故障 xxx 分钟」的负数/荒谬时长。
    ``repeat_reminder_s > 0`` 时，长时间 DOWN 会把 ``last_notified_ts`` 往前挪，
    让 ``alert_router`` 认为又到了重提醒时间（但不产生 transition）。
    """
    fail_threshold = max(1, int(fail_threshold))
    recover_threshold = max(1, int(recover_threshold))
    previous = state.state

    consecutive_ok = state.consecutive_ok + 1 if ok else 0
    consecutive_fail = 0 if ok else state.consecutive_fail + 1

    # 时钟回拨 / 休眠唤醒：重置起点，不跃迁。
    if ts < state.since:
        base = replace(
            state,
            since=ts,
            last_change=min(state.last_change, ts),
            consecutive_ok=consecutive_ok,
            consecutive_fail=consecutive_fail,
            last_check_ts=ts,
            last_latency_ms=latency_ms,
            last_detail=detail,
            last_ok_ts=ts if ok else state.last_ok_ts,
            updated_at=ts,
        )
        return StepResult(state=base, transition=False, from_state=previous, to_state=previous)

    target = _next_state(
        previous,
        ok=ok,
        consecutive_ok=consecutive_ok,
        consecutive_fail=consecutive_fail,
        fail_threshold=fail_threshold,
        recover_threshold=recover_threshold,
    )

    transition = target != previous
    flap_count = state.flap_count
    flap_merged = False
    since = state.since
    last_change = state.last_change

    if transition:
        since = ts
        last_change = ts
        if target == STATE_DOWN:
            if ts - state.since <= flap_window_s and state.since > 0:
                flap_count += 1
            else:
                flap_count = 1
            if flap_count >= flap_threshold:
                target = STATE_FLAPPING
                flap_merged = True
        elif target == STATE_UP and ts - state.since >= flap_window_s:
            # 稳定一段时间后清掉抖动计数（下一轮 DOWN 重新开始计）。
            flap_count = 0
    elif ok and target == STATE_UP and state.since > 0 and ts - state.since >= flap_window_s:
        # 已经 UP 且稳定超过窗口：抖动计数自然衰减，不必等下一次跃迁。
        flap_count = 0

    next_state = replace(
        state,
        state=target,
        since=since,
        last_change=last_change,
        consecutive_ok=consecutive_ok,
        consecutive_fail=consecutive_fail,
        flap_count=flap_count,
        last_check_ts=ts,
        last_ok_ts=ts if ok else state.last_ok_ts,
        last_latency_ms=latency_ms,
        last_detail=detail,
        updated_at=ts,
    )

    # 长时间 DOWN 的重提醒：把「已通知时间」往前推，让路由器重新发一条。
    if (
        not transition
        and repeat_reminder_s > 0
        and is_bad(target)
        and state.last_notified_state == target
        and state.last_notified_ts is not None
        and ts - state.last_notified_ts >= repeat_reminder_s
    ):
        next_state = replace(next_state, last_notified_ts=ts - repeat_reminder_s)

    return StepResult(
        state=next_state,
        transition=transition,
        from_state=previous,
        to_state=target,
        flap_merged=flap_merged,
    )


def _next_state(
    current: str,
    *,
    ok: bool,
    consecutive_ok: int,
    consecutive_fail: int,
    fail_threshold: int,
    recover_threshold: int,
) -> str:
    """纯状态转移表。未知状态一律按 UNKNOWN 处理，避免脏数据把引擎带偏。"""
    if current not in STATE_ORDER:
        current = STATE_UNKNOWN

    if ok:
        if current in (STATE_DOWN, STATE_FLAPPING, STATE_RECOVERING):
            return STATE_UP if consecutive_ok >= recover_threshold else STATE_RECOVERING
        if current == STATE_SUSPECT:
            return STATE_UP
        return STATE_UP

    # 失败
    if current in (STATE_DOWN, STATE_FLAPPING):
        return current
    if current in (STATE_RECOVERING,):
        return STATE_DOWN
    if current == STATE_UP:
        return STATE_SUSPECT if consecutive_fail < fail_threshold else STATE_DOWN
    if current == STATE_SUSPECT:
        return STATE_DOWN if consecutive_fail >= fail_threshold else STATE_SUSPECT
    # UNKNOWN 首轮失败：至少要失败 fail_threshold 次才判 DOWN，
    # 否则刚加进来的目标会因为一次网络抖动就报警。
    return STATE_SUSPECT if consecutive_fail < fail_threshold else STATE_DOWN
