"""告警路由单测：四件抑制手段 + 文本渲染 + 重提醒判定。"""

from __future__ import annotations

from datetime import datetime

import pytest

from netops.core.alert_router import (
    SUPPRESS_DEPENDENCY,
    SUPPRESS_MAINTENANCE,
    SUPPRESS_NO_POLICY,
    SUPPRESS_NO_ROUTE,
    SUPPRESS_QUIET,
    AlertRouter,
    PendingNotification,
    RouteContext,
    RouterConfig,
    build_body,
    build_message,
    build_title,
    dependency_root_cause,
    is_quiet_now,
    severity_for,
    should_remind,
    target_policy,
)
from netops.core.config import (
    AppConfig,
    MaintenanceWindow,
    NotifyChannelConfig,
    NotifyPolicy,
    NotifyRoute,
)
from netops.core.monitor_db import (
    STATE_DOWN,
    STATE_FLAPPING,
    STATE_RECOVERING,
    STATE_SUSPECT,
    STATE_UP,
    MonitorTarget,
    TargetState,
)

NOW = 1_800_000_000.0
WALL = datetime(2026, 11, 24, 21, 30)


def _channel(channel_id: str = "pp", *, enabled: bool = True) -> NotifyChannelConfig:
    return NotifyChannelConfig(id=channel_id, channel_id="pushplus", enabled=enabled)


def _config(
    *,
    policies: tuple[NotifyPolicy, ...] | None = None,
    channels: tuple[NotifyChannelConfig, ...] | None = None,
    windows: tuple[MaintenanceWindow, ...] = (),
    quiet_hours: tuple[str, ...] = (),
    rate_limit: int = 30,
    group_window_s: float = 15.0,
) -> AppConfig:
    return AppConfig(
        notify_channels=channels if channels is not None else (_channel(),),
        notify_policies=policies
        if policies is not None
        else (
            NotifyPolicy(
                name="默认",
                routes=(NotifyRoute("critical", ("pp",), 15), NotifyRoute("recovery", ("pp",), 0)),
            ),
        ),
        maintenance_windows=windows,
        monitor=__import__("netops.core.config", fromlist=["MonitorSettings"]).MonitorSettings(
            quiet_hours=quiet_hours, rate_limit_per_min=rate_limit, group_window_s=group_window_s
        ),
    )


def _target(target_id: int = 1, **kwargs) -> MonitorTarget:
    base = {
        "id": target_id,
        "name": f"SW-{target_id}",
        "address": f"10.0.0.{target_id}",
        "probe_type": "icmp",
    }
    base.update(kwargs)
    return MonitorTarget(**base)  # type: ignore[arg-type]


def _state(target_id: int = 1, **kwargs) -> TargetState:
    base = {
        "target_id": target_id,
        "state": STATE_DOWN,
        "since": NOW - 300,
        "last_change": NOW - 300,
        "last_check_ts": NOW,
        "last_latency_ms": None,
        "last_detail": "请求超时",
        "updated_at": NOW,
    }
    base.update(kwargs)
    return TargetState(**base)  # type: ignore[arg-type]


def _ctx(
    target=None,
    state=None,
    *,
    from_state=STATE_SUSPECT,
    to_state=STATE_DOWN,
    severity="critical",
    **kwargs,
) -> RouteContext:
    target = target or _target()
    state = state or _state(target.id)
    return RouteContext(
        target=target,
        state=state,
        from_state=from_state,
        to_state=to_state,
        severity=severity,
        now=NOW,
        wall=kwargs.pop("wall", WALL),
        message=kwargs.pop("message", ""),
        states=kwargs.pop("states", {}),
        targets=kwargs.pop("targets", {}),
    )


# -- 严重级别 -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("from_state", "to_state", "expected"),
    [
        (STATE_UP, STATE_SUSPECT, "info"),
        (STATE_SUSPECT, STATE_DOWN, "critical"),
        (STATE_DOWN, STATE_RECOVERING, "recovery"),
        (STATE_DOWN, STATE_UP, "recovery"),
        (STATE_RECOVERING, STATE_UP, "info"),
        (STATE_UP, STATE_FLAPPING, "warning"),
    ],
)
def test_severity_for(from_state: str, to_state: str, expected: str) -> None:
    assert severity_for(from_state, to_state) == expected


# -- 文本 ---------------------------------------------------------------------


def test_build_title_includes_group() -> None:
    target = _target(group_name="核心层")
    assert build_title(target=target, severity="critical") == "[故障] SW-1 · 10.0.0.1（核心层）"


def test_build_title_tcp_includes_port() -> None:
    target = _target(probe_type="tcp", params={"port": 443}, address="www.example.com")
    assert build_title(target=target, severity="recovery").startswith(
        "[恢复] SW-1 · www.example.com:443"
    )


def test_build_body_contains_transition_and_detail() -> None:
    body = build_body(
        target=_target(remark="机房 A"),
        from_state=STATE_UP,
        to_state=STATE_DOWN,
        state=_state(last_latency_ms=None, last_detail="请求超时"),
        severity="critical",
    )
    assert "正常 → 故障" in body
    assert "请求超时" in body
    assert "备注：机房 A" in body


def test_build_body_recovery_shows_duration() -> None:
    state = _state(state=STATE_RECOVERING, since=NOW - 7200, last_latency_ms=3.2)
    body = build_body(
        target=_target(),
        from_state=STATE_DOWN,
        to_state=STATE_RECOVERING,
        state=state,
        severity="recovery",
    )
    assert "故障持续：2 小时 0 分钟" in body
    assert "延迟：3.2 ms" in body


def test_build_message_returns_title_and_body() -> None:
    title, body = build_message(
        target=_target(),
        from_state=STATE_SUSPECT,
        to_state=STATE_DOWN,
        state=_state(),
        severity="critical",
    )
    assert title.startswith("[故障]")
    assert "可疑 → 故障" in body


# -- 策略匹配 -----------------------------------------------------------------


def test_target_policy_prefers_tag_match() -> None:
    core = NotifyPolicy(name="核心", tags=("core",), routes=(NotifyRoute("critical", ("pp",), 0),))
    default = NotifyPolicy(name="默认", routes=(NotifyRoute("critical", ("pp",), 0),))
    config = _config(policies=(core, default))
    assert target_policy(config, _target(tags=("core",))).name == "核心"
    assert target_policy(config, _target(tags=("access",))).name == "默认"


def test_target_policy_none_when_no_match() -> None:
    config = _config(policies=(NotifyPolicy(name="核心", tags=("core",)),))
    assert target_policy(config, _target(tags=("access",))) is None


# -- 路由：正常路径 -----------------------------------------------------------


def test_route_returns_notifications() -> None:
    router = AlertRouter(_config())
    decision = router.route(_ctx())
    assert decision.sends
    assert not decision.suppressed
    assert [item.channel_id for item in decision.notifications] == ["pp"]
    assert decision.notifications[0].severity == "critical"
    assert decision.notifications[0].target_ids == (1,)


def test_route_skips_disabled_channel() -> None:
    config = _config(channels=(_channel(enabled=False),))
    decision = AlertRouter(config).route(_ctx())
    assert not decision.sends
    assert decision.suppressed
    assert decision.reason == "渠道未启用"


def test_route_without_policy_is_suppressed() -> None:
    config = _config(policies=(NotifyPolicy(name="核心", tags=("core",)),))
    decision = AlertRouter(config).route(_ctx(target=_target(tags=("access",))))
    assert decision.suppressed
    assert decision.reason == SUPPRESS_NO_POLICY


def test_route_without_matching_severity_is_suppressed() -> None:
    config = _config(
        policies=(NotifyPolicy(name="p", routes=(NotifyRoute("critical", ("pp",), 0),)),)
    )
    decision = AlertRouter(config).route(_ctx(severity="info", to_state=STATE_SUSPECT))
    assert decision.suppressed
    assert decision.reason.startswith(SUPPRESS_NO_ROUTE)


def test_warning_falls_back_to_critical_route() -> None:
    config = _config(
        policies=(NotifyPolicy(name="p", routes=(NotifyRoute("critical", ("pp",), 0),)),)
    )
    decision = AlertRouter(config).route(
        _ctx(severity="warning", from_state=STATE_UP, to_state=STATE_FLAPPING)
    )
    assert decision.sends
    assert decision.notifications[0].severity == "warning"


def test_route_uses_custom_message_body() -> None:
    decision = AlertRouter(_config()).route(_ctx(message="自定义正文"))
    assert decision.notifications[0].body == "自定义正文"


# -- 抑制一：维护窗口 ---------------------------------------------------------


def test_maintenance_window_suppresses() -> None:
    window = MaintenanceWindow(
        name="割接",
        start=datetime(2026, 11, 24, 20, 0),
        end=datetime(2026, 11, 25, 2, 0),
        targets=("SW-1",),
    )
    decision = AlertRouter(_config(windows=(window,))).route(_ctx())
    assert decision.suppressed
    assert decision.reason.startswith(SUPPRESS_MAINTENANCE)
    assert "割接" in decision.reason


def test_maintenance_window_only_for_listed_target() -> None:
    window = MaintenanceWindow(
        name="割接",
        start=datetime(2026, 11, 24, 20, 0),
        end=datetime(2026, 11, 25, 2, 0),
        targets=("SW-9",),
    )
    decision = AlertRouter(_config(windows=(window,))).route(_ctx())
    assert decision.sends


# -- 抑制二：依赖抑制 ---------------------------------------------------------


def test_dependency_suppression_direct() -> None:
    core = _target(1, name="CORE")
    access = _target(2, name="ACC", depends_on=(1,))
    states = {1: _state(1, state=STATE_DOWN)}
    router = AlertRouter(_config())
    decision = router.route(
        _ctx(
            target=access,
            state=_state(2),
            states=states,
            targets={1: core, 2: access},
        )
    )
    assert decision.suppressed
    assert decision.reason.startswith(SUPPRESS_DEPENDENCY)
    assert decision.root_cause_id == 1


def test_dependency_suppression_transitive() -> None:
    core = _target(1, name="CORE")
    dist = _target(2, name="DIST", depends_on=(1,))
    access = _target(3, name="ACC", depends_on=(2,))
    states = {1: _state(1, state=STATE_FLAPPING), 2: _state(2, state=STATE_UP)}
    decision = AlertRouter(_config()).route(
        _ctx(
            target=access,
            state=_state(3),
            states=states,
            targets={1: core, 2: dist, 3: access},
        )
    )
    assert decision.suppressed
    assert decision.root_cause_id == 1


def test_dependency_not_suppressed_when_upstream_healthy() -> None:
    core = _target(1, name="CORE")
    access = _target(2, name="ACC", depends_on=(1,))
    states = {1: _state(1, state=STATE_UP)}
    decision = AlertRouter(_config()).route(
        _ctx(target=access, state=_state(2), states=states, targets={1: core})
    )
    assert decision.sends


def test_dependency_cycle_does_not_hang() -> None:
    a = _target(1, name="A", depends_on=(2,))
    b = _target(2, name="B", depends_on=(1,))
    ctx = _ctx(target=a, states={1: _state(1), 2: _state(2)}, targets={1: a, 2: b})
    assert dependency_root_cause(ctx) == 2


# -- 抑制三：免打扰 -----------------------------------------------------------


def test_quiet_hours_suppress_warning_only() -> None:
    policy = NotifyPolicy(
        name="p",
        routes=(NotifyRoute("critical", ("pp",), 0), NotifyRoute("warning", ("pp",), 0)),
        quiet_hours=("20:00-23:00",),
    )
    router = AlertRouter(_config(policies=(policy,)))
    assert is_quiet_now(policy, WALL, severity="warning") is True
    assert router.route(_ctx(severity="warning", to_state=STATE_FLAPPING)).suppressed
    # 故障不受免打扰影响
    assert router.route(_ctx(severity="critical")).sends


def test_global_quiet_hours_suppress_warning() -> None:
    config = _config(
        policies=(
            NotifyPolicy(
                name="p",
                routes=(NotifyRoute("critical", ("pp",), 0), NotifyRoute("warning", ("pp",), 0)),
            ),
        ),
        quiet_hours=("21:00-22:00",),
    )
    decision = AlertRouter(config).route(_ctx(severity="warning", to_state=STATE_FLAPPING))
    assert decision.suppressed
    assert decision.reason == SUPPRESS_QUIET


# -- 抑制四：分组聚合 + 限流 ---------------------------------------------------


def test_flush_merges_same_channel() -> None:
    router = AlertRouter(_config())
    item_a = PendingNotification(
        "pp", "critical", "[故障] A", "A 故障", target_ids=(1,), rule="默认"
    )
    item_b = PendingNotification(
        "pp", "critical", "[故障] B", "B 故障", target_ids=(2,), rule="默认"
    )
    router.hold(item_a, now=NOW)
    router.hold(item_b, now=NOW + 1)
    merged = router.flush(now=NOW + 20)
    assert len(merged) == 1
    assert merged[0].target_ids == (1, 2)
    assert "A 故障" in merged[0].body and "B 故障" in merged[0].body
    assert merged[0].title.startswith("2 台设备")


def test_flush_keeps_channels_separate() -> None:
    router = AlertRouter(_config())
    router.hold(PendingNotification("pp", "critical", "A", "A"), now=NOW)
    router.hold(PendingNotification("other", "critical", "B", "B"), now=NOW)
    merged = router.flush(now=NOW + 20)
    assert len(merged) == 2


def test_flush_waits_for_group_window() -> None:
    router = AlertRouter(_config())
    router.hold(PendingNotification("pp", "critical", "A", "A"), now=NOW)
    assert router.flush(now=NOW + 5) == ()
    assert len(router.flush(now=NOW + 16)) == 1


def test_flush_force_drains() -> None:
    router = AlertRouter(_config())
    router.hold(PendingNotification("pp", "critical", "A", "A"), now=NOW)
    assert len(router.flush(now=NOW, force=True)) == 1


def test_rate_limit_defers_not_drops() -> None:
    config = _config(rate_limit=1)
    router = AlertRouter(config)
    router.hold(PendingNotification("pp", "critical", "A", "A"), now=NOW)
    assert len(router.flush(now=NOW + 20)) == 1
    router.hold(PendingNotification("pp", "recovery", "B", "B"), now=NOW)
    deferred = router.flush(now=NOW + 40)
    assert len(deferred) == 1
    assert deferred[0].dedup_key.endswith(":deferred")
    assert router.rate_limited_count == 1


def test_update_config_swaps_policies() -> None:
    router = AlertRouter(_config())
    assert router.route(_ctx()).sends
    router.update_config(_config(policies=(NotifyPolicy(name="empty"),)))
    assert router.route(_ctx()).suppressed


# -- 重提醒 -------------------------------------------------------------------


def test_should_remind_after_interval() -> None:
    state = _state(state=STATE_DOWN, last_notified_ts=NOW - 1800, last_notified_state=STATE_DOWN)
    assert should_remind(state, now=NOW, repeat_interval_s=1800, severity="critical")
    assert not should_remind(state, now=NOW, repeat_interval_s=3600, severity="critical")


def test_should_remind_requires_recovery_state_or_bad() -> None:
    state = _state(state=STATE_UP, last_notified_ts=NOW - 9999, last_notified_state=STATE_UP)
    assert not should_remind(state, now=NOW, repeat_interval_s=60, severity="critical")
    assert not should_remind(state, now=NOW, repeat_interval_s=60, severity="recovery")


def test_should_remind_disabled_when_zero() -> None:
    state = _state(state=STATE_DOWN, last_notified_ts=NOW - 9999, last_notified_state=STATE_DOWN)
    assert not should_remind(state, now=NOW, repeat_interval_s=0, severity="critical")


# -- 路由器构造 ---------------------------------------------------------------


def test_router_config_from_app_config() -> None:
    config = _config(rate_limit=7, group_window_s=3.0)
    router_config = RouterConfig.from_config(config)
    assert router_config.rate_limit_per_min == 7
    assert router_config.group_window_s == 3.0
    assert router_config.repeat_interval_s == 1800
