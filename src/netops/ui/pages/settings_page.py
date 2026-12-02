"""系统设置页面（sys.settings）。

把 ``core/config.py`` 已经支持的配置项暴露到界面：监控调度与告警全局参数、
日志与数据目录、按探测类型的最小周期、全局免打扰时段。

设计约束（继承自推送渠道页的做法）：

- **保存前必校验**：先用界面值重建 :class:`~netops.core.config.AppConfig`，
  再过一遍 :func:`~netops.core.config.validate_config_data`（JSON Schema）
  与免打扰时段解析。非法值在写盘前就被拦下，不会把引擎下一轮热加载打挂。
- **热加载而非重启**：保存只改 ``config.yaml``；``netops.netmon`` 通过 mtime
  检测在约 10 秒内自动热加载（见 ``core/scheduler.py`` 的 ``_maybe_reload_config``），
  无需重启引擎。日志级别与数据目录两类参数要重启 GUI 才生效，界面明确告知。
- **不阻塞 UI**：本页没有任何网络调用；配置文件是小体积 YAML，与渠道页保持同一
  约定——同步读写，异常一律转成 ``InlineError`` 文案。

页面本身不持进程状态：所有值都从 :class:`AppConfig` 来、回 :class:`AppConfig` 去，
:func:`build_config` 是纯函数，可以脱离 Qt 单测。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSpinBox,
    QWidget,
)

from netops.core.config import (
    APP_LOG_LEVELS,
    AppConfig,
    ConfigError,
    MonitorSettings,
    QuietWindow,
    default_config,
    default_config_path,
    load_config,
    save_config,
    validate_config_data,
)
from netops.ui.widgets.forms import (
    InlineError,
    PrimaryButton,
    SecondaryButton,
    ToolPage,
    make_line_edit,
    make_text_edit,
    result_card,
)

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查用
    pass

__all__ = [
    "MIN_INTERVAL_PROBE_TYPES",
    "SettingsPage",
    "build_config",
    "parse_quiet_hours",
]

#: 按探测类型配置最小周期的类型清单。``http`` / ``snmp`` / ``h3c_ap`` 探测器尚未实现，
#: 这里依然显示——配置先行，等探测器注册后立即生效，无需再改界面。
MIN_INTERVAL_PROBE_TYPES: tuple[str, ...] = ("icmp", "tcp", "http", "snmp", "h3c_ap")

_PROBE_HINTS = {
    "icmp": "ICMP Ping",
    "tcp": "TCP 端口探测",
    "http": "HTTP 探测（未实现）",
    "snmp": "SNMP 探测（未实现）",
    "h3c_ap": "H3C AP 探测（未实现）",
}


class _NumberField:
    """一个数字配置项的界面描述：字段名、标签、取值范围、小数位数。

    取值范围严格对齐 ``CONFIG_SCHEMA`` 里的 ``minimum`` / ``maximum``，
    所以旋钮本身就把值夹在合法区间内，JSON Schema 校验只是兜底。
    """

    __slots__ = ("key", "label", "hint", "minimum", "maximum", "decimals", "tip")

    def __init__(
        self,
        key: str,
        label: str,
        hint: str,
        *,
        minimum: float,
        maximum: float,
        decimals: int = 0,
        tip: str = "",
    ) -> None:
        self.key = key
        self.label = label
        self.hint = hint
        self.minimum = minimum
        self.maximum = maximum
        self.decimals = decimals
        self.tip = tip or f"{label}（{hint}）"


#: ``monitor`` 段的全部标量字段，顺序即界面顺序。
MONITOR_FIELDS: tuple[_NumberField, ...] = (
    _NumberField(
        "default_interval_s",
        "默认周期",
        "秒",
        minimum=5,
        maximum=86400,
        tip="新监控目标的默认探测周期；按探测类型的最小周期会向上取整。",
    ),
    _NumberField(
        "max_concurrency",
        "并发上限",
        "个",
        minimum=1,
        maximum=512,
        tip="同时进行的探测数量上限，防止把现场设备或本机网卡打满。",
    ),
    _NumberField(
        "fail_threshold",
        "失败阈值",
        "次",
        minimum=1,
        maximum=20,
        tip="连续失败这么多次才判定为故障（DOWN），滤掉单次丢包。",
    ),
    _NumberField(
        "recover_threshold",
        "恢复阈值",
        "次",
        minimum=1,
        maximum=20,
        tip="连续成功这么多次才判定恢复，避免刚恢复又立刻判故障。",
    ),
    _NumberField(
        "repeat_interval_min",
        "重提醒间隔",
        "分钟",
        minimum=0,
        maximum=10080,
        tip="持续故障期间每隔多久再提醒一次；0 表示只在状态跃迁时提醒。",
    ),
    _NumberField(
        "flap_window_s",
        "抖动窗口",
        "秒",
        minimum=0,
        maximum=3600,
        tip="窗口内反复上线下线则合并判定为「链路抖动」；0 表示不启用抖动判定。",
    ),
    _NumberField(
        "probe_timeout_s",
        "探测超时",
        "秒",
        minimum=0.2,
        maximum=60,
        decimals=1,
        tip="单次探测的最长等待时间（连接超时，不是读取超时）。",
    ),
    _NumberField(
        "result_retention_days",
        "明细保留",
        "天",
        minimum=1,
        maximum=365,
        tip="逐次探测结果在数据库里的保留天数，过期由引擎定期裁剪。",
    ),
    _NumberField(
        "notify_scan_interval_s",
        "队列扫描",
        "秒",
        minimum=1,
        maximum=300,
        decimals=1,
        tip="通知队列到期扫描间隔，决定发送失败后的重试反应速度。",
    ),
    _NumberField(
        "retry_base_s",
        "退避基数",
        "秒",
        minimum=1,
        maximum=3600,
        decimals=1,
        tip="发送失败后的首次重试等待时间，之后按指数退避（×2、×4…）。",
    ),
    _NumberField(
        "retry_max_s",
        "退避上限",
        "秒",
        minimum=1,
        maximum=86400,
        decimals=1,
        tip="指数退避的上限，不能小于退避基数，否则断网一夜也追不上来。",
    ),
    _NumberField(
        "rate_limit_per_min",
        "通知限流",
        "条/分",
        minimum=1,
        maximum=600,
        tip="全局每分钟最多投递的通知条数；超出的通知延迟发送，不丢弃。",
    ),
    _NumberField(
        "group_window_s",
        "聚合窗口",
        "秒",
        minimum=0,
        maximum=600,
        decimals=1,
        tip="同渠道、同级别、同策略的告警在窗口内合并成一条（「3 台设备故障」）。",
    ),
    _NumberField(
        "wake_settle_s",
        "唤醒等待",
        "秒",
        minimum=0,
        maximum=300,
        decimals=1,
        tip="macOS 休眠唤醒后等待多久再补探测，给网络接口留出重新上线的时间。",
    ),
    _NumberField(
        "worker_batch",
        "单轮投递",
        "条",
        minimum=1,
        maximum=1024,
        tip="每一轮最多处理多少条待发通知，避免一次性把推送渠道打满。",
    ),
)

#: ``app`` 段的标量字段（``data_dir`` / ``log_level`` 单独处理）。
APP_FIELDS: tuple[_NumberField, ...] = (
    _NumberField(
        "log_max_bytes",
        "单文件大小",
        "字节",
        minimum=100_000,
        maximum=1_000_000_000,
        tip="单个日志文件写到多大就轮转，至少 100 KB。",
    ),
    _NumberField(
        "log_backup_count",
        "保留份数",
        "个",
        minimum=1,
        maximum=50,
        tip="保留多少个历史日志文件，超出后自动删除最旧的。",
    ),
)


def parse_quiet_hours(text: str) -> tuple[str, ...]:
    """解析免打扰时段多行文本，返回规范化后的字符串元组。

    每行一条 ``HH:MM-HH:MM``；空行与 ``#`` 开头的注释行忽略。
    格式非法时抛 :class:`ConfigError`，消息直接展示给用户。
    """
    entries: list[str] = []
    for raw in str(text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        QuietWindow.parse(line)  # 只借它校验， Canonical 化沿用用户原文
        if line not in entries:
            entries.append(line)
    return tuple(entries)


def _min_intervals(values: dict[str, int], base: MonitorSettings) -> dict[str, int]:
    """按界面值覆盖最小周期；未在界面上出现的键（用户手写在 yaml 里的）原样保留。"""
    merged = dict(base.min_interval_by_probe)
    for probe_type in MIN_INTERVAL_PROBE_TYPES:
        merged[probe_type] = int(values[probe_type])
    return merged


def build_config(values: dict[str, object], base: AppConfig) -> AppConfig:
    """把界面值合并进 ``base`` 得到新配置；任何非法值抛 :class:`ConfigError`。

    纯函数：不碰文件系统、不碰 Qt，便于单测覆盖全部分支。
    """
    quiet = parse_quiet_hours(str(values.get("quiet_hours", "")))

    monitor_changes: dict[str, object] = {"quiet_hours": quiet}
    for field in MONITOR_FIELDS:
        raw = values.get(field.key, getattr(base.monitor, field.key))
        monitor_changes[field.key] = (
            float(raw) if field.decimals else int(raw)  # type: ignore[call-overload]
        )
    monitor_changes["min_interval_by_probe"] = _min_intervals(
        {key: int(values[key]) for key in MIN_INTERVAL_PROBE_TYPES},  # type: ignore[arg-type]
        base.monitor,
    )

    retry_base = float(monitor_changes["retry_base_s"])
    retry_max = float(monitor_changes["retry_max_s"])
    if retry_max < retry_base:
        raise ConfigError("退避上限不能小于退避基数，否则指数退避永远追不上来。")

    max_bytes = int(values["log_max_bytes"])  # type: ignore[call-overload]
    if max_bytes < 100_000:
        raise ConfigError("日志单文件大小至少 100 KB，太小的文件会频繁轮转。")

    monitor = replace(base.monitor, **monitor_changes)  # type: ignore[arg-type]
    app = replace(
        base.app,
        data_dir=str(values.get("data_dir", base.app.data_dir)).strip(),
        log_level=str(values.get("log_level", base.app.log_level)),
        log_max_bytes=max_bytes,
        log_backup_count=int(values["log_backup_count"]),  # type: ignore[call-overload]
    )
    updated = replace(base, app=app, monitor=monitor)

    # JSON Schema 兜底：旋钮已把值夹在合法区间，这里挡的是漏配字段与类型错位。
    validate_config_data(updated.to_dict())
    return updated


class SettingsPage(ToolPage):
    """系统设置页：监控参数、日志与数据目录、免打扰时段。"""

    def __init__(
        self,
        *,
        config_path: Path | None = None,
        parent=None,  # noqa: ANN001 - Qt 父指针
    ) -> None:
        super().__init__(
            title="系统设置",
            subtitle="监控调度与告警的全局参数；保存后监控引擎约 10 秒内自动热加载，无需重启。",
            parent=parent,
        )
        self._config_path = config_path
        self._config = self._load()

        self.error = InlineError()
        self.body.addWidget(self.error)

        self._build_about_card()
        self._build_monitor_card()
        self._build_app_card()
        self._build_action_bar()

        self.load_from_config(self._config)

    # -- 界面搭建 -----------------------------------------------------------
    def _build_about_card(self) -> None:
        from netops.core.context import APP_VERSION
        from netops.platform_.os_layer import data_dir, platform_label

        card = result_card("配置文件", "改动只写 YAML，Token 等密钥仍只存系统钥匙串")
        self.config_path_value = make_line_edit()
        self.config_path_value.setReadOnly(True)
        card.body.addWidget(_field_row("配置文件", self.config_path_value, stretch=True))

        info = QHBoxLayout()
        info.setSpacing(18)
        info.addWidget(QLabel(f"版本 {APP_VERSION}"))
        info.addWidget(QLabel(platform_label()))
        info.addWidget(QLabel(f"数据目录：{data_dir()}"))
        info.addStretch(1)
        card.body.addLayout(info)
        self.add_card(card)

    def _build_monitor_card(self) -> None:
        card = result_card(
            "监控与告警参数",
            "取值范围与 config.yaml 的校验规则一致；鼠标悬停每一项可看作用说明",
        )
        self._monitor_spins: dict[str, QSpinBox | QDoubleSpinBox] = {}

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(10)
        for index, field in enumerate(MONITOR_FIELDS):
            spin = self._make_spin(field)
            self._monitor_spins[field.key] = spin
            grid.addWidget(
                _field_row(field.label, spin, field.hint),
                index // 2,
                index % 2,
            )
        for column in (0, 1):
            grid.setColumnStretch(column, 1)
        card.body.addLayout(grid)

        card.body.addWidget(_section_label("免打扰时段"))
        self.quiet_input = make_text_edit(
            "HH:MM-HH:MM，每行一条，例如：\n23:00-07:00\n# 井号开头为注释",
            rows=3,
        )
        card.body.addWidget(self.quiet_input)
        quiet_hint = _hint_label("只压「警告 / 提示」级通知；故障与恢复永远送达。")
        quiet_hint.setContentsMargins(84, 0, 0, 0)
        card.body.addWidget(quiet_hint)

        card.body.addWidget(_section_label("按探测类型的最小周期"))
        self._min_interval_spins: dict[str, QSpinBox] = {}
        probe_grid = QGridLayout()
        probe_grid.setHorizontalSpacing(18)
        probe_grid.setVerticalSpacing(10)
        for index, probe_type in enumerate(MIN_INTERVAL_PROBE_TYPES):
            field = _NumberField(
                probe_type,
                _PROBE_HINTS.get(probe_type, probe_type),
                "秒",
                minimum=1,
                maximum=86400,
                tip=f"{probe_type} 探测的最小允许周期，防止把设备打高。",
            )
            spin = self._make_spin(field)
            self._min_interval_spins[probe_type] = spin
            probe_grid.addWidget(
                _field_row(_probe_label(probe_type), spin, "秒"),
                index // 3,
                index % 3,
            )
        for column in range(3):
            probe_grid.setColumnStretch(column, 1)
        card.body.addLayout(probe_grid)

        self.add_card(card)

    def _build_app_card(self) -> None:
        card = result_card("应用与日志", "日志级别与数据目录在重启 GUI 后生效")
        self._app_spins: dict[str, QSpinBox] = {}
        for field in APP_FIELDS:
            spin = self._make_spin(field)
            self._app_spins[field.key] = spin
            card.body.addWidget(_field_row(field.label, spin, field.hint))

        self.log_level_combo = QComboBox()
        self.log_level_combo.setObjectName("ToolInput")
        for level in APP_LOG_LEVELS:
            self.log_level_combo.addItem(level, level)
        self.log_level_combo.setToolTip("GUI 与监控引擎的日志级别，排查问题时调到 DEBUG。")
        self.log_level_combo.setMaximumWidth(132)
        card.body.addWidget(_field_row("日志级别", self.log_level_combo))

        self.data_dir_input = make_line_edit("留空表示使用系统默认目录")
        self.data_dir_input.setToolTip("修改后需要重启 GUI；引擎的数据目录由启动参数决定。")
        card.body.addWidget(_field_row("数据目录", self.data_dir_input, stretch=True))

        self.add_card(card)

    def _build_action_bar(self) -> None:
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.save_button = PrimaryButton("保存设置")
        self.save_button.clicked.connect(self.save_settings)
        self.reload_button = SecondaryButton("重新加载")
        self.reload_button.clicked.connect(self.reload_config)
        self.reset_button = SecondaryButton("重置为默认值")
        self.reset_button.clicked.connect(self.reset_form)
        for button in (self.save_button, self.reload_button, self.reset_button):
            bar.addWidget(button)
        bar.addStretch(1)
        self.body.addLayout(bar)

        self.status_label = QLabel("—")
        self.status_label.setObjectName("FieldHint")
        self.status_label.setWordWrap(True)
        self.body.addWidget(self.status_label)

    @staticmethod
    def _make_spin(field: _NumberField) -> QSpinBox | QDoubleSpinBox:
        """按字段描述造旋钮：整数用 QSpinBox，小数用 QDoubleSpinBox。

        取值范围直接取自 ``CONFIG_SCHEMA``，所以旋钮本身就不可能产出非法值；
        ``setValue`` 也走同一套边界，避免回填历史配置时把越界值画成 0。
        """
        if field.decimals:
            spin: QSpinBox | QDoubleSpinBox = QDoubleSpinBox()
            spin.setDecimals(field.decimals)
            spin.setRange(float(field.minimum), float(field.maximum))
            spin.setSingleStep(0.5 if field.maximum <= 60 else 1.0)
            spin.setValue(float(field.minimum))
        else:
            spin = QSpinBox()
            spin.setRange(int(field.minimum), int(field.maximum))
            spin.setValue(int(field.minimum))
        spin.setObjectName("ToolInput")
        # 设置项都是短数字：收窄输入框，让单位提示紧跟在数值后面而不是飘到行尾。
        # 注意不要用 NoButtons——这套 QSS 下 Qt 会把行编辑区压成 0 宽，数值直接不可见。
        spin.setMaximumWidth(132)
        if field.tip:
            spin.setToolTip(field.tip)
        return spin

    # -- 数据 ---------------------------------------------------------------
    def form_values(self) -> dict[str, object]:
        """当前界面值（保存逻辑与测试共用）。"""
        values: dict[str, object] = {
            field.key: self._monitor_spins[field.key].value() for field in MONITOR_FIELDS
        }
        for probe_type in MIN_INTERVAL_PROBE_TYPES:
            values[probe_type] = self._min_interval_spins[probe_type].value()
        for field in APP_FIELDS:
            values[field.key] = self._app_spins[field.key].value()
        values["log_level"] = str(self.log_level_combo.currentData() or "INFO")
        values["data_dir"] = self.data_dir_input.text().strip()
        values["quiet_hours"] = self.quiet_input.toPlainText()
        return values

    def load_from_config(self, config: AppConfig) -> None:
        """把配置回填到界面。"""
        for field in MONITOR_FIELDS:
            spin = self._monitor_spins[field.key]
            value = getattr(config.monitor, field.key)
            spin.setValue(float(value) if field.decimals else int(value))
        for probe_type in MIN_INTERVAL_PROBE_TYPES:
            spin = self._min_interval_spins[probe_type]
            configured = config.monitor.min_interval_by_probe.get(probe_type)
            spin.setValue(int(configured) if configured else spin.minimum())
        self._app_spins["log_max_bytes"].setValue(int(config.app.log_max_bytes))
        self._app_spins["log_backup_count"].setValue(int(config.app.log_backup_count))
        index = self.log_level_combo.findData(config.app.log_level)
        self.log_level_combo.setCurrentIndex(index if index >= 0 else 0)
        self.data_dir_input.setText(config.app.data_dir)
        self.quiet_input.setPlainText("\n".join(config.monitor.quiet_hours))
        self.config_path_value.setText(str(self._config_target_path()))
        self.error.clear_error()

    def reset_form(self) -> None:
        """把界面恢复成内置默认值（只改界面，不写盘）。"""
        self.load_from_config(default_config())
        self.status_label.setText("已恢复为默认值（尚未保存，点击「保存设置」生效）。")

    # -- 配置读写 -----------------------------------------------------------
    def _load(self) -> AppConfig:
        try:
            if self._config_path is None:
                return load_config()
            return load_config(self._config_path)
        except ConfigError as exc:
            self._pending_error = f"配置文件不可用，已回退到默认配置：{exc}"
            return default_config()

    def _config_target_path(self) -> Path:
        if self._config_path is not None:
            return self._config_path
        source = self._config.source_path
        return source if source is not None else default_config_path()

    def reload_config(self) -> bool:
        """从磁盘重新加载，丢弃未保存的界面修改。"""
        self._config = self._load()
        self.load_from_config(self._config)
        message = getattr(self, "_pending_error", "")
        if message:
            self.error.show_error(message)
            self._pending_error = ""
            self.status_label.setText("加载失败，界面为默认值。")
            return False
        self.status_label.setText(f"已重新加载：{self._config_target_path()}")
        return True

    def save_settings(self) -> bool:
        """校验并写回配置。返回 ``False`` 表示校验失败，界面值未被清空。"""
        try:
            updated = build_config(self.form_values(), self._config)
            save_config(updated, self._config_target_path())
        except ConfigError as exc:
            self.error.show_error(str(exc))
            self.status_label.setText("保存失败，请修正上面的参数。")
            return False
        except OSError as exc:
            self.error.show_error(f"写入配置文件失败：{exc}")
            return False

        self._config = updated
        self._pending_error = ""
        self.error.clear_error()
        self.status_label.setText(
            f"已保存到 {self._config_target_path()}；监控引擎将在约 10 秒内热加载，"
            "日志级别与数据目录需重启 GUI 生效。"
        )
        self.load_from_config(updated)
        return True


def _field_row(label_text: str, widget, hint: str = "", *, stretch: bool = False) -> QWidget:
    """设置页专用的紧凑行：[标签][输入][单位] 三段紧挨，尾部补弹性空白。

    不用 ``FieldRow`` 是因为它会用 stretch 把输入框撑满整行，配合单位提示时
    会出现「数值……一大段空白……单位」的断裂感；设置页需要的是紧凑一行。
    """
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    name = QLabel(label_text)
    name.setObjectName("FieldLabel")
    name.setFixedWidth(76)
    name.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    layout.addWidget(name)
    layout.addWidget(widget, 1 if stretch else 0)
    if hint:
        layout.addWidget(_hint_label(hint))
    if not stretch:
        # 让输入控件占满剩余宽度的行，不能再补弹性空白，否则会被平分而缩水。
        layout.addStretch(1)
    return row


def _section_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("ToolSectionLabel")
    return label


def _hint_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("FieldHint")
    label.setWordWrap(True)
    return label


def _probe_label(probe_type: str) -> str:
    """探测类型的短标签：界面上放不下英文类型名，用中文 + 类型名 ToolTip。"""
    return {
        "icmp": "ICMP 周期",
        "tcp": "TCP 周期",
        "http": "HTTP 周期",
        "snmp": "SNMP 周期",
        "h3c_ap": "AP 周期",
    }.get(probe_type, probe_type)
