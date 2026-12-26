"""What a control loop steers devices with: limits from bands, the clip to a grid limit, the failsafe gate and the trigger budget."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from flexmeasures_client.adapters.control import (
    FailsafeGate,
    TriggerBudget,
    band_limits,
    clip_to_site_limit,
    plan_limits,
)
from flexmeasures_client.reaction import ReactionRule, ReactionSchedule
from tests.reaction_curves import rule as rule_for

T0 = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
SLOT = timedelta(minutes=15)
EV = ("0 W", "11 kW")
PV = ("-5 kW", "0 W")
BATTERY = ("-5 kW", "5 kW")


def rule(*band, reference=4.0, react=1.0) -> ReactionRule:
    """A rule whose curve reaches the band; the band is what these functions read of it."""
    return rule_for(band[0][0], *band, reference=reference, react=react)


# band_limits


def test_limits_mode_is_a_ceiling_at_the_setpoint_for_a_consumer():
    assert band_limits(rule((0, 11)), 8, capacity=EV, unit="kW") == (0, 8)
    assert band_limits(rule((0, 11)), 8, capacity=EV, unit="kW", setpoint=6) == (0, 6)


def test_limits_mode_lets_a_producer_produce_all_it_can_unless_curtailed():
    # PV planned at -3 kW may produce all the sun gives, down to its capacity, also beyond a band that ends at its plan.
    assert band_limits(rule((-5, 0)), -3, capacity=PV, unit="kW") == (-5, 0)
    assert band_limits(rule((-3, 0)), -3, capacity=PV, unit="kW") == (-5, 0)
    assert band_limits(None, -3, capacity=PV, unit="kW") == (-5, 0)
    # Also at a plan of zero, as at night.
    assert band_limits(None, 0, capacity=PV, unit="kW") == (-5, 0)
    # Where curtailment is needed, it may produce less, never more.
    assert band_limits(rule((-5, 0)), -3, capacity=PV, unit="kW", curtail=True) == (
        -3,
        0,
    )
    assert band_limits(
        rule((-5, 0)), -3, capacity=PV, unit="kW", setpoint=-1, curtail=True
    ) == (-1, 0)


def test_a_free_producer_is_never_asked_to_run_in_a_hole_of_its_band():
    # A producer with a hole between -5 and -2 kW stays in the range of its setpoint.
    assert band_limits(
        rule((-8, -5), (-2, 0)), -1, capacity=("-8 kW", "0 W"), unit="kW"
    ) == (-2, 0)
    assert band_limits(
        rule((-8, -5), (-2, 0)), -6, capacity=("-8 kW", "0 W"), unit="kW"
    ) == (-8, -5)


def test_a_device_that_also_consumes_is_curtailed_to_its_setpoint_when_producing():
    # A two-way device steered by limits is not a producer: freeing it would discharge it at full power.
    assert band_limits(rule((-5, 5)), -2, capacity=BATTERY, unit="kW") == (-2, 0)


def test_limits_mode_keeps_the_band_floor_a_target_needs():
    # A band that needs at least 3 kW of charging keeps that floor.
    assert band_limits(rule((3, 11)), 8, capacity=EV, unit="kW") == (3, 8)


def test_a_band_with_holes_maps_to_the_one_range_the_setpoint_is_in():
    """Disjoint ranges (operation modes) never become their hull: the device stays in the mode of its setpoint."""
    modes = rule((0, 0), (1.4, 11))
    # Charging: within the charging mode, down to its minimum current, not to zero across the hole.
    assert band_limits(modes, 6, capacity=EV, unit="kW") == (1.4, 6)
    # Idle: the idle mode.
    assert band_limits(modes, 0, capacity=EV, unit="kW") == (0, 0)
    # A setpoint in the hole goes to the nearer edge, here the charging mode's minimum.
    assert band_limits(modes, 1, capacity=EV, unit="kW", setpoint=1) == (1.4, 1.4)
    v2g = rule((-11, -1.4), (0, 0), (1.4, 11))
    assert band_limits(v2g, -5, capacity=("-11 kW", "11 kW"), unit="kW") == (-5, -1.4)


def test_profile_mode_prescribes_the_setpoint():
    assert band_limits(
        rule((0, 11)), 8, capacity=EV, unit="kW", control="profile", setpoint=5
    ) == (5, 5)
    assert band_limits(
        rule((-5, 0)), -3, capacity=PV, unit="kW", control="profile"
    ) == (
        -3,
        -3,
    )


def test_a_point_band_leaves_the_room_to_the_capacity():
    """A slot in which the device does not react has the plan as its band; a device steered by limits may still do less."""
    assert band_limits(rule((8, 8), react=0), 8, capacity=EV, unit="kW") == (0, 8)
    assert band_limits(None, 8, capacity=EV, unit="kW") == (0, 8)
    assert band_limits(
        rule((8, 8), react=0), 8, capacity=EV, unit="kW", control="profile"
    ) == (8, 8)


def test_limits_stay_within_the_capacity():
    assert band_limits(rule((-20, 20)), 15, capacity=EV, unit="kW") == (0, 11)
    # A battery's band within the capacity, both ways.
    assert band_limits(rule((-5, 5)), 2, capacity=BATTERY, unit="kW") == (0, 2)
    assert band_limits(rule((-5, 5)), -2, capacity=BATTERY, unit="kW") == (-2, 0)


def test_band_limits_refuse_bare_numbers_and_unknown_controls():
    with pytest.raises(TypeError):
        band_limits(rule((0, 11)), 8, capacity=(0, 11000), unit="kW")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="control"):
        band_limits(rule((0, 11)), 8, capacity=EV, unit="kW", control="setpoint")  # type: ignore[arg-type]


def test_capacity_is_read_in_the_schedule_unit():
    assert band_limits(rule((0, 11000)), 8000, capacity=EV, unit="W") == (0, 8000)


# plan_limits


def schedule(values, rules=None, start=T0) -> ReactionSchedule:
    return ReactionSchedule(
        start=start, resolution=SLOT, unit="kW", values=list(values), rules=rules
    )


def test_plan_limits_give_one_limit_per_slot_from_now_until_the_end():
    plan = schedule([8, 6, 4], [rule((0, 11))] * 3)
    limits = plan_limits(
        plan,
        start=T0 + timedelta(minutes=5),
        until=T0 + timedelta(hours=1),
        capacity=EV,
    )
    assert [(lim.start, lim.end) for lim in limits] == [
        (T0 + timedelta(minutes=5), T0 + SLOT),
        (T0 + SLOT, T0 + 2 * SLOT),
        (T0 + 2 * SLOT, T0 + 3 * SLOT),
    ]
    assert [lim.bounds("kW") for lim in limits] == [(0, 8), (0, 6), (0, 4)]
    assert {lim.reason for lim in limits} == {"plan"}


def test_plan_limits_stop_where_the_rules_go_stale():
    plan = schedule([8, 6, 4], [rule((0, 11))] * 3)
    limits = plan_limits(
        plan, start=T0, until=T0 + SLOT + timedelta(minutes=5), capacity=EV
    )
    assert limits[-1].end == T0 + SLOT + timedelta(minutes=5)
    assert len(limits) == 2


def test_plan_limits_take_overrides_with_their_reason():
    plan = schedule([8, 6], [rule((0, 11))] * 2)
    limits = plan_limits(
        plan,
        start=T0,
        until=T0 + 2 * SLOT,
        capacity=EV,
        overrides={0: (5.0, "react"), 1: (3.0, "grid-limit")},
    )
    assert [(lim.bounds("kW"), lim.reason) for lim in limits] == [
        ((0, 5), "react"),
        ((0, 3), "grid-limit"),
    ]


# clip_to_site_limit


def test_the_excess_is_taken_in_chain_order_down_to_each_floor_in_turn():
    setpoints = {"pv": -2.0, "ev": 8.0, "battery": 3.0}
    # The PV produces all it can already, so it cannot give way.
    floors = {"pv": [-2.0, -2.0], "ev": [1.4, 0.0], "battery": [0.0, -5.0]}
    order = ["pv", "ev", "battery"]
    # 4 + 9 = 13 against 10: 3 kW too much, all of it from the EV, the first that can give way.
    assert clip_to_site_limit(setpoints, floors, order, 4.0, "10 kW", "kW") == {
        "pv": -2.0,
        "ev": 5.0,
        "battery": 3.0,
    }
    # 9 kW too much: the EV down to its mode's minimum, then the battery takes the rest within its mode.
    clipped = clip_to_site_limit(setpoints, floors, order, 4.0, "4 kW", "kW")
    assert clipped == pytest.approx({"pv": -2.0, "ev": 1.4, "battery": 0.6})
    # 12 kW too much: both to their first floor is not enough, so the EV goes off and the battery discharges.
    clipped = clip_to_site_limit(setpoints, floors, order, 4.0, "1 kW", "kW")
    assert clipped == pytest.approx({"pv": -2.0, "ev": 0.0, "battery": -1.0})


def test_nothing_is_clipped_within_the_limit_and_nothing_is_ever_raised():
    setpoints = {"ev": 3.0}
    assert clip_to_site_limit(setpoints, {"ev": [0.0]}, ["ev"], 4.0, "10 kW", "kW") == {
        "ev": 3.0
    }
    # A floor above the setpoint does not raise it.
    assert clip_to_site_limit(setpoints, {"ev": [5.0]}, ["ev"], 9.0, "10 kW", "kW") == {
        "ev": 3.0
    }


def test_an_export_limit_is_relieved_by_raising_devices_in_chain_order():
    """A limit on feed-in: the excess is taken by raising the devices towards their ceilings, the PV curtailed first, then the battery charging more."""
    setpoints = {"pv": -5.0, "battery": 0.0, "ev": 0.0}
    ceilings = {"pv": [0.0, 0.0], "battery": [5.0, 5.0], "ev": [0.0, 0.0]}
    order = ["battery", "pv", "ev"]
    # A base load of 0.5 kW and 5 kW of PV: 4.5 kW of feed-in against 3 kW allowed.
    clipped = clip_to_site_limit(
        setpoints,
        {},
        order,
        0.5,
        "3 kW",
        "kW",
        direction="production",
        ceilings=ceilings,
    )
    assert clipped == pytest.approx({"pv": -5.0, "battery": 1.5, "ev": 0.0})
    # Within the limit nothing moves, and a limit on production does not lower anything.
    assert (
        clip_to_site_limit(
            setpoints,
            {},
            order,
            3.0,
            "3 kW",
            "kW",
            direction="production",
            ceilings=ceilings,
        )
        == setpoints
    )
    with pytest.raises(ValueError, match="ceilings"):
        clip_to_site_limit(
            setpoints, {}, order, 0.5, "3 kW", "kW", direction="production"
        )
    with pytest.raises(ValueError, match="direction"):
        clip_to_site_limit(setpoints, {}, order, 0.5, "3 kW", "kW", direction="import")  # type: ignore[arg-type]


def test_a_symmetric_limit_is_relieved_on_whichever_side_binds():
    # The PV, steered by limits, cannot be made to produce more, nor the charger to consume more.
    floors = {"pv": [0.0], "ev": [0.0]}
    ceilings = {"pv": [0.0], "ev": [10.0]}
    order = ["pv", "ev"]
    # Importing 12 kW against 8 kW: the EV gives 4 kW.
    assert clip_to_site_limit(
        {"pv": 0.0, "ev": 10.0},
        floors,
        order,
        2.0,
        "8 kW",
        "kW",
        direction="both",
        ceilings=ceilings,
    ) == pytest.approx({"pv": 0.0, "ev": 6.0})
    # Feeding in 9 kW against 8 kW: the PV is curtailed by 1 kW.
    assert clip_to_site_limit(
        {"pv": -10.0, "ev": 0.0},
        floors,
        order,
        1.0,
        "8 kW",
        "kW",
        direction="both",
        ceilings=ceilings,
    ) == pytest.approx({"pv": -9.0, "ev": 0.0})


def test_the_clip_reads_the_limit_as_a_quantity():
    assert clip_to_site_limit(
        {"ev": 8000.0}, {"ev": [0.0]}, ["ev"], 4000.0, "10 kW", "W"
    ) == {"ev": 6000.0}
    with pytest.raises(TypeError):
        clip_to_site_limit({"ev": 8.0}, {"ev": [0.0]}, ["ev"], 4.0, 10, "kW")  # type: ignore[arg-type]


# FailsafeGate


def test_the_failsafe_gate_names_why_rules_cannot_be_followed():
    gate = FailsafeGate(max_age=timedelta(hours=2))
    plan = schedule([8] * 16, [rule((0, 11))] * 16)
    assert gate.reason(T0, None, None) == "no schedule"
    # A schedule without rules is followed as a plan, until it goes stale.
    assert gate.reason(T0, schedule([8] * 16), T0) is None
    assert gate.reason(T0 + timedelta(hours=2), schedule([8] * 16), T0) == "stale plan"
    assert gate.reason(T0 - timedelta(minutes=1), schedule([8] * 16), T0) == (
        "no plan for this slot"
    )
    assert gate.reason(T0 - timedelta(minutes=1), plan, T0) == "no rule for this slot"
    assert gate.reason(T0 + 4 * timedelta(hours=1), plan, T0) == "no rule for this slot"
    assert gate.reason(T0 + timedelta(hours=1), plan, T0) is None
    assert gate.reason(T0 + timedelta(hours=2), plan, T0) == "stale rules"


def test_rules_are_fresh_until_their_age_or_the_schedule_end():
    gate = FailsafeGate(max_age=timedelta(hours=2))
    plan = schedule([8] * 16, [rule((0, 11))] * 16)
    assert gate.fresh_until(plan, T0) == T0 + timedelta(hours=2)
    assert gate.fresh_until(plan, T0 - timedelta(hours=1)) == T0 + timedelta(hours=1)
    short = schedule([8] * 4, [rule((0, 11))] * 4)
    assert gate.fresh_until(short, T0) == T0 + timedelta(hours=1)
    assert gate.fresh_until(schedule([8]), T0) == T0 + SLOT
    assert gate.fresh_until(None, T0) is None
    with pytest.raises(ValueError):
        FailsafeGate(max_age=timedelta(0))


# TriggerBudget


def test_the_budget_holds_a_least_interval_and_a_count_per_period():
    budget = TriggerBudget(
        min_interval=timedelta(minutes=1), budget=3, period=timedelta(minutes=5)
    )
    assert budget.allows(T0)
    budget.spend(T0)
    assert not budget.allows(T0 + timedelta(seconds=59))
    assert budget.allows(T0 + timedelta(minutes=1))
    budget.spend(T0 + timedelta(minutes=1))
    budget.spend(T0 + timedelta(minutes=2))
    assert not budget.allows(T0 + timedelta(minutes=4))
    # The first trigger leaves the period.
    assert budget.allows(T0 + timedelta(minutes=5))


# The schedule's unit


def test_a_schedule_in_another_unit_keeps_its_curve_and_groups_in_step_with_its_values():
    from flexmeasures_client.adapters.control.state import _in_unit
    from flexmeasures_client.reaction import GroupLimit

    group = GroupLimit(
        group="asset:3",
        members=(1, 2),
        reference=5.0,
        low=-1.0,
        high=float("inf"),
        curve=((0.0, 0.0), (2.0, -2.0)),
    )
    schedule = ReactionSchedule(
        start=T0,
        resolution=SLOT,
        unit="kW",
        values=[8.0],
        rules=[
            ReactionRule(
                reference=4.0, curve=[(0.64, 8.0), (8.64, 0.0)], groups=[group]
            )
        ],
    )
    (converted,) = _in_unit(schedule, "W").rules
    assert converted.reference == pytest.approx(4000)
    assert converted.curve == (
        (pytest.approx(640), pytest.approx(8000)),
        (pytest.approx(8640), 0),
    )
    assert converted.band == [(0, pytest.approx(8000))]
    (converted_group,) = converted.groups
    assert converted_group.reference == pytest.approx(5000)
    assert (converted_group.low, converted_group.high) == (
        pytest.approx(-1000),
        float("inf"),
    )
    assert converted_group.curve == (
        (0, 0),
        (pytest.approx(2000), pytest.approx(-2000)),
    )
