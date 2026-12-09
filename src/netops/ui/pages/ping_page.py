"""批量 Ping 页面（diag.ping）：目标表格优先，轻量刷新、可及时停止。

页面按 PingInfoView 的核心工作流设计：一次粘贴/导入多台设备，实时看到每台的
状态与累计统计。趋势图不再放在主界面；每个样本也不再重建整张表，而是通过
``QAbstractTableModel`` 更新单元格，并由 100ms UI 定时器批量消费后台事件。

探测运行在线程池里；每个系统 ping 子进程可轮询取消标志，点击停止后立即终止
当前子进程、阻止未开始目标继续排队。
"""

from __future__ import annotations

import csv
import re
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QSpinBox,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from netops.services import ping as ping_service
from netops.ui.async_bridge import TaskHandle, TaskRunner
from netops.ui.widgets.common import label
from netops.ui.widgets.forms import (
    FieldRow,
    InlineError,
    PrimaryButton,
    SecondaryButton,
    ToolPage,
    make_text_edit,
    result_card,
)

MAX_DURATION_S = 600
MAX_TABLE_ROWS = 2000
_ROUND_PRESETS = [1, 5, 10, 30, 100]
_TIMEOUT_PRESETS = [100, 250, 500, 1000, 2000, 5000, 10000]
_INTERVAL_PRESETS = [200, 500, 1000, 2000, 5000, 10000]
BATCH_REFRESH_MS = 100
#: 目标表的最小高度（像素）。批量 Ping 的主要工作区就是这张表，
#: 必须比上方设置卡片更高，否则一次只能看到寥寥几行。
MIN_TABLE_HEIGHT = 560
#: 收起设置后目标表的最小高度下限（视口太小时的保护值）。
COLLAPSED_MIN_TABLE = 400
#: 收起态下非表格的固定占用：工具页标题、设置卡标题行+按钮行+错误条、
#: 结果卡标题行+筛选栏+底部统计行、卡片内边距与间距。按实际布局取整。
PAGE_CHROME = 210
SUMMARY_COLUMNS = [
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
DETAIL_COLUMNS = ["时间", "目标", "序号", "状态", "延迟 (ms)", "TTL", "来源"]
_DASH = "—"
_ROOT = QModelIndex()


class PingTableModel(QAbstractTableModel):
    """每个目标固定一行；只更新变更行，不因每个采样重置全表。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._targets: list[str] = []
        self._summaries: dict[str, ping_service.TargetSummary] = {}
        self._remarks: dict[str, str] = {}
        self._state: dict[str, str] = {}
        self._row_for: dict[str, int] = {}

    def set_targets(self, targets: tuple[str, ...] | list[str]) -> None:
        self.beginResetModel()
        self._targets = list(targets)
        self._row_for = {target: row for row, target in enumerate(self._targets)}
        self._summaries.clear()
        self._state = {target: "等待" for target in self._targets}
        self.endResetModel()

    def update_summary(self, summary: ping_service.TargetSummary) -> None:
        row = self._row_for.get(summary.target)
        if row is None:
            return
        self._summaries[summary.target] = summary
        if summary.errors:
            status = "错误"
        elif summary.sent == 0:
            status = "探测中"
        elif summary.consecutive_failures:
            status = "超时"
        elif summary.packet_loss:
            status = "丢包"
        else:
            status = "在线"
        self._state[summary.target] = status
        left = self.index(row, 0)
        right = self.index(row, len(SUMMARY_COLUMNS) - 1)
        self.dataChanged.emit(
            left, right, [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ForegroundRole]
        )

    def set_remark(self, target: str, remark: str) -> None:
        self._remarks[target] = remark
        row = self._row_for.get(target)
        if row is not None:
            index = self.index(row, 9)
            self.dataChanged.emit(index, index, [Qt.ItemDataRole.DisplayRole])

    def rowCount(self, parent: QModelIndex = _ROOT) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._targets)

    def columnCount(self, parent: QModelIndex = _ROOT) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(SUMMARY_COLUMNS)

    def headerData(self, section: int, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return SUMMARY_COLUMNS[section]
        return section + 1

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        target = self._targets[index.row()]
        summary = self._summaries.get(target)
        if role == Qt.ItemDataRole.ForegroundRole and index.column() == 0:
            state = self._state.get(target, "等待")
            if state in {"超时", "错误"}:
                return Qt.GlobalColor.red
            if state == "丢包":
                return Qt.GlobalColor.darkYellow
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            if not summary:
                return (
                    self._state.get(target, "等待"),
                    target,
                    _DASH,
                    _DASH,
                    _DASH,
                    _DASH,
                    _DASH,
                    "0 / 0",
                    "0",
                    self._remarks.get(target, ""),
                )[index.column()]
            cells = (
                self._state.get(target, "等待"),
                target,
                _num(summary.last_rtt_ms),
                _num(summary.avg_ms),
                _num(summary.min_ms),
                _num(summary.max_ms),
                f"{summary.packet_loss:.1f}%",
                f"{summary.received} / {summary.sent}",
                str(summary.consecutive_failures),
                self._remarks.get(target, ""),
            )
            return cells[index.column()]
        if role == Qt.ItemDataRole.ToolTipRole and summary and summary.last_error:
            return summary.last_error
        return None

    def sort(self, column: int, order=Qt.SortOrder.AscendingOrder) -> None:
        if column < 0 or column >= len(SUMMARY_COLUMNS):
            return
        reverse = order == Qt.SortOrder.DescendingOrder
        self.layoutAboutToBeChanged.emit()
        if column == 0:
            rank = {"超时": 0, "错误": 0, "丢包": 1, "探测中": 2, "等待": 3, "在线": 4}
            self._targets.sort(
                key=lambda target: (rank.get(self._state.get(target, "等待"), 5), target),
                reverse=reverse,
            )
        elif column == 1:
            self._targets.sort(key=str.casefold, reverse=reverse)
        elif column == 9:
            self._targets.sort(
                key=lambda target: self._remarks.get(target, "").casefold(), reverse=reverse
            )
        else:

            def key(target: str):
                summary = self._summaries.get(target)
                if summary is None:
                    return (1, 0.0, target)
                numeric = {
                    2: summary.last_rtt_ms,
                    3: summary.avg_ms,
                    4: summary.min_ms,
                    5: summary.max_ms,
                    6: summary.packet_loss,
                    7: summary.received / summary.sent if summary.sent else 0.0,
                    8: float(summary.consecutive_failures),
                }.get(column)
                return (numeric is None, numeric or 0.0, target)

            self._targets.sort(key=key, reverse=reverse)
        self._row_for = {target: row for row, target in enumerate(self._targets)}
        self.layoutChanged.emit()

    def rows(self) -> list[list[str]]:
        return [
            [
                str(self.data(self.index(row, col), Qt.ItemDataRole.DisplayRole) or "")
                for col in range(self.columnCount())
            ]
            for row in range(self.rowCount())
        ]


class _PingBridge:
    """线程安全事件队列；工作线程只 append，UI timer 批量 drain。"""

    def __init__(self) -> None:
        from threading import Lock

        self._lock = Lock()
        self._events: deque[tuple[str, object]] = deque()
        self._samples: deque[ping_service.PingSample] = deque(maxlen=5000)
        self._dropped_samples = 0

    def sample(self, sample: ping_service.PingSample) -> None:
        with self._lock:
            if len(self._samples) == self._samples.maxlen:
                self._dropped_samples += 1
            self._samples.append(sample)

    def summary(self, summary: ping_service.TargetSummary) -> None:
        with self._lock:
            self._events.append(("summary", summary))

    def progress(self, completed: int, total: int, remaining: int) -> None:
        with self._lock:
            self._events.append(("progress", (completed, total, remaining)))

    def drain(self) -> list[tuple[str, object]]:
        with self._lock:
            events = list(self._events)
            self._events.clear()
            events.extend(("sample", sample) for sample in self._samples)
            self._samples.clear()
        return events

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


class PingPage(ToolPage):
    def __init__(self, parent=None) -> None:
        super().__init__(
            title="批量 Ping",
            subtitle="粘贴或导入多个 IP/主机名，按目标行查看连通状态、RTT 与丢包；结果量大时界面仍保持响应。",
            parent=parent,
        )
        self._runner = TaskRunner(self, max_threads=1)
        self._session: ping_service.PingSession | None = None
        self._handle: TaskHandle | None = None
        self._state = "idle"
        self._stop_requested = False
        self._report: ping_service.PingReport | None = None
        self._sample_count = 0
        self._started: datetime | None = None
        self._monotonic0 = 0.0
        self._cancel_reason = ""
        self._batch = _PingBridge()
        self._remarks: dict[str, str] = {}
        self._import_remarks: dict[str, str] = {}
        self.runner_factory: Callable[..., object] = ping_service.run_ping

        self._ticker = QTimer(self)
        self._ticker.setInterval(250)
        self._ticker.timeout.connect(self._on_tick)
        self._batch_ticker = QTimer(self)
        self._batch_ticker.setInterval(BATCH_REFRESH_MS)
        self._batch_ticker.timeout.connect(self._drain_events)

        self._build_input_card()
        self._build_result_card()
        self._set_state("idle")

    def _build_input_card(self) -> None:
        card = result_card(
            "目标与探测设置", "每行一个目标；可用「IP 描述」格式保留设备名，# 开头为注释"
        )
        # 主体装进独立容器，收起时只留标题行，目标表即可占满窗口。
        self.settings_body = QWidget()
        body = QVBoxLayout(self.settings_body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)

        self.targets_input = make_text_edit(
            "10.0.0.1 核心交换机\n10.0.0.2 汇聚交换机\n192.168.1.1\n# 支持从表格复制粘贴",
            rows=3,
        )
        body.addWidget(self.targets_input)
        import_row = QHBoxLayout()
        self.import_button = SecondaryButton("从 TXT/CSV 导入")
        self.import_button.clicked.connect(self._choose_import)
        self.normalize_button = SecondaryButton("校验并去重")
        self.normalize_button.clicked.connect(self.normalize_targets)
        import_row.addWidget(self.import_button)
        import_row.addWidget(self.normalize_button)
        import_row.addStretch(1)
        body.addLayout(import_row)

        settings = QHBoxLayout()
        self.rounds_spin = _make_spin(_ROUND_PRESETS)
        self.rounds_spin.setValue(5)
        settings.addWidget(FieldRow("轮数", self.rounds_spin, label_width=44))
        self.continuous_check = QCheckBox("连续监控")
        self.continuous_check.setObjectName("ToolCheck")
        self.continuous_check.setToolTip(f"持续运行，最长 {MAX_DURATION_S // 60} 分钟")
        self.continuous_check.toggled.connect(
            lambda checked: self.rounds_spin.setEnabled(not checked)
        )
        settings.addWidget(self.continuous_check)
        self.timeout_spin = _make_spin(_TIMEOUT_PRESETS)
        self.timeout_spin.setValue(ping_service.DEFAULT_PING_TIMEOUT_MS)
        settings.addWidget(FieldRow("单目标超时", self.timeout_spin, hint="ms", label_width=90))
        self.interval_spin = _make_spin(_INTERVAL_PRESETS)
        self.interval_spin.setValue(ping_service.DEFAULT_INTERVAL_MS)
        self.interval_spin.setMinimum(ping_service.MIN_INTERVAL_MS)
        settings.addWidget(FieldRow("轮询间隔", self.interval_spin, hint="ms", label_width=72))
        self.concurrency_spin = QSpinBox()
        self.concurrency_spin.setObjectName("ToolInput")
        self.concurrency_spin.setRange(1, ping_service.MAX_CONCURRENCY)
        self.concurrency_spin.setValue(ping_service.DEFAULT_CONCURRENCY)
        settings.addWidget(
            FieldRow(
                "并发",
                self.concurrency_spin,
                hint=f"上限 {ping_service.MAX_CONCURRENCY}",
                label_width=50,
            )
        )
        body.addLayout(settings)
        card.body.addWidget(self.settings_body)

        # 操作按钮行与错误条放在折叠主体之外：收起设置后仍要能
        # 开始 / 停止 / 清空，并看到失败原因。
        actions = QHBoxLayout()
        self.start_button = PrimaryButton("开始批量 Ping")
        self.start_button.clicked.connect(self.start)
        self.stop_button = SecondaryButton("立即停止")
        self.stop_button.clicked.connect(self.stop)
        self.pause_button = SecondaryButton("暂停")
        self.pause_button.clicked.connect(self.toggle_pause)
        self.clear_button = SecondaryButton("清空结果")
        self.clear_button.clicked.connect(self.clear_results)
        actions.addWidget(self.start_button)
        actions.addWidget(self.pause_button)
        actions.addWidget(self.stop_button)
        actions.addWidget(self.clear_button)
        actions.addStretch(1)
        self.progress_label = label("等待开始", "EmptyHint")
        self.remaining = self.progress_label
        actions.addWidget(self.progress_label)
        card.body.addLayout(actions)
        self.error = InlineError()
        card.body.addWidget(self.error)
        self._add_collapse_toggle(card)
        self.add_card(card)

    def _add_collapse_toggle(self, card) -> None:
        """在设置卡片标题行最右侧放「收起设置 / 展开设置」。"""
        head = card.body.itemAt(0)
        if head is None or head.layout() is None:  # pragma: no cover - 防御
            return
        layout = head.layout()
        self.collapse_button = SecondaryButton("收起设置")
        self.collapse_button.setToolTip("收起后目标表占满窗口，便于一次查看上百个目标")
        self.collapse_button.clicked.connect(self.toggle_settings)
        layout.addWidget(self.collapse_button)

    def toggle_settings(self) -> None:
        """收起 / 展开设置卡片主体；按钮文字随之反转。

        收起时同步把表格的 ``collapsed`` 动态属性置为 true，QSS 据此解除
        560px 最小高度——它在展开态是「别被挤成三行」的下限，在收起态却变成
        天花板，会让用户明明让出了空间却看不到更多行。
        """
        was_visible = self.settings_body.isVisible()
        self.settings_body.setVisible(not was_visible)
        self.collapse_button.setText("展开设置" if was_visible else "收起设置")
        self.summary_table.setProperty("collapsed", "true" if was_visible else "false")
        self._refresh_table_style()

    def _refresh_table_style(self) -> None:
        """收起 / 展开后重新求值表格的最小高度。

        展开态用固定下限 ``MIN_TABLE_HEIGHT``，保证不被设置卡片挤成三行；
        收起态改为「窗口视口 - 固定余量」，让表格吃掉设置卡片让出的空间。

        余量是常量而不是现场量出来的：``QScrollArea`` 开着
        ``setWidgetResizable(True)``，内容高度一变它就把内容整体压回视口，
        此时去量 ``result_card.height()`` 拿到的是已被压缩的旧值，算出来的
        最小高度反而偏小（实测把表格从 562 压到 508）。固定余量则稳定可预期。
        """
        table = self.summary_table
        table.style().unpolish(table)
        table.style().polish(table)
        if self.settings_collapsed():
            viewport = self.scroll.viewport().height()
            table.setMinimumHeight(max(COLLAPSED_MIN_TABLE, viewport - PAGE_CHROME))
        else:
            table.setMinimumHeight(MIN_TABLE_HEIGHT)
        table.updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 接口
        """窗口尺寸变化时更新收起态的最小高度，保证表格始终铺满。"""
        super().resizeEvent(event)
        if self.settings_collapsed():
            self._refresh_table_style()

    def settings_collapsed(self) -> bool:
        """设置区是否已收起。

        用 ``isHidden()`` 而不是 ``isVisible()``：后者对尚未 show 的 widget
        恒为 False（父窗口没显示时子控件也不算可见），会让状态查询在离屏
        测试和窗口最小化时给出错误答案。
        """
        return self.settings_body.isHidden()

    def _build_result_card(self) -> None:
        card = result_card("目标状态", "单目标一行；选中行可复制 IP，支持按状态过滤和导出汇总")
        toolbar = QHBoxLayout()
        self.filter_combo = QComboBox()
        self.filter_combo.setObjectName("ToolInput")
        self.filter_combo.addItems(["全部目标", "仅在线", "仅异常", "等待探测"])
        self.filter_combo.currentIndexChanged.connect(self._apply_filter)
        toolbar.addWidget(QLabel("筛选"))
        toolbar.addWidget(self.filter_combo)
        self.detail_check = QCheckBox("记录采样明细（会增加内存占用）")
        self.detail_check.setObjectName("ToolCheck")
        self.detail_check.setChecked(False)
        toolbar.addWidget(self.detail_check)
        toolbar.addStretch(1)
        self.copy_button = SecondaryButton("复制选中目标")
        self.copy_button.clicked.connect(self.copy_selected_targets)
        self.export_csv_button = SecondaryButton("导出汇总 CSV")
        self.export_csv_button.clicked.connect(self._choose_export_summary)
        self.export_csv_button.setEnabled(False)
        toolbar.addWidget(self.copy_button)
        toolbar.addWidget(self.export_csv_button)
        card.body.addLayout(toolbar)

        self.summary_model = PingTableModel(self)
        self.summary_table = QTableView()
        self.summary_table.setObjectName("PingTargetTable")
        self.summary_table.setModel(self.summary_model)
        self.summary_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.summary_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.summary_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.summary_table.setSortingEnabled(True)
        self.summary_table.setAlternatingRowColors(True)
        # 批量场景下一次要看几十上百个目标：行高压到 24px，并给表格一个
        # 足以铺满常规窗口的最小高度，避免被上方设置卡片挤成两三行。
        self.summary_table.verticalHeader().setDefaultSectionSize(24)
        self.summary_table.setMinimumHeight(MIN_TABLE_HEIGHT)
        self.summary_table.verticalHeader().setVisible(False)
        header = self.summary_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        for col in range(2, 9):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(9, QHeaderView.ResizeMode.Stretch)
        card.body.addWidget(self.summary_table, 1)

        self.detail_table = _make_detail_table()
        self.detail_table.setVisible(False)
        self.detail_table.setMaximumHeight(180)
        card.body.addWidget(self.detail_table)
        self.detail_summary = label("等待探测", "EmptyHint")
        card.body.addWidget(self.detail_summary)
        self.add_card(card, 1)

    def _set_state(self, state: str) -> None:
        self._state = state
        editable = state in {"idle", "finished"}
        self.start_button.setEnabled(editable)
        self.pause_button.setEnabled(state in {"running", "paused"})
        self.pause_button.setText("继续" if state == "paused" else "暂停")
        self.stop_button.setEnabled(state in {"running", "paused"})
        self.clear_button.setEnabled(editable)
        self.rounds_spin.setEnabled(editable and not self.continuous_check.isChecked())
        for widget in (
            self.targets_input,
            self.continuous_check,
            self.timeout_spin,
            self.interval_spin,
            self.concurrency_spin,
            self.import_button,
            self.normalize_button,
        ):
            widget.setEnabled(editable)
        self.filter_combo.setEnabled(True)
        self.detail_check.setEnabled(editable)

    def state(self) -> str:
        return self._state

    def _build_session(self) -> ping_service.PingSession:
        parsed = _parse_target_lines(
            self.targets_input.toPlainText(), limit=ping_service.MAX_TARGETS
        )
        self._remarks = dict(self._import_remarks)
        self._remarks.update({target: remark for target, remark in parsed if remark})
        targets = tuple(target for target, _ in parsed)
        rounds = None if self.continuous_check.isChecked() else self.rounds_spin.value()
        return ping_service.PingSession(
            targets,
            rounds=rounds,
            interval_ms=self.interval_spin.value(),
            timeout_ms=self.timeout_spin.value(),
            concurrency=self.concurrency_spin.value(),
            max_duration_s=MAX_DURATION_S,
            runner=self.runner_factory,
            on_sample=self._batch.sample if self.detail_check.isChecked() else None,
            on_summary=self._batch.summary,
            on_progress=self._batch.progress,
            should_cancel=self._should_cancel,
            should_pause=self._should_pause,
            sleep=self._interruptible_sleep,
        )

    def start(self) -> bool:
        self.error.clear_error()
        try:
            session = self._build_session()
        except ping_service.PingError as exc:
            self.error.show_error(str(exc))
            return False
        self.clear_results()
        self._session = session
        self._sample_count = 0
        self._stop_requested = False
        self._report = None
        self._cancel_reason = ""
        self._started = datetime.now()
        self._monotonic0 = time.monotonic()
        self.summary_model.set_targets(session.targets)
        for target, remark in self._remarks.items():
            if remark:
                self.summary_model.set_remark(target, remark)
        self.progress_label.setText(f"准备 {len(session.targets)} 个目标…")
        self._set_state("running")
        self._ticker.start()
        self._batch_ticker.start()
        self._handle = self._runner.submit(session.run)
        self._handle.finished.connect(self._on_finished)
        self._handle.failed.connect(self._on_failed)
        self._handle.cancelled.connect(self._on_cancelled)
        return True

    def set_targets(self, text: str) -> None:
        self.targets_input.setPlainText(text)

    def set_rounds(self, rounds: int | None) -> None:
        if rounds is None:
            self.continuous_check.setChecked(True)
        else:
            self.continuous_check.setChecked(False)
            self.rounds_spin.setValue(rounds)

    def toggle_pause(self) -> None:
        if self._state == "running":
            self._set_state("paused")
            self.progress_label.setText("暂停中（当前已启动的 Ping 完成后暂停）")
        elif self._state == "paused":
            self._set_state("running")
            self.progress_label.setText("已恢复探测")

    def stop(self) -> None:
        if self._state not in {"running", "paused"}:
            return
        self._cancel_reason = "已手动停止"
        self._stop_requested = True
        self.progress_label.setText("正在停止当前探测…")

    def clear_results(self) -> None:
        self._report = None
        self._sample_count = 0
        self.summary_model.set_targets([])
        self.detail_table.setRowCount(0)
        self.detail_summary.setText("等待探测")
        self.progress_label.setText("等待开始")
        self.export_csv_button.setEnabled(False)
        self.detail_table.setVisible(False)

    def shutdown(self) -> None:
        self._stop_requested = True
        self._ticker.stop()
        self._batch_ticker.stop()
        self._runner.shutdown()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def _interruptible_sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self._stop_requested:
                return
            time.sleep(min(0.05, max(deadline - time.monotonic(), 0.0)))

    def _should_cancel(self) -> bool:
        return self._stop_requested

    def _should_pause(self) -> bool:
        return self._state == "paused"

    def _drain_events(self) -> None:
        events = self._batch.drain()
        if not events:
            return
        latest_summaries: dict[str, ping_service.TargetSummary] = {}
        progress = None
        samples: list[ping_service.PingSample] = []
        for kind, value in events:
            if kind == "summary":
                latest_summaries[value.target] = value
            elif kind == "progress":
                progress = value
            elif kind == "sample":
                samples.append(value)
        for summary in latest_summaries.values():
            self.summary_model.update_summary(summary)
        if self.detail_check.isChecked():
            for sample in samples[-200:]:
                self._append_detail(sample)
        if progress:
            completed, total, remaining = progress
            self.progress_label.setText(f"本轮完成 {completed}/{total}，剩余 {remaining} 个")
        self._sample_count += len(samples)
        self.detail_summary.setText(f"累计完成 {self._sample_count:,} 次目标探测")

    def _on_sample(self, sample: ping_service.PingSample) -> None:
        """兼容单条事件入口；主运行路径由 _drain_events 批量刷新。"""
        self._batch.sample(sample)
        self._drain_events()

    def _append_detail(self, sample: ping_service.PingSample) -> None:
        table = self.detail_table
        if not self.detail_check.isChecked():
            return
        table.setVisible(True)
        table.insertRow(0)
        stamp = (self._started or datetime.now()).strftime("%H:%M:%S")
        cells = [
            stamp,
            sample.target,
            str(sample.seq),
            sample.status_text,
            _num(sample.rtt_ms),
            str(sample.ttl or _DASH),
            sample.from_addr or _DASH,
        ]
        for col, value in enumerate(cells):
            table.setItem(0, col, QTableWidgetItem(value))
        while table.rowCount() > MAX_TABLE_ROWS:
            table.removeRow(table.rowCount() - 1)

    def _apply_filter(self, index: int) -> None:
        for row in range(self.summary_model.rowCount()):
            status = self.summary_model.data(self.summary_model.index(row, 0))
            visible = (
                index == 0
                or (index == 1 and status == "在线")
                or (index == 2 and status in {"超时", "错误", "丢包"})
                or (index == 3 and status in {"等待", "探测中"})
            )
            self.summary_table.setRowHidden(row, not visible)

    def copy_selected_targets(self) -> str:
        rows = sorted({item.row() for item in self.summary_table.selectionModel().selectedRows()})
        values = [str(self.summary_model.data(self.summary_model.index(row, 1))) for row in rows]
        text = "\n".join(values)
        if text:
            QGuiApplication.clipboard().setText(text)
        return text

    def _choose_import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "导入目标", "", "目标文件 (*.txt *.csv);;所有文件 (*)"
        )
        if path:
            self.import_targets(path)

    def import_targets(self, path: str | Path) -> int:
        try:
            text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            self.error.show_error(f"读取目标文件失败：{exc}")
            return 0
        self._import_remarks = {}
        self.targets_input.setPlainText(text)
        try:
            entries = _parse_import_file(text, limit=ping_service.MAX_TARGETS)
        except ping_service.PingError as exc:
            self.error.show_error(str(exc))
            return 0
        self._import_remarks = {target: remark for target, remark in entries if remark}
        self.error.clear_error()
        self.targets_input.setPlainText("\n".join(target for target, _ in entries))
        return len(entries)

    def normalize_targets(self) -> int:
        try:
            normalized = _parse_target_lines(
                self.targets_input.toPlainText(), limit=ping_service.MAX_TARGETS
            )
        except ping_service.PingError as exc:
            self.error.show_error(str(exc))
            return 0
        self.error.clear_error()
        self._import_remarks = {
            target: self._import_remarks[target]
            for target, _remark in normalized
            if target in self._import_remarks
        }
        self.targets_input.setPlainText("\n".join(target for target, _ in normalized))
        return len(normalized)

    def _on_tick(self) -> None:
        if self._state == "idle":
            self._ticker.stop()
            return
        if self._state in {"running", "paused"}:
            self.progress_label.setText(
                f"{self.progress_label.text().split(' · ')[0]} · 已运行 {_fmt_duration(time.monotonic() - self._monotonic0)}"
            )

    def _on_finished(self, report: object) -> None:
        self._ticker.stop()
        self._batch_ticker.stop()
        self._drain_events()
        self._handle = None
        if not isinstance(report, ping_service.PingReport):
            self._on_failed("探测返回了意外结果")
            return
        self._report = report
        for summary in report.summaries:
            self.summary_model.update_summary(summary)
        self._set_state("finished")
        self.progress_label.setText(
            f"{self._cancel_reason or '探测结束'}：{report.rounds_done} 轮，"
            f"发送 {report.transmitted} / 接收 {report.received} / 丢包 {report.packet_loss:.1f}%"
        )
        self.export_csv_button.setEnabled(True)

    def _on_failed(self, message: str) -> None:
        self._ticker.stop()
        self._batch_ticker.stop()
        self._handle = None
        self._set_state("idle")
        self.error.show_error(f"探测失败：{message}")
        self.progress_label.setText("探测失败")

    def _on_cancelled(self) -> None:
        if self._session:
            self._on_finished(self._session.snapshot_report(cancelled=True))

    def report(self) -> ping_service.PingReport | None:
        return self._report
        return self._report

    def export_csv(self, path: str | Path) -> int:
        """导出目标汇总；未开始时不创建空文件，探测中允许导出当前快照。"""
        if self._session is None:
            return 0
        summaries = self._report.summaries if self._report else self._session.summaries()
        rows = [SUMMARY_COLUMNS]
        rows.extend(
            _summary_csv_row(item, self._remarks.get(item.target, "")) for item in summaries
        )
        with Path(path).open("w", encoding="utf-8-sig", newline="") as handle:
            csv.writer(handle).writerows(rows)
        return len(rows) - 1

    def export_samples_csv(self, path: str | Path) -> int:
        """导出原始逐条采样；主界面不默认保留明细。"""
        if self._report is None:
            return 0
        rows = self._report.csv_rows()
        with Path(path).open("w", encoding="utf-8-sig", newline="") as handle:
            csv.writer(handle).writerows(rows)
        return len(rows) - 1

    def _choose_export_summary(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出目标汇总", "ping-summary.csv", "CSV 文件 (*.csv)"
        )
        if path:
            self.export_csv(path)

    def export_markdown(self, path: str | Path) -> int:
        if self._report is None:
            return 0
        text = self._report.to_markdown()
        Path(path).write_text(text, encoding="utf-8")
        return len(text.splitlines())

    def _choose_export_markdown(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 Markdown", "ping-report.md", "Markdown 文件 (*.md)"
        )
        if path:
            self.export_markdown(path)

    def run_blocking(self, *, timeout_ms: int = 5) -> None:
        if self._handle is not None:
            self._runner.wait_for_idle(30_000)
        _process_events(timeout_ms)

    def summary_rows(self) -> list[list[str]]:
        return self.summary_model.rows()

    def detail_rows(self) -> list[list[str]]:
        return [
            [
                self.detail_table.item(row, col).text()
                for col in range(self.detail_table.columnCount())
            ]
            for row in range(self.detail_table.rowCount())
        ]

    def status_text(self) -> str:
        return self.progress_label.text()

    def error_text(self) -> str:
        return self.error.text()

    @property
    def chart(self):
        """兼容旧测试与外部集成；主界面不再创建/显示趋势图。"""
        return _NullChart()


class _NullChart:
    def clear(self) -> None:
        return None

    def add_sample(self, *_args, **_kwargs) -> None:
        return None

    def series_names(self) -> list[str]:
        return []

    def point_count(self, _target: str) -> int:
        return 0

    def max_rtt(self) -> float | None:
        return None


class _SampleBridge:
    """兼容旧测试的信号形状；实际批量 UI 使用线程安全的事件队列。"""

    def __init__(self, callback=None) -> None:
        self.callback = callback

    def emit_sample(self, sample: ping_service.PingSample) -> None:
        if self.callback:
            self.callback(sample)


def _parse_import_file(text: str, *, limit: int) -> tuple[tuple[str, str], ...]:
    """解析导入文件：每行第一列是目标，后续字段/文本全部作为备注。"""
    targets: list[str] = []
    remarks: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "," in line or "\t" in line or ";" in line or "；" in line:
            parts = [part.strip() for part in re.split(r"[,，;；\t]+", line) if part.strip()]
        else:
            target, _, description = line.partition(" ")
            parts = [target, description.strip()] if description.strip() else [target]
        target = parts[0]
        targets.append(target)
        if len(parts) > 1:
            remarks[target.casefold()] = " ".join(parts[1:])
    parsed = ping_service.parse_targets("\n".join(targets), limit=limit)
    return tuple((target, remarks.get(target.casefold(), "")) for target in parsed)


def _parse_target_lines(text: str, *, limit: int) -> tuple[tuple[str, str], ...]:
    """解析 IP、主机名和可选描述；兼容逐行、多地址分隔和「IP 描述」。"""
    tokens: list[str] = []
    remarks: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # CSV/TSV：第一列为目标，第二列为描述；普通行先按标点/空白拆词。
        if "," in line or "\t" in line or ";" in line or "；" in line:
            parts = [
                part.strip()
                for part in line.replace("\t", ",").replace(";", ",").replace("；", ",").split(",")
                if part.strip()
            ]
        else:
            parts = line.split()
        if not parts:
            continue
        first = parts[0]
        # 若剩余部分全部不像地址，则视作设备描述；否则整行都是目标列表。
        rest = parts[1:]
        if rest and not any(_looks_like_target(part) for part in rest):
            tokens.append(first)
            remarks[first.casefold()] = " ".join(rest)
        else:
            tokens.extend(parts)
    parsed = ping_service.parse_targets("\n".join(tokens), limit=limit)
    return tuple((target, remarks.get(target.casefold(), "")) for target in parsed)


def _looks_like_target(value: str) -> bool:
    try:
        import ipaddress

        ipaddress.ip_address(value)
        return True
    except ValueError:
        return bool(re.fullmatch(r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", value))


def _summary_csv_row(item: ping_service.TargetSummary, remark: str) -> list[str]:
    return [
        "错误" if item.errors else "超时" if item.consecutive_failures else "在线",
        item.target,
        _num(item.last_rtt_ms),
        _num(item.avg_ms),
        _num(item.min_ms),
        _num(item.max_ms),
        f"{item.packet_loss:.1f}%",
        f"{item.received} / {item.sent}",
        str(item.consecutive_failures),
        remark,
    ]


def _make_spin(values: list[int]) -> QSpinBox:
    spin = QSpinBox()
    spin.setObjectName("ToolInput")
    spin.setRange(min(values), max(values))
    spin.setSingleStep(values[1] - values[0] if len(values) > 1 else 1)
    return spin


def _make_detail_table() -> QTableWidget:
    table = QTableWidget(0, len(DETAIL_COLUMNS))
    table.setObjectName("ResultTable")
    table.setHorizontalHeaderLabels(DETAIL_COLUMNS)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setAlternatingRowColors(True)
    table.verticalHeader().setVisible(False)
    return table


def _num(value: float | None) -> str:
    return _DASH if value is None else f"{value:.3f}"


def _fmt_duration(seconds: float) -> str:
    total = int(max(seconds, 0.0))
    minutes, secs = divmod(total, 60)
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


def _process_events(timeout_ms: int) -> None:
    deadline = time.monotonic() + timeout_ms / 1000
    application = QApplication.instance()
    if application is None:
        return
    while time.monotonic() < deadline:
        application.processEvents()
        time.sleep(0.005)
