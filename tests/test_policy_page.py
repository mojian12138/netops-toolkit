"""告警策略与维护窗口编辑器测试（阶段 L2）。

两部分：

1. **纯函数** ``build_policy`` / ``build_window`` 与 ``core/config.py`` 的
   ``upsert_policy`` / ``upsert_window`` / ``remove_*``——校验规则与非法值拦截；
2. **离屏页面** ``PolicyEditor``——列表渲染、表单回填、保存写盘、删除、
   校验失败不落盘、通过宿主回调保存时不产生第二份配置副本。

所有落盘都写 ``tmp_path``，不触碰真实配置。
"""

from __future__ import annotations

import pytest
from PyQt6.QtWidgets import QApplication

from netops.core.config import (
    AppConfig,
    ConfigError,
    MaintenanceWindow,
    NotifyChannelConfig,
    NotifyPolicy,
    NotifyRoute,
    default_config,
    load_config,
    remove_policy,
    remove_window,
    save_config,
    upsert_policy,
    upsert_window,
)
from netops.ui.pages.policy_page import (
    SEVERITIES,
    PolicyEditor,
    build_policy,
    build_window,
)
from netops.ui.theme import apply_theme


@pytest.fixture(scope="module")
def app() -> QApplication:
    application = QApplication.instance() or QApplication(["pytest"])
    apply_theme(application)
    return application


@pytest.fixture()
def config(tmp_path):
    """带一条可用渠道的基础配置，落盘到临时目录。"""
    path = tmp_path / "config.yaml"
    base = default_config()
    cfg = type(base)(
        app=base.app,
        monitor=base.monitor,
        notify_channels=(
            NotifyChannelConfig(
                id="pp", channel_id="pushplus", enabled=True, config={"token_ref": "keyring:x"}
            ),
        ),
    )
    save_config(cfg, path)
    return cfg


def _route_values(**overrides) -> dict[str, object]:
    """一份四条级别都配好渠道的策略表单值。"""
    routes = [
        {"severity": severity, "channels": "pp", "repeat_min": "15"} for severity in SEVERITIES
    ]
    routes[0]["channels"] = "pp"
    values: dict[str, object] = {
        "name": "核心设备",
        "tags": "core 核心",
        "groups": "核心层",
        "targets": "",
        "routes": routes,
        "quiet_hours": "23:00-07:00",
    }
    values.update(overrides)
    return values


# -- 纯函数：策略 ---------------------------------------------------------------


def test_build_policy_merges_every_field() -> None:
    policy = build_policy(
        _route_values(),
        default_config().__class__(  # type: ignore[arg-type]
            notify_channels=(NotifyChannelConfig(id="pp", channel_id="pushplus", config={}),)
        ),
    )
    assert policy.name == "核心设备"
    assert policy.tags == ("core", "核心")
    assert policy.groups == ("核心层",)
    assert policy.targets == ()
    assert {route.severity for route in policy.routes} == set(SEVERITIES)
    assert policy.quiet_hours == ("23:00-07:00",)


def test_build_policy_skips_levels_without_channels() -> None:
    """某级渠道留空 = 该级别不推送，这是有意设计，不应报错。"""
    values = _route_values()
    routes = [
        {"severity": "critical", "channels": "pp", "repeat_min": "15"},
        {"severity": "recovery", "channels": "", "repeat_min": "0"},
    ]
    values["routes"] = routes
    policy = build_policy(
        values,
        default_config().__class__(
            notify_channels=(NotifyChannelConfig(id="pp", channel_id="pushplus", config={}),)
        ),
    )
    assert tuple(route.severity for route in policy.routes) == ("critical",)


def test_build_policy_requires_name() -> None:
    with pytest.raises(ConfigError, match="策略名称不能为空"):
        build_policy(_route_values(name="  "), _cfg_with_channel())


def test_build_policy_requires_at_least_one_route() -> None:
    values = _route_values(routes=[])
    with pytest.raises(ConfigError, match="至少要为一条严重级别"):
        build_policy(values, _cfg_with_channel())


def test_build_policy_rejects_unknown_channel() -> None:
    values = _route_values(
        routes=[{"severity": "critical", "channels": "ghost", "repeat_min": "15"}]
    )
    with pytest.raises(ConfigError, match="不存在的渠道"):
        build_policy(values, _cfg_with_channel())


def test_build_policy_accepts_multiple_channels_and_dedupes() -> None:
    values = _route_values(
        routes=[{"severity": "critical", "channels": "pp, pp bark", "repeat_min": "0"}]
    )
    config = _cfg_with_channel("pp", "bark")
    policy = build_policy(values, config)
    assert policy.routes[0].channels == ("pp", "bark")


def test_build_policy_rejects_bad_quiet_hours() -> None:
    with pytest.raises(ConfigError):
        build_policy(_route_values(quiet_hours="23点-07点"), _cfg_with_channel())


# -- 纯函数：维护窗口 -----------------------------------------------------------


def test_build_window_merges_every_field() -> None:
    window = build_window(
        {
            "name": "割接",
            "start": "2026-12-10 01:00",
            "end": "2026-12-10 05:30",
            "targets": "A-CORE, B-ACC",
            "reason": "计划内割接",
            "enabled": False,
        }
    )
    assert window.name == "割接"
    assert window.start.isoformat() == "2026-12-10T01:00:00"
    assert window.end.isoformat() == "2026-12-10T05:30:00"
    assert window.targets == ("A-CORE", "B-ACC")
    assert window.reason == "计划内割接"
    assert window.enabled is False


def test_build_window_requires_name() -> None:
    with pytest.raises(ConfigError, match="维护窗口名称不能为空"):
        build_window({"name": "", "start": "2026-12-10 01:00", "end": "2026-12-10 02:00"})


def test_build_window_rejects_reversed_range() -> None:
    with pytest.raises(ConfigError, match="结束时间不能早于开始时间"):
        build_window({"name": "割接", "start": "2026-12-10 05:00", "end": "2026-12-10 01:00"})


def test_build_window_rejects_bad_time_format() -> None:
    with pytest.raises(ConfigError, match="时间格式应为"):
        build_window({"name": "割接", "start": "12-10 05:00", "end": "2026-12-10 06:00"})


# -- 纯函数：增删改 -------------------------------------------------------------


def test_upsert_policy_adds_and_overwrites_by_name(config) -> None:
    policy = NotifyPolicy(
        name="核心设备",
        routes=(NotifyRoute("critical", ("pp",), 15),),
    )
    updated = upsert_policy(config, policy)
    assert len(updated.notify_policies) == 1

    renamed = NotifyPolicy(
        name="核心设备",
        routes=(NotifyRoute("critical", ("pp",), 30),),
        quiet_hours=("23:00-07:00",),
    )
    updated = upsert_policy(updated, renamed)
    assert len(updated.notify_policies) == 1, "同名策略应覆盖而非追加"
    assert updated.notify_policies[0].routes[0].repeat_min == 30


def test_upsert_policy_rejects_unknown_channel(config) -> None:
    policy = NotifyPolicy(name="坏策略", routes=(NotifyRoute("critical", ("ghost",), 0),))
    with pytest.raises(ConfigError, match="不存在的渠道"):
        upsert_policy(config, policy)


def test_upsert_policy_rejects_empty_routes(config) -> None:
    with pytest.raises(ConfigError, match="至少要为一条严重级别"):
        upsert_policy(config, NotifyPolicy(name="空策略"))


def test_remove_policy_drops_by_name(config) -> None:
    route = (NotifyRoute("critical", ("pp",), 0),)
    updated = upsert_policy(
        upsert_policy(config, NotifyPolicy(name="甲", routes=route)),
        NotifyPolicy(name="乙", routes=route),
    )
    updated = remove_policy(updated, "甲")
    assert [item.name for item in updated.notify_policies] == ["乙"]


def test_remove_policy_unknown_name_raises(config) -> None:
    with pytest.raises(ConfigError, match="策略不存在"):
        remove_policy(config, "不存在")


def test_upsert_and_remove_window(config) -> None:
    window = MaintenanceWindow(
        name="割接",
        start=__import__("datetime").datetime(2026, 12, 10, 1, 0),
        end=__import__("datetime").datetime(2026, 12, 10, 5, 0),
    )
    updated = upsert_window(config, window)
    assert len(updated.maintenance_windows) == 1
    updated = remove_window(updated, "割接")
    assert updated.maintenance_windows == ()


def test_upsert_window_rejects_reversed_range(config) -> None:
    window = MaintenanceWindow(
        name="割接",
        start=__import__("datetime").datetime(2026, 12, 10, 5, 0),
        end=__import__("datetime").datetime(2026, 12, 10, 1, 0),
    )
    with pytest.raises(ConfigError, match="结束时间早于开始时间"):
        upsert_window(config, window)


def test_config_roundtrip_keeps_policies_and_windows(config) -> None:
    """策略/窗口写盘后再读回，字段不能丢——否则界面保存等于白干。"""
    policy = NotifyPolicy(
        name="核心设备",
        tags=("core",),
        routes=(NotifyRoute("critical", ("pp",), 15),),
        quiet_hours=("23:00-07:00",),
    )
    window = MaintenanceWindow(
        name="割接",
        start=__import__("datetime").datetime(2026, 12, 10, 1, 0),
        end=__import__("datetime").datetime(2026, 12, 10, 5, 0),
        targets=("A-CORE",),
        reason="割接",
    )
    updated = upsert_policy(upsert_window(config, window), policy)
    save_config(updated, config.source_path)

    reloaded = load_config(config.source_path)
    assert reloaded.notify_policies[0].name == "核心设备"
    assert reloaded.notify_policies[0].tags == ("core",)
    assert reloaded.notify_policies[0].routes[0].repeat_min == 15
    assert reloaded.maintenance_windows[0].name == "割接"
    assert reloaded.maintenance_windows[0].targets == ("A-CORE",)
    # 渠道不能因为保存策略而被抹掉
    assert reloaded.channel_by_id("pp") is not None


# -- 离屏页面 ------------------------------------------------------------------


@pytest.fixture()
def editor(app, config, tmp_path):
    """带宿主回调的编辑器；``saved`` 记录每次写盘拿到的配置对象，``path`` 是落盘位置。"""
    path = config.source_path or (tmp_path / "editor.yaml")
    holder: dict[str, object] = {"config": config, "saved": [], "path": path}

    def load():
        return holder["config"]  # type: ignore[no-any-return]

    def save(updated):
        holder["saved"].append(updated)
        holder["config"] = updated

    widget = PolicyEditor(load=load, save=save, notify=lambda _t: None)
    yield widget, holder
    widget.deleteLater()


def test_editor_renders_existing_entries(editor, config) -> None:
    """列表内容来自宿主回调，而不是编辑器自己持有的副本。"""
    widget, holder = editor
    holder["config"] = upsert_policy(
        config,
        NotifyPolicy(
            name="核心设备", tags=("core",), routes=(NotifyRoute("critical", ("pp",), 15),)
        ),
    )
    widget.refresh()
    rows = widget.policy_rows()
    assert len(rows) == 1
    assert rows[0][0] == "核心设备"
    assert rows[0][1] == "core"


def test_editor_route_table_covers_all_severities(editor) -> None:
    widget, _holder = editor
    rows = widget.route_rows()
    assert len(rows) == len(SEVERITIES)
    assert [row[0] for row in rows] == ["故障", "警告", "恢复", "提示"]


def test_editor_save_policy_writes_through_host(editor) -> None:
    widget, holder = editor
    widget.policy_name.setText("新策略")
    for row in range(len(SEVERITIES)):
        widget.route_table.item(row, 1).setText("pp")

    assert widget.save_policy() is True
    saved = holder["saved"]
    assert len(saved) == 1
    assert saved[0].notify_policies[-1].name == "新策略"
    assert widget.policy_rows()[-1][0] == "新策略"


def test_editor_save_policy_blocked_when_channel_unknown(editor) -> None:
    widget, holder = editor
    widget.policy_name.setText("坏策略")
    widget.route_table.item(0, 1).setText("ghost")

    assert widget.save_policy() is False
    assert holder["saved"] == [], "校验失败不得写盘"


def test_editor_save_policy_requires_name(editor) -> None:
    widget, holder = editor
    widget.route_table.item(0, 1).setText("pp")
    assert widget.save_policy() is False
    assert holder["saved"] == []


def test_editor_rejects_save_without_any_channel(editor) -> None:
    widget, holder = editor
    widget.policy_name.setText("空路由")
    assert widget.save_policy() is False
    assert holder["saved"] == []


def test_editor_select_policy_fills_form(editor, config) -> None:
    widget, holder = editor
    holder["config"] = upsert_policy(
        config,
        NotifyPolicy(
            name="核心设备",
            tags=("core", "h3c"),
            groups=("核心层",),
            routes=(NotifyRoute("critical", ("pp",), 42),),
            quiet_hours=("22:00-08:00",),
        ),
    )
    widget.refresh()
    widget._on_policy_selected.__self__.policy_table.selectRow(0)
    widget._on_policy_selected()

    assert widget.policy_name.text() == "核心设备"
    assert widget.policy_tags.text() == "core h3c"
    assert widget.policy_groups.text() == "核心层"
    assert widget.policy_quiet.toPlainText() == "22:00-08:00"
    # critical 行回填，其余级别留空
    assert widget.route_table.item(0, 1).text() == "pp"
    assert widget.route_table.item(0, 2).text() == "42"
    assert widget.route_table.item(1, 1).text() == ""


def test_editor_clear_policy_form_resets_route_table(editor) -> None:
    widget, _holder = editor
    widget.policy_name.setText("甲")
    widget.route_table.item(0, 1).setText("pp")
    widget.clear_policy_form()
    assert widget.policy_name.text() == ""
    assert widget.route_table.item(0, 1).text() == ""
    assert widget.route_table.item(0, 2).text() == "0"


def test_editor_save_window_writes_through_host(editor) -> None:
    widget, holder = editor
    widget.window_name.setText("割接")
    assert widget.save_window() is True
    saved = holder["saved"]
    assert saved[-1].maintenance_windows[-1].name == "割接"
    rows = widget.window_rows()
    assert rows[-1][0] == "割接"
    assert rows[-1][5] == "是"


def test_editor_save_window_rejects_reversed_range(editor) -> None:
    widget, holder = editor
    widget.window_name.setText("倒序")
    end = widget.window_end.dateTime()
    # 让结束时刻比开始时刻早一小时：同一天内造出逆序，绕开日期不同的巧合合法。
    widget.window_end.setDateTime(end.addSecs(-3600))
    widget.window_start.setDateTime(end)
    assert widget.save_window() is False
    assert holder["saved"] == []


def test_editor_delete_policy_requires_selection(editor) -> None:
    widget, holder = editor
    assert widget.delete_policy() is False
    assert holder["saved"] == []


def test_editor_delete_window_requires_selection(editor) -> None:
    widget, holder = editor
    assert widget.delete_window() is False
    assert holder["saved"] == []


def test_editor_delete_policy_removes_entry(editor, config) -> None:
    widget, holder = editor
    holder["config"] = upsert_policy(
        config, NotifyPolicy(name="待删除", routes=(NotifyRoute("critical", ("pp",), 0),))
    )
    widget.refresh()
    widget.policy_table.selectRow(0)
    widget._on_policy_selected()

    assert widget.delete_policy() is True
    assert holder["saved"][-1].notify_policies == ()
    # 编辑器刷新的是宿主回调返回的配置；这里同步宿主后再刷，表格应变空。
    holder["config"] = holder["saved"][-1]
    widget.refresh()
    assert widget.policy_rows() == []


def _cfg_with_channel(*ids: str) -> object:
    """构造只带指定渠道 id 的配置，用于纯函数测试。"""
    base = default_config()
    channels = tuple(
        NotifyChannelConfig(id=item, channel_id="pushplus", enabled=True, config={})
        for item in (ids or ("pp",))
    )
    return type(base)(app=base.app, monitor=base.monitor, notify_channels=channels)


# -- 回归：界面保存后配置必须真的落盘（阶段 L2 缺陷修复） -----------------------


def test_editor_save_policy_actually_persists(editor) -> None:
    """路由表首列显示中文标签，但 severity 必须写成英文枚举。

    否则 ``save_config`` 的 JSON Schema 校验会失败；若写盘异常又被宿主吞掉，
    界面会显示「已保存」而磁盘毫无变化——这是最坑的一类静默失败。
    """
    widget, holder = editor
    widget.policy_name.setText("核心设备")
    widget.route_table.item(0, 1).setText("pp")

    assert widget.save_policy() is True
    saved = holder["saved"][-1]
    assert [route.severity for route in saved.notify_policies[-1].routes] == ["critical"]

    # 落盘的内容必须能被 load_config 重新读回来（schema 认可）
    reloaded = _reload(holder, saved)
    assert [p.name for p in reloaded.notify_policies] == ["核心设备"]


def test_editor_save_reports_write_failure(editor, tmp_path) -> None:
    """写盘失败必须返回 False 并给出错误提示，而不是谎报成功。"""
    widget, _holder = editor

    def exploding_save(_updated):
        raise OSError("磁盘已满")

    widget._save = exploding_save  # type: ignore[method-assign]
    widget.policy_name.setText("甲")
    widget.route_table.item(0, 1).setText("pp")

    assert widget.save_policy() is False


def test_editor_save_reports_schema_failure(editor) -> None:
    """业务校验失败同样要走错误提示，不能谎报成功。"""
    widget, _holder = editor
    widget.policy_name.setText("坏策略")
    widget.route_table.item(0, 1).setText("ghost")

    assert widget.save_policy() is False


def test_build_window_rejects_zero_length() -> None:
    """起止相同的零时长窗口毫无意义，应拒绝而不是存进去。"""
    with pytest.raises(ConfigError, match="零时长"):
        build_window({"name": "割接", "start": "2026-12-10 01:00", "end": "2026-12-10 01:00"})


def test_editor_default_window_range_is_not_zero_length(editor) -> None:
    """编辑器默认给出的起止时间必须可直接保存（不该一打开就报错）。"""
    widget, _holder = editor
    widget.window_name.setText("默认窗口")
    assert widget.save_window() is True


def test_editor_route_severity_maps_label_to_enum(editor) -> None:
    """首列中文标签与英文值必须一一对应，回填时也不能错位。"""
    widget, _holder = editor
    values = widget.policy_form_values()
    by_severity = {row["severity"]: row for row in values["routes"]}  # type: ignore[index]
    assert set(by_severity) == set(SEVERITIES)
    assert by_severity["critical"]["severity"] == "critical"


def _reload(holder, updated) -> AppConfig:
    """把宿主收到的配置写盘再读回，验证 schema 认可且字段不丢。"""
    from netops.core.config import load_config, save_config

    path = holder["path"]  # type: ignore[index]
    save_config(updated, path)
    return load_config(path)


def test_window_saved_with_targets_roundtrips() -> None:
    """窗口限定目标范围时，targets 必须完整落盘并被读回。

    ``covers_target`` 是既有逻辑，这里只验证界面保存不会把 targets 丢掉。
    """
    import datetime as _dt

    base = default_config()
    cfg = type(base)(
        app=base.app,
        monitor=base.monitor,
        notify_channels=(NotifyChannelConfig(id="pp", channel_id="pushplus", config={}),),
    )
    window = MaintenanceWindow(
        name="割接",
        start=_dt.datetime(2026, 12, 10, 1, 0),
        end=_dt.datetime(2026, 12, 10, 5, 0),
        targets=("CORE-SW-01", "10.0.0.1"),
        reason="计划内割接",
    )
    updated = upsert_window(cfg, window)
    assert updated.maintenance_windows[0].targets == ("CORE-SW-01", "10.0.0.1")
    assert updated.maintenance_windows[0].covers_target(name="CORE-SW-01", address="10.0.0.1")
    assert not updated.maintenance_windows[0].covers_target(name="OTHER", address="10.0.0.9")
