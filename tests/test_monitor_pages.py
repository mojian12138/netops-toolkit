"""监控四页 UI 测试（dashboard / targets / channels / queue）。

全部在离屏后端运行，用临时 SQLite 与内存钥匙串，不发真实网络请求、不碰真实配置。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from netops.core.config import (
    NotifyChannelConfig,
    NotifyPolicy,
    NotifyRoute,
    default_config,
    load_config,
    save_config,
)
from netops.core.contracts import NotifyMessage, SendResult
from netops.core.db import Database
from netops.core.monitor_db import MonitorStore
from netops.core.secrets import KeyringSecrets
from netops.ui.pages.channels_page import ChannelsPage
from netops.ui.pages.dashboard_page import DashboardPage
from netops.ui.pages.queue_page import QueuePage
from netops.ui.pages.targets_page import TargetsPage
from netops.ui.theme import apply_theme

WALL = 1_800_000_000.0


@pytest.fixture(scope="module")
def app() -> QApplication:
    application = QApplication.instance() or QApplication(["pytest"])
    apply_theme(application)
    return application


class _MemoryBackend:
    """内存钥匙串后端：不碰 macOS Keychain。"""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service_name: str, username: str) -> str | None:
        return self.store.get((service_name, username))

    def set_password(self, service_name: str, username: str, password: str) -> None:
        self.store[(service_name, username)] = password

    def delete_password(self, service_name: str, username: str) -> None:
        self.store.pop((service_name, username), None)


@pytest.fixture()
def store(tmp_path) -> MonitorStore:
    database = Database(tmp_path / "monitor-ui.sqlite3")
    database.connect()
    monitor = MonitorStore(database)
    up = monitor.add_target(
        name="A-CORE",
        address="10.0.0.1",
        probe_type="icmp",
        group_name="核心层",
        tags=["core"],
        interval_s=30,
    )
    down = monitor.add_target(
        name="B-ACC",
        address="10.0.0.2",
        probe_type="tcp",
        params={"port": 443},
        group_name="接入层",
        tags=["access"],
        interval_s=60,
        depends_on=(up.id,),
    )
    monitor.save_state(
        __import__("netops.core.monitor_db", fromlist=["TargetState"]).TargetState(
            target_id=up.id, state="UP", since=WALL - 600, last_check_ts=WALL, last_latency_ms=1.5
        )
    )
    monitor.save_state(
        __import__("netops.core.monitor_db", fromlist=["TargetState"]).TargetState(
            target_id=down.id,
            state="DOWN",
            since=WALL - 300,
            last_check_ts=WALL,
            last_detail="连接被拒绝",
        )
    )
    monitor.add_event(
        target_id=down.id,
        ts=WALL,
        from_state="UP",
        to_state="DOWN",
        severity="critical",
        message="接入交换机掉线",
    )
    monitor.add_event(
        target_id=down.id,
        ts=WALL - 10,
        from_state="UP",
        to_state="DOWN",
        severity="critical",
        message="被上游抑制",
        suppressed=True,
        suppress_reason="上游故障抑制：A-CORE",
    )
    monitor.enqueue(
        channel_id="pp",
        title="[故障] B-ACC",
        body="正文",
        severity="critical",
        target_id=down.id,
        now=WALL,
    )
    monitor.add_log(
        channel_id="pp", ok=True, severity="critical", title="[故障] B-ACC", latency_ms=120.0
    )
    yield monitor
    database.close()


@pytest.fixture()
def config_file(tmp_path) -> Path:
    path = tmp_path / "config.yaml"
    config = default_config()
    config = type(config)(
        monitor=config.monitor,
        notify_channels=(
            NotifyChannelConfig(
                id="pp",
                channel_id="pushplus",
                enabled=True,
                config={"token_ref": "keyring:netops/pp"},
            ),
        ),
        notify_policies=(
            NotifyPolicy(
                name="核心设备",
                tags=("core",),
                routes=(NotifyRoute("critical", ("pp",), 15),),
                quiet_hours=("23:00-07:00",),
            ),
        ),
    )
    save_config(config, path)
    return path


def _flush(page, app) -> None:
    """等后台任务结束并把排队中的 Qt 信号派发到主线程。"""
    page._runner.wait_for_idle(3000)
    app.processEvents()


class _FakeNotifier:
    """假推送渠道：记录调用，不发网络请求。"""

    calls: list = []

    async def send(self, msg: NotifyMessage, cfg: dict) -> SendResult:
        _FakeNotifier.calls.append((msg, cfg))
        return SendResult(ok=True)


class _FailingNotifier:
    async def send(self, msg: NotifyMessage, cfg: dict) -> SendResult:
        return SendResult(ok=False, error="token 无效", retryable=False)


# -- DashboardPage ------------------------------------------------------------


def test_dashboard_metrics_and_tables(app, store) -> None:
    page = DashboardPage(db=store.database)
    try:
        page.refresh()
        total, ok, bad, suspect, queue, engine = page.metrics()
        assert total == "2"
        assert ok == "1"
        assert bad == "1"
        assert queue == "1"
        assert engine in ("运行中", "未运行")

        rows = page.status_rows()
        assert len(rows) == 2
        names = [row[0] for row in rows]
        assert "A-CORE" in names and "B-ACC" in names
        core_row = next(row for row in rows if row[0] == "A-CORE")
        assert core_row[3] == "正常"
        assert core_row[4] == "1.5"
        acc_row = next(row for row in rows if row[0] == "B-ACC")
        assert acc_row[3] == "故障"
        assert acc_row[1] == "10.0.0.2:443"

        events = page.event_rows()
        assert len(events) == 2
        assert any("上游故障抑制" in row[4] for row in events)
    finally:
        page.shutdown()


def test_dashboard_without_database(app) -> None:
    page = DashboardPage(db=None)
    try:
        page.refresh()
        assert page.metrics() == ("0", "0", "0", "0", "0", "—")
        assert page.status_rows() == []
        assert page.event_rows() == []
        assert page.unavailable_notice.isVisible() or not page.unavailable_notice.isHidden()
    finally:
        page.shutdown()


# -- TargetsPage --------------------------------------------------------------


def test_targets_page_lists_targets(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        rows = page.table_rows()
        assert len(rows) == 2
        # 列：名称 / 地址 / 状态 / 波动 / 周期 / 类型 / 端口 / 最近检查
        acc = next(row for row in rows if row[0] == "B-ACC")
        assert acc[1] == "10.0.0.2:443"
        assert acc[2] == "故障"
        assert acc[4] == "60"
        assert acc[5] == "TCP 端口"
        assert acc[6] == "443"
        core = next(row for row in rows if row[0] == "A-CORE")
        assert core[2] == "正常"
        assert core[3] == "—"
    finally:
        page.shutdown()


def test_targets_page_quick_add_ip(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        page.quick_input.setText("192.168.1.1")
        assert page.quick_add() is True
        target = store.target_by_name("192.168.1.1")
        assert target is not None
        assert target.probe_type == "icmp"
        assert target.params == {}
        assert target.interval_s == 30
        assert page.quick_input.text() == ""
    finally:
        page.shutdown()


def test_targets_page_quick_add_host_port_uses_tcp(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        page.quick_input.setText("gw.example.com:8443")
        assert page.quick_add() is True
        target = store.target_by_name("gw.example.com:8443")
        assert target is not None
        assert target.probe_type == "tcp"
        assert target.params == {"port": 8443}
    finally:
        page.shutdown()


def test_targets_page_quick_add_url_strips_scheme_and_path(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        page.quick_input.setText("https://www.example.com/status")
        assert page.quick_add() is True
        assert store.target_by_name("www.example.com") is not None
    finally:
        page.shutdown()


def test_targets_page_quick_add_duplicate_shows_error(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        page.quick_input.setText("A-CORE")
        assert page.quick_add() is False
        assert "已存在" in page.error_text()
    finally:
        page.shutdown()


def test_targets_page_quick_add_empty_shows_error(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        page.quick_input.setText("   ")
        assert page.quick_add() is False
        assert "输入" in page.error_text()
    finally:
        page.shutdown()


def test_targets_page_edit_selected_expands_advanced(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        page.refresh()
        page.table.selectRow(0)
        assert page.edit_selected() is True
        assert page.advanced.toggle_button.isChecked()
        assert "保存修改" in page.status_label.text()
    finally:
        page.shutdown()


def test_targets_page_add_and_delete(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        page.name_input.setText("C-NEW")
        page.address_input.setText("10.0.0.3")
        page.interval_spin.setValue(45)
        assert page.add_target() is True
        assert any(row[0] == "C-NEW" for row in page.table_rows())

        assert page.select_target("C-NEW") is True
        assert page.name_input.text() == "C-NEW"
        assert page.interval_spin.value() == 45
        assert page.delete_target() is True
        assert not any(row[0] == "C-NEW" for row in page.table_rows())
    finally:
        page.shutdown()


def test_targets_page_update_existing(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        assert page.select_target("A-CORE") is True
        page.interval_spin.setValue(90)
        page.group_input.setText("核心机房")
        assert page.save_target() is True
        target = store.target_by_name("A-CORE")
        assert target is not None
        assert target.interval_s == 90
        assert target.group_name == "核心机房"
    finally:
        page.shutdown()


def test_targets_page_duplicate_name_shows_error(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        page.name_input.setText("A-CORE")
        page.address_input.setText("10.0.0.9")
        assert page.add_target() is False
        assert "已存在" in page.error_text()
    finally:
        page.shutdown()


def test_targets_page_flap_column_shows_count(app, store) -> None:
    from netops.core.monitor_db import TargetState

    store.save_state(
        TargetState(
            target_id=store.target_by_name("B-ACC").id,  # type: ignore[union-attr]
            state="FLAPPING",
            since=WALL - 30,
            flap_count=3,
        )
    )
    page = TargetsPage(db=store.database)
    try:
        page.refresh()
        acc = next(row for row in page.table_rows() if row[0] == "B-ACC")
        assert acc[2] == "网络波动"
        assert acc[3] == "3 次"
    finally:
        page.shutdown()


def test_targets_page_toggle_enabled(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        assert page.select_target("B-ACC") is True
        assert page.toggle_target() is True
        target = store.target_by_name("B-ACC")
        assert target is not None and target.enabled is False
    finally:
        page.shutdown()


def test_targets_page_tcp_port_stored(app, store) -> None:
    page = TargetsPage(db=store.database)
    try:
        page.name_input.setText("D-TCP")
        page.address_input.setText("10.0.0.4")
        page.probe_combo.setCurrentIndex(page.probe_combo.findData("tcp"))
        page.port_spin.setValue(8443)
        assert page.add_target() is True
        target = store.target_by_name("D-TCP")
        assert target is not None
        assert target.probe_type == "tcp"
        assert target.params["port"] == 8443
    finally:
        page.shutdown()


def test_targets_page_without_database_disables_writes(app) -> None:
    page = TargetsPage(db=None)
    try:
        assert not page.add_button.isEnabled()
        assert not page.save_button.isEnabled()
        assert not page.delete_button.isEnabled()
        assert page.add_target() is False
    finally:
        page.shutdown()


# -- ChannelsPage -------------------------------------------------------------


def test_channels_page_lists_channels(app, config_file) -> None:
    page = ChannelsPage(config_path=config_file)
    try:
        rows = page.channel_rows()
        assert len(rows) == 1
        assert rows[0][0] == "pp"
        assert rows[0][1] == "PushPlus（微信）"
        assert rows[0][2] == "是"
        assert "keyring:" in rows[0][3]
        assert "明文" not in rows[0][3]
    finally:
        page.shutdown()


def test_channels_page_shows_policies(app, config_file) -> None:
    page = ChannelsPage(config_path=config_file)
    try:
        policies = page.policy_rows()
        assert len(policies) == 1
        assert policies[0][0] == "核心设备"
        assert policies[0][1] == "core"
        assert "critical" in policies[0][2]
        assert policies[0][4] == "23:00-07:00"
    finally:
        page.shutdown()


def test_channels_page_save_writes_keyring_ref_only(app, config_file) -> None:
    backend = _MemoryBackend()
    page = ChannelsPage(config_path=config_file, secrets=KeyringSecrets(backend=backend))
    try:
        page.id_input.setText("pp2")
        page.token_input.setText("super-secret-token")
        page.enabled_check.setChecked(True)
        assert page.save_channel() is True

        # 钥匙串里有明文，配置文件里只有引用
        assert backend.store[("netops", "pp2")] == "super-secret-token"
        text = config_file.read_text(encoding="utf-8")
        assert "super-secret-token" not in text
        assert "keyring:netops/pp2" in text

        reloaded = load_config(config_file)
        channel = reloaded.channel_by_id("pp2")
        assert channel is not None and channel.enabled is True
        assert channel.config["token_ref"] == "keyring:netops/pp2"
    finally:
        page.shutdown()


def test_channels_page_save_without_token_keeps_existing_ref(app, config_file) -> None:
    backend = _MemoryBackend()
    backend.set_password("netops", "pp", "old-token")
    page = ChannelsPage(config_path=config_file, secrets=KeyringSecrets(backend=backend))
    try:
        assert page.select_channel("pp") is True
        page.enabled_check.setChecked(False)
        assert page.save_channel() is True
        reloaded = load_config(config_file)
        channel = reloaded.channel_by_id("pp")
        assert channel is not None
        assert channel.enabled is False
        assert channel.config["token_ref"] == "keyring:netops/pp"
    finally:
        page.shutdown()


def test_channels_page_send_test_message(app, config_file) -> None:
    _FakeNotifier.calls = []
    page = ChannelsPage(config_path=config_file, notifier_factory=_FakeNotifier)
    try:
        assert page.select_channel("pp") is True
        page.send_test()
        _flush(page, app)
        assert _FakeNotifier.calls, "测试消息应调用推送渠道"
        assert "已发送" in page.status_text()
    finally:
        page.shutdown()


def test_channels_page_send_failure_shows_error(app, config_file) -> None:
    page = ChannelsPage(config_path=config_file, notifier_factory=_FailingNotifier)
    try:
        assert page.select_channel("pp") is True
        page.send_test()
        _flush(page, app)
        assert "token 无效" in page.error_text()
    finally:
        page.shutdown()


def test_channels_page_delete_referenced_channel_is_blocked(app, config_file) -> None:
    """仍被策略引用的渠道不允许删除——否则策略会指向不存在的渠道。"""
    page = ChannelsPage(config_path=config_file)
    try:
        assert page.select_channel("pp") is True
        assert page.delete_channel() is False
        assert "不存在的渠道" in page.error_text() or "引用" in page.error_text()
        assert load_config(config_file).channel_by_id("pp") is not None
    finally:
        page.shutdown()


def test_channels_page_delete_unreferenced_channel(app, config_file) -> None:
    config = load_config(config_file)
    save_config(
        type(config)(
            monitor=config.monitor,
            notify_channels=(
                NotifyChannelConfig(id="solo", channel_id="pushplus", enabled=True, config={}),
            ),
            notify_policies=(),
        ),
        config_file,
    )
    page = ChannelsPage(config_path=config_file)
    try:
        assert page.select_channel("solo") is True
        assert page.delete_channel() is True
        assert page.channel_rows() == []
        assert load_config(config_file).channel_by_id("solo") is None
    finally:
        page.shutdown()


def test_channels_page_requires_channel_id(app, config_file) -> None:
    page = ChannelsPage(config_path=config_file)
    try:
        page.id_input.setText("")
        assert page.save_channel() is False
        assert "不能为空" in page.error_text()
    finally:
        page.shutdown()


# -- QueuePage ----------------------------------------------------------------


def test_queue_page_lists_queue_and_logs(app, store) -> None:
    page = QueuePage(db=store.database)
    try:
        page.refresh()
        rows = page.queue_rows()
        assert len(rows) == 1
        assert rows[0][0] == "1"
        assert rows[0][2] == "pp"
        assert rows[0][5] == "待发送"
        logs = page.log_rows()
        assert len(logs) == 1
        assert logs[0][3] == "成功"
        assert logs[0][4] == "120"
    finally:
        page.shutdown()


def test_queue_page_requeue_and_drop(app, store) -> None:
    page = QueuePage(db=store.database)
    try:
        page.queue_table.selectRow(0)
        assert page.requeue_selected() is True
        assert page.queue_rows()[0][5] == "待发送"
        page.queue_table.selectRow(0)
        assert page.drop_selected() is True
        assert page.queue_rows() == []
    finally:
        page.shutdown()


def test_queue_page_requeue_without_selection_shows_error(app, store) -> None:
    page = QueuePage(db=store.database)
    try:
        assert page.requeue_selected() is False
        assert "选择" in page.error_text()
    finally:
        page.shutdown()


def test_queue_page_clear_sent(app, store) -> None:
    item_id = store.enqueue(channel_id="pp", title="已发送", body="x", now=WALL)
    store.claim(item_id, now=WALL)
    store.mark_sent(item_id, now=WALL)
    page = QueuePage(db=store.database)
    try:
        page.refresh()
        assert any(row[5] == "已发送" for row in page.queue_rows())
        assert page.clear_sent() == 1
        assert not any(row[5] == "已发送" for row in page.queue_rows())
    finally:
        page.shutdown()


def test_queue_page_filter(app, store) -> None:
    dead_id = store.enqueue(channel_id="pp", title="死信", body="x", now=WALL)
    store.claim(dead_id, now=WALL)
    store.mark_failed(dead_id, error="失败", next_retry_ts=WALL, dead=True)
    page = QueuePage(db=store.database)
    try:
        page.refresh()
        assert len(page.queue_rows()) == 2
        index = page.filter_combo.findData("dead")
        page.filter_combo.setCurrentIndex(index)
        page.refresh()
        assert len(page.queue_rows()) == 1
        assert page.queue_rows()[0][5] == "失败"
    finally:
        page.shutdown()


def test_queue_page_without_database(app) -> None:
    page = QueuePage(db=None)
    try:
        page.refresh()
        assert page.queue_rows() == []
        assert page.log_rows() == []
    finally:
        page.shutdown()


def test_monitor_pages_do_not_block_on_store(app, store) -> None:
    """页面读取的是同一份数据库；引擎进程写入后页面刷新即可看到。"""
    page = DashboardPage(db=store.database)
    try:
        page.refresh()
        before = page.metrics()[0]
        store.add_target(name="E-NEW", address="10.0.0.5", probe_type="icmp")
        page.refresh()
        assert page.metrics()[0] == str(int(before) + 1)
    finally:
        page.shutdown()


def test_engine_status_visible_on_dashboard(app, store) -> None:
    store.set_meta("engine_heartbeat_ts", f"{time.time():.3f}")
    page = DashboardPage(db=store.database)
    try:
        page.refresh()
        assert page.metrics()[5] == "运行中"
    finally:
        page.shutdown()
