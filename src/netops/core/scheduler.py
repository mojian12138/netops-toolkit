"""监控调度引擎：探测 → 状态机 → 告警路由 → 持久化队列 → 推送。

进程模型：本模块在 ``netops.netmon`` 独立进程里跑（**不 import 任何 PyQt**），
UI 只读同一份 SQLite。引擎与 UI 之间零 IPC，UI 崩了照常告警。

一次 tick 的固定顺序::

    1. 重新加载目标（UI 改了配置下一轮生效）
    2. 挑出到期目标 → 信号量限流并发探测 → 落 probe_results
    3. 状态机推进 → 跃迁则写 events + 交给 AlertRouter
    4. flush 分组缓冲 → 通知入 notify_queue
    5. 投递队列到期项 → 成功/失败（失败指数退避）→ 写 notify_log
    6. 周期性裁剪历史、写心跳

关键约定：

- **计时用 ``time.monotonic()``**，写库用 ``time.time()``；两者分开注入，便于测试。
- **休眠唤醒补偿**：monotonic 不走但挂钟走了，说明机器睡过一觉。醒来后把所有
  目标的到期时间重置（``wake_settle_s`` 后）并立刻补一轮探测，避免把「睡了一夜」
  误判成「故障一整夜」。
- **只在跃迁时告警**；持续故障由 ``repeat_interval`` 重提醒。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from netops.core.alert_router import (
    AlertRouter,
    Decision,
    PendingNotification,
    RouteContext,
    should_remind,
)
from netops.core.config import AppConfig, ConfigError, load_config
from netops.core.contracts import Notifier, NotifyMessage, Probe, ProbeResult
from netops.core.monitor_db import (
    STATE_FLAPPING,
    MonitorStore,
    MonitorTarget,
    ProbeSample,
    TargetState,
)
from netops.core.state_machine import is_bad, step

__all__ = [
    "ENGINE_HEARTBEAT_KEY",
    "ENGINE_STARTED_KEY",
    "ENGINE_VERSION_KEY",
    "MonitorEngine",
    "TargetRuntime",
    "TickReport",
    "engine_status",
]

_log = logging.getLogger(__name__)

ENGINE_HEARTBEAT_KEY = "engine_heartbeat_ts"
ENGINE_STARTED_KEY = "engine_started_ts"
ENGINE_VERSION_KEY = "engine_version"
WAKE_SUSPECT_S = 90.0
#: 目标增删改后多久重新加载一次（秒）——UI 保存后不必重启 netmon。
RELOAD_INTERVAL_S = 10.0
#: 探测结果与日志的裁剪周期（秒）。
PRUNE_INTERVAL_S = 3600.0


@dataclass(slots=True)
class TargetRuntime:
    """引擎内存态：目标 + 状态 + 下次到期时间（monotonic）。"""

    target: MonitorTarget
    state: TargetState
    next_due: float = 0.0
    probing: bool = False

    @property
    def interval_s(self) -> int:
        return max(1, int(self.target.interval_s))


@dataclass(slots=True)
class TickReport:
    """一轮调度的产出，供日志与测试断言。"""

    probed: int = 0
    transitions: int = 0
    enqueued: int = 0
    delivered: int = 0
    failed: int = 0
    suppressed: int = 0
    reloaded: int = 0
    woke: bool = False
    next_due_in: float = 0.0
    decisions: list[Decision] = field(default_factory=list)


class MonitorEngine:
    """监控引擎。构造后调用 ``serve`` 常驻，或手动 ``tick`` 驱动（测试用）。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: MonitorStore,
        probes: Mapping[str, type[Probe]] | None = None,
        notifiers: Mapping[str, type[Notifier]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        config_path: Path | None = None,
    ) -> None:
        if probes is None or notifiers is None:
            from netops.core.contracts import REGISTRY
            from netops.notifiers import discover_notifiers
            from netops.probes import discover_probes

            if not REGISTRY.probes:
                discover_probes()
            if not REGISTRY.notifiers:
                discover_notifiers()
            probes = probes or REGISTRY.probes
            notifiers = notifiers or REGISTRY.notifiers

        self._config = config
        self._store = store
        self._probes: dict[str, type[Probe]] = dict(probes)
        self._notifiers: dict[str, type[Notifier]] = dict(notifiers)
        self._monotonic = monotonic
        self._wall = wall_clock
        self._router = AlertRouter(config)
        self._runtimes: dict[int, TargetRuntime] = {}
        self._semaphore = asyncio.Semaphore(max(1, config.monitor.max_concurrency))
        self._last_wall = self._wall()
        self._last_mono = self._monotonic()
        self._last_reload = 0.0
        self._last_prune = self._monotonic()
        self._wake_count = 0
        #: 配置文件路径与 mtime：UI 改完保存后，引擎在下一轮自动热加载。
        self._config_path = config_path
        self._config_mtime: float | None = None
        if config_path is not None and config_path.exists():
            self._config_mtime = config_path.stat().st_mtime
        self._last_config_check = self._monotonic()

    # -- 只读属性（CLI / UI / 测试用） --------------------------------------
    @property
    def config(self) -> AppConfig:
        return self._config

    @property
    def router(self) -> AlertRouter:
        return self._router

    @property
    def runtimes(self) -> dict[int, TargetRuntime]:
        return dict(self._runtimes)

    @property
    def wake_count(self) -> int:
        """检测到的休眠唤醒次数（用于自检与日志）。"""
        return self._wake_count

    def update_config(self, config: AppConfig) -> None:
        """配置热更新：与 UI 保存的 config.yaml 同步。"""
        self._config = config
        self._router.update_config(config)

    # -- 目标加载 -----------------------------------------------------------
    def reload_targets(self) -> int:
        """把数据库里的目标同步进内存态；返回加载条数。"""
        now = self._monotonic()
        targets = self._store.targets(enabled_only=True)
        fresh: dict[int, TargetRuntime] = {}
        for target in targets:
            existing = self._runtimes.get(target.id)
            if existing is None:
                # 新目标立即探一次：netmon 重启后状态马上刷新，不用干等一个周期。
                fresh[target.id] = TargetRuntime(
                    target=target, state=self._store.state(target.id), next_due=now
                )
            else:
                existing.target = target
                fresh[target.id] = existing
        removed = set(self._runtimes) - set(fresh)
        for target_id in removed:
            _log.info("目标已移除或禁用，停止监控：%s", target_id)
        self._runtimes = fresh
        return len(fresh)

    # -- 一轮调度 -----------------------------------------------------------
    async def tick(self) -> TickReport:
        """执行一轮：探测到期目标 + 投递队列。可被测试直接调用。"""
        report = TickReport()
        mono = self._monotonic()
        wall = self._wall()

        if self._detect_wake(mono, wall):
            report.woke = True
            settle = self._config.monitor.wake_settle_s
            for runtime in self._runtimes.values():
                runtime.next_due = mono + settle

        if not self._runtimes or mono - self._last_reload >= RELOAD_INTERVAL_S:
            report.reloaded = self.reload_targets()
            self._last_reload = mono

        if self._maybe_reload_config(mono):
            report.reloaded += 0  # 配置热加载不改变目标列表本身

        due = [runtime for runtime in self._runtimes.values() if runtime.next_due <= mono]
        if due:
            results = await asyncio.gather(
                *(self._probe(runtime) for runtime in due), return_exceptions=True
            )
            for runtime, outcome in zip(due, results, strict=True):
                if isinstance(outcome, BaseException):
                    if isinstance(outcome, asyncio.CancelledError):
                        raise outcome
                    _log.warning("目标 %s 探测异常：%s", runtime.target.name, outcome)
                    outcome = ProbeResult(ok=False, detail=f"探测异常：{outcome}")
                decision = self._apply_result(runtime, outcome, wall)
                report.probed += 1
                if decision is not None:
                    report.decisions.append(decision)
                    if decision.suppressed:
                        report.suppressed += 1
                    elif decision.notifications:
                        report.transitions += 1

        report.enqueued = self.flush_notifications(now=wall)
        delivered, failed = await self.deliver_due()
        report.delivered = delivered
        report.failed = failed

        self._maybe_prune(mono)
        self._store.set_meta(ENGINE_HEARTBEAT_KEY, f"{self._wall():.3f}")

        report.next_due_in = self.seconds_until_due()
        return report

    async def serve(self, stop: asyncio.Event, *, max_ticks: int | None = None) -> None:
        """常驻循环。``stop`` 被 set 后优雅退出（flush 缓冲、放回卡住的队列项）。"""
        self.reload_targets()
        self._store.set_meta(ENGINE_STARTED_KEY, f"{self._wall():.3f}")
        self._store.set_meta(ENGINE_VERSION_KEY, "1")
        recovered = self._store.recover_stuck(now=self._wall())
        if recovered:
            _log.warning("把 %d 条卡在发送中的通知放回队列", recovered)
        _log.info(
            "监控引擎启动：%d 个目标，%d 个探测器，%d 个推送渠道",
            len(self._runtimes),
            len(self._probes),
            len(self._notifiers),
        )

        ticks = 0
        while not stop.is_set():
            if max_ticks is not None and ticks >= max_ticks:
                break
            report = await self.tick()
            ticks += 1
            if report.probed or report.delivered or report.woke:
                _log.info(
                    "tick#%d 探测 %d 跃迁 %d 入队 %d 送达 %d 失败 %d 抑制 %d",
                    ticks,
                    report.probed,
                    report.transitions,
                    report.enqueued,
                    report.delivered,
                    report.failed,
                    report.suppressed,
                )
            delay = max(0.2, min(report.next_due_in, 5.0))
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                continue

        for notification in self._router.flush(now=self._wall(), force=True):
            self._enqueue(notification, target_id=None, event_id=None)
        _log.info("监控引擎退出（共 %d 轮）", ticks)

    def seconds_until_due(self) -> float:
        if not self._runtimes:
            return 5.0
        mono = self._monotonic()
        return max(0.2, min(runtime.next_due - mono for runtime in self._runtimes.values()))

    def _maybe_reload_config(self, mono: float) -> bool:
        """配置文件 mtime 变化则热加载；失败沿用旧配置并记警告。"""
        if self._config_path is None:
            return False
        if mono - self._last_config_check < RELOAD_INTERVAL_S:
            return False
        self._last_config_check = mono
        try:
            mtime = self._config_path.stat().st_mtime
        except OSError:
            return False
        if mtime == self._config_mtime:
            return False
        self._config_mtime = mtime
        try:
            self.update_config(load_config(self._config_path))
        except ConfigError as exc:
            _log.warning("配置热加载失败，沿用旧配置：%s", exc)
            return False
        _log.info("检测到配置更新，已热加载：%s", self._config_path)
        return True

    # -- 探测与状态推进 -----------------------------------------------------
    async def _probe(self, runtime: TargetRuntime) -> ProbeResult:
        target = runtime.target
        probe_cls = self._probes.get(target.probe_type)
        if probe_cls is None:
            return ProbeResult(ok=False, detail=f"未知探测类型：{target.probe_type}")

        cfg = dict(target.params)
        cfg.setdefault("timeout_s", self._config.monitor.probe_timeout_s)
        interval = self._config.monitor.clamp_interval(target.probe_type, target.interval_s)
        runtime.probing = True
        started = self._monotonic()
        try:
            async with self._semaphore:
                probe = probe_cls()
                result = await probe.check(target, cfg)
        except asyncio.CancelledError:
            runtime.next_due = self._monotonic() + interval
            raise
        except Exception as exc:  # noqa: BLE001 - 单个探测器不许拖垮引擎
            _log.warning("探测器 %s 抛异常：%s", target.probe_type, exc, exc_info=True)
            result = ProbeResult(ok=False, detail=f"探测失败：{exc}")
        finally:
            runtime.probing = False
            # 探测耗时也算进周期，避免慢目标被连续打满。
            elapsed = self._monotonic() - started
            runtime.next_due = self._monotonic() + max(interval - elapsed, 0.5)
        return result

    def _apply_result(
        self, runtime: TargetRuntime, result: ProbeResult, wall: float
    ) -> Decision | None:
        """探测结果 → 状态机 → 事件 → 路由。返回 ``None`` 表示无跃迁无提醒。"""
        target = runtime.target
        self._store.record_sample(
            ProbeSample(
                target_id=target.id,
                ts=wall,
                ok=result.ok,
                latency_ms=result.latency_ms,
                detail=result.detail,
            )
        )

        # ts 用挂钟秒（写库、与 since 同源）；时钟回拨由 state_machine 兜住。
        outcome = step(
            runtime.state,
            ok=result.ok,
            ts=wall,
            latency_ms=result.latency_ms,
            detail=result.detail,
            fail_threshold=target.fail_threshold,
            recover_threshold=target.recover_threshold,
            flap_window_s=float(self._config.monitor.flap_window_s),
            repeat_reminder_s=0.0,
        )
        runtime.state = outcome.state
        self._store.save_state(outcome.state)

        if not outcome.transition:
            return self._maybe_remind(runtime, wall)

        severity = outcome.severity
        ctx = RouteContext(
            target=target,
            state=outcome.state,
            from_state=outcome.from_state,
            to_state=outcome.to_state,
            severity=severity,
            now=wall,
            wall=datetime.fromtimestamp(wall),
            states=self._state_snapshot(),
            targets=self._target_snapshot(),
        )
        decision = self._router.route(ctx)
        self._store.add_event(
            target_id=target.id,
            ts=wall,
            kind="transition",
            from_state=outcome.from_state,
            to_state=outcome.to_state,
            severity=severity,
            message=decision.event_message,
            root_cause_id=decision.root_cause_id,
            suppressed=decision.suppressed,
            suppress_reason=decision.reason,
        )
        if decision.notifications:
            self._mark_notified(runtime, wall)
            for notification in decision.notifications:
                self._router.hold(notification, now=wall)
        _log.info(
            "目标 %s %s → %s（%s）%s",
            target.name,
            outcome.from_state,
            outcome.to_state,
            severity,
            f"已抑制：{decision.reason}" if decision.suppressed else "已入通知缓冲",
        )
        return decision

    def _maybe_remind(self, runtime: TargetRuntime, wall: float) -> Decision | None:
        """持续故障的重提醒：状态没跃迁，但到了重提醒间隔就再发一条。"""
        state = runtime.state
        if not is_bad(state.state):
            return None
        severity = "warning" if state.state == STATE_FLAPPING else "critical"
        if not should_remind(
            state,
            now=wall,
            repeat_interval_s=self._router.router_config.repeat_interval_s,
            severity=severity,
        ):
            return None

        target = runtime.target
        ctx = RouteContext(
            target=target,
            state=state,
            from_state=state.state,
            to_state=state.state,
            severity=severity,
            now=wall,
            wall=datetime.fromtimestamp(wall),
            states=self._state_snapshot(),
            targets=self._target_snapshot(),
        )
        decision = self._router.route(ctx)
        message = decision.event_message or f"{target.name} 仍处于 {state.state}"
        self._store.add_event(
            target_id=target.id,
            ts=wall,
            kind="reminder",
            from_state=state.state,
            to_state=state.state,
            severity=severity,
            message=f"[重提醒] {message}",
            root_cause_id=decision.root_cause_id,
            suppressed=decision.suppressed,
            suppress_reason=decision.reason,
        )
        if decision.notifications:
            self._mark_notified(runtime, wall)
            for notification in decision.notifications:
                self._router.hold(notification, now=wall)
        return decision

    def _state_snapshot(self) -> dict[int, TargetState]:
        """当前全部目标的实时状态，供依赖抑制判定上游是否同时故障。"""
        return {item.target.id: item.state for item in self._runtimes.values()}

    def _target_snapshot(self) -> dict[int, MonitorTarget]:
        return {item.target.id: item.target for item in self._runtimes.values()}

    def _mark_notified(self, runtime: TargetRuntime, wall: float) -> None:
        runtime.state = _replace_state(
            runtime.state, last_notified_ts=wall, last_notified_state=runtime.state.state
        )
        self._store.save_state(runtime.state)

    # -- 通知入队与投递 -----------------------------------------------------
    def flush_notifications(self, *, now: float) -> int:
        """把到期的分组通知写进持久化队列，返回入队条数。"""
        count = 0
        for notification in self._router.flush(now=now):
            count += self._enqueue(notification, target_id=None, event_id=None, now=now)
        return count

    def _enqueue(
        self,
        notification: PendingNotification,
        *,
        target_id: int | None,
        event_id: int | None,
        now: float | None = None,
    ) -> int:
        target = target_id
        if target is None and len(notification.target_ids) == 1:
            target = notification.target_ids[0]
        self._store.enqueue(
            channel_id=notification.channel_id,
            title=notification.title,
            body=notification.body,
            severity=notification.severity,
            target_id=target,
            event_id=event_id,
            refs={"rule": notification.rule} if notification.rule else {},
            dedup_key=notification.dedup_key,
            now=now,
        )
        return 1

    async def deliver_due(self) -> tuple[int, int]:
        """投递队列里到期的通知。返回 ``(成功数, 失败数)``。"""
        moment = self._wall()
        items = self._store.due_items(now=moment, limit=self._config.monitor.worker_batch)
        delivered = 0
        failed = 0
        for item in items:
            if not self._store.claim(item.id, now=moment):
                continue
            channel = self._config.channel_by_id(item.channel_id)
            if channel is None:
                self._store.mark_failed(
                    item.id,
                    error=f"渠道不存在：{item.channel_id}",
                    next_retry_ts=moment + 86400,
                    dead=True,
                )
                failed += 1
                continue
            notifier_cls = self._notifiers.get(channel.channel_id)
            if notifier_cls is None:
                self._store.mark_failed(
                    item.id,
                    error=f"推送类型未注册：{channel.channel_id}",
                    next_retry_ts=moment + 86400,
                    dead=True,
                )
                failed += 1
                continue

            message = NotifyMessage(
                title=item.title,
                body=item.body,
                severity=item.severity,
                refs=dict(item.refs),
            )
            started = self._monotonic()
            try:
                result = await notifier_cls().send(message, dict(channel.config))
            except asyncio.CancelledError:
                self._store.mark_failed(
                    item.id, error="引擎退出，等待重试", next_retry_ts=moment + 60
                )
                raise
            except Exception as exc:  # noqa: BLE001 - 渠道异常不能中断引擎
                _log.warning("渠道 %s 发送异常：%s", channel.id, exc, exc_info=True)
                result = None
                error = f"{type(exc).__name__}: {exc}"
            else:
                error = result.error
            latency_ms = (self._monotonic() - started) * 1000

            if result is not None and result.ok:
                self._store.mark_sent(item.id, now=self._wall())
                self._store.add_log(
                    channel_id=channel.id,
                    ok=True,
                    severity=item.severity,
                    title=item.title,
                    target_id=item.target_id,
                    latency_ms=latency_ms,
                )
                delivered += 1
                continue

            retryable = bool(result.retryable) if result is not None else True
            max_retries = int(channel.config.get("max_retries", 5))
            dead = (not retryable) or item.retries + 1 >= max_retries
            delay = min(
                self._config.monitor.retry_base_s * (2**item.retries),
                self._config.monitor.retry_max_s,
            )
            self._store.mark_failed(
                item.id,
                error=error or "发送失败",
                next_retry_ts=self._wall() + delay,
                dead=dead,
            )
            self._store.add_log(
                channel_id=channel.id,
                ok=False,
                severity=item.severity,
                title=item.title,
                target_id=item.target_id,
                error=error or "发送失败",
                latency_ms=latency_ms,
            )
            failed += 1
            _log.warning(
                "通知发送失败（渠道 %s，第 %d 次，%s）：%s",
                channel.id,
                item.retries + 1,
                "不再重试" if dead else f"{delay:.0f}s 后重试",
                error,
            )
        return delivered, failed

    # -- 维护 ---------------------------------------------------------------
    def _detect_wake(self, mono: float, wall: float) -> bool:
        """挂钟跑得比单调钟快很多 → 机器睡过一觉。"""
        wall_delta = wall - self._last_wall
        mono_delta = mono - self._last_mono
        self._last_wall = wall
        self._last_mono = mono
        if wall_delta - mono_delta > WAKE_SUSPECT_S:
            self._wake_count += 1
            _log.warning(
                "检测到休眠唤醒（挂钟前进 %.0fs，单调钟 %.0fs），重置全部目标到期时间",
                wall_delta,
                mono_delta,
            )
            return True
        return False

    def _maybe_prune(self, mono: float) -> None:
        if mono - self._last_prune < PRUNE_INTERVAL_S:
            return
        self._last_prune = mono
        wall = self._wall()
        removed = self._store.prune_results(
            retention_days=self._config.monitor.result_retention_days, now=wall
        )
        logs = self._store.prune_logs(retention_days=90, now=wall)
        if removed or logs:
            _log.info("裁剪历史：探测明细 %d 条，通知日志 %d 条", removed, logs)


def _replace_state(state: TargetState, **changes: object) -> TargetState:
    return replace(state, **changes)  # type: ignore[arg-type]


def engine_status(store: MonitorStore, *, now: float | None = None) -> dict[str, object]:
    """给 UI 用的引擎状态：心跳是否新鲜、启动时间、版本。"""
    moment = now if now is not None else time.time()
    heartbeat_raw = store.get_meta(ENGINE_HEARTBEAT_KEY)
    heartbeat = float(heartbeat_raw) if heartbeat_raw else None
    started_raw = store.get_meta(ENGINE_STARTED_KEY)
    return {
        "running": heartbeat is not None and moment - heartbeat < 90,
        "heartbeat_ts": heartbeat,
        "started_ts": float(started_raw) if started_raw else None,
        "version": store.get_meta(ENGINE_VERSION_KEY) or "",
        "age_s": moment - heartbeat if heartbeat else None,
    }
