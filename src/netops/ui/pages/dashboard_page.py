"""监控总览页面（monitor.dashboard）。

一屏展示：指标卡（目标总数 / 正常 / 故障 / 可疑 / 队列待发 / 引擎状态）、
目标状态表与最近事件表。所有数据都来自 ``MonitorStore`` 的快查询——引擎在
独立进程 ``netops.netmon`` 中运行，本页只读同一份 WAL SQLite，与引擎零 IPC。
每 10 秒自动刷新一次，页面隐藏或关闭即暂停定时器。
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QCloseEvent, QColor, QHideEvent, QShowEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from netops.core.monitor_db import (
    QUEUE_PENDING,
    STATE_DOWN,
    STATE_FLAPPING,
    STATE_SUSPECT,
    STATE_UNKNOWN,
    STATE_UP,
    MonitorStore,
    MonitorTarget,
    TargetState,
)
from netops.core.scheduler import engine_status
from netops.core.state_machine import state_color, state_label
from netops.ui.async_bridge import TaskRunner
from netops.ui.widgets.common import MetricTile, Notice
from netops.ui.widgets.forms import PrimaryButton, ToolPage, result_card

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查用
    from netops.core.db import Database

__all__ = ["DashboardPage", "REFRESH_INTERVAL_MS"]

#: 自动刷新间隔；页面 showEvent 启动、hideEvent / shutdown 停止。
REFRESH_INTERVAL_MS = 10_000

_TILE_KEYS: tuple[str, ...] = ("total", "ok", "bad", "suspect", "queue", "engine")
_TILE_CAPTIONS: dict[str, str] = {
    "total": "目标总数",
    "ok": "正常",
    "bad": "故障（DOWN+抖动）",
    "suspect": "可疑",
    "queue": "队列待发",
    "engine": "引擎状态",
}

_TARGET_COLUMNS = ["名称", "地址", "探测类型", "状态", "延迟 ms", "最近检查", "分组"]
_EVENT_COLUMNS = ["时间", "目标", "跃迁", "级别", "抑制原因"]

_EVENT_LIMIT = 20
_DASH = "—"


def _fmt_ts(ts: float | None) -> str:
    """Unix 时间戳 → 「MM-dd HH:mm:ss」；空值显示占位符。"""
    if not ts:
        return _DASH
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")


def _fmt_latency(ms: float | None) -> str:
    """延迟毫秒数保留 1 位小数；未探测显示占位符。"""
    return _DASH if ms is None else f"{ms:.1f}"


def _make_table(columns: list[str]) -> QTableWidget:
    table = QTableWidget(0, len(columns))
    table.setObjectName("ResultTable")
    table.setHorizontalHeaderLabels(columns)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setAlternatingRowColors(True)
    table.verticalHeader().setVisible(False)
    return table


def _table_rows(table: QTableWidget) -> list[list[str]]:
    """读取表格全部行文本，供测试与外部展示。"""
    return [
        [
            table.item(row, column).text() if table.item(row, column) else ""
            for column in range(table.columnCount())
        ]
        for row in range(table.rowCount())
    ]


class DashboardPage(ToolPage):
    """监控总览页：指标卡 + 目标状态表 + 最近事件表。"""

    def __init__(self, db: Database | None = None, *, parent: QWidget | None = None) -> None:
        super().__init__(
            title="监控总览",
            subtitle="所有监控目标的一屏总览：在线状态、当前故障、告警队列与引擎运行状态。",
            parent=parent,
        )
        self._db = db
        self._store = MonitorStore(db) if db is not None else None
        self._targets: list[MonitorTarget] = []
        self._target_names: dict[int, str] = {}
        self._runner = TaskRunner(self, max_threads=1)

        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_INTERVAL_MS)
        self._timer.timeout.connect(self.refresh)

        # 数据库不可用（smoke 测试注入 db=None）时的顶部提示条；有库时隐藏。
        self.unavailable_notice = Notice("数据库不可用，监控数据无法读取；请从应用入口启动后再试。")
        self.unavailable_notice.hide()
        self.body.addWidget(self.unavailable_notice)

        self._values = self._build_tiles()
        self._build_toolbar()
        self._build_status_card()
        self._build_event_card()
        self.refresh()

    # -- 界面搭建 -----------------------------------------------------------
    def _build_tiles(self) -> dict[str, QLabel]:
        """顶排指标卡；返回各卡数值 Label 便于刷新。"""
        values: dict[str, QLabel] = {}
        row = QHBoxLayout()
        row.setSpacing(12)
        for key in _TILE_KEYS:
            tile = MetricTile(_DASH if key == "engine" else "0", _TILE_CAPTIONS[key])
            value = tile.findChild(QLabel, "MetricValue")
            if value is None:  # pragma: no cover - MetricTile 固定结构，防御
                value = QLabel("0")
            values[key] = value
            row.addWidget(tile, 1)
        container = QWidget()
        container.setLayout(row)
        self.body.addWidget(container)
        return values

    def _build_toolbar(self) -> None:
        row = QHBoxLayout()
        row.setSpacing(8)
        auto_notice = Notice(
            f"每 {REFRESH_INTERVAL_MS // 1000} 秒自动刷新，页面隐藏或关闭时暂停", muted=True
        )
        row.addWidget(auto_notice)
        row.addStretch(1)
        self.refresh_button = PrimaryButton("刷新")
        self.refresh_button.clicked.connect(self.refresh)
        row.addWidget(self.refresh_button)
        self.body.addLayout(row)

    def _build_status_card(self) -> None:
        card = result_card("目标状态", "状态列按当前探测结果着色；与 netmon 引擎共享同一份 SQLite")
        self.status_table = _make_table(_TARGET_COLUMNS)
        header = self.status_table.horizontalHeader()
        for column in (0, 1, 2, 3, 4, 5):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.status_table.setMinimumHeight(180)
        self.status_table.setMaximumHeight(300)
        card.body.addWidget(self.status_table)
        self.add_card(card)

    def _build_event_card(self) -> None:
        card = result_card("最近事件", f"最近 {_EVENT_LIMIT} 条状态跃迁与抑制记录")
        self.event_table = _make_table(_EVENT_COLUMNS)
        header = self.event_table.horizontalHeader()
        for column in (0, 1, 2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.event_table.setMinimumHeight(140)
        self.event_table.setMaximumHeight(240)
        card.body.addWidget(self.event_table)
        self.add_card(card)

    # -- 数据刷新 -----------------------------------------------------------
    def refresh(self) -> None:
        """重新读取指标、目标状态与最近事件（主线程快查询，与 script_page 一致）。"""
        if self._store is None:
            self._show_unavailable()
            return
        self.unavailable_notice.hide()
        self._targets = list(self._store.targets())
        self._target_names = {target.id: target.name for target in self._targets}
        states = self._store.states()
        counts = self._store.queue_counts()
        stats = self._store.stats()
        by_state = stats.by_state
        self._values["total"].setText(str(stats.total))
        self._values["ok"].setText(str(by_state.get(STATE_UP, 0)))
        self._values["bad"].setText(
            str(by_state.get(STATE_DOWN, 0) + by_state.get(STATE_FLAPPING, 0))
        )
        self._values["suspect"].setText(str(by_state.get(STATE_SUSPECT, 0)))
        self._values["queue"].setText(str(counts.get(QUEUE_PENDING, 0)))
        self._values["engine"].setText(self._engine_text())
        self._fill_status_table(states)
        self._fill_event_table()

    def _show_unavailable(self) -> None:
        """数据库不可用：指标归零、表格清空，但绝不抛异常。"""
        self.unavailable_notice.show()
        for key in _TILE_KEYS:
            self._values[key].setText(_DASH if key == "engine" else "0")
        self._targets = []
        self._target_names = {}
        self.status_table.setRowCount(0)
        self.event_table.setRowCount(0)

    def _engine_text(self) -> str:
        """引擎状态文案：心跳新鲜 → 运行中；读 meta 失败 → 占位符。"""
        if self._store is None:  # pragma: no cover - refresh 已在入口分流
            return _DASH
        try:
            status = engine_status(self._store)
        except Exception:  # noqa: BLE001 - 单个指标卡读失败不影响整页
            return _DASH
        return "运行中" if status.get("running") else "未运行"

    def _fill_status_table(self, states: dict[int, TargetState]) -> None:
        table = self.status_table
        table.setRowCount(len(self._targets))
        for row, target in enumerate(self._targets):
            state = states.get(target.id)
            state_key = state.state if state is not None else STATE_UNKNOWN
            cells = [
                target.name,
                target.endpoint,
                target.probe_type,
                state_label(state_key),
                _fmt_latency(state.last_latency_ms if state is not None else None),
                _fmt_ts(state.last_check_ts if state is not None else None),
                target.group_name or _DASH,
            ]
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column == 3:
                    item.setForeground(QColor(state_color(state_key)))
                table.setItem(row, column, item)

    def _fill_event_table(self) -> None:
        events = self._store.events(limit=_EVENT_LIMIT) if self._store is not None else []
        table = self.event_table
        table.setRowCount(len(events))
        for row, event in enumerate(events):
            if event.target_id == 0:
                name = "系统"
            else:
                name = self._target_names.get(event.target_id, f"#{event.target_id}")
            if event.from_state and event.to_state:
                transition = f"{state_label(event.from_state)} → {state_label(event.to_state)}"
            else:
                transition = state_label(event.to_state) if event.to_state else _DASH
            cells = [
                _fmt_ts(event.ts),
                name,
                transition,
                event.severity or _DASH,
                event.suppress_reason if event.suppressed else "",
            ]
            for column, text in enumerate(cells):
                table.setItem(row, column, QTableWidgetItem(text))

    # -- 对外接口 -----------------------------------------------------------
    def metrics(self) -> tuple[str, str, str, str, str, str]:
        """返回 6 个指标卡的当前文本（目标总数 / 正常 / 故障 / 可疑 / 待发 / 引擎）。"""
        return (
            self._values["total"].text(),
            self._values["ok"].text(),
            self._values["bad"].text(),
            self._values["suspect"].text(),
            self._values["queue"].text(),
            self._values["engine"].text(),
        )

    def status_rows(self) -> list[list[str]]:
        """目标状态表全部行文本（测试断言用）。"""
        return _table_rows(self.status_table)

    def event_rows(self) -> list[list[str]]:
        """最近事件表全部行文本（测试断言用）。"""
        return _table_rows(self.event_table)

    # -- 生命周期 -----------------------------------------------------------
    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt 接口
        super().showEvent(event)
        self._timer.start()

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt 接口
        super().hideEvent(event)
        self._timer.stop()

    def shutdown(self) -> None:
        """页面销毁前调用：停掉自动刷新定时器并回收后台线程。"""
        self._timer.stop()
        self._runner.shutdown()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt 接口
        self.shutdown()
        super().closeEvent(event)
