"""监控数据层单测：目标 CRUD、状态快照、探测明细、事件、通知队列与统计。"""

from __future__ import annotations

import pytest

from netops.core.db import Database
from netops.core.monitor_db import (
    QUEUE_DEAD,
    QUEUE_PENDING,
    QUEUE_SENDING,
    QUEUE_SENT,
    STATE_DOWN,
    STATE_UP,
    MonitorStore,
    MonitorStoreError,
    MonitorTarget,
    NotifyLogEntry,
    ProbeSample,
    TargetState,
)

NOW = 1_800_000_000.0


@pytest.fixture()
def store(tmp_path) -> MonitorStore:
    database = Database(tmp_path / "monitor.sqlite3")
    database.connect()
    yield MonitorStore(database)
    database.close()


def _add(store: MonitorStore, name: str = "SW-01", **kwargs) -> MonitorTarget:
    params = {"timeout_s": 3.0}
    params.update(kwargs.pop("params", {}))
    return store.add_target(
        name=name,
        address=kwargs.pop("address", "10.0.0.1"),
        probe_type=kwargs.pop("probe_type", "icmp"),
        params=params,
        **kwargs,
    )


# -- 目标 ---------------------------------------------------------------------


def test_add_target_defaults(store: MonitorStore) -> None:
    target = _add(store)
    assert target.name == "SW-01"
    assert target.interval_s == 30
    assert target.fail_threshold == 3
    assert target.recover_threshold == 2
    assert target.enabled is True
    assert target.params == {"timeout_s": 3.0}


def test_add_target_creates_state_row(store: MonitorStore) -> None:
    target = _add(store)
    assert store.state(target.id).state == "UNKNOWN"


def test_duplicate_target_name_rejected(store: MonitorStore) -> None:
    _add(store)
    with pytest.raises(MonitorStoreError, match="已存在"):
        _add(store)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"name": "  "}, "目标名称"),
        ({"address": ""}, "目标地址"),
        ({"interval_s": 1}, "探测周期"),
        ({"fail_threshold": 0}, "失败阈值"),
        ({"recover_threshold": 99}, "恢复阈值"),
    ],
)
def test_add_target_validation(store: MonitorStore, kwargs, message: str) -> None:
    payload = {"name": "X", "address": "1.1.1.1", **kwargs}
    with pytest.raises(MonitorStoreError, match=message):
        store.add_target(**payload)


def test_update_target_fields(store: MonitorStore) -> None:
    target = _add(store)
    updated = store.update_target(
        target.id, interval_s=60, tags=["core", "机房A"], enabled=False, depends_on=[7]
    )
    assert updated.interval_s == 60
    assert updated.tags == ("core", "机房A")
    assert updated.enabled is False
    assert updated.depends_on == (7,)
    assert updated.updated_at >= target.updated_at


def test_update_target_rejects_unknown_field(store: MonitorStore) -> None:
    target = _add(store)
    with pytest.raises(MonitorStoreError, match="不支持更新"):
        store.update_target(target.id, bogus=1)


def test_update_target_duplicate_name_rejected(store: MonitorStore) -> None:
    first = _add(store, "A", address="10.0.0.1")
    _add(store, "B", address="10.0.0.2")
    with pytest.raises(MonitorStoreError, match="已存在"):
        store.update_target(first.id, name="B")


def test_targets_ordered_and_filtered(store: MonitorStore) -> None:
    _add(store, "B", address="10.0.0.2", group_name="access")
    _add(store, "A", address="10.0.0.1", group_name="core")
    disabled = _add(store, "C", address="10.0.0.3", enabled=False)
    # 排序规则：先分组名、再目标名；没有分组的目标排最前
    assert [target.name for target in store.targets()] == ["C", "B", "A"]
    assert [target.name for target in store.targets(enabled_only=True)] == ["B", "A"]
    assert disabled.enabled is False


def test_target_by_name(store: MonitorStore) -> None:
    target = _add(store)
    assert store.target_by_name("SW-01") == target
    assert store.target_by_name("nope") is None


def test_endpoint_includes_tcp_port(store: MonitorStore) -> None:
    target = _add(store, probe_type="tcp", address="10.0.0.9", params={"port": 443}, name="WEB")
    assert target.endpoint == "10.0.0.9:443"


def test_delete_target_cascades_state_and_samples(store: MonitorStore) -> None:
    target = _add(store)
    store.record_sample(ProbeSample(target_id=target.id, ts=NOW, ok=True))
    assert store.delete_target(target.id)
    assert store.target(target.id) is None
    assert store.states() == {}
    assert store.recent_samples(target.id) == []
    assert store.delete_target(target.id) is False


# -- 状态 ---------------------------------------------------------------------


def test_save_state_round_trip(store: MonitorStore) -> None:
    target = _add(store)
    state = TargetState(
        target_id=target.id,
        state=STATE_DOWN,
        since=NOW,
        last_change=NOW,
        consecutive_fail=3,
        last_check_ts=NOW,
        last_ok_ts=NOW - 600,
        last_latency_ms=12.5,
        last_detail="请求超时",
        last_notified_ts=NOW,
        last_notified_state=STATE_DOWN,
        suppressed_by=9,
        updated_at=NOW,
    )
    store.save_state(state)
    loaded = store.state(target.id)
    assert loaded.state == STATE_DOWN
    assert loaded.consecutive_fail == 3
    assert loaded.last_latency_ms == 12.5
    assert loaded.last_detail == "请求超时"
    assert loaded.suppressed_by == 9


def test_state_for_missing_target_returns_virtual_unknown(store: MonitorStore) -> None:
    """目标不存在时返回不落库的 UNKNOWN 快照，避免外键失败。"""
    state = store.state(999)
    assert state.state == "UNKNOWN"
    assert state.target_id == 999
    assert 999 not in store.states()


# -- 探测明细 -----------------------------------------------------------------


def test_record_and_read_samples(store: MonitorStore) -> None:
    target = _add(store)
    for index in range(3):
        store.record_sample(
            ProbeSample(
                target_id=target.id,
                ts=NOW + index,
                ok=index != 1,
                latency_ms=float(index),
                detail=f"#{index}",
            )
        )
    samples = store.recent_samples(target.id, limit=2)
    assert len(samples) == 2
    assert samples[0].ts == NOW + 2
    assert samples[1].ok is False


def test_prune_results(store: MonitorStore) -> None:
    target = _add(store)
    store.record_sample(ProbeSample(target_id=target.id, ts=NOW - 10 * 86400, ok=True))
    store.record_sample(ProbeSample(target_id=target.id, ts=NOW, ok=True))
    removed = store.prune_results(retention_days=7, now=NOW)
    assert removed == 1
    assert len(store.recent_samples(target.id)) == 1


def test_latency_average(store: MonitorStore) -> None:
    target = _add(store)
    for latency in (10.0, 20.0, 30.0):
        store.record_sample(ProbeSample(target_id=target.id, ts=NOW, ok=True, latency_ms=latency))
    store.record_sample(ProbeSample(target_id=target.id, ts=NOW, ok=False))
    assert store.latency_average(now=NOW) == 20.0
    assert store.latency_average(now=NOW + 2 * 86400) is None


# -- 事件 ---------------------------------------------------------------------


def test_events_filters_and_counts(store: MonitorStore) -> None:
    target = _add(store)
    store.add_event(target_id=target.id, ts=NOW - 100, message="old")
    store.add_event(target_id=target.id, ts=NOW, message="new", suppressed=True)
    store.add_event(target_id=0, ts=NOW, kind="global", message="global")

    assert len(store.events(limit=10)) == 3
    assert len(store.events(limit=10, target_id=target.id)) == 2
    assert len(store.events(limit=10, include_suppressed=False)) == 2
    # count_events_since 只数未抑制事件：全局那条 + 更早的 old 不算（早于 NOW-1）
    assert store.count_events_since(NOW - 1) == 1


def test_event_row_to_dataclass(store: MonitorStore) -> None:
    target = _add(store)
    event_id = store.add_event(
        target_id=target.id,
        ts=NOW,
        from_state=STATE_UP,
        to_state=STATE_DOWN,
        severity="critical",
        message="掉线",
        root_cause_id=42,
        suppressed=False,
    )
    event = next(item for item in store.events(limit=5) if item.id == event_id)
    assert event.from_state == STATE_UP
    assert event.root_cause_id == 42
    assert event.suppressed is False


# -- 通知队列 -----------------------------------------------------------------


def _enqueue(store: MonitorStore, **kwargs) -> int:
    payload = {
        "channel_id": "pp",
        "title": "[故障] SW-01",
        "body": "正文",
        "severity": "critical",
        "now": NOW,
    }
    payload.update(kwargs)
    return store.enqueue(**payload)


def test_enqueue_and_due_items(store: MonitorStore) -> None:
    item_id = _enqueue(store)
    items = store.due_items(now=NOW)
    assert [item.id for item in items] == [item_id]
    assert items[0].status == QUEUE_PENDING
    assert items[0].refs == {}
    assert store.due_items(now=NOW - 1) == []


def test_claim_is_exclusive(store: MonitorStore) -> None:
    item_id = _enqueue(store)
    assert store.claim(item_id, now=NOW) is True
    assert store.claim(item_id, now=NOW) is False
    assert store.queue_items(status=QUEUE_SENDING)[0].id == item_id


def test_mark_sent(store: MonitorStore) -> None:
    item_id = _enqueue(store)
    store.claim(item_id, now=NOW)
    store.mark_sent(item_id, now=NOW + 1)
    item = store.queue_items(status=QUEUE_SENT)[0]
    assert item.sent_ts == NOW + 1


def test_mark_failed_schedules_retry(store: MonitorStore) -> None:
    item_id = _enqueue(store)
    store.claim(item_id, now=NOW)
    store.mark_failed(item_id, error="网络不可达", next_retry_ts=NOW + 30)
    item = store.queue_items(status=QUEUE_PENDING)[0]
    assert item.retries == 1
    assert item.last_error == "网络不可达"
    assert store.due_items(now=NOW) == []
    assert len(store.due_items(now=NOW + 30)) == 1


def test_mark_failed_dead(store: MonitorStore) -> None:
    item_id = _enqueue(store)
    store.claim(item_id, now=NOW)
    store.mark_failed(item_id, error="token 失效", next_retry_ts=NOW + 86400, dead=True)
    assert store.queue_items(status=QUEUE_DEAD)[0].id == item_id


def test_recover_stuck(store: MonitorStore) -> None:
    item_id = _enqueue(store)
    store.claim(item_id, now=NOW)
    assert store.recover_stuck(stale_s=300, now=NOW + 100) == 0
    assert store.recover_stuck(stale_s=300, now=NOW + 400) == 1
    assert store.queue_items(status=QUEUE_PENDING)[0].retries == 0


def test_requeue_resets_counters(store: MonitorStore) -> None:
    item_id = _enqueue(store)
    store.claim(item_id, now=NOW)
    store.mark_failed(item_id, error="x", next_retry_ts=NOW + 500)
    store.requeue(item_id, now=NOW + 1)
    item = store.queue_items()[0]
    assert item.status == QUEUE_PENDING
    assert item.retries == 0
    assert item.last_error == ""
    assert item.next_retry_ts == NOW + 1


def test_drop_and_clear_sent(store: MonitorStore) -> None:
    first = _enqueue(store)
    second = _enqueue(store, title="B")
    store.claim(second, now=NOW)
    store.mark_sent(second, now=NOW)
    assert store.clear_sent() == 1
    assert store.drop(first) is True
    assert store.drop(first) is False
    assert store.queue_items() == []


def test_queue_counts_and_stats(store: MonitorStore) -> None:
    target = _add(store)
    store.save_state(TargetState(target_id=target.id, state=STATE_DOWN, since=NOW))
    first = _enqueue(store, target_id=target.id)
    store.claim(first, now=NOW)
    store.mark_failed(first, error="x", next_retry_ts=NOW + 10)
    _enqueue(store, title="dead", severity="info")
    store.add_event(target_id=target.id, ts=NOW, message="down")

    assert store.queue_counts() == {QUEUE_PENDING: 2}
    stats = store.stats(now=NOW)
    assert stats.total == 1
    assert stats.enabled == 1
    assert stats.by_state[STATE_DOWN] == 1
    assert stats.queue_pending == 2
    assert stats.events_24h == 1


# -- 日志与元数据 -------------------------------------------------------------


def test_notify_log(store: MonitorStore) -> None:
    store.add_log(channel_id="pp", ok=True, severity="critical", title="A", latency_ms=12.0)
    store.add_log(channel_id="pp", ok=False, error="超时", title="B")
    entries = store.logs(limit=10)
    assert len(entries) == 2
    assert isinstance(entries[0], NotifyLogEntry)
    assert entries[0].ok is False
    assert entries[0].error == "超时"


def test_prune_logs(store: MonitorStore) -> None:
    store.add_log(channel_id="pp", ok=True, ts=NOW - 100 * 86400)
    store.add_log(channel_id="pp", ok=True, ts=NOW)
    assert store.prune_logs(retention_days=90, now=NOW) == 1
    assert len(store.logs()) == 1


def test_meta_round_trip(store: MonitorStore) -> None:
    assert store.get_meta("k") is None
    store.set_meta("k", "v")
    assert store.get_meta("k") == "v"
    store.set_meta("k", "w")
    assert store.get_meta("k") == "w"


def test_tags_accept_comma_string(store: MonitorStore) -> None:
    target = _add(store, tags="core, 机房A ,core")
    assert target.tags == ("core", "机房A")
