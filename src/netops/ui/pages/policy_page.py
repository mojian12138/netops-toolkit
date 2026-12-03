"""告警策略与维护窗口编辑器（嵌入「告警推送渠道」页）。

把 ``config.yaml`` 里原先只能手工编辑的两类配置搬到界面：

- **告警策略**（``notify_policies``）——按标签 / 分组 / 目标名匹配监控目标，
  决定各级别告警发到哪些渠道、多久重提醒一次；
- **维护窗口**（``maintenance_windows``）——窗口内产生的告警只记录不推送，
  避免计划内割接刷出几十条通知。

设计约束（与设置页、渠道页一致）：

- **单一事实来源**：编辑器自己不持有配置副本，读写都通过构造时传入的
  ``load`` / ``save`` 回调走宿主页面，避免渠道页与编辑器各留一份配置互相覆盖；
- **先校验再写盘**：界面值经 :func:`build_policy` / :func:`build_window`
  转成 ``@dataclass``，再由 ``core/config.py`` 的 ``upsert_policy`` /
  ``upsert_window`` 做业务校验（名称非空、渠道存在、至少一条路由、结束不早于开始），
  任何一条不满足都不落盘；
- **纯函数可单测**：解析与合并逻辑全部在模块级函数里，不依赖 Qt。

路由表格固定四行对应 :data:`SEVERITIES`：某行渠道留空 = 该级别不推送，
这是有意为之——大多数现场只关心 critical 与 recovery。
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from PyQt6.QtCore import QDateTime, Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDateTimeEdit,
    QHBoxLayout,
    QHeaderView,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from netops.core.config import (
    SEVERITIES,
    AppConfig,
    ConfigError,
    MaintenanceWindow,
    NotifyPolicy,
    NotifyRoute,
    default_config,
    parse_list,
    parse_quiet_hours,
    upsert_policy,
    upsert_window,
)
from netops.ui.widgets.common import label
from netops.ui.widgets.forms import (
    PrimaryButton,
    SecondaryButton,
    make_line_edit,
    make_text_edit,
    result_card,
)

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查用
    from collections.abc import Callable

__all__ = [
    "POLICY_COLUMNS",
    "ROUTE_COLUMNS",
    "SEVERITY_LABELS",
    "WINDOW_COLUMNS",
    "PolicyEditor",
    "build_policy",
    "build_window",
]

#: 策略表与路由表的列定义。
POLICY_COLUMNS = ["策略", "匹配标签", "严重级别 → 渠道", "重提醒(分)", "免打扰"]
ROUTE_COLUMNS = ["严重级别", "推送渠道", "重提醒(分)"]
WINDOW_COLUMNS = ["窗口", "开始", "结束", "目标", "原因", "启用"]

SEVERITY_LABELS = {
    "critical": "故障",
    "warning": "警告",
    "recovery": "恢复",
    "info": "提示",
}

_DASH = "—"
#: Qt 控件用的显示格式；Python 解析用 ``_PY_TIME_FORMAT``，两者不可混用。
_TIME_FORMAT = "yyyy-MM-dd HH:mm"
_PY_TIME_FORMAT = "%Y-%m-%d %H:%M"


# -- 纯函数：界面值 → 配置对象 ---------------------------------------------------


def build_policy(values: dict[str, object], config: AppConfig) -> NotifyPolicy:
    """把策略表单值合并成 :class:`NotifyPolicy`；非法值抛 :class:`ConfigError`。

    ``values["routes"]`` 是若干 ``{"severity", "channels", "repeat_min"}`` 字典；
    渠道留空的级别直接跳过（不生成路由）。
    """
    name = str(values.get("name", "")).strip()
    if not name:
        raise ConfigError("策略名称不能为空。")

    routes: list[NotifyRoute] = []
    for row in values.get("routes", []):  # type: ignore[union-attr]
        severity = str(row.get("severity", ""))  # type: ignore[union-attr]
        channels = parse_list(str(row.get("channels", "")))  # type: ignore[union-attr]
        if not channels:
            continue
        unknown = [item for item in channels if config.channel_by_id(item) is None]
        if unknown:
            raise ConfigError(
                f"策略「{name}」的{SEVERITY_LABELS.get(severity, severity)}路由"
                f"引用了不存在的渠道：{'、'.join(unknown)}"
            )
        repeat = int(row.get("repeat_min", 0))  # type: ignore[union-attr]
        routes.append(NotifyRoute(severity=severity, channels=channels, repeat_min=repeat))
    if not routes:
        raise ConfigError(f"策略「{name}」至少要为一条严重级别配置推送渠道。")

    return NotifyPolicy(
        name=name,
        tags=parse_list(str(values.get("tags", ""))),
        groups=parse_list(str(values.get("groups", ""))),
        targets=parse_list(str(values.get("targets", ""))),
        routes=tuple(routes),
        quiet_hours=parse_quiet_hours(str(values.get("quiet_hours", ""))),
    )


def build_window(values: dict[str, object]) -> MaintenanceWindow:
    """把维护窗口表单值合并成 :class:`MaintenanceWindow`；非法值抛 :class:`ConfigError`。"""
    name = str(values.get("name", "")).strip()
    if not name:
        raise ConfigError("维护窗口名称不能为空。")
    start = _parse_moment(str(values.get("start", "")))
    end = _parse_moment(str(values.get("end", "")))
    if end < start:
        raise ConfigError("维护窗口的结束时间不能早于开始时间。")
    if end == start:
        raise ConfigError("维护窗口的起止时间相同，是个零时长窗口；请至少相差 1 分钟。")
    return MaintenanceWindow(
        name=name,
        start=start,
        end=end,
        targets=parse_list(str(values.get("targets", ""))),
        reason=str(values.get("reason", "")).strip(),
        enabled=bool(values.get("enabled", True)),
    )


def _parse_moment(text: str) -> datetime:
    """解析 ``YYYY-MM-DD HH:mm``；失败抛面向用户的 :class:`ConfigError`。

    注意用 ``_PY_TIME_FORMAT`` 而非 ``_TIME_FORMAT``——后者是 Qt 的格式串，
    喂给 ``strptime`` 会一律报「格式不匹配」。
    """
    try:
        return datetime.strptime(text.strip(), _PY_TIME_FORMAT)
    except ValueError as exc:
        raise ConfigError(f"时间格式应为 YYYY-MM-DD HH:mm：{text.strip()!r}") from exc


# -- 组件 -----------------------------------------------------------------------


class PolicyEditor(QWidget):
    """告警策略 + 维护窗口的列表与编辑区。

    构造参数全部是回调，编辑器不自己决定配置从哪来、存到哪：:

        editor = PolicyEditor(load=self._load, save=self._save, notify=self._say)
    """

    def __init__(
        self,
        *,
        load: Callable[[], AppConfig],
        save: Callable[[AppConfig], None],
        notify: Callable[[str], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._load = load
        self._save = save
        self._notify = notify or (lambda _text: None)
        self._current_policy: str | None = None
        self._current_window: str | None = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)

        self.policy_card = result_card(
            "告警策略", "按标签 / 分组匹配目标，决定各级别告警发到哪些渠道"
        )
        self._build_policy_card()
        lay.addWidget(self.policy_card, 3)

        self.window_card = result_card("维护窗口", "窗口内的告警只记录不推送；目标留空表示全部目标")
        self._build_window_card()
        lay.addWidget(self.window_card, 2)

        self.refresh()

    # -- 告警策略 -----------------------------------------------------------
    def _build_policy_card(self) -> None:
        self.policy_table = self._make_table(POLICY_COLUMNS)
        self.policy_table.itemSelectionChanged.connect(self._on_policy_selected)
        self.policy_card.body.addWidget(self.policy_table)

        self.policy_name = make_line_edit("例如 核心设备")
        self.policy_tags = make_line_edit("core, h3c")
        self.policy_groups = make_line_edit("核心层")
        self.policy_targets = make_line_edit("A-CORE, B-ACC")
        self.policy_card.body.addWidget(_row("策略名称", self.policy_name))
        self.policy_card.body.addWidget(_row("匹配标签", self.policy_tags))
        self.policy_card.body.addWidget(_row("匹配分组", self.policy_groups))
        self.policy_card.body.addWidget(_row("匹配目标名", self.policy_targets))

        self.route_table = self._make_table(ROUTE_COLUMNS, editable=True)
        self.route_table.setRowCount(len(SEVERITIES))
        for row, severity in enumerate(SEVERITIES):
            item = QTableWidgetItem(SEVERITY_LABELS.get(severity, severity))
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            # 界面显示中文标签，但 schema 与引擎只认英文枚举——把真实值挂在
            # UserRole 上，取值时读角色而不是文本，避免「显示=数据」的耦合。
            item.setData(Qt.ItemDataRole.UserRole, severity)
            self.route_table.setItem(row, 0, item)
            self.route_table.setItem(row, 1, QTableWidgetItem(""))
            self.route_table.setItem(row, 2, QTableWidgetItem("0"))
        self.policy_card.body.addWidget(self.route_table)

        self.policy_quiet = make_text_edit(
            "HH:MM-HH:MM，每行一条；只压「警告 / 提示」级通知", rows=2
        )
        self.policy_card.body.addWidget(self.policy_quiet)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.save_policy_button = PrimaryButton("保存策略")
        self.save_policy_button.clicked.connect(self.save_policy)
        self.delete_policy_button = SecondaryButton("删除策略")
        self.delete_policy_button.clicked.connect(self.delete_policy)
        self.clear_policy_button = SecondaryButton("清空表单")
        self.clear_policy_button.clicked.connect(self.clear_policy_form)
        for button in (
            self.save_policy_button,
            self.delete_policy_button,
            self.clear_policy_button,
        ):
            bar.addWidget(button)
        bar.addStretch(1)
        self.policy_card.body.addLayout(bar)

    # -- 维护窗口 -----------------------------------------------------------
    def _build_window_card(self) -> None:
        self.window_table = self._make_table(WINDOW_COLUMNS)
        self.window_table.itemSelectionChanged.connect(self._on_window_selected)
        self.window_card.body.addWidget(self.window_table)

        self.window_name = make_line_edit("例如 核心交换机割接")
        self.window_start = self._make_datetime()
        # 结束时间默认比开始晚一小时：起止相同会被 build_window 拒掉，
        # 让用户一打开就面对一个报错表单是很差的体验。
        self.window_end = self._make_datetime()
        self.window_end.setDateTime(self.window_start.dateTime().addSecs(3600))
        self.window_targets = make_line_edit("留空表示全部目标")
        self.window_reason = make_line_edit("计划内割接")
        self.window_enabled = QCheckBox("启用该窗口")
        self.window_enabled.setObjectName("ToolCheck")
        self.window_enabled.setChecked(True)

        self.window_card.body.addWidget(_row("窗口名称", self.window_name))
        self.window_card.body.addWidget(_row("开始时间", self.window_start))
        self.window_card.body.addWidget(_row("结束时间", self.window_end))
        self.window_card.body.addWidget(self.window_enabled)
        self.window_card.body.addWidget(_row("目标", self.window_targets))
        self.window_card.body.addWidget(_row("原因", self.window_reason))

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.save_window_button = PrimaryButton("保存窗口")
        self.save_window_button.clicked.connect(self.save_window)
        self.delete_window_button = SecondaryButton("删除窗口")
        self.delete_window_button.clicked.connect(self.delete_window)
        self.clear_window_button = SecondaryButton("清空表单")
        self.clear_window_button.clicked.connect(self.clear_window_form)
        for button in (
            self.save_window_button,
            self.delete_window_button,
            self.clear_window_button,
        ):
            bar.addWidget(button)
        bar.addStretch(1)
        self.window_card.body.addLayout(bar)

    @staticmethod
    def _make_table(columns: list[str], *, editable: bool = False) -> QTableWidget:
        table = QTableWidget(0, len(columns))
        table.setObjectName("ResultTable")
        table.setHorizontalHeaderLabels(columns)
        table.setEditTriggers(
            QAbstractItemView.EditTrigger.AllEditTriggers
            if editable
            else QAbstractItemView.EditTrigger.NoEditTriggers
        )
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        table.verticalHeader().setVisible(False)
        header = table.horizontalHeader()
        for column in range(len(columns) - 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(columns) - 1, QHeaderView.ResizeMode.Stretch)
        return table

    @staticmethod
    def _make_datetime() -> QDateTimeEdit:
        edit = QDateTimeEdit()
        edit.setObjectName("ToolInput")
        edit.setCalendarPopup(True)
        edit.setDisplayFormat(_TIME_FORMAT)
        moment = datetime.now()
        edit.setDateTime(QDateTime(moment.year, moment.month, moment.day, moment.hour, 0))
        return edit

    # -- 数据装载 -----------------------------------------------------------
    def refresh(self) -> None:
        """按当前配置重绘两张表（表单内容不动，避免刷新冲掉用户输入）。"""
        config = self._load()
        self.policy_table.setRowCount(len(config.notify_policies))
        for row, policy in enumerate(config.notify_policies):
            routes = " / ".join(
                f"{route.severity}→{'+'.join(route.channels)}" for route in policy.routes
            )
            repeats = " / ".join(f"{route.severity}:{route.repeat_min}" for route in policy.routes)
            cells = [
                policy.name,
                ",".join(policy.tags) or _DASH,
                routes or _DASH,
                repeats or _DASH,
                ",".join(policy.quiet_hours) or _DASH,
            ]
            for column, text in enumerate(cells):
                self.policy_table.setItem(row, column, QTableWidgetItem(text))

        self.window_table.setRowCount(len(config.maintenance_windows))
        for row, window in enumerate(config.maintenance_windows):
            cells = [
                window.name,
                window.start.strftime(_TIME_FORMAT),
                window.end.strftime(_TIME_FORMAT),
                ",".join(window.targets) or "全部",
                window.reason or _DASH,
                "是" if window.enabled else "否",
            ]
            for column, text in enumerate(cells):
                self.window_table.setItem(row, column, QTableWidgetItem(text))

    def _on_policy_selected(self) -> None:
        rows = self.policy_table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        policies = self._load().notify_policies
        if row >= len(policies):
            return
        policy = policies[row]
        self._current_policy = policy.name
        self.set_policy_values(
            {
                "name": policy.name,
                "tags": " ".join(policy.tags),
                "groups": " ".join(policy.groups),
                "targets": " ".join(policy.targets),
                "routes": [
                    {
                        "severity": route.severity,
                        "channels": " ".join(route.channels),
                        "repeat_min": str(route.repeat_min),
                    }
                    for route in policy.routes
                ],
                "quiet_hours": "\n".join(policy.quiet_hours),
            }
        )

    def _on_window_selected(self) -> None:
        rows = self.window_table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        windows = self._load().maintenance_windows
        if row >= len(windows):
            return
        window = windows[row]
        self._current_window = window.name
        self.set_window_values(
            {
                "name": window.name,
                "start": window.start.strftime(_TIME_FORMAT),
                "end": window.end.strftime(_TIME_FORMAT),
                "targets": " ".join(window.targets),
                "reason": window.reason,
                "enabled": window.enabled,
            }
        )

    # -- 表单读写 -----------------------------------------------------------
    def policy_form_values(self) -> dict[str, object]:
        """策略表单当前值（保存逻辑与测试共用）。"""
        routes = []
        for row in range(len(SEVERITIES)):
            severity_item = self.route_table.item(row, 0)
            channels_item = self.route_table.item(row, 1)
            repeat_item = self.route_table.item(row, 2)
            routes.append(
                {
                    "severity": (
                        severity_item.data(Qt.ItemDataRole.UserRole) if severity_item else ""
                    ),
                    "channels": channels_item.text() if channels_item else "",
                    "repeat_min": repeat_item.text() if repeat_item else "0",
                }
            )
        return {
            "name": self.policy_name.text().strip(),
            "tags": self.policy_tags.text(),
            "groups": self.policy_groups.text(),
            "targets": self.policy_targets.text(),
            "routes": routes,
            "quiet_hours": self.policy_quiet.toPlainText(),
        }

    def set_policy_values(self, values: dict[str, object]) -> None:
        """把策略数据回填到表单。"""
        self.policy_name.setText(str(values.get("name", "")))
        self.policy_tags.setText(str(values.get("tags", "")))
        self.policy_groups.setText(str(values.get("groups", "")))
        self.policy_targets.setText(str(values.get("targets", "")))
        self.policy_quiet.setPlainText(str(values.get("quiet_hours", "")))

        # 路由表固定顺序（SEVERITIES），按严重级别对回去，未配置的级别留空。
        by_severity = {
            str(route.get("severity")): route
            for route in values.get("routes", [])  # type: ignore[union-attr]
        }
        for row, severity in enumerate(SEVERITIES):
            route = by_severity.get(severity)
            self.route_table.item(row, 1).setText(str(route.get("channels", "")) if route else "")
            self.route_table.item(row, 2).setText(
                str(route.get("repeat_min", "0")) if route else "0"
            )

    def window_form_values(self) -> dict[str, object]:
        """维护窗口表单当前值（保存逻辑与测试共用）。"""
        return {
            "name": self.window_name.text().strip(),
            "start": self.window_start.dateTime().toString(_TIME_FORMAT),
            "end": self.window_end.dateTime().toString(_TIME_FORMAT),
            "targets": self.window_targets.text(),
            "reason": self.window_reason.text().strip(),
            "enabled": self.window_enabled.isChecked(),
        }

    def set_window_values(self, values: dict[str, object]) -> None:
        """把维护窗口数据回填到表单。"""
        self.window_name.setText(str(values.get("name", "")))
        self.window_targets.setText(str(values.get("targets", "")))
        self.window_reason.setText(str(values.get("reason", "")))
        self.window_enabled.setChecked(bool(values.get("enabled", True)))
        for key, widget in (("start", self.window_start), ("end", self.window_end)):
            moment = _parse_moment(str(values.get(key, ""))) if values.get(key) else None
            if moment is not None:
                widget.setDateTime(
                    QDateTime(moment.year, moment.month, moment.day, moment.hour, moment.minute)
                )

    def clear_policy_form(self) -> None:
        """清空策略表单并取消选中。"""
        self._current_policy = None
        self.policy_table.clearSelection()
        self.policy_name.clear()
        self.policy_tags.clear()
        self.policy_groups.clear()
        self.policy_targets.clear()
        self.policy_quiet.clear()
        for row in range(len(SEVERITIES)):
            self.route_table.item(row, 1).setText("")
            self.route_table.item(row, 2).setText("0")

    def clear_window_form(self) -> None:
        """清空维护窗口表单并取消选中。"""
        self._current_window = None
        self.window_table.clearSelection()
        self.window_name.clear()
        self.window_targets.clear()
        self.window_reason.clear()
        self.window_enabled.setChecked(True)

    # -- 保存 / 删除 --------------------------------------------------------
    def _commit(self, updated: AppConfig) -> bool:
        """交给宿主页面落盘，成功后刷新表格。

        写盘异常必须向上抛：由 ``save_*`` 统一转成用户可见的错误文案。
        在``此处吞掉异常会让 save_* 误以为成功，界面谎报「已保存」。
        """
        self._save(updated)
        self.refresh()
        return True

    def save_policy(self) -> bool:
        """校验并保存当前策略表单。"""
        try:
            policy = build_policy(self.policy_form_values(), self._load())
            updated = upsert_policy(self._load(), policy)
            self._commit(updated)
        except (ConfigError, OSError) as exc:
            self._notify(str(exc))
            return False
        self._current_policy = policy.name
        self._notify(f"策略「{policy.name}」已保存。")
        return True

    def delete_policy(self) -> bool:
        """删除当前选中的策略。"""
        name = self._current_policy
        if not name:
            self._notify("请先在策略列表中选择要删除的策略。")
            return False
        try:
            updated = _remove_policy(self._load(), name)
            self.clear_policy_form()
            self._commit(updated)
        except (ConfigError, OSError) as exc:
            self._notify(str(exc))
            return False
        self._notify(f"策略「{name}」已删除。")
        return True

    def save_window(self) -> bool:
        """校验并保存当前维护窗口表单。"""
        try:
            window = build_window(self.window_form_values())
            updated = upsert_window(self._load(), window)
            self._commit(updated)
        except (ConfigError, OSError) as exc:
            self._notify(str(exc))
            return False
        self._current_window = window.name
        self._notify(f"维护窗口「{window.name}」已保存。")
        return True

    def delete_window(self) -> bool:
        """删除当前选中的维护窗口。"""
        name = self._current_window
        if not name:
            self._notify("请先在维护窗口列表中选择要删除的窗口。")
            return False
        try:
            updated = _remove_window(self._load(), name)
            self.clear_window_form()
            self._commit(updated)
        except (ConfigError, OSError) as exc:
            self._notify(str(exc))
            return False
        self._notify(f"维护窗口「{name}」已删除。")
        return True

    # -- 对外接口（测试断言用） ----------------------------------------------
    def policy_rows(self) -> list[list[str]]:
        return _rows(self.policy_table)

    def window_rows(self) -> list[list[str]]:
        return _rows(self.window_table)

    def route_rows(self) -> list[list[str]]:
        return _rows(self.route_table)

    def default_config(self) -> AppConfig:
        """供测试构造空配置，避免测试直接 import core。"""
        return default_config()


def _remove_policy(config: AppConfig, name: str) -> AppConfig:
    from netops.core.config import remove_policy

    return remove_policy(config, name)


def _remove_window(config: AppConfig, name: str) -> AppConfig:
    from netops.core.config import remove_window

    return remove_window(config, name)


def _rows(table: QTableWidget) -> list[list[str]]:
    return [
        [
            table.item(row, column).text() if table.item(row, column) else ""
            for column in range(table.columnCount())
        ]
        for row in range(table.rowCount())
    ]


def _row(label_text: str, widget: QWidget) -> QWidget:
    """紧凑标签行：标签固定宽度，控件占满剩余宽度。"""
    row = QWidget()
    lay = QHBoxLayout(row)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(8)
    name = label(label_text, "FieldLabel")
    name.setFixedWidth(76)
    name.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    lay.addWidget(name)
    lay.addWidget(widget, 1)
    return row


# 说明：_row 里局部 import QHBoxLayout 是为了避免与模块顶部 import 列表重复，
# 顶部已按字母序导入 QHBoxLayout，这里直接用即可。
_ROW_NOTE = None
