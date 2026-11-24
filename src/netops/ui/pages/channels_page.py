"""告警推送渠道页面（monitor.channels）。

三块内容：

1. **渠道列表**——已有推送渠道（id / 类型 / 启用 / token 配置情况）；
2. **渠道编辑**——新增或修改 PushPlus 渠道。Token 明文只写进系统钥匙串
   （macOS Keychain），配置文件里只留 ``keyring:service/key`` 引用；
3. **策略与维护窗口**——只读展示。策略与窗口在 ``config.yaml`` 里编辑，
   保存后 netmon 引擎会自动热加载（≤10s），无需重启。

「发送测试消息」是本页唯一的网络动作，走 ``TaskRunner`` 在后台线程执行。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from netops.core.config import (
    AppConfig,
    ConfigError,
    NotifyChannelConfig,
    default_config,
    default_config_path,
    load_config,
    remove_channel,
    save_config,
    upsert_channel,
)
from netops.core.contracts import NotifyMessage
from netops.core.secrets import KeyringSecrets, SecretError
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
    from netops.core.contracts import SendResult

__all__ = ["CHANNEL_TYPES", "ChannelsPage", "token_ref_for"]

#: 支持的推送类型（对应 ``notifiers`` 注册表的 channel_id）。
CHANNEL_TYPES: tuple[tuple[str, str], ...] = (("pushplus", "PushPlus（微信）"),)

_CHANNEL_LABELS = dict(CHANNEL_TYPES)
_TEMPLATES = ("html", "txt", "json", "markdown")
_PUSH_CHANNELS = ("wechat", "webhook", "cp", "mail", "sms")
_CHANNEL_COLUMNS = ["渠道 id", "类型", "启用", "Token 配置", "推送通道"]
_POLICY_COLUMNS = ["策略", "匹配标签", "严重级别 → 渠道", "重提醒(分)", "免打扰"]
_WINDOW_COLUMNS = ["窗口", "开始", "结束", "目标", "原因"]
_DASH = "—"


def token_ref_for(channel_id: str) -> str:
    """渠道 id → 钥匙串引用（配置里只存这个）。"""
    return f"keyring:netops/{channel_id}"


class _SendBridge(QObject):
    """测试发送结果回到主线程的信号桥。"""

    done = pyqtSignal(object)
    failed = pyqtSignal(str)


class ChannelsPage(ToolPage):
    """推送渠道配置页。"""

    def __init__(
        self,
        db=None,  # noqa: ANN001 - 渠道页与数据库无关，保留参数以统一页面工厂签名
        *,
        parent: QWidget | None = None,
        config_path: Path | None = None,
        secrets: KeyringSecrets | None = None,
        notifier_factory=None,  # noqa: ANN001 - 测试注入假渠道
    ) -> None:
        super().__init__(
            title="告警推送渠道",
            subtitle="配置 PushPlus 等推送渠道；Token 只写入系统钥匙串，配置文件仅保存引用。",
            parent=parent,
        )
        self._config_path = config_path
        self._secrets = secrets or KeyringSecrets()
        self._notifier_factory = notifier_factory
        self._config: AppConfig = default_config()
        self._current_id: str | None = None
        self._runner = TaskRunner(self, max_threads=1)

        self._bridge = _SendBridge(parent=self)
        self._bridge.done.connect(self._on_send_done)
        self._bridge.failed.connect(self._on_send_failed)

        self.error = InlineError()
        self.body.addWidget(self.error)

        self._build_channel_card()
        self._build_policy_card()
        self.refresh()

    # -- 界面搭建 -----------------------------------------------------------
    def _build_channel_card(self) -> None:
        card = result_card(
            "推送渠道",
            "保存后 netmon 引擎下一轮自动生效；策略与维护窗口在 config.yaml 中编辑",
        )
        self.channel_table = QTableWidget(0, len(_CHANNEL_COLUMNS))
        self.channel_table.setObjectName("ResultTable")
        self.channel_table.setHorizontalHeaderLabels(_CHANNEL_COLUMNS)
        self.channel_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.channel_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.channel_table.setAlternatingRowColors(True)
        self.channel_table.verticalHeader().setVisible(False)
        header = self.channel_table.horizontalHeader()
        for column in range(len(_CHANNEL_COLUMNS) - 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(_CHANNEL_COLUMNS) - 1, QHeaderView.ResizeMode.Stretch)
        self.channel_table.itemSelectionChanged.connect(self._on_channel_selected)
        card.body.addWidget(self.channel_table)

        self.id_input = make_line_edit("例如 pushplus_main")
        self.type_combo = QComboBox()
        self.type_combo.setObjectName("ToolInput")
        for type_id, text in CHANNEL_TYPES:
            self.type_combo.addItem(text, type_id)
        self.enabled_check = QCheckBox("启用该渠道")
        self.enabled_check.setObjectName("ToolCheck")
        self.enabled_check.setChecked(True)
        self.token_input = QLineEdit()
        self.token_input.setObjectName("ToolInput")
        self.token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_input.setPlaceholderText("留空表示不修改已保存的 Token")
        self.template_combo = QComboBox()
        self.template_combo.setObjectName("ToolInput")
        for template in _TEMPLATES:
            self.template_combo.addItem(template, template)
        self.push_combo = QComboBox()
        self.push_combo.setObjectName("ToolInput")
        for channel in _PUSH_CHANNELS:
            self.push_combo.addItem(channel, channel)
        self.timeout_spin = QComboBox()
        self.timeout_spin.setObjectName("ToolInput")
        for seconds in (5, 10, 15, 30):
            self.timeout_spin.addItem(f"{seconds} 秒", seconds)

        for label_text, widget in (
            ("渠道 id", self.id_input),
            ("类型", self.type_combo),
            ("Token", self.token_input),
            ("模板", self.template_combo),
            ("推送通道", self.push_combo),
            ("超时", self.timeout_spin),
        ):
            card.body.addWidget(FieldRow(label_text, widget))
        card.body.addWidget(self.enabled_check)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.save_button = PrimaryButton("保存渠道")
        self.save_button.clicked.connect(self.save_channel)
        self.test_button = SecondaryButton("发送测试消息")
        self.test_button.clicked.connect(self.send_test)
        self.delete_button = SecondaryButton("删除渠道")
        self.delete_button.clicked.connect(self.delete_channel)
        self.clear_button = SecondaryButton("清空表单")
        self.clear_button.clicked.connect(self.clear_form)
        for button in (self.save_button, self.test_button, self.delete_button, self.clear_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        card.body.addLayout(buttons)

        self.status_label = QLabel("—")
        self.status_label.setObjectName("FieldHint")
        self.status_label.setWordWrap(True)
        card.body.addWidget(self.status_label)
        self.add_card(card)

    def _build_policy_card(self) -> None:
        card = result_card("告警策略", "按标签 / 分组匹配目标，决定告警发到哪些渠道")
        self.policy_table = QTableWidget(0, len(_POLICY_COLUMNS))
        self.policy_table.setObjectName("ResultTable")
        self.policy_table.setHorizontalHeaderLabels(_POLICY_COLUMNS)
        self.policy_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.policy_table.setAlternatingRowColors(True)
        self.policy_table.verticalHeader().setVisible(False)
        header = self.policy_table.horizontalHeader()
        for column in range(len(_POLICY_COLUMNS) - 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(_POLICY_COLUMNS) - 1, QHeaderView.ResizeMode.Stretch)
        card.body.addWidget(self.policy_table)

        self.window_table = QTableWidget(0, len(_WINDOW_COLUMNS))
        self.window_table.setObjectName("ResultTable")
        self.window_table.setHorizontalHeaderLabels(_WINDOW_COLUMNS)
        self.window_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.window_table.setAlternatingRowColors(True)
        self.window_table.verticalHeader().setVisible(False)
        card.body.addWidget(self.window_table)

        notice = Notice(
            "策略与维护窗口直接在 config.yaml 中编辑；保存后 netmon 引擎会在下一轮自动热加载。",
            muted=True,
        )
        card.body.addWidget(notice)
        self.add_card(card)

    # -- 数据 ---------------------------------------------------------------
    def refresh(self) -> None:
        """重新载入配置与渠道列表。"""
        self._config = self._load()
        self._fill_channel_table()
        self._fill_policy_tables()

    def _load(self) -> AppConfig:
        path = self._config_path
        try:
            if path is None:
                return load_config()
            return load_config(path)
        except ConfigError as exc:
            self.error.show_error(f"配置文件不可用，已回退到默认配置：{exc}")
            return default_config()

    def _config_target_path(self) -> Path:
        if self._config_path is not None:
            return self._config_path
        source = self._config.source_path
        return source if source is not None else default_config_path()

    def _fill_channel_table(self) -> None:
        channels = self._config.notify_channels
        self.channel_table.setRowCount(len(channels))
        for row, channel in enumerate(channels):
            token_ref = str(channel.config.get("token_ref", ""))
            cells = [
                channel.id,
                _CHANNEL_LABELS.get(channel.channel_id, channel.channel_id),
                "是" if channel.enabled else "否",
                token_ref or _DASH,
                str(channel.config.get("channel", _DASH)),
            ]
            for column, text in enumerate(cells):
                self.channel_table.setItem(row, column, QTableWidgetItem(text))

    def _fill_policy_tables(self) -> None:
        policies = self._config.notify_policies
        self.policy_table.setRowCount(len(policies))
        for row, policy in enumerate(policies):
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

        windows = self._config.maintenance_windows
        self.window_table.setRowCount(len(windows))
        for row, window in enumerate(windows):
            cells = [
                window.name,
                window.start.strftime("%Y-%m-%d %H:%M"),
                window.end.strftime("%Y-%m-%d %H:%M"),
                ",".join(window.targets) or "全部",
                window.reason or _DASH,
            ]
            for column, text in enumerate(cells):
                self.window_table.setItem(row, column, QTableWidgetItem(text))

    # -- 表单 ---------------------------------------------------------------
    def form_values(self) -> dict[str, object]:
        """当前表单内容（测试与保存逻辑共用）。"""
        return {
            "id": self.id_input.text().strip(),
            "channel_id": str(self.type_combo.currentData() or "pushplus"),
            "enabled": self.enabled_check.isChecked(),
            "template": str(self.template_combo.currentData() or "html"),
            "push_channel": str(self.push_combo.currentData() or "wechat"),
            "timeout_s": int(self.timeout_spin.currentData() or 10),
        }

    def set_form_values(self, values: dict[str, object]) -> None:
        """把渠道数据回填到表单。"""
        self.id_input.setText(str(values.get("id", "")))
        channel_id = str(values.get("channel_id", "pushplus"))
        index = self.type_combo.findData(channel_id)
        if index >= 0:
            self.type_combo.setCurrentIndex(index)
        self.enabled_check.setChecked(bool(values.get("enabled", True)))
        template = str(values.get("template", "html"))
        index = self.template_combo.findData(template)
        if index >= 0:
            self.template_combo.setCurrentIndex(index)
        push_channel = str(values.get("push_channel", "wechat"))
        index = self.push_combo.findData(push_channel)
        if index >= 0:
            self.push_combo.setCurrentIndex(index)
        timeout = int(values.get("timeout_s", 10))
        index = self.timeout_spin.findData(timeout)
        if index >= 0:
            self.timeout_spin.setCurrentIndex(index)

    def select_channel(self, channel_id: str) -> bool:
        """按 id 选中渠道并回填表单。"""
        for row, channel in enumerate(self._config.notify_channels):
            if channel.id == channel_id:
                self.channel_table.selectRow(row)
                self._current_id = channel.id
                self.set_form_values(
                    {
                        "id": channel.id,
                        "channel_id": channel.channel_id,
                        "enabled": channel.enabled,
                        "template": str(channel.config.get("template", "html")),
                        "push_channel": str(channel.config.get("channel", "wechat")),
                        "timeout_s": int(channel.config.get("timeout_s", 10)),
                    }
                )
                return True
        return False

    def clear_form(self) -> None:
        """清空表单。"""
        self._current_id = None
        self.id_input.clear()
        self.token_input.clear()
        self.enabled_check.setChecked(True)
        self.type_combo.setCurrentIndex(0)
        self.template_combo.setCurrentIndex(0)
        self.push_combo.setCurrentIndex(0)
        self.timeout_spin.setCurrentIndex(1)
        self.channel_table.clearSelection()
        self.error.clear_error()
        self.status_label.setText("—")

    # -- 操作 ---------------------------------------------------------------
    def save_channel(self) -> bool:
        """保存渠道：Token 写钥匙串，配置只存引用。"""
        values = self.form_values()
        channel_id = str(values["id"])
        if not channel_id:
            self.error.show_error("渠道 id 不能为空。")
            return False

        existing = self._config.channel_by_id(channel_id)
        config: dict[str, object] = dict(existing.config) if existing else {}
        token = self.token_input.text().strip()
        if token:
            ref = token_ref_for(channel_id)
            try:
                self._secrets.set(ref, token)
            except SecretError as exc:
                self.error.show_error(f"写入钥匙串失败：{exc}")
                return False
            config["token_ref"] = ref
        elif existing and existing.config.get("token_ref"):
            config["token_ref"] = existing.config["token_ref"]
        else:
            config.pop("token_ref", None)

        config["template"] = values["template"]
        config["channel"] = values["push_channel"]
        config["timeout_s"] = values["timeout_s"]
        config.setdefault("max_retries", 5)

        channel = NotifyChannelConfig(
            id=channel_id,
            channel_id=str(values["channel_id"]),
            enabled=bool(values["enabled"]),
            config=config,
        )
        try:
            updated = upsert_channel(self._config, channel)
            save_config(updated, self._config_target_path())
        except ConfigError as exc:
            self.error.show_error(str(exc))
            return False
        self._config = updated
        self.error.clear_error()
        self.status_label.setText(f"渠道 {channel_id} 已保存。")
        self.refresh()
        return True

    def delete_channel(self) -> bool:
        """删除当前选中渠道。"""
        if self._current_id is None:
            self.error.show_error("请先在列表中选择要删除的渠道。")
            return False
        try:
            updated = remove_channel(self._config, self._current_id)
            save_config(updated, self._config_target_path())
        except ConfigError as exc:
            self.error.show_error(str(exc))
            return False
        self._config = updated
        self.clear_form()
        self.refresh()
        return True

    def send_test(self) -> None:
        """用当前选中渠道发一条测试消息（后台线程执行）。"""
        if self._current_id is None:
            self.error.show_error("请先在列表中选择要测试的渠道。")
            return
        channel = self._config.channel_by_id(self._current_id)
        if channel is None:
            self.error.show_error("渠道不存在。")
            return
        notifier_cls = self._notifier_factory
        if notifier_cls is None:
            from netops.core.contracts import REGISTRY
            from netops.notifiers import discover_notifiers

            if not REGISTRY.notifiers:
                discover_notifiers()
            notifier_cls = REGISTRY.notifiers.get(channel.channel_id)
        if notifier_cls is None:
            self.error.show_error(f"未注册的推送类型：{channel.channel_id}")
            return

        message = NotifyMessage(
            title="NetOps 测试告警",
            body="这是一条来自 NetOps Toolkit 的测试消息，收到即表示推送通路正常。",
            severity="info",
        )
        config = dict(channel.config)
        self.test_button.setEnabled(False)
        self.error.clear_error()

        async def job() -> SendResult:
            return await notifier_cls().send(message, config)  # type: ignore[misc]

        handle = self._runner.submit_async(job)
        handle.finished.connect(self._bridge.done.emit)
        handle.failed.connect(self._bridge.failed.emit)

    # -- 回调 ---------------------------------------------------------------
    def _on_send_done(self, result: object) -> None:
        self.test_button.setEnabled(True)
        ok = bool(getattr(result, "ok", False))
        error = str(getattr(result, "error", ""))
        if ok:
            self.status_label.setText("测试消息已发送成功。")
            self.error.clear_error()
        else:
            self.status_label.setText(f"测试发送失败：{error}")
            self.error.show_error(f"测试发送失败：{error}")

    def _on_send_failed(self, message: str) -> None:
        self.test_button.setEnabled(True)
        self.error.show_error(f"测试发送异常：{message}")

    def _on_channel_selected(self) -> None:
        rows = self.channel_table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        channels = self._config.notify_channels
        if row >= len(channels):
            return
        channel = channels[row]
        self._current_id = channel.id
        self.set_form_values(
            {
                "id": channel.id,
                "channel_id": channel.channel_id,
                "enabled": channel.enabled,
                "template": str(channel.config.get("template", "html")),
                "push_channel": str(channel.config.get("channel", "wechat")),
                "timeout_s": int(channel.config.get("timeout_s", 10)),
            }
        )

    # -- 对外接口 -----------------------------------------------------------
    def channel_rows(self) -> list[list[str]]:
        """渠道表全部行文本（测试断言用）。"""
        return [
            [
                self.channel_table.item(row, column).text()
                if self.channel_table.item(row, column)
                else ""
                for column in range(self.channel_table.columnCount())
            ]
            for row in range(self.channel_table.rowCount())
        ]

    def policy_rows(self) -> list[list[str]]:
        """策略表全部行文本（测试断言用）。"""
        return [
            [
                self.policy_table.item(row, column).text()
                if self.policy_table.item(row, column)
                else ""
                for column in range(self.policy_table.columnCount())
            ]
            for row in range(self.policy_table.rowCount())
        ]

    def window_rows(self) -> list[list[str]]:
        """维护窗口表全部行文本（测试断言用）。"""
        return [
            [
                self.window_table.item(row, column).text()
                if self.window_table.item(row, column)
                else ""
                for column in range(self.window_table.columnCount())
            ]
            for row in range(self.window_table.rowCount())
        ]

    def error_text(self) -> str:
        return self.error.text()

    def status_text(self) -> str:
        return self.status_label.text()

    def shutdown(self) -> None:
        """页面销毁前调用：回收后台线程。"""
        self._runner.shutdown()
