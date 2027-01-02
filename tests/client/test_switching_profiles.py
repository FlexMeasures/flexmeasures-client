"""Tests for the ModePolicy's rounding, slot-start and timing options, and for the switching profiles that set them."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from flexmeasures_client.reaction import (
    SWITCHING_PROFILES,
    ModePolicy,
    SwitchingProfile,
    switching_profile,
)

T0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
BAND = [(-5.6, -1.4), (0.0, 0.0), (1.4, 5.6)]  # kW: discharging, idle, charging
IDLE, DISCHARGING, CHARGING = (0.0, 0.0), (-5.6, -1.4), (1.4, 5.6)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def policy(**kwargs) -> ModePolicy:
    defaults = dict(
        dwell=timedelta(0),
        margin="230 W",
        unit="kW",
        rounding="plan",
        at_slot_start="keep",
    )
    defaults.update(kwargs)
    return ModePolicy(**defaults)


def test_the_margin_is_a_hysteresis_on_both_sides_of_an_edge():
    mode = policy()
    mode.start_slot(0.0, BAND)
    # Entering: 100 W past the edge is not enough, 300 W is.
    assert mode.observe(at(0), -1.5) == 0.0
    assert mode.observe(at(10), -1.7) == pytest.approx(-1.7)
    # Leaving: 100 W inside the hole holds the mode's edge, 400 W inside lets go.
    assert mode.observe(at(20), -1.3) == pytest.approx(-1.4)
    assert mode.observe(at(30), -1.0) == 0.0
    assert mode.switches == 2


def test_a_value_in_the_hole_rounds_to_the_plans_side():
    mode = policy(margin="0 W")
    mode.start_slot(-2.0, BAND)  # planned to discharge
    assert mode.current == DISCHARGING
    # Without the plan's side, -0.3 kW would round to idle; it rounds towards discharging, the plan's mode.
    assert mode.observe(at(0), -0.3) == pytest.approx(-1.4)
    assert mode.current == DISCHARGING


def test_keeping_the_mode_at_a_slot_start_does_not_undo_a_switch():
    mode = policy()
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), -2.0)
    assert mode.current == DISCHARGING
    mode.start_slot(0.0, BAND)  # the next slot plans idle again
    assert mode.current == DISCHARGING
    resetting = policy(at_slot_start="plan")
    resetting.start_slot(0.0, BAND)
    resetting.observe(at(0), -2.0)
    resetting.start_slot(0.0, BAND)
    assert resetting.current == IDLE


def test_a_band_without_the_current_side_forces_the_plans_mode():
    mode = policy(min_gap=timedelta(hours=1))
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), -2.0)
    assert mode.current == DISCHARGING
    mode.start_slot(
        0.0, [(0.0, 0.0), (1.4, 5.6)]
    )  # the state of charge leaves no room to discharge
    assert mode.current == IDLE
    assert mode.observe(at(10), -2.0) == 0.0


def test_new_rules_without_the_current_mode_wait_for_the_timing_limits():
    """With ``timing_at_slot_start``, a band that drops the current mode does not switch the device within its least gap."""
    mode = policy(min_gap=timedelta(seconds=120), timing_at_slot_start=True)
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), -2.0)
    assert mode.current == DISCHARGING
    # New rules 10 s after the switch: the state of charge leaves no room to discharge.
    mode.start_slot(0.0, [(0.0, 0.0), (1.4, 5.6)])
    assert mode.current == DISCHARGING and mode.slot_start_changes == 0
    assert mode.observe(at(10), 0.0) == pytest.approx(-1.4)
    assert mode.kept_at(at(60), 3.0, [(0.0, 0.0), (1.4, 5.6)]) == pytest.approx(-1.4)
    # Once the least gap has passed, the device leaves for the band's mode nearest the raw value.
    assert mode.observe(at(119), 0.0) == pytest.approx(-1.4)
    assert mode.observe(at(120), 0.0) == 0.0
    assert mode.current == IDLE and mode.switches == 2


def test_a_device_held_outside_its_band_leaves_even_for_a_value_in_its_old_mode():
    mode = policy(min_gap=timedelta(seconds=120), timing_at_slot_start=True)
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), -2.0)
    mode.start_slot(0.0, [(0.0, 0.0), (1.4, 5.6)])
    assert mode.observe(at(119), -2.0, decided=True) == pytest.approx(-2.0)
    assert mode.observe(at(120), -2.0, decided=True) == 0.0


@pytest.mark.parametrize("settings", [{"at_slot_start": "plan"}, {"dwell": None}])
def test_timing_limits_under_new_rules_need_a_policy_which_can_leave_its_mode(settings):
    with pytest.raises(ValueError, match="timing_at_slot_start needs"):
        policy(timing_at_slot_start=True, **settings)


def test_a_value_whose_mode_the_curve_chose_needs_no_margin():
    """A curve jumps to the edge of a mode, which never clears a margin past the hole; the timing limits still hold the device."""
    mode = policy(min_gap=timedelta(seconds=120))
    mode.start_slot(0.0, BAND)
    assert mode.observe(at(0), 1.4) == 0.0
    assert mode.observe(at(1), 1.4, decided=True) == pytest.approx(1.4)
    assert mode.current == CHARGING
    # Back to idle only after the least gap.
    assert mode.observe(at(60), 0.0, decided=True) == pytest.approx(1.4)
    assert mode.observe(at(121), 0.0, decided=True) == 0.0


def test_a_later_slot_gets_the_mode_which_the_device_may_be_in_by_then():
    mode = policy(min_gap=timedelta(seconds=120))
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), 2.0)
    assert mode.current == CHARGING
    # Within the least gap the device still charges, at the nearest power; after it, the later slot's own value holds.
    assert mode.kept_at(at(60), 0.0, BAND) == pytest.approx(1.4)
    assert mode.kept_at(at(120), 0.0, BAND) == 0.0
    assert mode.kept_at(at(60), 3.0, BAND) == 3.0
    # A policy which takes the plan's mode at each slot start holds nothing back.
    plan = policy(min_gap=timedelta(seconds=120), at_slot_start="plan")
    plan.start_slot(0.0, BAND)
    plan.observe(at(0), 2.0)
    assert plan.kept_at(at(60), 0.0, BAND) == 0.0


def test_switching_profiles_keep_their_timing_limits_under_new_rules():
    assert switching_profile("ev-charger").mode_policy("kW").timing_at_slot_start
    assert (
        not switching_profile("hold-plan-mode").mode_policy("kW").timing_at_slot_start
    )


def test_the_least_gap_counts_from_any_change_a_slot_starts_included():
    mode = policy(min_gap=timedelta(seconds=120), at_slot_start="plan")
    mode.start_slot(-2.0, BAND)
    mode.observe(at(0), -2.0)
    mode.start_slot(0.0, BAND)  # the plan's mode changes to idle at this slot start
    mode.observe(at(10), -2.0)
    assert mode.current == IDLE  # within 120 s of the slot start's change
    mode.observe(at(130), -2.0)
    assert mode.current == DISCHARGING


def test_least_times_on_and_off():
    mode = policy(min_on=timedelta(minutes=5), min_off=timedelta(minutes=1))
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), 0.0)
    assert mode.observe(at(10), -2.0) == pytest.approx(
        -2.0
    )  # nothing recorded yet: free to start
    assert mode.observe(at(20), 0.0) == pytest.approx(-1.4)  # held on for 5 minutes
    assert mode.observe(at(310), 0.0) == 0.0
    assert mode.observe(at(320), -2.0) == 0.0  # held off for a minute
    assert mode.observe(at(370), -2.0) == pytest.approx(-2.0)


def test_reversing_waits_and_may_have_to_pass_idle():
    mode = policy(min_reversal=timedelta(minutes=5), direct_reversal=False)
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), -2.0)
    assert mode.current == DISCHARGING
    # Asked to charge, the device goes idle first, then waits five minutes from leaving the discharging side.
    assert mode.observe(at(10), 2.0) == 0.0
    assert mode.observe(at(20), 2.0) == 0.0
    assert mode.observe(at(310), 2.0) == pytest.approx(2.0)


def test_the_mode_the_device_reports_wins():
    mode = policy()
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), -2.0)
    assert mode.current == DISCHARGING
    mode.realized(at(5), 0.0)  # the device refused the switch, or stopped by itself
    assert mode.current == IDLE


def test_the_devices_own_limits_make_a_profile_stricter_never_looser():
    profile = switching_profile("v2g-charger")
    stricter = profile.with_device_limits(
        min_on=timedelta(minutes=2),
        min_reversal=timedelta(minutes=1),
        direct_reversal=False,
    )
    assert stricter.min_on == timedelta(minutes=2)
    assert stricter.min_reversal == profile.min_reversal == timedelta(minutes=5)
    assert stricter.direct_reversal is False
    assert (stricter.margin, stricter.min_gap, stricter.deadband) == (
        profile.margin,
        profile.min_gap,
        profile.deadband,
    )
    # A device that states a shorter least time than the profile does not loosen it.
    on_off = switching_profile("on-off")
    assert on_off.with_device_limits(
        min_on=timedelta(minutes=2), min_off=timedelta(minutes=10)
    ).min_on == timedelta(minutes=5)
    assert on_off.with_device_limits(
        min_off=timedelta(minutes=10)
    ).min_off == timedelta(minutes=10)


def test_the_deadband_spares_commands_within_a_mode():
    profile = switching_profile("ev-charger")
    assert profile.needs_command(None, -2.0, "kW")
    assert not profile.needs_command(-2.0, -2.2, "kW")  # 200 W, within one ampere
    assert profile.needs_command(-2.0, -2.3, "kW")
    assert profile.needs_command(-1.4, 0.0, "kW")  # a new mode always goes out
    assert not profile.needs_command(-2000.0, -2200.0, "W")


def test_holding_the_plans_mode_still_follows_the_plan_from_slot_to_slot():
    mode = switching_profile("hold-plan-mode").mode_policy("kW")
    mode.start_slot(-2.0, BAND)
    assert mode.observe(at(0), 0.0) == pytest.approx(-1.4)
    mode.start_slot(0.0, BAND)
    assert mode.current == IDLE
    assert mode.observe(at(300), -3.0) == 0.0


def test_every_profile_makes_a_policy_and_unknown_names_are_listed():
    for profile in SWITCHING_PROFILES.values():
        assert isinstance(profile.mode_policy("W"), ModePolicy)
    with pytest.raises(KeyError, match="ev-charger"):
        switching_profile("ev")
    with pytest.raises(ValueError, match="should be a power"):
        SwitchingProfile(name="wrong", margin="230 Wh")


# Two charging modes, as a charger that switches between one phase and three.
PHASES = [(-5.6, -1.4), (0.0, 0.0), (1.4, 3.7), (4.2, 11.0)]
ONE_PHASE, THREE_PHASES = (1.4, 3.7), (4.2, 11.0)


def test_a_waiting_reversal_passes_idle_even_when_direct_reversal_is_allowed():
    mode = policy(min_reversal=timedelta(minutes=5))  # direct_reversal stays True
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), 3.0)
    assert mode.current == CHARGING
    assert mode.observe(at(10), -4.0) == 0.0  # not straight to discharging
    assert (
        mode.observe(at(200), -4.0) == 0.0
    )  # still within five minutes of leaving the charging side
    assert mode.observe(at(320), -4.0) == pytest.approx(-4.0)


def test_the_v2g_profile_never_reverses_directly():
    profile = switching_profile("v2g-charger")
    assert profile.direct_reversal is False
    mode = profile.mode_policy("kW")
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), 3.0)
    assert mode.observe(at(130), -4.0) == 0.0


def test_a_switch_still_settling_is_not_undone_by_a_late_report():
    mode = policy(settle=timedelta(seconds=30), min_gap=timedelta(seconds=120))
    mode.start_slot(0.0, BAND)
    assert mode.observe(at(0), 3.0) == pytest.approx(3.0)
    mode.realized(
        at(10), power=0.0
    )  # the meter still shows the device idle: it is ramping up
    assert mode.current == CHARGING
    assert mode.observe(at(20), 3.0) == pytest.approx(3.0)


def test_a_refused_switch_returns_to_the_old_mode_and_retries_after_the_gap():
    mode = policy(settle=timedelta(seconds=30), min_gap=timedelta(seconds=120))
    mode.start_slot(0.0, BAND)
    mode.observe(at(0), 3.0)
    mode.realized(
        at(40), power=0.0
    )  # past the settle time, still idle: refused, or slow
    assert mode.current == IDLE
    assert mode.observe(at(50), 3.0) == 0.0  # no new attempt every sample
    assert mode.observe(at(160), 3.0) == pytest.approx(3.0)  # 120 s after the refusal
    assert (mode.switches, mode.retries) == (1, 1)


def test_a_slow_start_is_one_switch_not_many():
    mode = policy(settle=timedelta(seconds=30), min_gap=timedelta(seconds=120))
    mode.start_slot(0.0, BAND)
    for second in range(0, 300, 10):
        mode.observe(at(second), 3.0)
        # The car only starts drawing after 90 s.
        mode.realized(at(second + 5), power=3.0 if second >= 90 else 0.0)
    assert mode.current == CHARGING
    assert mode.switches == 1


def test_a_device_pausing_in_a_powered_mode_stays_in_it_unless_it_says_otherwise():
    mode = policy()
    mode.start_slot(3.0, BAND)
    mode.realized(
        at(0), power=0.0
    )  # a full car draws nothing, but the charger is still in charging mode
    assert mode.current == CHARGING
    mode.realized(at(10), mode=(0.0, 0.0))  # the device reports idle explicitly
    assert mode.current == IDLE


def test_a_switch_the_device_makes_itself_is_followed():
    mode = policy()
    mode.start_slot(0.0, BAND)
    mode.realized(at(0), power=2.0)
    assert mode.current == CHARGING


def test_two_modes_on_one_side_are_two_modes():
    mode = policy()
    mode.start_slot(2.0, PHASES)
    assert mode.current == ONE_PHASE
    assert mode.observe(at(0), 8.0) == pytest.approx(8.0)  # switches to three phases
    assert mode.current == THREE_PHASES
    mode.start_slot(
        2.0, PHASES
    )  # keeping the mode keeps three phases, not the first charging range
    assert mode.current == THREE_PHASES
    mode.realized(at(10), power=2.0)  # the charger fell back to one phase
    assert mode.current == ONE_PHASE


def test_a_new_mode_on_the_same_side_always_needs_a_command():
    coarse = SwitchingProfile(name="coarse", deadband="1 kW")
    # 600 W is within the deadband, but it moves the charger from one phase to three.
    assert coarse.needs_command(3.6, 4.2, "kW", band=PHASES)
    assert not coarse.needs_command(4.2, 4.8, "kW", band=PHASES)
    assert not coarse.needs_command(
        3.6, 4.2, "kW"
    )  # without the band, only a change of side counts


def test_a_running_device_timer_holds_the_mode():
    mode = policy()
    mode.start_slot(0.0, BAND)
    mode.hold_until(at(60))
    assert mode.observe(at(0), 3.0) == 0.0
    assert mode.observe(at(60), 3.0) == pytest.approx(3.0)


def test_a_forced_change_at_a_slot_start_is_counted_and_timed_from_the_next_sample():
    mode = policy(min_reversal=timedelta(minutes=5), min_gap=timedelta(0))
    mode.start_slot(3.0, BAND)
    mode.observe(at(0), 3.0)
    mode.start_slot(0.0, [(-5.6, -1.4), (0.0, 0.0)])  # no charging room left
    assert mode.current == IDLE and mode.slot_start_changes == 1
    assert mode.observe(at(10), -4.0) == 0.0
    # Both clocks start at the slot's first sample, 10 s: discharging may start five minutes after it.
    assert mode.observe(at(305), -4.0) == 0.0
    assert mode.observe(at(310), -4.0) == pytest.approx(-4.0)


def test_bands_given_as_lists_behave_as_tuples():
    mode = policy()
    mode.start_slot(0.0, [[-5.6, -1.4], [0.0, 0.0], [1.4, 5.6]])
    mode.observe(at(0), 3.0)
    mode.start_slot(0.0, [[-5.6, -1.4], [0.0, 0.0], [1.4, 5.6]])
    assert mode.current == CHARGING and isinstance(mode.current, tuple)


def test_a_hold_on_one_transition_leaves_the_others_free():
    mode = policy()
    mode.start_slot(2.0, PHASES)
    mode.hold_until(at(60), to=(0.0, 0.0))  # a timer that blocks stopping
    assert mode.observe(at(0), 8.0) == pytest.approx(8.0)  # three phases is still free
    # Asked to export 0.5 kW, which rounds to idle: stopping waits for the timer.
    assert mode.observe(at(10), -0.5) == pytest.approx(4.2)
    assert mode.observe(at(60), -0.5) == 0.0


def test_a_refused_forced_change_at_a_slot_start_is_followed():
    mode = policy()
    mode.start_slot(3.0, BAND)
    mode.observe(at(0), 3.0)
    mode.start_slot(
        0.0, [(-5.6, -1.4), (0.0, 0.0)]
    )  # no charging room left: forced to idle
    assert mode.current == IDLE
    mode.realized(at(10), power=3.0)  # the device keeps charging
    assert mode.current == CHARGING
    reported = policy()
    reported.start_slot(3.0, BAND)
    reported.observe(at(0), 3.0)
    reported.start_slot(0.0, [(-5.6, -1.4), (0.0, 0.0)])
    reported.realized(at(10), mode=(1.4, 5.6))  # the device reports its charging mode
    assert reported.current == CHARGING
