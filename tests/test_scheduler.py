"""监控引擎单测：探测 → 状态机 → 路由 → 持久化队列 → 投递的完整闭环。

全部用假探测器 / 假推送渠道与可控时钟驱动：不联网、不发真消息、不依赖 macOS。

注意两个容易踩的点：

* 引擎用的是**目标自己的** ``fail_threshold`` / ``recover_threshold``，
  ``MonitorSettings`` 里的同名项只是新建目标时的默认值；
* 新目标加载时立即到期，所以第一次 ``tick`` 就会探测，不需要先空跑一轮。
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from netops.core.config import (
    AppConfig,
    MaintenanceWindow,
    MonitorSettings,
    NotifyChannelConfig,
    NotifyPolicy,
    NotifyRoute,
    save_config,
)
from netops.core.contracts import NotifyMessage, ProbeResult, SendResult
from netops.core.db import Database
from netops.core.monitor_db import (
    QUEUE_DEAD,
    QUEUE_PENDING,
    QUEUE_SENT,
    STATE_DOWN,
    STATE_UP,
    MonitorStore,
    MonitorTarget,
    ProbeSample,
)
from netops.core.scheduler import MonitorEngine, engine_status

WALL0 = 1_800_000_000.0


class FakeClock:
    """可控时钟：``monotonic`` 与挂钟一起走，``sleep`` 只走挂钟（模拟休眠）。"""

    def __init__(self, mono: float = 1000.0, wall: float = WALL0) -> None:
        self.mono = mono
        self.wall = wall

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return self.wall

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds

    def sleep(self, seconds: float) -> None:
        self.wall += seconds


# -- 假探测器 / 假渠道 ---------------------------------------------------------


def make_probe(handler):
    """把 ``handler(target, cfg) -> ProbeResult`` 包成引擎可实例化的探测器类。"""

    class _Probe:
        type_id = "fake"
        config_schema: dict = {}

        async def check(self, target, cfg):
            return await handler(target, cfg)

    return _Probe


def make_notifier(handler, calls: list | None = None):
    class _Notifier:
        channel_id = "fake"

        async def send(self, msg: NotifyMessage, cfg: dict) -> SendResult:
            if calls is not None:
                calls.append((msg, cfg))
            return await handler(msg, cfg)

    return _Notifier


def scripted_probe(results: list[bool], *, latency: float = 1.5):
    """按顺序吐结果的探测器；列表用完后一律成功。"""

    async def handler(target, cfg):
        ok = results.pop(0) if results else True
        return ProbeResult(
            ok=ok,
            latency_ms=latency if ok else None,
            detail="回包" if ok else "请求超时",
        )

    return make_probe(handler)


def always_bad(detail: str = "请求超时"):
    async def handler(target, cfg):
        return ProbeResult(ok=False, detail=detail)

    return make_probe(handler)


def ok_notifier(calls: list | None = None):
    async def handler(msg, cfg):
        return SendResult(ok=True)

    return make_notifier(handler, calls)


def failing_notifier(retryable: bool = True, error: str = "网络不可达"):
    async def handler(msg, cfg):
        return SendResult(ok=False, error=error, retryable=retryable)

    return make_notifier(handler)


# -- 配置与夹具 ---------------------------------------------------------------


def make_monitor(**overrides) -> MonitorSettings:
    base = {
        "default_interval_s": 5,
        "max_concurrency": 4,
        "fail_threshold": 1,
        "recover_threshold": 1,
        "repeat_interval_min": 30,
        "flap_window_s": 60,
        "min_interval_by_probe": {},
        "probe_timeout_s": 2.0,
        "retry_base_s": 30.0,
        "retry_max_s": 600.0,
        "rate_limit_per_min": 100,
        "group_window_s": 0.0,
        "wake_settle_s": 0.0,
        "worker_batch": 16,
    }
    base.update(overrides)
    return MonitorSettings(**base)  # type: ignore[arg-type]


def make_config(
    *,
    monitor: MonitorSettings | None = None,
    channels: tuple[NotifyChannelConfig, ...] | None = None,
    policies: tuple[NotifyPolicy, ...] | None = None,
    windows: tuple[MaintenanceWindow, ...] = (),
    **monitor_overrides,
) -> AppConfig:
    return AppConfig(
        monitor=monitor or make_monitor(**monitor_overrides),
        notify_channels=channels
        if channels is not None
        else (NotifyChannelConfig(id="fake_main", channel_id="fake", enabled=True),),
        notify_policies=policies
        if policies is not None
        else (
            NotifyPolicy(
                name="默认",
                routes=(
                    NotifyRoute("critical", ("fake_main",), 15),
                    NotifyRoute("recovery", ("fake_main",), 0),
                    NotifyRoute("warning", ("fake_main",), 15),
                ),
            ),
        ),
        maintenance_windows=windows,
    )


@pytest.fixture()
def store(tmp_path) -> MonitorStore:
    database = Database(tmp_path / "engine.sqlite3")
    database.connect()
    yield MonitorStore(database)
    database.close()


def add_target(
    store: MonitorStore,
    name: str = "SW-01",
    address: str = "10.0.0.1",
    *,
    interval_s: int = 30,
    fail_threshold: int = 1,
    recover_threshold: int = 1,
    **kwargs,
) -> MonitorTarget:
    return store.add_target(
        name=name,
        address=address,
        probe_type=kwargs.pop("probe_type", "fake"),
        interval_s=interval_s,
        fail_threshold=fail_threshold,
        recover_threshold=recover_threshold,
        **kwargs,
    )


def build_engine(
    store: MonitorStore,
    *,
    probe=None,
    notifier=None,
    notifiers: dict | None = None,
    config: AppConfig | None = None,
    clock: FakeClock | None = None,
    config_path=None,
    **monitor_overrides,
) -> tuple[MonitorEngine, FakeClock]:
    clock = clock or FakeClock()
    engine = MonitorEngine(
        config=config or make_config(**monitor_overrides),
        store=store,
        probes={"fake": probe or scripted_probe([True] * 50)},
        notifiers=notifiers if notifiers is not None else {"fake": notifier or ok_notifier()},
        monotonic=clock.monotonic,
        wall_clock=clock.time,
        config_path=config_path,
    )
    return engine, clock


async def tick_after(engine: MonitorEngine, clock: FakeClock, seconds: float = 60.0):
    """推进时钟后跑一轮（新目标第一次 tick 就会探测）。"""
    clock.advance(seconds)
    return await engine.tick()


# -- 基本闭环 -----------------------------------------------------------------


async def test_probe_success_updates_state_and_sample(store: MonitorStore) -> None:
    target = add_target(store)
    engine, _ = build_engine(store)
    report = await engine.tick()

    assert report.probed == 1
    assert store.state(target.id).state == STATE_UP
    samples = store.recent_samples(target.id)
    assert len(samples) == 1
    assert samples[0].ok is True
    assert samples[0].latency_ms == 1.5
    assert store.events(limit=5)[0].from_state == "UNKNOWN"


async def test_unknown_probe_type_recorded_as_failure(store: MonitorStore) -> None:
    target = add_target(store, probe_type="nope")
    engine, _ = build_engine(store)
    await engine.tick()
    state = store.state(target.id)
    assert state.state == STATE_DOWN
    assert "未知探测类型" in state.last_detail


async def test_probe_exception_is_contained(store: MonitorStore) -> None:
    async def boom(target, cfg):
        raise RuntimeError("探测器内部异常")

    target = add_target(store)
    engine, _ = build_engine(store, probe=make_probe(boom))
    await engine.tick()
    state = store.state(target.id)
    assert state.state == STATE_DOWN
    assert "探测失败" in state.last_detail


async def test_threshold_below_one_failure_is_suspect(store: MonitorStore) -> None:
    """目标自己的失败阈值优先于全局默认：3 次才 DOWN，单次只是 SUSPECT。"""
    target = add_target(store, fail_threshold=3)
    engine, _ = build_engine(store, probe=always_bad())
    await engine.tick()
    assert store.state(target.id).state == "SUSPECT"
    # SUSPECT 不告警
    assert store.queue_items() == []


async def test_down_then_recovery_sends_both_alerts(store: MonitorStore) -> None:
    add_target(store)
    calls: list = []
    engine, clock = build_engine(
        store, probe=scripted_probe([False, True]), notifier=ok_notifier(calls)
    )
    await engine.tick()
    assert [item.severity for item in store.queue_items(status=QUEUE_SENT)] == ["critical"]

    await tick_after(engine, clock)
    assert [item.severity for item in store.queue_items(status=QUEUE_SENT)] == [
        "recovery",
        "critical",
    ]
    assert len(calls) == 2
    assert calls[0][0].title.startswith("[故障]")
    assert calls[1][0].title.startswith("[恢复]")


async def test_events_record_transitions(store: MonitorStore) -> None:
    add_target(store)
    engine, clock = build_engine(store, probe=scripted_probe([False, True]))
    await engine.tick()
    await tick_after(engine, clock)
    transitions = [(event.from_state, event.to_state) for event in store.events(limit=10)]
    assert ("UNKNOWN", STATE_DOWN) in transitions
    assert (STATE_DOWN, STATE_UP) in transitions


# -- 抑制（引擎侧只验「抑制原因有没有落库」） ----------------------------------


async def test_maintenance_window_suppresses_queue(store: MonitorStore) -> None:
    add_target(store)
    config = make_config(
        windows=(
            MaintenanceWindow(name="割接", start=datetime(2026, 1, 1), end=datetime(2030, 1, 1)),
        )
    )
    engine, _ = build_engine(store, probe=always_bad(), config=config)
    await engine.tick()

    event = store.events(limit=5)[0]
    assert event.suppressed is True
    assert "维护窗口" in event.suppress_reason
    assert store.queue_items() == []


async def test_dependency_suppression_marks_root_cause(store: MonitorStore) -> None:
    # 目标列表按名称排序，上游名排前面保证先被探测
    core = add_target(store, name="A-CORE", address="10.0.0.254")
    access = add_target(store, name="B-ACC", address="10.0.0.1", depends_on=(core.id,))
    engine, _ = build_engine(store, probe=always_bad("链路 down"))
    await engine.tick()

    events = {event.target_id: event for event in store.events(limit=10)}
    assert events[core.id].suppressed is False
    assert events[access.id].suppressed is True
    assert events[access.id].root_cause_id == core.id
    assert "上游" in events[access.id].suppress_reason
    # 只发上游一条，接入设备不刷屏
    assert len(store.queue_items()) == 1


async def test_disabled_channel_suppresses_with_reason(store: MonitorStore) -> None:
    add_target(store)
    config = make_config(
        channels=(NotifyChannelConfig(id="fake_main", channel_id="fake", enabled=False),),
        policies=(NotifyPolicy(name="默认", routes=(NotifyRoute("critical", ("fake_main",), 0),)),),
    )
    engine, _ = build_engine(store, probe=always_bad(), config=config)
    await engine.tick()
    event = store.events(limit=5)[0]
    assert event.suppressed is True
    assert event.suppress_reason == "渠道未启用"
    assert store.queue_items() == []


# -- 队列与投递 ---------------------------------------------------------------


async def test_failed_delivery_retries_with_backoff(store: MonitorStore) -> None:
    add_target(store)
    engine, clock = build_engine(
        store, probe=always_bad(), notifier=failing_notifier(error="连接超时")
    )
    await engine.tick()

    item = store.queue_items()[0]
    assert item.status == QUEUE_PENDING
    assert item.retries == 1
    assert item.last_error == "连接超时"
    assert item.next_retry_ts == pytest.approx(clock.wall + 30.0, abs=1.0)
    log = store.logs(limit=1)[0]
    assert log.ok is False
    assert log.error == "连接超时"


async def test_retry_backoff_grows_and_caps(store: MonitorStore) -> None:
    add_target(store)
    engine, clock = build_engine(
        store,
        probe=always_bad(),
        notifier=failing_notifier(),
        repeat_interval_min=100_000,  # 关掉重提醒，只看退避
    )
    await engine.tick()
    item_id = store.queue_items()[0].id

    delays: list[float] = []
    for _ in range(4):
        item = next(entry for entry in store.queue_items() if entry.id == item_id)
        delays.append(item.next_retry_ts - clock.wall)
        await tick_after(engine, clock, 3600)

    assert delays[0] == pytest.approx(30.0, abs=1.0)
    assert delays[1] == pytest.approx(60.0, abs=1.0)
    assert delays[2] == pytest.approx(120.0, abs=1.0)
    assert delays[3] == pytest.approx(240.0, abs=1.0)
    assert max(delays) <= 600.0


async def test_non_retryable_failure_goes_dead(store: MonitorStore) -> None:
    add_target(store)
    engine, _ = build_engine(
        store, probe=always_bad(), notifier=failing_notifier(retryable=False, error="token 失效")
    )
    await engine.tick()
    assert store.queue_items(status=QUEUE_DEAD)[0].last_error == "token 失效"


async def test_max_retries_marks_dead(store: MonitorStore) -> None:
    add_target(store)
    engine, clock = build_engine(
        store,
        probe=always_bad(),
        notifier=failing_notifier(),
        repeat_interval_min=100_000,
    )
    await engine.tick()
    for _ in range(6):
        await tick_after(engine, clock, 7200)
    assert store.queue_items(status=QUEUE_DEAD)


async def test_unregistered_notifier_type_goes_dead(store: MonitorStore) -> None:
    add_target(store)
    engine, _ = build_engine(store, probe=always_bad(), notifiers={})
    await engine.tick()
    assert "未注册" in store.queue_items(status=QUEUE_DEAD)[0].last_error


async def test_missing_channel_goes_dead(store: MonitorStore) -> None:
    add_target(store)
    engine, clock = build_engine(store, probe=always_bad())
    await engine.tick()
    store.enqueue(channel_id="ghost", title="x", body="y", now=clock.wall)
    clock.advance(1)
    delivered, failed = await engine.deliver_due()
    assert (delivered, failed) == (0, 1)
    assert "渠道不存在" in store.queue_items(status=QUEUE_DEAD)[0].last_error


async def test_delivery_logs_latency(store: MonitorStore) -> None:
    add_target(store)
    engine, _ = build_engine(store, probe=always_bad(), notifier=ok_notifier())
    await engine.tick()
    entry = store.logs(limit=1)[0]
    assert entry.ok is True
    assert entry.latency_ms is not None


# -- 调度 ---------------------------------------------------------------------


async def test_reload_picks_up_new_and_dropped_targets(store: MonitorStore) -> None:
    engine, _ = build_engine(store)
    assert engine.reload_targets() == 0
    target = add_target(store)
    assert engine.reload_targets() == 1
    store.set_enabled(target.id, False)
    assert engine.reload_targets() == 0
    assert engine.runtimes == {}


async def test_new_target_is_probed_on_first_tick(store: MonitorStore) -> None:
    add_target(store)
    engine, _ = build_engine(store)
    report = await engine.tick()
    assert report.probed == 1


async def test_wake_detection_resets_schedule(store: MonitorStore) -> None:
    add_target(store)
    engine, clock = build_engine(store)
    await engine.tick()
    clock.sleep(3600)  # 系统睡了一小时：挂钟走了，单调钟没走
    report = await engine.tick()
    assert report.woke is True
    assert engine.wake_count == 1
    assert all(runtime.next_due >= clock.mono for runtime in engine.runtimes.values())


async def test_wake_probes_immediately_without_fake_outage(store: MonitorStore) -> None:
    target = add_target(store)
    engine, clock = build_engine(store, probe=scripted_probe([False, True]))
    await engine.tick()
    assert store.state(target.id).state == STATE_DOWN
    clock.sleep(7200)
    await engine.tick()
    assert store.state(target.id).state == STATE_UP


async def test_repeat_reminder_after_interval(store: MonitorStore) -> None:
    add_target(store)
    engine, clock = build_engine(
        store, probe=always_bad(), notifier=ok_notifier(), repeat_interval_min=30
    )
    await engine.tick()
    assert len(store.queue_items()) == 1

    await tick_after(engine, clock, 31 * 60)
    assert len(store.queue_items()) == 2
    assert "reminder" in [event.kind for event in store.events(limit=5)]


async def test_rate_limited_notification_is_deferred_not_dropped(store: MonitorStore) -> None:
    add_target(store)
    config = make_config(
        rate_limit_per_min=1,
        channels=(
            NotifyChannelConfig(id="ch_a", channel_id="fake", enabled=True),
            NotifyChannelConfig(id="ch_b", channel_id="fake", enabled=True),
        ),
        policies=(
            NotifyPolicy(
                name="默认",
                routes=(
                    NotifyRoute("critical", ("ch_a", "ch_b"), 0),
                    NotifyRoute("recovery", ("ch_a", "ch_b"), 0),
                ),
            ),
        ),
    )
    engine, _ = build_engine(store, probe=always_bad(), config=config)
    await engine.tick()

    statuses = [item.dedup_key for item in store.queue_items()]
    deferred = [key for key in statuses if key.endswith(":deferred")]
    assert len(statuses) == 2, "两个渠道各一条"
    assert deferred, "超出每分钟配额的第二条必须降级为延迟发送，而不是丢掉"


async def test_seconds_until_due_within_interval(store: MonitorStore) -> None:
    add_target(store)
    engine, clock = build_engine(store)
    await engine.tick()
    clock.advance(100)
    assert 0.0 <= engine.seconds_until_due() <= 30.0


async def test_engine_status_reports_running_and_stale(store: MonitorStore) -> None:
    engine, clock = build_engine(store)
    await engine.tick()
    fresh = engine_status(store, now=clock.wall)
    assert fresh["running"] is True
    assert fresh["heartbeat_ts"] == pytest.approx(clock.wall, abs=1.0)
    stale = engine_status(store, now=clock.wall + 3600)
    assert stale["running"] is False


async def test_serve_runs_limited_ticks(store: MonitorStore) -> None:
    add_target(store)
    engine, _ = build_engine(store, probe=always_bad(), notifier=ok_notifier())
    stop = asyncio.Event()
    await engine.serve(stop, max_ticks=1)
    assert store.queue_items(status=QUEUE_SENT)


async def test_serve_recovers_stuck_queue_items(store: MonitorStore) -> None:
    add_target(store)
    item_id = store.enqueue(channel_id="fake_main", title="t", body="b", now=WALL0 - 1000)
    store.claim(item_id, now=WALL0 - 1000)
    engine, _ = build_engine(store)
    stop = asyncio.Event()
    await engine.serve(stop, max_ticks=1)
    assert store.queue_items(status=QUEUE_SENT)[0].id == item_id


async def test_prune_runs_periodically(store: MonitorStore) -> None:
    target = add_target(store)
    engine, clock = build_engine(store)
    await engine.tick()
    store.record_sample(ProbeSample(target_id=target.id, ts=WALL0 - 30 * 86400, ok=True))
    await tick_after(engine, clock, 4000)
    # 30 天前的明细被裁掉，只剩最近这一轮探测的
    assert all(sample.ts >= WALL0 for sample in store.recent_samples(target.id, limit=100))


async def test_config_hot_reload_on_file_change(store: MonitorStore, tmp_path) -> None:
    """UI 保存 config.yaml 后，引擎下一轮自动热加载，无需重启 netmon。"""
    import os

    add_target(store)
    config_file = tmp_path / "config.yaml"
    save_config(make_config(), config_file)
    engine, clock = build_engine(store, config_path=config_file)
    await engine.tick()
    assert engine.config.monitor.rate_limit_per_min == 100

    save_config(make_config(rate_limit_per_min=7), config_file)
    stat = config_file.stat()
    os.utime(config_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    clock.advance(60)
    await engine.tick()
    assert engine.config.monitor.rate_limit_per_min == 7


async def test_config_hot_reload_survives_invalid_yaml(store: MonitorStore, tmp_path) -> None:
    import os

    add_target(store)
    config_file = tmp_path / "config.yaml"
    save_config(make_config(), config_file)
    engine, clock = build_engine(store, config_path=config_file)
    await engine.tick()

    config_file.write_text("monitor: [broken\n", encoding="utf-8")
    stat = config_file.stat()
    os.utime(config_file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    clock.advance(60)
    await engine.tick()
    # 非法配置沿用旧值，引擎不崩
    assert engine.config.monitor.rate_limit_per_min == 100
