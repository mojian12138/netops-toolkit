"""告警记录与队列页面（monitor.queue）。

两块内容：

1. **通知队列**——netmon 投递前先把通知写进 SQLite 队列，发送失败按指数退避重试，
   断网 / 进程重启都不丢告警。本页可手动重发、丢弃、清理已发送记录；
2. **发送日志**——每次投递尝试的结果（成功 / 失败原因 / 耗时），保留 90 天。

页面只读只写同一份数据库，不与 netmon 进程通信；队列状态由引擎持续更新，
本页每次刷新读到的都是最新快照。
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from netops.core.monitor_db import QUEUE_DEAD, QUEUE_PENDING, QUEUE_SENT, MonitorStore
from netops.ui.widgets.common import MetricTile, Notice
from netops.ui.widgets.forms import (
    InlineError,
    PrimaryButton,
    SecondaryButton,
    ToolPage,
    result_card,
)

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查用
    from netops.core.db import Database

__all__ = ["QUEUE_FILTERS", "QueuePage"]

#: 状态筛选下拉项：``(显示文案, 过滤值)``；``None`` 表示全部。
QUEUE_FILTERS: tuple[tuple[str, str | None], ...] = (
    ("全部", None),
    ("待发送", QUEUE_PENDING),
    ("发送中", "sending"),
    ("已发送", QUEUE_SENT),
    ("失败（死信）", QUEUE_DEAD),
)

_STATUS_LABELS = {
    QUEUE_PENDING: "待发送",
    "sending": "发送中",
    QUEUE_SENT: "已发送",
    QUEUE_DEAD: "失败",
}

_QUEUE_COLUMNS = ["ID", "创建时间", "渠道", "级别", "标题", "状态", "重试", "下次重试", "错误"]
_LOG_COLUMNS = ["时间", "渠道", "级别", "结果", "耗时 ms", "错误"]
_DASH = "—"


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return _DASH
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")


class QueuePage(ToolPage):
    """通知队列 + 发送日志页。"""

    def __init__(self, db: Database | None = None, *, parent: QWidget | None = None) -> None:
        super().__init__(
            title="告警记录与队列",
            subtitle="查看未送达的告警队列与历史通知日志；断网期间告警不丢，恢复后自动补发。",
            parent=parent,
        )
        self._db = db
        self._store = MonitorStore(db) if db is not None else None

        self.unavailable_notice = Notice("数据库不可用，无法查看告警队列。")
        self.unavailable_notice.hide()
        self.body.addWidget(self.unavailable_notice)

        self.error = InlineError()
        self.body.addWidget(self.error)

        self._build_tiles()
        self._build_queue_card()
        self._build_log_card()
        self.refresh()

    # -- 界面搭建 -----------------------------------------------------------
    def _build_tiles(self) -> None:
        """顶排指标卡：待发送 / 死信 / 已发送 / 24h 事件数。"""
        row = QHBoxLayout()
        row.setSpacing(12)
        self._tile_labels: dict[str, QLabel] = {}
        for key, caption in (
            ("pending", "待发送"),
            ("dead", "失败（死信）"),
            ("sent", "已发送"),
            ("events", "24h 事件数"),
        ):
            tile = MetricTile("0", caption)
            value = tile.findChild(QLabel, "MetricValue")
            if value is not None:
                self._tile_labels[key] = value
            row.addWidget(tile, 1)
        container = QWidget()
        container.setLayout(row)
        self.body.addWidget(container)

    def _build_queue_card(self) -> None:
        card = result_card(
            "通知队列",
            "引擎投递前先入队；失败按指数退避重试，超过次数转「失败（死信）」",
        )
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        toolbar.addWidget(QLabel("状态"))
        self.filter_combo = QComboBox()
        self.filter_combo.setObjectName("ToolInput")
        for text, value in QUEUE_FILTERS:
            self.filter_combo.addItem(text, value)
        self.filter_combo.currentIndexChanged.connect(self.refresh)
        toolbar.addWidget(self.filter_combo)
        toolbar.addStretch(1)

        self.requeue_button = PrimaryButton("重发选中")
        self.requeue_button.clicked.connect(self.requeue_selected)
        self.drop_button = SecondaryButton("丢弃选中")
        self.drop_button.clicked.connect(self.drop_selected)
        self.clear_button = SecondaryButton("清空已发送")
        self.clear_button.clicked.connect(self.clear_sent)
        for button in (self.requeue_button, self.drop_button, self.clear_button):
            toolbar.addWidget(button)
        card.body.addLayout(toolbar)

        self.queue_table = QTableWidget(0, len(_QUEUE_COLUMNS))
        self.queue_table.setObjectName("ResultTable")
        self.queue_table.setHorizontalHeaderLabels(_QUEUE_COLUMNS)
        self.queue_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.queue_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.queue_table.setAlternatingRowColors(True)
        self.queue_table.verticalHeader().setVisible(False)
        header = self.queue_table.horizontalHeader()
        for column in range(len(_QUEUE_COLUMNS) - 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(_QUEUE_COLUMNS) - 1, QHeaderView.ResizeMode.Stretch)
        card.body.addWidget(self.queue_table)
        self.add_card(card)

    def _build_log_card(self) -> None:
        card = result_card("发送日志", "最近 100 条投递结果，保留 90 天")
        toolbar = QHBoxLayout()
        toolbar.addStretch(1)
        self.prune_button = SecondaryButton("清理 90 天前日志")
        self.prune_button.clicked.connect(self.prune_logs)
        toolbar.addWidget(self.prune_button)
        card.body.addLayout(toolbar)

        self.log_table = QTableWidget(0, len(_LOG_COLUMNS))
        self.log_table.setObjectName("ResultTable")
        self.log_table.setHorizontalHeaderLabels(_LOG_COLUMNS)
        self.log_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.log_table.setAlternatingRowColors(True)
        self.log_table.verticalHeader().setVisible(False)
        header = self.log_table.horizontalHeader()
        for column in range(len(_LOG_COLUMNS) - 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(_LOG_COLUMNS) - 1, QHeaderView.ResizeMode.Stretch)
        card.body.addWidget(self.log_table)
        self.add_card(card)

    # -- 数据 ---------------------------------------------------------------
    def refresh(self) -> None:
        """重新载入队列与日志。"""
        if self._store is None:
            self.unavailable_notice.show()
            self.queue_table.setRowCount(0)
            self.log_table.setRowCount(0)
            return
        self.unavailable_notice.hide()
        status = self.filter_combo.currentData()
        items = self._store.queue_items(status=status, limit=200)
        self.queue_table.setRowCount(len(items))
        for row, item in enumerate(items):
            cells = [
                str(item.id),
                _fmt_ts(item.created_ts),
                item.channel_id,
                item.severity,
                item.title,
                _STATUS_LABELS.get(item.status, item.status),
                str(item.retries),
                _fmt_ts(item.next_retry_ts) if item.status == QUEUE_PENDING else _DASH,
                item.last_error or _DASH,
            ]
            for column, text in enumerate(cells):
                self.queue_table.setItem(row, column, QTableWidgetItem(text))

        logs = self._store.logs(limit=100)
        self.log_table.setRowCount(len(logs))
        for row, entry in enumerate(logs):
            cells = [
                _fmt_ts(entry.ts),
                entry.channel_id,
                entry.severity,
                "成功" if entry.ok else "失败",
                f"{entry.latency_ms:.0f}" if entry.latency_ms is not None else _DASH,
                entry.error or _DASH,
            ]
            for column, text in enumerate(cells):
                self.log_table.setItem(row, column, QTableWidgetItem(text))

        stats = self._store.stats()
        self._set_tile("pending", str(stats.queue_pending))
        self._set_tile("dead", str(stats.queue_dead))
        self._set_tile("sent", str(self._store.queue_counts().get(QUEUE_SENT, 0)))
        self._set_tile("events", str(stats.events_24h))

    def _set_tile(self, key: str, value: str) -> None:
        label = self._tile_labels.get(key)
        if label is not None:
            label.setText(value)

    # -- 操作 ---------------------------------------------------------------
    def selected_item_id(self) -> int | None:
        """当前选中的队列项 id。"""
        rows = self.queue_table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        item = self.queue_table.item(row, 0)
        if item is None:
            return None
        try:
            return int(item.text())
        except ValueError:
            return None

    def requeue_selected(self) -> bool:
        """把选中的队列项重置为待发送（立即重试）。"""
        if self._store is None:
            return False
        item_id = self.selected_item_id()
        if item_id is None:
            self.error.show_error("请先在列表中选择一条队列记录。")
            return False
        if not self._store.requeue(item_id):
            self.error.show_error("重发失败：记录不存在。")
            return False
        self.error.clear_error()
        self.refresh()
        return True

    def drop_selected(self) -> bool:
        """丢弃选中的队列项。"""
        if self._store is None:
            return False
        item_id = self.selected_item_id()
        if item_id is None:
            self.error.show_error("请先在列表中选择一条队列记录。")
            return False
        if not self._store.drop(item_id):
            self.error.show_error("丢弃失败：记录不存在。")
            return False
        self.error.clear_error()
        self.refresh()
        return True

    def clear_sent(self) -> int:
        """清空已发送记录，返回删除条数。"""
        if self._store is None:
            return 0
        removed = self._store.clear_sent()
        self.error.clear_error()
        self.refresh()
        return removed

    def prune_logs(self) -> int:
        """清理 90 天前的发送日志，返回删除条数。"""
        if self._store is None:
            return 0
        removed = self._store.prune_logs(retention_days=90)
        self.error.clear_error()
        self.refresh()
        return removed

    # -- 对外接口 -----------------------------------------------------------
    def queue_rows(self) -> list[list[str]]:
        """队列表全部行文本（测试断言用）。"""
        return [
            [
                self.queue_table.item(row, column).text()
                if self.queue_table.item(row, column)
                else ""
                for column in range(self.queue_table.columnCount())
            ]
            for row in range(self.queue_table.rowCount())
        ]

    def log_rows(self) -> list[list[str]]:
        """日志表全部行文本（测试断言用）。"""
        return [
            [
                self.log_table.item(row, column).text() if self.log_table.item(row, column) else ""
                for column in range(self.log_table.columnCount())
            ]
            for row in range(self.log_table.rowCount())
        ]

    def error_text(self) -> str:
        return self.error.text()

    def shutdown(self) -> None:
        """页面销毁前调用（本页无后台线程，留空以便统一调用）。"""
        return None
