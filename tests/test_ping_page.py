"""Ping 页面测试（diag.ping）：全部用假 runner，不发起真实网络请求。"""

from __future__ import annotations

import csv

import pytest
from PyQt6.QtWidgets import QApplication

from netops.platform_.os_layer import CommandError, PingReply, PingResult
from netops.ui.pages.ping_page import PingPage
from netops.ui.theme import apply_theme


@pytest.fixture(scope="module")
def app() -> QApplication:
    application = QApplication.instance() or QApplication(["pytest"])
    apply_theme(application)
    return application


@pytest.fixture()
def page(app) -> PingPage:
    widget = PingPage()
    # 必须 show：未显示的 widget 没有真实视口高度，收起设置时表格高度不会变化。
    widget.resize(1240, 900)
    widget.show()
    _settle(widget)
    yield widget
    widget.shutdown()
    widget.deleteLater()


def _ok(target: str, rtt: float = 1.5, ttl: int = 64) -> PingResult:
    reply = PingReply(seq=0, ttl=ttl, rtt_ms=rtt, from_addr=target)
    return PingResult(
        target=target,
        replies=(reply,),
        transmitted=1,
        received=1,
        packet_loss=0.0,
        min_ms=rtt,
        avg_ms=rtt,
        max_ms=rtt,
    )


def _timeout(target: str) -> PingResult:
    reply = PingReply(seq=0, ttl=None, rtt_ms=None, from_addr="", timed_out=True)
    return PingResult(
        target=target,
        replies=(reply,),
        transmitted=1,
        received=0,
        packet_loss=100.0,
        min_ms=None,
        avg_ms=None,
        max_ms=None,
    )


class FakeRunner:
    def __init__(self, mapping: dict[str, PingResult | Exception] | None = None) -> None:
        self.mapping = mapping or {}
        self.calls: list[str] = []

    def __call__(self, target: str, **kwargs) -> PingResult:
        self.calls.append(target)
        value = self.mapping.get(target)
        if isinstance(value, Exception):
            raise value
        return value if value is not None else _ok(target)


def _run(page: PingPage, targets: str, *, rounds: int = 2, runner=None) -> None:
    page.runner_factory = runner or FakeRunner()
    page.set_targets(targets)
    page.set_rounds(rounds)
    page.interval_spin.setValue(200)
    assert page.start()
    page.run_blocking()


def test_initial_state(page: PingPage) -> None:
    assert page.state() == "idle"
    assert page.start_button.isEnabled()
    assert page.summary_model.rowCount() == 0
    assert page.export_csv_button.isEnabled() is False
    assert not page.pause_button.isEnabled()
    assert not page.stop_button.isEnabled()
    assert not page.export_csv_button.isEnabled()
    assert page.status_text() == "等待开始"
    assert page.detail_table.isHidden(), "逐条明细默认关闭，避免大批量时逐样本写表"


def test_invalid_targets_show_error_and_do_not_start(page: PingPage) -> None:
    page.set_targets("192.168.1.999")
    assert page.start() is False
    assert "不是合法 IPv4" in page.error_text()
    assert page.state() == "idle"


def test_empty_targets_show_error(page: PingPage) -> None:
    page.set_targets("  \n# 注释\n")
    assert page.start() is False
    assert "至少输入一个" in page.error_text()


def test_single_target_fills_summary_and_detail(page: PingPage) -> None:
    _run(page, "127.0.0.1", rounds=2)

    assert page.state() == "finished"
    rows = page.summary_rows()
    assert len(rows) == 1
    assert rows[0][0] == "在线"
    assert rows[0][1] == "127.0.0.1"
    assert rows[0][2:7] == ["1.500", "1.500", "1.500", "1.500", "0.0%"]
    assert rows[0][7:9] == ["2 / 2", "0"]
    assert page.detail_rows() == []
    assert page.export_csv_button.isEnabled()


def test_batch_targets_all_appear(page: PingPage) -> None:
    runner = FakeRunner()
    _run(page, "192.168.1.1, 192.168.1.2\n10.0.0.1", rounds=1, runner=runner)

    assert sorted(runner.calls) == ["10.0.0.1", "192.168.1.1", "192.168.1.2"]
    assert [row[1] for row in page.summary_rows()] == ["192.168.1.1", "192.168.1.2", "10.0.0.1"]
    assert [row[0] for row in page.summary_rows()] == ["在线"] * 3


def test_timeout_marks_row_and_loss(page: PingPage) -> None:
    _run(page, "10.0.0.1", rounds=2, runner=FakeRunner({"10.0.0.1": _timeout("10.0.0.1")}))

    row = page.summary_rows()[0]
    assert row[0] == "超时"
    assert row[1] == "10.0.0.1"
    assert row[6] == "100.0%"
    assert row[7:9] == ["0 / 2", "2"]
    assert page.detail_rows() == []


def test_runner_error_is_reported(page: PingPage) -> None:
    _run(page, "10.0.0.9", rounds=1, runner=FakeRunner({"10.0.0.9": CommandError("命令执行超时")}))

    row = page.summary_rows()[0]
    assert row[0] == "错误"
    assert row[1] == "10.0.0.9"
    assert page.detail_rows() == []


def test_status_line_reports_totals(page: PingPage) -> None:
    _run(page, "1.1.1.1", rounds=2)
    assert page.status_text().startswith("探测结束：2 轮，发送 2 / 接收 2 / 丢包 0.0%")


def test_pause_and_resume_toggle_state(page: PingPage) -> None:
    page.runner_factory = FakeRunner()
    page.set_targets("1.1.1.1")
    page.set_rounds(5)
    page.interval_spin.setValue(200)
    assert page.start()
    page.toggle_pause()
    assert page.state() == "paused"
    assert page.pause_button.text() == "继续"
    page.toggle_pause()
    assert page.state() == "running"
    page.stop()
    page.run_blocking()


def test_stop_ends_session_early(page: PingPage) -> None:
    page.runner_factory = FakeRunner()
    page.set_targets("1.1.1.1")
    page.set_rounds(100)
    page.interval_spin.setValue(200)
    assert page.start()
    page.stop()
    page.run_blocking()

    assert page.state() == "finished"
    assert "已手动停止" in page.status_text()
    report = page.report()
    assert report is not None
    assert report.cancelled
    assert report.rounds_done < 100


def test_clear_results_resets_tables(page: PingPage) -> None:
    _run(page, "1.1.1.1", rounds=1)
    page.clear_results()
    assert page.summary_rows() == []
    assert page.detail_rows() == []
    assert page.report() is None
    assert not page.export_csv_button.isEnabled()


def test_export_csv_contains_timestamp_rtt_ttl(page: PingPage, tmp_path) -> None:
    _run(page, "1.1.1.1", rounds=2)
    target = tmp_path / "ping.csv"
    assert page.export_csv(target) == 1

    with target.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == [
        "状态",
        "目标",
        "最近 RTT (ms)",
        "平均 RTT (ms)",
        "最小 (ms)",
        "最大 (ms)",
        "丢包率",
        "成功 / 失败",
        "连续失败",
        "备注",
    ]
    assert rows[1][0:3] == ["在线", "1.1.1.1", "1.500"]
    assert rows[1][7] == "2 / 2"
    assert target.read_bytes()[:3] == b"\xef\xbb\xbf"


def test_export_markdown_contains_statistics(page: PingPage, tmp_path) -> None:
    _run(page, "1.1.1.1", rounds=2)
    target = tmp_path / "ping.md"
    assert page.export_markdown(target) > 0
    text = target.read_text(encoding="utf-8")
    assert "# Ping 探测报告" in text
    assert "合计：发送 2 / 接收 2 / 丢包 0.0%" in text
    assert "| 1.1.1.1 | 2 | 2 | 0.0% |" in text


def test_export_without_report_is_noop(page: PingPage, tmp_path) -> None:
    assert page.export_csv(tmp_path / "a.csv") == 0
    assert page.export_markdown(tmp_path / "a.md") == 0
    assert not (tmp_path / "a.csv").exists()
    assert not (tmp_path / "a.md").exists()


def test_main_view_has_no_trend_chart(page: PingPage) -> None:
    """主视图把空间留给批量目标表，不创建折线图。"""
    from netops.ui.widgets.trend import RttTrendChart

    assert not page.findChildren(RttTrendChart)
    assert page.summary_table.model().rowCount() == 0


def test_target_line_parser_keeps_legacy_lists_and_device_descriptions(page: PingPage) -> None:
    from netops.ui.pages.ping_page import _parse_target_lines

    assert _parse_target_lines("192.168.1.1, 192.168.1.2\n10.0.0.1", limit=10) == (
        ("192.168.1.1", ""),
        ("192.168.1.2", ""),
        ("10.0.0.1", ""),
    )
    assert _parse_target_lines("10.0.0.1 核心交换机", limit=10) == (("10.0.0.1", "核心交换机"),)


def test_import_targets_from_text_file(page: PingPage, tmp_path) -> None:
    target_file = tmp_path / "targets.txt"
    target_file.write_text("10.0.0.1 CORE\n10.0.0.2 AGG\n# ignored\n", encoding="utf-8")
    assert page.import_targets(target_file) == 2
    assert page.targets_input.toPlainText().splitlines() == ["10.0.0.1", "10.0.0.2"]
    page.runner_factory = FakeRunner()
    assert page.start()
    page.stop()
    page.run_blocking()
    assert [row[9] for row in page.summary_rows()] == ["CORE", "AGG"]


def test_copy_selected_targets_and_filter(page: PingPage) -> None:
    _run(
        page, "10.0.0.1\n10.0.0.2", rounds=1, runner=FakeRunner({"10.0.0.2": _timeout("10.0.0.2")})
    )
    page.filter_combo.setCurrentIndex(1)
    assert page.summary_table.isRowHidden(0) is False
    assert page.summary_table.isRowHidden(1) is True
    page.summary_table.selectRow(0)
    assert page.copy_selected_targets() == "10.0.0.1"


def test_import_and_normalize_preserve_device_remarks(page: PingPage, tmp_path) -> None:
    source = tmp_path / "devices.csv"
    source.write_text("10.0.0.1,CORE-SW\n10.0.0.2,ACCESS-SW\n", encoding="utf-8")
    assert page.import_targets(source) == 2
    assert page.targets_input.toPlainText().splitlines() == ["10.0.0.1", "10.0.0.2"]
    assert page.normalize_targets() == 2
    page.runner_factory = FakeRunner()
    assert page.start()
    page.stop()
    page.run_blocking()
    rows = page.summary_rows()
    assert [row[9] for row in rows] == ["CORE-SW", "ACCESS-SW"]


def test_large_batch_keeps_table_virtualized_and_chart_free(page: PingPage) -> None:
    from netops.ui.widgets.trend import RttTrendChart

    targets = "\n".join(f"10.20.{i // 254}.{i % 254 + 1}" for i in range(200))
    page.runner_factory = FakeRunner()
    page.set_targets(targets)
    page.set_rounds(1)
    page.interval_spin.setValue(200)
    assert page.start()
    page.run_blocking()
    assert page.summary_model.rowCount() == 200
    assert len(page.summary_rows()) == 200
    assert page.detail_rows() == []
    assert page.findChildren(RttTrendChart) == []


def _settle(page, rounds: int = 8) -> None:
    """让 Qt 把布局与样式变更完全落地。"""
    app = QApplication.instance()
    if app is None:  # pragma: no cover - 测试环境总先建 QApplication
        return
    for _ in range(rounds):
        app.processEvents()


def test_settings_collapse_frees_table_height(page: PingPage) -> None:
    """收起设置后目标表必须真的变高，而不是只隐藏控件。"""
    compact = page.summary_table.height()
    page.toggle_settings()
    _settle(page, 12)
    assert page.settings_collapsed() is True
    assert page.collapse_button.text() == "展开设置"
    assert page.summary_table.height() > compact
    # 收起后操作按钮与错误条仍可用（错误条无错时本就隐藏，
    # 这里验证它仍挂在不被折叠的父级上，出错时能照常显示）。
    assert page.start_button.isVisible()
    assert page.stop_button.isVisible()
    assert page.error.isHidden() is False or page.error.parent() is not page.settings_body


def test_settings_collapse_restores(page: PingPage) -> None:
    """再点一次必须完整还原，不能停留在收起态。"""
    compact = page.summary_table.height()
    page.toggle_settings()
    _settle(page, 12)
    expanded = page.summary_table.height()
    page.toggle_settings()
    _settle(page, 12)
    assert page.settings_collapsed() is False
    assert page.collapse_button.text() == "收起设置"
    # 允许 2px 误差：QSS 的 min-height:560px 与含 1px 边框的 562 会有差值。
    assert abs(page.summary_table.height() - compact) <= 2
    assert expanded > compact
