"""系统设置页测试（sys.settings）。

覆盖两层：

1. **纯函数** ``parse_quiet_hours`` / ``build_config``——不依赖 Qt，校验合并语义
   与非法值拦截；
2. **离屏页面** ``SettingsPage``——回填、保存写盘、重新加载、重置、损坏配置降级。

所有落盘都写 ``tmp_path``，绝不触碰真实 ``~/Library/Application Support``。
"""

from __future__ import annotations

import pytest
from PyQt6.QtWidgets import QApplication

from netops.core.config import ConfigError, default_config, load_config
from netops.ui.pages.settings_page import (
    MIN_INTERVAL_PROBE_TYPES,
    MONITOR_FIELDS,
    SettingsPage,
    build_config,
    parse_quiet_hours,
)
from netops.ui.theme import apply_theme


@pytest.fixture(scope="module")
def app() -> QApplication:
    application = QApplication.instance() or QApplication(["pytest"])
    apply_theme(application)
    return application


def _form_values(base=None, **overrides) -> dict[str, object]:
    """按默认配置拼一份完整界面值，便于逐项覆盖。"""
    config = base or default_config()
    values: dict[str, object] = {
        field.key: getattr(config.monitor, field.key) for field in MONITOR_FIELDS
    }
    for probe_type in MIN_INTERVAL_PROBE_TYPES:
        values[probe_type] = int(config.monitor.min_interval_by_probe.get(probe_type, 5))
    values.update(
        {
            "log_max_bytes": config.app.log_max_bytes,
            "log_backup_count": config.app.log_backup_count,
            "log_level": config.app.log_level,
            "data_dir": config.app.data_dir,
            "quiet_hours": "\n".join(config.monitor.quiet_hours),
        }
    )
    values.update(overrides)
    return values


# -- 纯函数：免打扰时段解析 ----------------------------------------------------


def test_parse_quiet_hours_keeps_valid_lines_and_skips_noise() -> None:
    text = "23:00-07:00\n\n# 夜间免打扰\n09:30-12:00\n23:00-07:00\n"
    assert parse_quiet_hours(text) == ("23:00-07:00", "09:30-12:00")


def test_parse_quiet_hours_rejects_bad_format() -> None:
    with pytest.raises(ConfigError):
        parse_quiet_hours("23点-07点")
    with pytest.raises(ConfigError):
        parse_quiet_hours("25:00-07:00")


def test_parse_quiet_hours_empty_returns_empty_tuple() -> None:
    assert parse_quiet_hours("") == ()
    assert parse_quiet_hours("\n# 只有注释\n") == ()


# -- 纯函数：配置合并 ---------------------------------------------------------


def test_build_config_applies_monitor_values() -> None:
    values = _form_values(default_interval_s=60, max_concurrency=8, fail_threshold=5)
    config = build_config(values, default_config())
    assert config.monitor.default_interval_s == 60
    assert config.monitor.max_concurrency == 8
    assert config.monitor.fail_threshold == 5


def test_build_config_keeps_fractional_values() -> None:
    values = _form_values(probe_timeout_s=2.5, retry_base_s=15.0)
    config = build_config(values, default_config())
    assert config.monitor.probe_timeout_s == pytest.approx(2.5)
    assert config.monitor.retry_base_s == pytest.approx(15.0)


def test_build_config_writes_min_interval_for_every_probe_type() -> None:
    values = _form_values(icmp=11, tcp=22, http=33, snmp=44, h3c_ap=55)
    config = build_config(values, default_config())
    assert config.monitor.min_interval_by_probe["icmp"] == 11
    assert config.monitor.min_interval_by_probe["tcp"] == 22
    assert config.monitor.min_interval_by_probe["h3c_ap"] == 55


def test_build_config_keeps_unknown_probe_keys_from_yaml() -> None:
    """用户手写在 yaml 里、界面上没有的自定义探测类型必须原样保留。"""
    from dataclasses import replace

    base = default_config()
    base = replace(
        base,
        monitor=replace(
            base.monitor, min_interval_by_probe={**base.monitor.min_interval_by_probe, "custom": 7}
        ),
    )
    config = build_config(_form_values(), base)
    assert config.monitor.min_interval_by_probe["custom"] == 7


def test_build_config_preserves_channels_policies_and_windows() -> None:
    """设置页只管 app/monitor 两段，其余段必须原样带过去，不能被清空。"""
    base = default_config()
    values = _form_values()
    config = build_config(values, base)
    assert config.notify_channels == base.notify_channels
    assert config.notify_policies == base.notify_policies
    assert config.maintenance_windows == base.maintenance_windows
    assert config.source_path == base.source_path


def test_build_config_rejects_retry_max_below_base() -> None:
    values = _form_values(retry_base_s=600.0, retry_max_s=30.0)
    with pytest.raises(ConfigError, match="退避上限"):
        build_config(values, default_config())


def test_build_config_rejects_small_log_file() -> None:
    values = _form_values(log_max_bytes=1000)
    with pytest.raises(ConfigError, match="100 KB"):
        build_config(values, default_config())


def test_build_config_parses_quiet_hours_and_log_level() -> None:
    values = _form_values(quiet_hours="23:00-07:00", log_level="DEBUG")
    config = build_config(values, default_config())
    assert config.monitor.quiet_hours == ("23:00-07:00",)
    assert config.app.log_level == "DEBUG"


def test_build_config_is_passed_by_json_schema() -> None:
    """合并结果必须能通过 save_config 的校验——否则保存时才炸。"""
    config = build_config(_form_values(), default_config())
    from netops.core.config import validate_config_data

    validate_config_data(config.to_dict())  # 不抛即通过


# -- 离屏页面 -----------------------------------------------------------------


@pytest.fixture()
def page(app, tmp_path) -> SettingsPage:
    return SettingsPage(config_path=tmp_path / "config.yaml")


def test_page_loads_defaults_when_config_missing(page: SettingsPage) -> None:
    assert page.form_values()["default_interval_s"] == default_config().monitor.default_interval_s
    assert page.error.isHidden()


def test_page_reflects_existing_config(app, tmp_path) -> None:
    from netops.core.config import save_config

    path = tmp_path / "config.yaml"
    base = default_config()
    from dataclasses import replace

    save_config(replace(base, monitor=replace(base.monitor, fail_threshold=7)), path)

    page = SettingsPage(config_path=path)
    assert page.form_values()["fail_threshold"] == 7


def test_page_min_interval_spins_have_every_probe_type(page: SettingsPage) -> None:
    values = page.form_values()
    for probe_type in MIN_INTERVAL_PROBE_TYPES:
        assert probe_type in values
        assert int(values[probe_type]) >= 1


def test_page_save_writes_yaml_and_reloads(app, tmp_path) -> None:
    path = tmp_path / "config.yaml"
    page = SettingsPage(config_path=path)
    page._monitor_spins["default_interval_s"].setValue(45)
    page.log_level_combo.setCurrentIndex(page.log_level_combo.findData("WARNING"))

    assert page.save_settings() is True
    assert path.exists()

    reloaded = load_config(path)
    assert reloaded.monitor.default_interval_s == 45
    assert reloaded.app.log_level == "WARNING"
    assert page.error.isHidden()


def test_page_save_reports_error_and_keeps_values(app, tmp_path) -> None:
    path = tmp_path / "config.yaml"
    page = SettingsPage(config_path=path)
    # 旋钮把值夹在合法区间，所以拿退避关系制造一次校验失败。
    base_spin = page._monitor_spins["retry_base_s"]
    max_spin = page._monitor_spins["retry_max_s"]
    base_spin.setValue(600)
    max_spin.setValue(10)

    assert page.save_settings() is False
    assert not page.error.isHidden()
    assert "退避上限" in page.error.text()
    assert not path.exists(), "校验失败不得写盘"
    # 界面值必须保留，便于用户就地修正
    assert page.form_values()["retry_base_s"] == pytest.approx(600)


def test_page_reload_discards_unsaved_edits(app, tmp_path) -> None:
    path = tmp_path / "config.yaml"
    page = SettingsPage(config_path=path)
    page._monitor_spins["default_interval_s"].setValue(99)

    assert page.reload_config() is True
    assert (
        page.form_values()["default_interval_s"] == default_config().monitor.default_interval_s
    ), "重新加载应丢弃未保存的界面修改"


def test_page_reset_restores_defaults_without_writing(app, tmp_path) -> None:
    path = tmp_path / "config.yaml"
    page = SettingsPage(config_path=path)
    page._monitor_spins["default_interval_s"].setValue(99)

    page.reset_form()
    assert page.form_values()["default_interval_s"] == default_config().monitor.default_interval_s
    assert not path.exists(), "重置只改界面，不写盘"
    assert "尚未保存" in page.status_label.text()


def test_page_breaks_gracefully_on_corrupt_config(app, tmp_path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("app: {log_level: NOPE}\n", encoding="utf-8")

    page = SettingsPage(config_path=path)
    # 构造时不弹错，但 reload 会把降级原因展示出来
    assert page.reload_config() is False
    assert not page.error.isHidden()


def test_page_config_path_is_shown(page: SettingsPage, tmp_path) -> None:
    assert str(tmp_path / "config.yaml") in page.config_path_value.text()
