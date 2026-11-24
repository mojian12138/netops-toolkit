"""netmon 进程 CLI 测试：--status / --once。

``--once`` 会真实执行一次 ``/sbin/ping 127.0.0.1``（macOS 无需提权，亚秒级返回），
是引擎「发现 → 探测 → 状态机 → 落库」的最小真机闭环；其余全部走临时数据目录，
不触碰真实用户数据。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from netops.core.db import Database
from netops.core.monitor_db import MonitorStore
from netops.core.scheduler import ENGINE_HEARTBEAT_KEY
from netops.netmon import __main__ as netmon_main
from netops.platform_.os_layer import data_dir

PING_BIN = Path("/sbin/ping")


@pytest.fixture()
def store() -> MonitorStore:
    """conftest 已把 NETOPS_DATA_DIR 指到临时目录；CLI 与本夹具共用同一份库。"""
    database = Database(data_dir() / netmon_main.DB_FILENAME)
    database.connect()
    yield MonitorStore(database)
    database.close()


def _clean(store: MonitorStore) -> None:
    for target in store.targets():
        store.delete_target(target.id)


def test_status_never_started(store: MonitorStore, capsys) -> None:
    _clean(store)
    code = netmon_main.main(["--status"])
    out = capsys.readouterr().out
    assert code == 0
    assert "从未启动" in out
    assert "共 0 个目标" in out


def test_status_lists_targets_and_states(store: MonitorStore, capsys) -> None:
    _clean(store)
    store.add_target(name="CLI-ICMP", address="127.0.0.1", probe_type="icmp", interval_s=30)
    store.set_meta(ENGINE_HEARTBEAT_KEY, "1800000000.000")
    code = netmon_main.main(["--status"])
    out = capsys.readouterr().out
    assert code == 0
    assert "CLI-ICMP" in out
    assert "UNKNOWN" in out
    assert "共 1 个目标" in out


@pytest.mark.skipif(not PING_BIN.exists(), reason="需要 /sbin/ping（macOS）")
def test_once_runs_real_probe_cycle(store: MonitorStore) -> None:
    """真机最小闭环：--once 探测 127.0.0.1 → 状态落库为 UP。"""
    _clean(store)
    target = store.add_target(
        name="E2E-LOCAL", address="127.0.0.1", probe_type="icmp", interval_s=30
    )
    try:
        code = netmon_main.main(["--once"])
        assert code == 0
        state = store.state(target.id)
        assert state.state == "UP"
        assert state.last_latency_ms is not None and state.last_latency_ms >= 0
        samples = store.recent_samples(target.id)
        assert len(samples) == 1 and samples[0].ok is True
    finally:
        store.delete_target(target.id)


@pytest.mark.skipif(not PING_BIN.exists(), reason="需要 /sbin/ping（macOS）")
def test_once_records_event_on_transition(store: MonitorStore) -> None:
    _clean(store)
    target = store.add_target(
        name="E2E-LOCAL2", address="127.0.0.1", probe_type="icmp", interval_s=30
    )
    try:
        assert netmon_main.main(["--once"]) == 0
        events = store.events(limit=5, target_id=target.id)
        assert events and events[0].to_state == "UP"
        assert events[0].severity == "info"
    finally:
        store.delete_target(target.id)


def test_status_report_includes_queue_and_config(store: MonitorStore) -> None:
    from netops.core.config import default_config

    report = netmon_main.engine_status_report(store, default_config())
    assert report["targets"] == []
    assert report["queue"] == {}
    assert "config_path" in report
