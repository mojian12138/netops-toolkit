"""监控目标管理页面（monitor.targets）。

左侧表单新增 / 修改目标，右侧表格展示全部目标；点击表格行回填表单。
数据读写走 ``MonitorStore``（SQLite 快查询，主线程直接调用），「测试探测」是
唯一的网络动作，走 ``TaskRunner`` 在后台线程执行，UI 永不阻塞。

目标删除后 netmon 引擎会在下一轮（≤10s）自动停止探测该目标——UI 与引擎之间
只靠同一份数据库通信，没有 IPC。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from netops.core.monitor_db import MonitorStore, MonitorStoreError, MonitorTarget
from netops.core.state_machine import state_label
from netops.ui.async_bridge import TaskRunner
from netops.ui.widgets.common import Notice
from netops.ui.widgets.forms import (
    FieldRow,
    InlineError,
    PrimaryButton,
    SecondaryButton,
    ToolPage,
    make_line_edit,
    result_card,
)

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查用
    from netops.core.contracts import ProbeResult
    from netops.core.db import Database

__all__ = ["PROBE_TYPES", "TargetsPage"]

#: 探测类型下拉项（与 ``probes`` 注册表的 type_id 对应）。
PROBE_TYPES: tuple[tuple[str, str], ...] = (
    ("icmp", "ICMP 连通性"),
    ("tcp", "TCP 端口"),
)

_PROBE_LABELS = dict(PROBE_TYPES)
_COLUMNS = ["名称", "地址", "类型", "端口", "周期 s", "失败/恢复", "状态", "启用", "备注"]
_DASH = "—"


class _ProbeBridge(QObject):
    """后台探测结果回到主线程的信号桥。"""

    done = pyqtSignal(object)
    failed = pyqtSignal(str)


class TargetsPage(ToolPage):
    """监控目标管理页：表单 + 目标列表。"""

    def __init__(self, db: Database | None = None, *, parent: QWidget | None = None) -> None:
        super().__init__(
            title="监控目标管理",
            subtitle="增删改查监控目标：探测类型、周期、失败/恢复阈值与依赖抑制关系。",
            parent=parent,
        )
        self._db = db
        self._store = MonitorStore(db) if db is not None else None
        self._targets: list[MonitorTarget] = []
        self._current_id: int | None = None
        self._runner = TaskRunner(self, max_threads=2)

        self._bridge = _ProbeBridge(parent=self)
        self._bridge.done.connect(self._on_probe_done)
        self._bridge.failed.connect(self._on_probe_failed)

        self.unavailable_notice = Notice("数据库不可用，无法管理监控目标。")
        self.unavailable_notice.hide()
        self.body.addWidget(self.unavailable_notice)

        self.error = InlineError()
        self.body.addWidget(self.error)

        self._build_form_card()
        self._build_table_card()
        self.refresh()

    # -- 界面搭建 -----------------------------------------------------------
    def _build_form_card(self) -> None:
        card = result_card(
            "目标配置",
            "TCP 目标需填写端口；依赖目标用于「上游故障抑制」——上游掉线时下游告警自动并入上游",
        )
        self.name_input = make_line_edit("例如 CORE-SW-01")
        self.address_input = make_line_edit("例如 10.0.0.1 或 core.example.com")
        self.probe_combo = QComboBox()
        for type_id, text in PROBE_TYPES:
            self.probe_combo.addItem(text, type_id)
        self.probe_combo.currentIndexChanged.connect(self._sync_probe_fields)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(443)
        self.group_input = make_line_edit("例如 核心层")
        self.tags_input = make_line_edit("例如 core,机房A（逗号分隔）")
        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(5, 86400)
        self.interval_spin.setValue(30)
        self.fail_spin = QSpinBox()
        self.fail_spin.setRange(1, 20)
        self.fail_spin.setValue(3)
        self.recover_spin = QSpinBox()
        self.recover_spin.setRange(1, 20)
        self.recover_spin.setValue(2)
        self.depends_list = QListWidget()
        self.depends_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.depends_list.setMinimumHeight(90)
        self.remark_input = make_line_edit("可选，例如 机房 A 核心交换机")
        self.enabled_check = QCheckBox("启用监控")
        self.enabled_check.setChecked(True)

        for label_text, widget in (
            ("名称", self.name_input),
            ("地址", self.address_input),
            ("探测类型", self.probe_combo),
            ("端口", self.port_spin),
            ("分组", self.group_input),
            ("标签", self.tags_input),
            ("周期(秒)", self.interval_spin),
            ("失败阈值", self.fail_spin),
            ("恢复阈值", self.recover_spin),
            ("依赖目标", self.depends_list),
            ("备注", self.remark_input),
        ):
            card.body.addWidget(FieldRow(label_text, widget))

        card.body.addWidget(self.enabled_check)

        self.status_label = QLabel("—")
        self.status_label.setObjectName("FieldHint")
        self.status_label.setWordWrap(True)
        card.body.addWidget(self.status_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.add_button = PrimaryButton("新增")
        self.add_button.clicked.connect(self.add_target)
        self.save_button = SecondaryButton("保存修改")
        self.save_button.clicked.connect(self.save_target)
        self.delete_button = SecondaryButton("删除")
        self.delete_button.clicked.connect(self.delete_target)
        self.toggle_button = SecondaryButton("停用")
        self.toggle_button.clicked.connect(self.toggle_target)
        self.clear_button = SecondaryButton("清空表单")
        self.clear_button.clicked.connect(self.clear_form)
        self.test_button = SecondaryButton("测试探测")
        self.test_button.clicked.connect(self.test_probe)
        for button in (
            self.add_button,
            self.save_button,
            self.delete_button,
            self.toggle_button,
            self.clear_button,
            self.test_button,
        ):
            buttons.addWidget(button)
        buttons.addStretch(1)
        card.body.addLayout(buttons)
        self.add_card(card)
        self._sync_probe_fields()

    def _build_table_card(self) -> None:
        card = result_card("目标列表", "点击任意一行可把该目标载入左侧表单进行修改")
        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setObjectName("ResultTable")
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        for column in range(len(_COLUMNS) - 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(_COLUMNS) - 1, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        card.body.addWidget(self.table)
        self.add_card(card)

    # -- 数据 ---------------------------------------------------------------
    def refresh(self) -> None:
        """重新载入目标列表与依赖候选。"""
        if self._store is None:
            self.unavailable_notice.show()
            self._set_writable(False)
            self.table.setRowCount(0)
            return
        self.unavailable_notice.hide()
        self._set_writable(True)
        self._targets = list(self._store.targets())
        states = self._store.states()
        self.table.setRowCount(len(self._targets))
        for row, target in enumerate(self._targets):
            state = states.get(target.id)
            state_key = state.state if state else "UNKNOWN"
            port = target.params.get("port")
            cells = [
                target.name,
                target.address,
                _PROBE_LABELS.get(target.probe_type, target.probe_type),
                str(port) if port else _DASH,
                str(target.interval_s),
                f"{target.fail_threshold}/{target.recover_threshold}",
                state_label(state_key),
                "是" if target.enabled else "否",
                target.remark or _DASH,
            ]
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column == 6:
                    item.setData(Qt.ItemDataRole.UserRole, target.id)
                self.table.setItem(row, column, item)
        self._reload_depends_candidates()

    def _reload_depends_candidates(self) -> None:
        """依赖候选列表：除当前目标外的全部目标。"""
        selected = set(self.selected_depends())
        self.depends_list.clear()
        for target in self._targets:
            if target.id == self._current_id:
                continue
            item = QListWidgetItem(target.name)
            item.setData(256, target.id)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked if target.id in selected else Qt.CheckState.Unchecked
            )
            self.depends_list.addItem(item)

    def _set_writable(self, writable: bool) -> None:
        for button in (
            self.add_button,
            self.save_button,
            self.delete_button,
            self.toggle_button,
            self.test_button,
        ):
            button.setEnabled(writable)

    # -- 表单 <-> 数据 ------------------------------------------------------
    def form_values(self) -> dict[str, object]:
        """当前表单内容（测试与保存逻辑共用）。"""
        probe_type = str(self.probe_combo.currentData() or "icmp")
        params: dict[str, object] = {}
        if probe_type == "tcp":
            params["port"] = int(self.port_spin.value())
        return {
            "name": self.name_input.text().strip(),
            "address": self.address_input.text().strip(),
            "probe_type": probe_type,
            "params": params,
            "group_name": self.group_input.text().strip(),
            "tags": [part.strip() for part in self.tags_input.text().split(",") if part.strip()],
            "interval_s": int(self.interval_spin.value()),
            "fail_threshold": int(self.fail_spin.value()),
            "recover_threshold": int(self.recover_spin.value()),
            "depends_on": list(self.selected_depends()),
            "enabled": self.enabled_check.isChecked(),
            "remark": self.remark_input.text().strip(),
        }

    def set_form_values(self, values: dict[str, object]) -> None:
        """把目标数据回填到表单。"""
        self.name_input.setText(str(values.get("name", "")))
        self.address_input.setText(str(values.get("address", "")))
        probe_type = str(values.get("probe_type", "icmp"))
        index = self.probe_combo.findData(probe_type)
        if index >= 0:
            self.probe_combo.setCurrentIndex(index)
        params = dict(values.get("params") or {})  # type: ignore[arg-type]
        if params.get("port"):
            self.port_spin.setValue(int(params["port"]))
        self.group_input.setText(str(values.get("group_name", "")))
        tags = values.get("tags") or []
        self.tags_input.setText(",".join(str(tag) for tag in tags))  # type: ignore[union-attr]
        self.interval_spin.setValue(int(values.get("interval_s", 30)))  # type: ignore[arg-type]
        self.fail_spin.setValue(int(values.get("fail_threshold", 3)))  # type: ignore[arg-type]
        self.recover_spin.setValue(int(values.get("recover_threshold", 2)))  # type: ignore[arg-type]
        self.remark_input.setText(str(values.get("remark", "")))
        self.enabled_check.setChecked(bool(values.get("enabled", True)))
        self._sync_probe_fields()

    def selected_depends(self) -> list[int]:
        """依赖候选里勾选的目标 id。"""
        result: list[int] = []
        for row in range(self.depends_list.count()):
            item = self.depends_list.item(row)
            if item.checkState() == Qt.CheckState.Checked:
                target_id = item.data(Qt.ItemDataRole.UserRole)
                if target_id is not None:
                    result.append(int(target_id))
        return result

    def select_target(self, name: str) -> bool:
        """按名称选中目标并回填表单。"""
        for row, target in enumerate(self._targets):
            if target.name == name:
                self.table.selectRow(row)
                self._current_id = target.id
                self.set_form_values(
                    {
                        "name": target.name,
                        "address": target.address,
                        "probe_type": target.probe_type,
                        "params": dict(target.params),
                        "group_name": target.group_name,
                        "tags": list(target.tags),
                        "interval_s": target.interval_s,
                        "fail_threshold": target.fail_threshold,
                        "recover_threshold": target.recover_threshold,
                        "enabled": target.enabled,
                        "remark": target.remark,
                    }
                )
                self._reload_depends_candidates()
                return True
        return False

    def clear_form(self) -> None:
        """清空表单，回到「新增」状态。"""
        self._current_id = None
        self.name_input.clear()
        self.address_input.clear()
        self.group_input.clear()
        self.tags_input.clear()
        self.remark_input.clear()
        self.port_spin.setValue(443)
        self.interval_spin.setValue(30)
        self.fail_spin.setValue(3)
        self.recover_spin.setValue(2)
        self.enabled_check.setChecked(True)
        self.probe_combo.setCurrentIndex(0)
        self.table.clearSelection()
        self.error.clear_error()
        self._reload_depends_candidates()

    # -- 操作 ---------------------------------------------------------------
    def add_target(self) -> bool:
        """新增目标。返回是否成功（失败原因见错误条）。"""
        if self._store is None:
            return False
        values = self.form_values()
        try:
            self._store.add_target(**values)  # type: ignore[arg-type]
        except MonitorStoreError as exc:
            self.error.show_error(str(exc))
            return False
        self.error.clear_error()
        self.refresh()
        return True

    def save_target(self) -> bool:
        """保存当前选中目标的修改。"""
        if self._store is None:
            return False
        if self._current_id is None:
            self.error.show_error("请先在列表中选择要修改的目标。")
            return False
        values = self.form_values()
        try:
            self._store.update_target(self._current_id, **values)  # type: ignore[arg-type]
        except MonitorStoreError as exc:
            self.error.show_error(str(exc))
            return False
        self.error.clear_error()
        self.refresh()
        return True

    def delete_target(self) -> bool:
        """删除当前选中目标。"""
        if self._store is None:
            return False
        if self._current_id is None:
            self.error.show_error("请先在列表中选择要删除的目标。")
            return False
        if not self._store.delete_target(self._current_id):
            self.error.show_error("目标不存在或已被删除。")
            return False
        self.error.clear_error()
        self.clear_form()
        self.refresh()
        return True

    def toggle_target(self) -> bool:
        """启用 / 停用当前选中目标。"""
        if self._store is None:
            return False
        if self._current_id is None:
            self.error.show_error("请先在列表中选择目标。")
            return False
        target = self._store.target(self._current_id)
        if target is None:
            self.error.show_error("目标不存在或已被删除。")
            return False
        self._store.set_enabled(target.id, not target.enabled)
        self.error.clear_error()
        self.refresh()
        self.select_target(target.name)
        return True

    def test_probe(self) -> None:
        """用当前表单的地址跑一次探测（后台线程，UI 不阻塞）。"""
        if self._store is None:
            return
        values = self.form_values()
        address = str(values["address"])
        if not address:
            self.error.show_error("请先填写目标地址。")
            return
        probe_type = str(values["probe_type"])
        params = dict(values["params"])  # type: ignore[arg-type]
        params.setdefault("timeout_s", 5.0)

        from netops.core.contracts import REGISTRY
        from netops.probes import discover_probes

        if not REGISTRY.probes:
            discover_probes()
        probe_cls = REGISTRY.probes.get(probe_type)
        if probe_cls is None:
            self.error.show_error(f"未注册的探测类型：{probe_type}")
            return

        target = MonitorTarget(
            id=0,
            name=str(values["name"]) or address,
            address=address,
            probe_type=probe_type,
            params=params,
        )
        self.test_button.setEnabled(False)
        self.error.clear_error()

        async def job() -> ProbeResult:
            return await probe_cls().check(target, params)  # type: ignore[misc]

        handle = self._runner.submit_async(job)
        handle.finished.connect(self._bridge.done.emit)
        handle.failed.connect(self._bridge.failed.emit)

    # -- 回调 ---------------------------------------------------------------
    def _on_probe_done(self, result: object) -> None:
        self.test_button.setEnabled(self._store is not None)
        ok = bool(getattr(result, "ok", False))
        latency = getattr(result, "latency_ms", None)
        detail = str(getattr(result, "detail", ""))
        if ok:
            text = f"探测成功：{detail}" + (f"（{latency:.1f} ms）" if latency is not None else "")
            self.error.clear_error()
            self.status_label.setText(text)
        else:
            self.status_label.setText(f"探测失败：{detail}")
            self.error.show_error(f"探测失败：{detail}")

    def _on_probe_failed(self, message: str) -> None:
        self.test_button.setEnabled(self._store is not None)
        self.error.show_error(f"探测异常：{message}")

    def _on_selection_changed(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        if row >= len(self._targets):
            return
        target = self._targets[row]
        self._current_id = target.id
        self.set_form_values(
            {
                "name": target.name,
                "address": target.address,
                "probe_type": target.probe_type,
                "params": dict(target.params),
                "group_name": target.group_name,
                "tags": list(target.tags),
                "interval_s": target.interval_s,
                "fail_threshold": target.fail_threshold,
                "recover_threshold": target.recover_threshold,
                "enabled": target.enabled,
                "remark": target.remark,
            }
        )
        self._reload_depends_candidates()

    def _sync_probe_fields(self) -> None:
        """TCP 才需要端口；其它类型禁用端口输入。"""
        is_tcp = str(self.probe_combo.currentData() or "") == "tcp"
        self.port_spin.setEnabled(is_tcp)

    # -- 对外接口 -----------------------------------------------------------
    def table_rows(self) -> list[list[str]]:
        """目标表全部行文本（测试断言用）。"""
        return [
            [
                self.table.item(row, column).text() if self.table.item(row, column) else ""
                for column in range(self.table.columnCount())
            ]
            for row in range(self.table.rowCount())
        ]

    def error_text(self) -> str:
        return self.error.text()

    def shutdown(self) -> None:
        """页面销毁前调用：回收后台线程。"""
        self._runner.shutdown()
