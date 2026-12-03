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
