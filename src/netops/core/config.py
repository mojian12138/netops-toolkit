"""配置加载与校验：YAML + JSON Schema，密钥只存 ``keyring:`` 引用。

配置文件默认放用户数据目录（``~/Library/Application Support/NetOpsToolkit/config.yaml``），
可用 ``NETOPS_CONFIG`` 环境变量或显式路径覆盖。文件不存在时**不报错**，
直接回落到内置默认值——首次启动、单测、launchd 冷启动都靠这个语义。

设计要点：

- 校验用 JSON Schema（``additionalProperties: false``），拼错的字段在加载时就报错，
  而不是等到监控引擎跑起来才发现渠道名写错；
- 所有结构用 ``@dataclass(frozen=True, slots=True)``，UI 侧改配置一律走
  ``upsert_channel`` / ``remove_channel`` 这类纯函数，返回新对象，避免就地改；
- 明文密钥永远不写进配置：渠道配置里只允许出现 ``keyring:service/key``。
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, time
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from netops.core.secrets import is_secret_ref
from netops.platform_.os_layer import data_dir

__all__ = [
    "APP_LOG_LEVELS",
    "CONFIG_ENV",
    "CONFIG_FILENAME",
    "CONFIG_SCHEMA",
    "SEVERITIES",
    "AppConfig",
    "AppSection",
    "ConfigError",
    "MaintenanceWindow",
    "MonitorSettings",
    "NotifyChannelConfig",
    "NotifyPolicy",
    "NotifyRoute",
    "QuietWindow",
    "channel_by_id",
    "default_config",
    "ensure_config_file",
    "load_config",
    "minute_of_day",
    "parse_datetime",
    "parse_list",
    "parse_quiet_hours",
    "remove_channel",
    "remove_policy",
    "remove_window",
    "resolve_config_path",
    "save_config",
    "upsert_channel",
    "upsert_policy",
    "upsert_window",
    "upsert_channel",
    "validate_config_data",
]

_log = logging.getLogger(__name__)

#: 覆盖配置路径的环境变量；launchd / 单测用得上。
CONFIG_ENV = "NETOPS_CONFIG"
CONFIG_FILENAME = "config.yaml"
APP_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
#: 告警严重级别。``critical`` / ``recovery`` 不受免打扰时段限制。
SEVERITIES = ("critical", "warning", "recovery", "info")
_QUIET_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$")


class ConfigError(ValueError):
    """配置文件不存在、格式非法或校验失败。消息面向用户，可直接展示。"""


# -- 数据结构 -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AppSection:
    """``app`` 段：日志与数据目录。"""

    data_dir: str = ""
    log_level: str = "INFO"
    log_max_bytes: int = 2_000_000
    log_backup_count: int = 5


@dataclass(frozen=True, slots=True)
class MonitorSettings:
    """``monitor`` 段：调度与告警的全局参数。"""

    default_interval_s: int = 30
    max_concurrency: int = 50
    fail_threshold: int = 3
    recover_threshold: int = 2
    repeat_interval_min: int = 30
    flap_window_s: int = 60
    min_interval_by_probe: dict[str, int] = field(default_factory=dict)
    probe_timeout_s: float = 5.0
    result_retention_days: int = 7
    notify_scan_interval_s: float = 5.0
    retry_base_s: float = 30.0
    retry_max_s: float = 1800.0
    rate_limit_per_min: int = 30
    group_window_s: float = 15.0
    quiet_hours: tuple[str, ...] = ()
    wake_settle_s: float = 5.0
    worker_batch: int = 64

    def min_interval_for(self, probe_type: str) -> int:
        """探测类型的周期下限；未配置的类型按默认周期走。"""
        return int(self.min_interval_by_probe.get(probe_type, 0))

    def clamp_interval(self, probe_type: str, interval_s: int) -> int:
        lower = max(self.min_interval_for(probe_type), 1)
        return max(int(interval_s), lower)


@dataclass(frozen=True, slots=True)
class QuietWindow:
    """免打扰时段。``start`` / ``end`` 为当天分钟数；跨零点时 ``start > end``。"""

    start_minute: int
    end_minute: int

    def covers(self, minute_of_day: int) -> bool:
        if self.start_minute == self.end_minute:
            return False
        if self.start_minute < self.end_minute:
            return self.start_minute <= minute_of_day < self.end_minute
        return minute_of_day >= self.start_minute or minute_of_day < self.end_minute

    @classmethod
    def parse(cls, text: str) -> QuietWindow:
        match = _QUIET_RE.match(text.strip())
        if not match:
            raise ConfigError(f"免打扰时段格式应为 HH:MM-HH:MM：{text!r}")
        sh, sm, eh, em = (int(part) for part in match.groups())
        if sh > 23 or eh > 23 or sm > 59 or em > 59:
            raise ConfigError(f"免打扰时段超出 24 小时范围：{text!r}")
        return cls(start_minute=sh * 60 + sm, end_minute=eh * 60 + em)


@dataclass(frozen=True, slots=True)
class NotifyChannelConfig:
    """一条推送渠道实例（``id`` 唯一），``config`` 里的密钥字段只允许 keyring 引用。"""

    id: str
    channel_id: str
    enabled: bool = False
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NotifyRoute:
    """严重级别 → 渠道与重提醒间隔。``repeat_min=0`` 表示不重提醒。"""

    severity: str
    channels: tuple[str, ...]
    repeat_min: int = 0


@dataclass(frozen=True, slots=True)
class NotifyPolicy:
    """告警策略：按标签 / 分组 / 目标名匹配，命中的目标按 ``routes`` 发通知。"""

    name: str
    tags: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    routes: tuple[NotifyRoute, ...] = ()
    quiet_hours: tuple[str, ...] = ()

    def matches(self, *, tags: tuple[str, ...], group: str, name: str) -> bool:
        """三个条件都为「空或命中」才算匹配；全空策略即默认策略。"""
        if self.tags and not set(self.tags) & set(tags):
            return False
        if self.groups and group not in self.groups:
            return False
        return not (self.targets and name not in self.targets)

    @property
    def quiet_windows(self) -> tuple[QuietWindow, ...]:
        return tuple(QuietWindow.parse(text) for text in self.quiet_hours)

    def route_for(self, severity: str) -> NotifyRoute | None:
        for route in self.routes:
            if route.severity == severity:
                return route
        return None


@dataclass(frozen=True, slots=True)
class MaintenanceWindow:
    """维护窗口：窗口内产生的告警只记录不推送。``targets`` 为空表示全部目标。"""

    name: str
    start: datetime
    end: datetime
    targets: tuple[str, ...] = ()
    reason: str = ""
    enabled: bool = True

    def covers(self, moment: datetime) -> bool:
        if not self.enabled:
            return False
        return self.start <= moment <= self.end

    def covers_target(self, *, name: str, address: str) -> bool:
        if not self.targets:
            return True
        return name in self.targets or address in self.targets


@dataclass(frozen=True, slots=True)
class AppConfig:
    """整份配置。``source_path`` 为 ``None`` 表示用的是内置默认值。"""

    app: AppSection = field(default_factory=AppSection)
    monitor: MonitorSettings = field(default_factory=MonitorSettings)
    notify_channels: tuple[NotifyChannelConfig, ...] = ()
    notify_policies: tuple[NotifyPolicy, ...] = ()
    maintenance_windows: tuple[MaintenanceWindow, ...] = ()
    source_path: Path | None = None

    # -- 查询 ---------------------------------------------------------------
    def channel_by_id(self, channel_id: str) -> NotifyChannelConfig | None:
        return channel_by_id(self, channel_id)

    @property
    def enabled_channels(self) -> tuple[NotifyChannelConfig, ...]:
        return tuple(item for item in self.notify_channels if item.enabled)

    def policy_for(self, *, tags: tuple[str, ...], group: str, name: str) -> NotifyPolicy | None:
        """返回第一个命中的策略；没有策略命中时返回 ``None``（不发通知）。"""
        for policy in self.notify_policies:
            if policy.matches(tags=tags, group=group, name=name):
                return policy
        return None

    def active_maintenance(
        self, moment: datetime, *, name: str, address: str
    ) -> MaintenanceWindow | None:
        for window in self.maintenance_windows:
            if window.covers(moment) and window.covers_target(name=name, address=address):
                return window
        return None

    # -- 序列化 -------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "app": {
                "data_dir": self.app.data_dir,
                "log_level": self.app.log_level,
                "log_max_bytes": self.app.log_max_bytes,
                "log_backup_count": self.app.log_backup_count,
            },
            "monitor": {
                "default_interval_s": self.monitor.default_interval_s,
                "max_concurrency": self.monitor.max_concurrency,
                "fail_threshold": self.monitor.fail_threshold,
                "recover_threshold": self.monitor.recover_threshold,
                "repeat_interval_min": self.monitor.repeat_interval_min,
                "flap_window_s": self.monitor.flap_window_s,
                "min_interval_by_probe": dict(self.monitor.min_interval_by_probe),
                "probe_timeout_s": self.monitor.probe_timeout_s,
                "result_retention_days": self.monitor.result_retention_days,
                "notify_scan_interval_s": self.monitor.notify_scan_interval_s,
                "retry_base_s": self.monitor.retry_base_s,
                "retry_max_s": self.monitor.retry_max_s,
                "rate_limit_per_min": self.monitor.rate_limit_per_min,
                "group_window_s": self.monitor.group_window_s,
                "quiet_hours": list(self.monitor.quiet_hours),
                "wake_settle_s": self.monitor.wake_settle_s,
                "worker_batch": self.monitor.worker_batch,
            },
            "notify_channels": [
                {
                    "id": channel.id,
                    "channel_id": channel.channel_id,
                    "enabled": channel.enabled,
                    "config": dict(channel.config),
                }
                for channel in self.notify_channels
            ],
            "notify_policies": [
                {
                    "name": policy.name,
                    "match": {
                        "tags": list(policy.tags),
                        "groups": list(policy.groups),
                        "targets": list(policy.targets),
                    },
                    "routes": [
                        {
                            "severity": route.severity,
                            "channels": list(route.channels),
                            "repeat_min": route.repeat_min,
                        }
                        for route in policy.routes
                    ],
                    "quiet_hours": list(policy.quiet_hours),
                }
                for policy in self.notify_policies
            ],
            "maintenance_windows": [
                {
                    "name": window.name,
                    "targets": list(window.targets),
                    "start": window.start.strftime("%Y-%m-%d %H:%M"),
                    "end": window.end.strftime("%Y-%m-%d %H:%M"),
                    "reason": window.reason,
                    "enabled": window.enabled,
                }
                for window in self.maintenance_windows
            ],
        }


# -- JSON Schema --------------------------------------------------------------

_CHANNEL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["id", "channel_id"],
    "additionalProperties": False,
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "channel_id": {"type": "string", "minLength": 1},
        "enabled": {"type": "boolean"},
        "config": {"type": "object"},
    },
}

_ROUTE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["severity", "channels"],
    "additionalProperties": False,
    "properties": {
        "severity": {"enum": list(SEVERITIES)},
        "channels": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "repeat_min": {"type": "integer", "minimum": 0, "maximum": 10080},
    },
}

_POLICY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["name"],
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "match": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "tags": {"type": "array", "items": {"type": "string"}},
                "groups": {"type": "array", "items": {"type": "string"}},
                "targets": {"type": "array", "items": {"type": "string"}},
            },
        },
        "routes": {"type": "array", "items": _ROUTE_SCHEMA},
        "quiet_hours": {"type": "array", "items": {"type": "string"}},
    },
}

_WINDOW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["name", "start", "end"],
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "targets": {"type": "array", "items": {"type": "string"}},
        "start": {"type": "string"},
        "end": {"type": "string"},
        "reason": {"type": "string"},
        "enabled": {"type": "boolean"},
    },
}

CONFIG_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "app": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "data_dir": {"type": "string"},
                "log_level": {"enum": list(APP_LOG_LEVELS)},
                "log_max_bytes": {"type": "integer", "minimum": 100_000},
                "log_backup_count": {"type": "integer", "minimum": 1, "maximum": 50},
            },
        },
        "monitor": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "default_interval_s": {"type": "integer", "minimum": 5, "maximum": 86400},
                "max_concurrency": {"type": "integer", "minimum": 1, "maximum": 512},
                "fail_threshold": {"type": "integer", "minimum": 1, "maximum": 20},
                "recover_threshold": {"type": "integer", "minimum": 1, "maximum": 20},
                "repeat_interval_min": {"type": "integer", "minimum": 0, "maximum": 10080},
                "flap_window_s": {"type": "integer", "minimum": 0, "maximum": 3600},
                "min_interval_by_probe": {
                    "type": "object",
                    "additionalProperties": {"type": "integer", "minimum": 1, "maximum": 86400},
                },
                "probe_timeout_s": {"type": "number", "minimum": 0.2, "maximum": 60},
                "result_retention_days": {"type": "integer", "minimum": 1, "maximum": 365},
                "notify_scan_interval_s": {"type": "number", "minimum": 1, "maximum": 300},
                "retry_base_s": {"type": "number", "minimum": 1, "maximum": 3600},
                "retry_max_s": {"type": "number", "minimum": 1, "maximum": 86400},
                "rate_limit_per_min": {"type": "integer", "minimum": 1, "maximum": 600},
                "group_window_s": {"type": "number", "minimum": 0, "maximum": 600},
                "quiet_hours": {"type": "array", "items": {"type": "string"}},
                "wake_settle_s": {"type": "number", "minimum": 0, "maximum": 300},
                "worker_batch": {"type": "integer", "minimum": 1, "maximum": 1024},
            },
        },
        "notify_channels": {"type": "array", "items": _CHANNEL_SCHEMA},
        "notify_policies": {"type": "array", "items": _POLICY_SCHEMA},
        "maintenance_windows": {"type": "array", "items": _WINDOW_SCHEMA},
    },
}


def validate_config_data(data: Any) -> None:
    """按 JSON Schema 校验原始字典；失败抛 ``ConfigError``（附字段路径）。"""
    if not isinstance(data, dict):
        raise ConfigError("配置文件顶层必须是映射（key: value）")
    validator = Draft202012Validator(CONFIG_SCHEMA)
    errors = sorted(validator.iter_errors(data), key=lambda err: list(err.absolute_path))
    if not errors:
        return
    first = errors[0]
    location = "/".join(str(part) for part in first.absolute_path) or "(顶层)"
    raise ConfigError(f"配置项不合法：{location} —— {first.message}")


def parse_datetime(value: str) -> datetime:
    """解析 ``YYYY-MM-DD HH:MM`` / ISO 8601；失败抛 ``ConfigError``。"""
    text = str(value).strip()
    if not text:
        raise ConfigError("时间不能为空")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
            try:
                parsed = datetime.strptime(text, fmt)
            except ValueError:
                continue
            return parsed
        raise ConfigError(f"时间格式应为 YYYY-MM-DD HH:MM：{value!r}") from None
    return parsed


# -- 加载 / 保存 ---------------------------------------------------------------


def default_config_path() -> Path:
    """默认配置路径：用户数据目录下的 ``config.yaml``。"""
    return data_dir() / CONFIG_FILENAME


def resolve_config_path(path: str | Path | None = None) -> Path:
    """按「显式路径 → NETOPS_CONFIG → 数据目录」优先级解析配置路径。"""
    if path is not None:
        return Path(path).expanduser()
    env = os.environ.get(CONFIG_ENV, "").strip()
    if env:
        return Path(env).expanduser()
    return default_config_path()


def default_config() -> AppConfig:
    """内置默认配置（未读任何文件）。"""
    return AppConfig(
        monitor=MonitorSettings(
            min_interval_by_probe={"icmp": 5, "tcp": 10, "http": 30, "snmp": 60, "h3c_ap": 120}
        ),
    )


def _monitor_settings(raw: dict[str, Any]) -> MonitorSettings:
    base = default_config().monitor
    known = {item.name for item in fields(MonitorSettings)}
    values: dict[str, Any] = {}
    for key, value in raw.items():
        if key in known:
            values[key] = tuple(value) if key == "quiet_hours" else value
    return replace(base, **values)


def _app_section(raw: dict[str, Any]) -> AppSection:
    known = {item.name for item in fields(AppSection)}
    return AppSection(**{key: value for key, value in raw.items() if key in known})


def _policy(raw: dict[str, Any]) -> NotifyPolicy:
    match = raw.get("match") or {}
    routes = tuple(
        NotifyRoute(
            severity=str(route["severity"]),
            channels=tuple(str(item) for item in route.get("channels", ())),
            repeat_min=int(route.get("repeat_min", 0)),
        )
        for route in raw.get("routes", ())
    )
    quiet = tuple(str(item) for item in raw.get("quiet_hours", ()))
    return NotifyPolicy(
        name=str(raw["name"]),
        tags=tuple(str(item) for item in match.get("tags", ())),
        groups=tuple(str(item) for item in match.get("groups", ())),
        targets=tuple(str(item) for item in match.get("targets", ())),
        routes=routes,
        quiet_hours=quiet,
    )


def _window(raw: dict[str, Any]) -> MaintenanceWindow:
    start = parse_datetime(raw["start"])
    end = parse_datetime(raw["end"])
    if end < start:
        raise ConfigError(f"维护窗口结束时间早于开始时间：{raw['name']}")
    return MaintenanceWindow(
        name=str(raw["name"]),
        start=start,
        end=end,
        targets=tuple(str(item) for item in raw.get("targets", ())),
        reason=str(raw.get("reason", "")),
        enabled=bool(raw.get("enabled", True)),
    )


def _build(data: dict[str, Any], path: Path | None) -> AppConfig:
    validate_config_data(data)
    channels: list[NotifyChannelConfig] = []
    seen: set[str] = set()
    for item in data.get("notify_channels", ()):
        channel_id = str(item["id"])
        if channel_id in seen:
            raise ConfigError(f"推送渠道 id 重复：{channel_id}")
        seen.add(channel_id)
        config = dict(item.get("config", {}))
        _check_secret_refs(config, channel_id)
        channels.append(
            NotifyChannelConfig(
                id=channel_id,
                channel_id=str(item["channel_id"]),
                enabled=bool(item.get("enabled", False)),
                config=config,
            )
        )
    policies = tuple(_policy(item) for item in data.get("notify_policies", ()))
    _check_policy_channels(policies, {channel.id for channel in channels})
    config = AppConfig(
        app=_app_section(data.get("app", {})),
        monitor=_monitor_settings(data.get("monitor", {})),
        notify_channels=tuple(channels),
        notify_policies=policies,
        maintenance_windows=tuple(_window(item) for item in data.get("maintenance_windows", ())),
        source_path=path,
    )
    for text in config.monitor.quiet_hours:
        QuietWindow.parse(text)
    for policy in config.notify_policies:
        _ = policy.quiet_windows  # 触发一次解析，格式错误立刻报错
    return config


#: 渠道配置里这些字段必须写成 keyring 引用，禁止明文。
_SECRET_KEYS = ("token", "secret", "password", "webhook_url_secret")


def _check_secret_refs(config: dict[str, Any], channel_id: str) -> None:
    for key, value in config.items():
        lowered = key.lower()
        if not any(part in lowered for part in _SECRET_KEYS):
            continue
        if isinstance(value, str) and not is_secret_ref(value) and "*" not in value:
            raise ConfigError(
                f"渠道 {channel_id} 的 {key} 必须写成 keyring:service/key 引用，禁止明文"
            )


def _check_policy_channels(policies: tuple[NotifyPolicy, ...], known: set[str]) -> None:
    for policy in policies:
        for route in policy.routes:
            for channel_id in route.channels:
                if channel_id not in known:
                    raise ConfigError(f"策略「{policy.name}」引用了不存在的渠道：{channel_id}")


def load_config(path: str | Path | None = None, *, must_exist: bool = False) -> AppConfig:
    """加载配置。文件不存在时返回默认配置（``must_exist=True`` 则抛错）。"""
    resolved = resolve_config_path(path)
    if not resolved.exists():
        if must_exist:
            raise ConfigError(f"配置文件不存在：{resolved}")
        _log.debug("配置文件不存在，使用默认配置：%s", resolved)
        return default_config()
    try:
        text = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"读取配置文件失败：{exc}") from exc
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"配置文件不是合法 YAML：{exc}") from exc
    return _build(data, resolved)


def save_config(config: AppConfig, path: str | Path | None = None) -> Path:
    """把配置写回 YAML（保留 ``source_path``，未指定时写默认位置）。"""
    resolved = (
        Path(path).expanduser()
        if path is not None
        else (config.source_path or default_config_path())
    )
    data = config.to_dict()
    validate_config_data(data)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    header = "# NetOps Toolkit 配置（由界面生成，可手工编辑）\n"
    resolved.write_text(header + text, encoding="utf-8")
    return resolved


def ensure_config_file(path: str | Path | None = None) -> Path:
    """配置不存在时落一份默认配置，返回最终路径。"""
    resolved = resolve_config_path(path)
    if not resolved.exists():
        save_config(replace(default_config(), source_path=resolved), resolved)
    return resolved


# -- 渠道增删改（UI 用） -------------------------------------------------------


def channel_by_id(config: AppConfig, channel_id: str) -> NotifyChannelConfig | None:
    for channel in config.notify_channels:
        if channel.id == channel_id:
            return channel
    return None


def upsert_channel(config: AppConfig, channel: NotifyChannelConfig) -> AppConfig:
    """按 ``id`` 覆盖或追加渠道，返回新配置对象。"""
    if not channel.id.strip():
        raise ConfigError("渠道 id 不能为空")
    if not channel.channel_id.strip():
        raise ConfigError("渠道类型不能为空")
    _check_secret_refs(dict(channel.config), channel.id)
    items = [item for item in config.notify_channels if item.id != channel.id]
    items.append(channel)
    updated = replace(config, notify_channels=tuple(items))
    _check_policy_channels(updated.notify_policies, {item.id for item in updated.notify_channels})
    return updated


def remove_channel(config: AppConfig, channel_id: str) -> AppConfig:
    """删除渠道；仍被策略引用时抛错，避免策略指向不存在的渠道。"""
    remaining = tuple(item for item in config.notify_channels if item.id != channel_id)
    if len(remaining) == len(config.notify_channels):
        raise ConfigError(f"渠道不存在：{channel_id}")
    updated = replace(config, notify_channels=remaining)
    _check_policy_channels(updated.notify_policies, {item.id for item in remaining})
    return updated


# -- 策略与维护窗口增删改（UI 用） -----------------------------------------------


def upsert_policy(config: AppConfig, policy: NotifyPolicy) -> AppConfig:
    """按 ``name`` 覆盖或追加告警策略，返回新配置对象。

    三层校验：名称非空、至少一条路由（否则策略命中的目标永远收不到告警）、
    路由引用的渠道必须存在；免打扰时段格式在此触发解析，错值立刻报错。
    """
    if not policy.name.strip():
        raise ConfigError("策略名称不能为空")
    if not policy.routes:
        raise ConfigError(f"策略「{policy.name}」至少要为一条严重级别配置推送渠道")
    known = {item.id for item in config.notify_channels}
    for route in policy.routes:
        for channel_id in route.channels:
            if channel_id not in known:
                raise ConfigError(
                    f"策略「{policy.name}」的 {route.severity} 路由引用了不存在的渠道：{channel_id}"
                )
        if not 0 <= route.repeat_min <= 10080:
            raise ConfigError(f"策略「{policy.name}」的重提醒间隔应在 0~10080 分钟之间")
    _ = policy.quiet_windows  # 触发一次解析，格式错误立刻报错
    items = [item for item in config.notify_policies if item.name != policy.name]
    items.append(policy)
    return replace(config, notify_policies=tuple(items))


def remove_policy(config: AppConfig, name: str) -> AppConfig:
    """按名称删除策略。"""
    remaining = tuple(item for item in config.notify_policies if item.name != name)
    if len(remaining) == len(config.notify_policies):
        raise ConfigError(f"策略不存在：{name}")
    return replace(config, notify_policies=remaining)


def upsert_window(config: AppConfig, window: MaintenanceWindow) -> AppConfig:
    """按 ``name`` 覆盖或追加维护窗口，返回新配置对象。"""
    if not window.name.strip():
        raise ConfigError("维护窗口名称不能为空")
    if window.end < window.start:
        raise ConfigError(f"维护窗口「{window.name}」结束时间早于开始时间")
    items = [item for item in config.maintenance_windows if item.name != window.name]
    items.append(window)
    return replace(config, maintenance_windows=tuple(items))


def remove_window(config: AppConfig, name: str) -> AppConfig:
    """按名称删除维护窗口。"""
    remaining = tuple(item for item in config.maintenance_windows if item.name != name)
    if len(remaining) == len(config.maintenance_windows):
        raise ConfigError(f"维护窗口不存在：{name}")
    return replace(config, maintenance_windows=remaining)


# -- 文本解析（UI 表单用） -------------------------------------------------------


def parse_list(text: str) -> tuple[str, ...]:
    """解析「逗号 / 空格 / 换行」分隔的标签列表，去重且保持顺序。"""
    seen: list[str] = []
    for raw in re.split(r"[,，;；\s]+", str(text)):
        item = raw.strip()
        if item and item not in seen:
            seen.append(item)
    return tuple(seen)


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
        QuietWindow.parse(line)  # 借它校验，Canonical 化沿用用户原文
        if line not in entries:
            entries.append(line)
    return tuple(entries)


def minute_of_day(moment: datetime | time) -> int:
    """供 UI / 测试使用：把时间转成当天分钟数。"""
    return moment.hour * 60 + moment.minute
