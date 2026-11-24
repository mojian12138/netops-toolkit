"""状态机单测：阈值跃迁、抖动合并、时钟回拨与重提醒。"""

from __future__ import annotations

import pytest

from netops.core.monitor_db import (
    STATE_DOWN,
    STATE_FLAPPING,
    STATE_RECOVERING,
    STATE_SUSPECT,
    STATE_UNKNOWN,
    STATE_UP,
    TargetState,
)
from netops.core.state_machine import (
    STATE_COLORS,
    STATE_LABELS,
    is_bad,
    state_color,
    state_label,
    step,
)


def _state(**kwargs) -> TargetState:
    base = {"target_id": 1, "state": STATE_UNKNOWN}
    base.update(kwargs)
    return TargetState(**base)  # type: ignore[arg-type]


def _run(results: list[bool], *, start: float = 1000.0, gap: float = 30.0, **kwargs):
    """按给定成败序列推进状态机，返回最后一次 StepResult 与中途所有跃迁。"""
    state = _state()
    transitions = []
    ts = start
    result = None
    for ok in results:
        result = step(state, ok=ok, ts=ts, **kwargs)
        if result.transition:
            transitions.append((result.from_state, result.to_state))
        state = result.state
        ts += gap
    assert result is not None
    return result, transitions


# -- 基本跃迁 ---------------------------------------------------------------


def test_first_success_goes_up() -> None:
    result, transitions = _run([True])
    assert result.to_state == STATE_UP
    assert transitions == [(STATE_UNKNOWN, STATE_UP)]
    assert result.severity == "info"


def test_suspect_before_down() -> None:
    result, transitions = _run([False], fail_threshold=3)
    assert result.to_state == STATE_SUSPECT
    assert transitions == [(STATE_UNKNOWN, STATE_SUSPECT)]


def test_reaches_down_after_threshold() -> None:
    result, transitions = _run([False, False, False], fail_threshold=3)
    assert result.to_state == STATE_DOWN
    assert transitions == [
        (STATE_UNKNOWN, STATE_SUSPECT),
        (STATE_SUSPECT, STATE_DOWN),
    ]
    assert result.severity == "critical"


def test_single_failure_does_not_alert_after_up() -> None:
    _, transitions = _run([True, False, True], fail_threshold=3)
    assert (STATE_UP, STATE_DOWN) not in transitions
    # 单次失败只进 SUSPECT，紧接着成功立刻回 UP，全程不产生故障告警
    assert transitions == [
        (STATE_UNKNOWN, STATE_UP),
        (STATE_UP, STATE_SUSPECT),
        (STATE_SUSPECT, STATE_UP),
    ]


def test_recovery_requires_consecutive_success() -> None:
    failed = [False, False, False]
    result, transitions = _run([*failed, True, True], fail_threshold=3, recover_threshold=2)
    assert result.to_state == STATE_UP
    assert transitions[-2:] == [(STATE_DOWN, STATE_RECOVERING), (STATE_RECOVERING, STATE_UP)]
    assert transitions[-1] == (STATE_RECOVERING, STATE_UP)


def test_failure_during_recovery_returns_to_down() -> None:
    result, transitions = _run(
        [False, False, False, True, False], fail_threshold=3, recover_threshold=2
    )
    assert result.to_state == STATE_DOWN
    assert transitions[-1] == (STATE_RECOVERING, STATE_DOWN)


def test_recovery_severity_is_recovery() -> None:
    result, _ = _run([False, False, False, True], fail_threshold=3, recover_threshold=2)
    assert result.to_state == STATE_RECOVERING
    assert result.severity == "recovery"


def test_unknown_needs_full_threshold_before_down() -> None:
    """刚加进来的目标不能因为一次抖动就报警。"""
    result, transitions = _run([False, False], fail_threshold=3)
    assert result.to_state == STATE_SUSPECT
    assert all(to != STATE_DOWN for _, to in transitions)


# -- 抖动合并 ---------------------------------------------------------------


def test_flapping_merges_repeated_down() -> None:
    state = _state()
    ts = 1000.0
    seen: list[str] = []
    # 4 轮快速 up/down（每轮失败 3 次、成功 2 次），窗口 60s
    for _round in range(4):
        for _ in range(3):
            result = step(state, ok=False, ts=ts, fail_threshold=3, flap_window_s=60)
            if result.transition:
                seen.append(result.to_state)
            state = result.state
            ts += 5
        for _ in range(2):
            result = step(state, ok=True, ts=ts, recover_threshold=2, flap_window_s=60)
            if result.transition:
                seen.append(result.to_state)
            state = result.state
            ts += 5
    # 前两轮各自报 DOWN，第三轮起合并成 FLAPPING，不再反复刷故障
    assert seen.count(STATE_DOWN) == 2
    assert STATE_FLAPPING in seen
    assert state.flap_count >= 3


def test_flapping_severity_is_warning() -> None:
    # 已在 DOWN 且窗口内已经抖过 2 轮，本次窗口内再次 DOWN → 合并为 FLAPPING
    state = _state(state=STATE_UP, since=1000.0, flap_count=2, consecutive_fail=2)
    result = step(state, ok=False, ts=1010.0, fail_threshold=3, flap_window_s=60, flap_threshold=3)
    assert result.to_state == STATE_FLAPPING
    assert result.flap_merged is True
    assert result.severity == "warning"


def test_flap_count_resets_after_stable_period() -> None:
    state = _state(state=STATE_UP, since=1000.0, last_change=1000.0, flap_count=5, consecutive_ok=5)
    result = step(state, ok=True, ts=2000.0, flap_window_s=60)
    assert result.state.flap_count == 0


# -- 时钟与重提醒 -----------------------------------------------------------


def test_clock_rollback_resets_since_without_transition() -> None:
    state = _state(state=STATE_DOWN, since=5000.0, last_change=5000.0, consecutive_fail=3)
    result = step(state, ok=False, ts=1000.0, fail_threshold=3)
    assert result.transition is False
    assert result.state.since == 1000.0
    assert result.state.state == STATE_DOWN


def test_repeat_reminder_moves_notified_ts_back() -> None:
    state = _state(
        state=STATE_DOWN,
        since=1000.0,
        last_notified_ts=1000.0,
        last_notified_state=STATE_DOWN,
        consecutive_fail=5,
    )
    result = step(state, ok=False, ts=1000.0 + 3600.0, fail_threshold=3, repeat_reminder_s=1800.0)
    assert result.transition is False
    assert result.state.last_notified_ts is not None
    assert result.state.last_notified_ts < 1000.0 + 3600.0


def test_no_repeat_reminder_when_disabled() -> None:
    state = _state(
        state=STATE_DOWN,
        since=1000.0,
        last_notified_ts=1000.0,
        last_notified_state=STATE_DOWN,
        consecutive_fail=5,
    )
    result = step(state, ok=False, ts=9000.0, fail_threshold=3, repeat_reminder_s=0.0)
    assert result.state.last_notified_ts == 1000.0


def test_repeat_reminder_skipped_before_interval() -> None:
    state = _state(
        state=STATE_DOWN,
        since=1000.0,
        last_notified_ts=1000.0,
        last_notified_state=STATE_DOWN,
        consecutive_fail=5,
    )
    result = step(state, ok=False, ts=1100.0, fail_threshold=3, repeat_reminder_s=1800.0)
    assert result.state.last_notified_ts == 1000.0


# -- 状态元数据 -------------------------------------------------------------


def test_state_labels_and_colors_cover_all_states() -> None:
    from netops.core.monitor_db import STATES

    for state in STATES:
        assert state in STATE_LABELS
        assert state in STATE_COLORS
        assert STATE_COLORS[state].startswith("#")


def test_is_bad_only_for_down_and_flapping() -> None:
    assert is_bad(STATE_DOWN)
    assert is_bad(STATE_FLAPPING)
    assert not is_bad(STATE_UP)
    assert not is_bad(STATE_SUSPECT)
    assert not is_bad(STATE_UNKNOWN)


def test_state_helpers_fall_back_for_unknown_value() -> None:
    assert state_label("BOGUS") == "BOGUS"
    assert state_color("BOGUS").startswith("#")


# -- 计数与时间戳 -----------------------------------------------------------


def test_consecutive_counters_track_correctly() -> None:
    state = _state()
    for index in range(2):
        result = step(state, ok=False, ts=1000.0 + index, fail_threshold=5)
        state = result.state
    assert state.consecutive_fail == 2
    assert state.consecutive_ok == 0

    result = step(state, ok=True, ts=1010.0, recover_threshold=2)
    assert result.state.consecutive_fail == 0
    assert result.state.consecutive_ok == 1


def test_latency_and_detail_updated_every_step() -> None:
    result = step(
        _state(), ok=True, ts=1000.0, latency_ms=12.5, detail="icmp 回包", fail_threshold=3
    )
    assert result.state.last_latency_ms == 12.5
    assert result.state.last_detail == "icmp 回包"
    assert result.state.last_ok_ts == 1000.0


def test_failed_probe_keeps_last_ok_ts() -> None:
    state = _state(state=STATE_UP, since=1000.0, last_ok_ts=1000.0)
    result = step(state, ok=False, ts=1030.0, fail_threshold=3)
    assert result.state.last_ok_ts == 1000.0
    assert result.state.last_latency_ms is None


@pytest.mark.parametrize("threshold", [0, -3])
def test_thresholds_are_clamped_to_one(threshold: int) -> None:
    result = step(_state(), ok=False, ts=1000.0, fail_threshold=threshold)
    assert result.to_state == STATE_DOWN
