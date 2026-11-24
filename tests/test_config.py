"""配置模块单测：YAML 解析、Schema 校验、密钥引用与渠道增删改。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
import yaml

from netops.core.config import (
    AppConfig,
    ConfigError,
    MaintenanceWindow,
    NotifyChannelConfig,
    NotifyPolicy,
    NotifyRoute,
    QuietWindow,
    default_config,
    load_config,
    minute_of_day,
    parse_datetime,
    remove_channel,
    save_config,
    upsert_channel,
    validate_config_data,
)

FULL_YAML = """
app:
  log_level: DEBUG
  log_max_bytes: 500000

monitor:
  default_interval_s: 15
  fail_threshold: 2
  min_interval_by_probe:
    icmp: 10
    tcp: 20
  quiet_hours: ["12:00-13:30"]

notify_channels:
  - id: pushplus_main
    channel_id: pushplus
    enabled: true
    config:
      token_ref: "keyring:netops/pushplus"
      channel: wechat

notify_policies:
  - name: 核心设备
    match: { tags: [core] }
    routes:
      - { severity: critical, channels: [pushplus_main], repeat_min: 15 }
      - { severity: recovery, channels: [pushplus_main], repeat_min: 0 }
    quiet_hours: ["23:00-07:00"]

maintenance_windows:
  - name: 机房割接
    start: "2026-11-25 22:00"
    end: "2026-11-26 02:00"
    targets: [CORE-SW-01]
    reason: 变更
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


# -- 默认与加载 ---------------------------------------------------------------


def test_default_config_has_sane_values() -> None:
    config = default_config()
    assert config.monitor.fail_threshold == 3
    assert config.monitor.recover_threshold == 2
    assert config.monitor.min_interval_by_probe["icmp"] == 5
    assert config.notify_channels == ()
    assert config.source_path is None


def test_missing_file_falls_back_to_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path / "nope.yaml")
    assert config.monitor.default_interval_s == 30
    assert config.source_path is None


def test_missing_file_with_must_exist_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="配置文件不存在"):
        load_config(tmp_path / "nope.yaml", must_exist=True)


def test_load_full_config(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path, FULL_YAML))
    assert config.app.log_level == "DEBUG"
    assert config.monitor.default_interval_s == 15
    assert config.monitor.fail_threshold == 2
    assert config.monitor.min_interval_by_probe["tcp"] == 20
    assert config.monitor.quiet_hours == ("12:00-13:30",)

    channel = config.channel_by_id("pushplus_main")
    assert channel is not None
    assert channel.channel_id == "pushplus"
    assert channel.enabled is True
    assert config.enabled_channels == (channel,)

    policy = config.policy_for(tags=("core",), group="", name="CORE-SW-01")
    assert policy is not None and policy.name == "核心设备"
    assert policy.route_for("critical") == NotifyRoute("critical", ("pushplus_main",), 15)
    assert policy.route_for("info") is None

    window = config.maintenance_windows[0]
    assert window.covers_target(name="CORE-SW-01", address="10.0.0.1")
    assert not window.covers_target(name="ACC-SW-01", address="10.0.0.2")
    assert config.source_path == tmp_path / "config.yaml"


def test_load_empty_file_uses_defaults(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path, "\n"))
    assert config.monitor.default_interval_s == 30


def test_invalid_yaml_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="YAML"):
        load_config(_write(tmp_path, "monitor: [unclosed\n"))


# -- 校验 ---------------------------------------------------------------------


def test_unknown_top_level_key_rejected() -> None:
    with pytest.raises(ConfigError, match="配置项不合法"):
        validate_config_data({"moniter": {}})


def test_bad_interval_rejected() -> None:
    with pytest.raises(ConfigError, match="default_interval_s"):
        validate_config_data({"monitor": {"default_interval_s": 1}})


def test_bad_log_level_rejected() -> None:
    with pytest.raises(ConfigError, match="log_level"):
        validate_config_data({"app": {"log_level": "VERBOSE"}})


def test_bad_severity_rejected() -> None:
    with pytest.raises(ConfigError, match="severity"):
        validate_config_data(
            {
                "notify_channels": [{"id": "c1", "channel_id": "pushplus"}],
                "notify_policies": [
                    {"name": "p", "routes": [{"severity": "fatal", "channels": ["c1"]}]}
                ],
            }
        )


def test_duplicate_channel_id_rejected(tmp_path: Path) -> None:
    text = """
notify_channels:
  - { id: c1, channel_id: pushplus }
  - { id: c1, channel_id: webhook }
"""
    with pytest.raises(ConfigError, match="渠道 id 重复"):
        load_config(_write(tmp_path, text))


def test_plaintext_token_rejected(tmp_path: Path) -> None:
    text = """
notify_channels:
  - id: c1
    channel_id: pushplus
    config: { token: "abc123" }
"""
    with pytest.raises(ConfigError, match="keyring"):
        load_config(_write(tmp_path, text))


def test_policy_referencing_unknown_channel_rejected(tmp_path: Path) -> None:
    text = """
notify_policies:
  - name: p
    routes: [{ severity: critical, channels: [ghost] }]
"""
    with pytest.raises(ConfigError, match="不存在的渠道"):
        load_config(_write(tmp_path, text))


def test_bad_quiet_hours_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="免打扰时段"):
        load_config(_write(tmp_path, "monitor:\n  quiet_hours: ['25:00-07:00']\n"))


def test_maintenance_window_end_before_start_rejected(tmp_path: Path) -> None:
    text = """
maintenance_windows:
  - name: bad
    start: "2026-11-26 02:00"
    end: "2026-11-25 22:00"
"""
    with pytest.raises(ConfigError, match="结束时间早于开始时间"):
        load_config(_write(tmp_path, text))


# -- 免打扰与维护窗口 ---------------------------------------------------------


def test_quiet_window_parse_and_cover() -> None:
    window = QuietWindow.parse("09:30-11:00")
    assert window.start_minute == 570
    assert window.end_minute == 660
    assert window.covers(570)
    assert window.covers(659)
    assert not window.covers(660)
    assert not window.covers(569)


def test_quiet_window_crosses_midnight() -> None:
    window = QuietWindow.parse("23:00-07:00")
    assert window.covers(23 * 60 + 30)
    assert window.covers(6 * 60)
    assert not window.covers(12 * 60)


def test_quiet_window_same_bounds_never_covers() -> None:
    assert not QuietWindow.parse("08:00-08:00").covers(480)


def test_parse_quiet_window_rejects_garbage() -> None:
    with pytest.raises(ConfigError):
        QuietWindow.parse("晚上11点到早上7点")


def test_policy_matching() -> None:
    policy = NotifyPolicy(name="接入", tags=("access",), groups=("接入层",))
    assert policy.matches(tags=("access", "x"), group="接入层", name="any")
    assert not policy.matches(tags=("core",), group="接入层", name="any")
    assert not policy.matches(tags=("access",), group="核心层", name="any")
    empty = NotifyPolicy(name="默认")
    assert empty.matches(tags=(), group="", name="") is True


def test_maintenance_window_covers_all_targets_when_empty() -> None:
    window = MaintenanceWindow(
        name="全局", start=datetime(2026, 11, 25, 22), end=datetime(2026, 11, 26, 2)
    )
    assert window.covers_target(name="ANY", address="1.1.1.1")
    assert window.covers(datetime(2026, 11, 25, 23))
    assert not window.covers(datetime(2026, 11, 26, 3))


def test_active_maintenance_lookup(tmp_path: Path) -> None:
    config = load_config(
        _write(
            tmp_path,
            """
maintenance_windows:
  - name: 变更
    start: "2026-11-25 22:00"
    end: "2026-11-26 02:00"
""",
        )
    )
    window = config.active_maintenance(datetime(2026, 11, 25, 23), name="SW1", address="10.0.0.1")
    assert window is not None and window.name == "变更"
    assert (
        config.active_maintenance(datetime(2026, 11, 27, 1), name="SW1", address="10.0.0.1") is None
    )


# -- 时间与周期辅助 -----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-11-25 22:00", datetime(2026, 11, 25, 22, 0)),
        ("2026-11-25T22:00:00", datetime(2026, 11, 25, 22, 0)),
        ("2026/11/25 22:00", datetime(2026, 11, 25, 22, 0)),
    ],
)
def test_parse_datetime(text: str, expected: datetime) -> None:
    assert parse_datetime(text) == expected


def test_parse_datetime_rejects_garbage() -> None:
    with pytest.raises(ConfigError):
        parse_datetime("昨天")


def test_minute_of_day() -> None:
    assert minute_of_day(datetime(2026, 11, 25, 8, 30)) == 510


def test_clamp_interval_respects_probe_minimum() -> None:
    monitor = default_config().monitor
    assert monitor.clamp_interval("icmp", 1) == 5
    assert monitor.clamp_interval("icmp", 30) == 30
    assert monitor.clamp_interval("unknown", 1) == 1


# -- 保存与渠道增删改 ---------------------------------------------------------


def test_save_and_reload_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    config = load_config(_write(tmp_path, FULL_YAML))
    saved = save_config(config, path)
    assert saved == path
    reloaded = load_config(path)
    assert reloaded.to_dict() == config.to_dict()


def test_saved_yaml_is_valid_and_has_header(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "config.yaml"
    save_config(default_config(), path)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("#")
    assert yaml.safe_load(text)["monitor"]["fail_threshold"] == 3


def test_upsert_channel_adds_and_replaces() -> None:
    config = AppConfig()
    channel = NotifyChannelConfig(id="c1", channel_id="pushplus", enabled=True)
    config = upsert_channel(config, channel)
    assert [item.id for item in config.notify_channels] == ["c1"]

    replaced = upsert_channel(config, NotifyChannelConfig(id="c1", channel_id="webhook"))
    assert len(replaced.notify_channels) == 1
    assert replaced.notify_channels[0].channel_id == "webhook"


def test_upsert_channel_requires_ids() -> None:
    with pytest.raises(ConfigError, match="渠道 id"):
        upsert_channel(AppConfig(), NotifyChannelConfig(id=" ", channel_id="pushplus"))
    with pytest.raises(ConfigError, match="渠道类型"):
        upsert_channel(AppConfig(), NotifyChannelConfig(id="c1", channel_id=" "))


def test_upsert_channel_rejects_plaintext_token() -> None:
    with pytest.raises(ConfigError, match="keyring"):
        upsert_channel(
            AppConfig(),
            NotifyChannelConfig(id="c1", channel_id="pushplus", config={"token": "plain"}),
        )


def test_remove_channel() -> None:
    config = upsert_channel(AppConfig(), NotifyChannelConfig(id="c1", channel_id="pushplus"))
    assert remove_channel(config, "c1").notify_channels == ()
    with pytest.raises(ConfigError, match="渠道不存在"):
        remove_channel(config, "ghost")


def test_remove_channel_blocked_while_referenced() -> None:
    config = upsert_channel(AppConfig(), NotifyChannelConfig(id="c1", channel_id="pushplus"))
    referenced = AppConfig(
        notify_channels=config.notify_channels,
        notify_policies=(NotifyPolicy(name="p", routes=(NotifyRoute("critical", ("c1",), 0),)),),
    )
    with pytest.raises(ConfigError, match="不存在的渠道"):
        remove_channel(referenced, "c1")
