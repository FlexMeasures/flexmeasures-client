"""A reaction rule's curve: the setpoint for each deviation, across a device's holes and the site's kinks."""

from __future__ import annotations

import math

import pytest

from flexmeasures_client.reaction import (
    GroupLimit,
    InvalidReactionError,
    ReactionRule,
    convert_reaction_units,
    curve_at,
    group_bounds,
    parse_reaction,
    react,
    unabsorbed,
)

CHARGER_BAND = [[0, 0], [1.4, 7.4], [9, 11]]
CURVE = [
    [-13.5, 11],
    [-11.5, 9],
    [-9.9, 9],
    [-9.9, 7.4],
    [-3.9, 1.4],
    [-2.5, 1.4],
    [-2.5, 0],
]


def _rule(curve=CURVE):
    """A rule as FlexMeasures v1.2.0 serves it: a reference and a curve, with the react share and band it still serves for older clients."""
    entry = {
        "reference": -7.5,
        "react": 1,
        "band": CHARGER_BAND,
        "curve": curve,
    }
    return parse_reaction({"values": [0], "reaction": [entry]})[0]


@pytest.mark.parametrize(
    "residual, expected",
    [
        (5.0, 0),  # import: the charger cannot go below idle
        (-2.4, 0),  # within the limit: it passes
        (-2.6, 1.4),  # just past the room: the first mode, with 1.3 kW of margin
        (-3.9, 1.4),
        (-5.0, 2.5),  # follows the sun within its mode
        (-9.9, 7.4),
        (-10.0, 9),  # 7.4 kW no longer keeps the export within the limit
        (-11.5, 9),
        (-12.5, 10),
        (-20.0, 11),  # flat beyond its end
    ],
)
def test_the_setpoint_follows_the_curve(residual, expected):
    """Linear between breakpoints, a step at a repeated deviation, flat beyond the ends; the export never crosses the 10 kW limit."""
    rule = _rule()
    setpoint = react(rule, 0.0, residual, current=(0.0, 0.0) if expected == 0 else None)
    assert setpoint == pytest.approx(expected)
    if residual < 0 and residual >= -13.5:
        assert -7.5 + residual + setpoint >= -10 - 1e-9


def test_the_curve_is_a_pure_function_of_the_residual():
    """The curve keeps no mode of its own: right past a jump it gives the next mode, whatever range the device is in; hysteresis is the mode policy's."""
    rule = _rule()
    assert react(rule, 0.0, -2.52, current=(0.0, 0.0)) == pytest.approx(1.4)
    assert react(rule, 0.0, -2.48, current=(1.4, 7.4)) == 0
    assert react(rule, 0.0, -2.5, current=(1.4, 7.4)) == 0


def test_with_a_curve_only_what_lies_beyond_its_ends_is_left_over():
    """The band exit: a deviation beyond the curve's first or last point; anything within it the curve answered, including a flat stretch it lets pass."""
    rule = _rule()
    assert unabsorbed(rule, 0.0, -2.6, 1.4) == 0
    # The curve ends below zero, so an import is left over from zero: the idle charger was asked for nothing between its last point and zero.
    assert unabsorbed(rule, 0.0, 3.0, 0.0) == pytest.approx(3.0)
    assert unabsorbed(rule, 0.0, -14.5, 11) == pytest.approx(-1.0)


@pytest.mark.parametrize(
    "curve",
    [
        [[0, 1], [1]],
        [[1, 1], [0, 0]],
        [[0, "a"]],
        [],
        {"deviation": [0], "power": [0]},
    ],
)
def test_a_malformed_curve_is_refused(curve):
    with pytest.raises(InvalidReactionError):
        _rule(curve=curve)


def test_a_curve_alone_derives_the_band_and_whether_the_device_reacts():
    """A server that serves only the curve: the band and whether the device reacts follow from it."""
    rule = parse_reaction(
        {"values": [0], "reaction": [{"reference": -7.5, "curve": CURVE}]}
    )[0]
    assert rule.reacts
    assert rule.band == [(0, 0), (1.4, 7.4), (9, 11)]
    flat = parse_reaction(
        {"values": [3.2], "reaction": [{"reference": 0, "curve": [[0, 3.2]]}]}
    )[0]
    assert not flat.reacts
    assert react(flat, 3.2, -5.0) == 3.2


def test_a_curve_beyond_react_and_band_is_followed_point_by_point():
    """A battery whose slope changes within its band (a soft group limit and a stepped tariff), which no single slope within a band gives."""
    from flexmeasures_client.reaction import curve_slope

    curve = [[-1.0, 1.0], [1.0, -1.0], [3.0, -1.0], [4.0, -2.0]]
    rule = parse_reaction(
        {"values": [0], "reaction": [{"reference": 0, "curve": curve}]}
    )[0]
    assert react(rule, 0.0, 0.5) == pytest.approx(-0.5)
    assert react(rule, 0.0, 2.5) == pytest.approx(-1.0)
    assert react(rule, 0.0, 3.5) == pytest.approx(-1.5)
    assert curve_slope(rule.curve, 2.5) == 0
    assert curve_slope(rule.curve, 3.5) == pytest.approx(-1.0)


def test_units_convert_the_curve_too():
    entry = {
        "reference": -7.5,
        "react": 1,
        "band": CHARGER_BAND,
        "curve": CURVE,
    }
    converted = convert_reaction_units(
        [entry], lambda values: [v * 1000 for v in values]
    )[0]
    assert converted["curve"][0] == pytest.approx([-13500, 11000])
    assert converted["curve"][-1][1] == 0
    # The served react and band, which the rule takes from the curve instead, are left as served.
    assert (converted["react"], converted["band"]) == (1, CHARGER_BAND)


BATTERY_CURVE = [[-7.5, 5], [-2.5, 0]]


@pytest.mark.parametrize(
    "deviation", [-1.0, -2.5, -5.0, -7.4, -7.6, -8.0, -12.0, -16.0]
)
def test_in_series_the_charger_jumps_where_the_battery_band_ends_and_nothing_is_absorbed_twice(
    deviation,
):
    """A battery (no holes, 5 kW) reacts first and the charger with holes after it, each on the residual the devices before it leave.

    Together they absorb exactly the deviation beyond the 2.5 kW room while the battery can; the charger stays idle until the battery is at its band's end,
    and then jumps, keeping the export within the 10 kW limit as far as both can.
    """
    from flexmeasures_client.reaction import curve_at, residuals

    battery = parse_reaction(
        {
            "values": [0],
            "reaction": [
                {
                    "reference": -7.5,
                    "react": 1,
                    "band": [[-5, 5]],
                    "curve": BATTERY_CURVE,
                }
            ],
        }
    )[0]
    charger = _rule()
    plans = {"battery": 0.0, "ev": 0.0}
    setpoints = {"battery": 0.0, "ev": 0.0}
    # Walk the chain as the loop does: each device's residual follows from the moves of the devices before it.
    for _ in range(3):
        r = residuals(deviation, ["battery", "ev"], plans, setpoints, setpoints)
        setpoints["battery"] = react(battery, 0.0, r["battery"])
        r = residuals(deviation, ["battery", "ev"], plans, setpoints, setpoints)
        setpoints["ev"] = curve_at(charger.curve, r["ev"])
    absorbed = setpoints["battery"] + setpoints["ev"]
    beyond_room = max(0.0, -2.5 - deviation)
    if beyond_room <= 5:
        # The battery takes it all; the charger is not asked for the same.
        assert setpoints["battery"] == pytest.approx(beyond_room)
        assert setpoints["ev"] == 0
    else:
        assert setpoints["battery"] == pytest.approx(5)
        assert setpoints["ev"] > 0
        assert absorbed >= beyond_room - 1e-9  # no deviation left beyond the room
    if deviation >= -2.5 - 5 - 11:
        assert -7.5 + deviation + absorbed >= -10 - 1e-9


def test_float_noise_across_a_jump_keeps_the_hole_between_two_modes():
    """A server served a jump with two deviations apart by float noise, and a band derived from it that merged two modes (demo rig, 9 Dec 2026).

    The rule keeps the hole: its band is what the curve reaches, with the jump's deviations made equal.
    """
    (rule,) = parse_reaction(
        {
            "values": [10.89],
            "reaction": [
                {
                    "reference": 1.5,
                    "react": 1.0,
                    "band": [[0.0, 0.0], [1.4, 10.89]],
                    "curve": [
                        [2.61, 10.89],
                        [4.499999999999999, 9.0],
                        [4.5, 7.4],
                        [6.1, 7.4],
                        [12.1, 1.4],
                        [12.1, 0.0],
                    ],
                }
            ],
        }
    )
    assert rule.band == [(0.0, 0.0), (1.4, 7.4), (9.0, 10.89)]
    assert rule.curve[1][0] == rule.curve[2][0]


def test_group_bounds_leave_the_room_the_other_members_do_not_take():
    """A charger behind a 6 kW feeder with a battery, both planned at 4.5 and 0 kW: the feeder's range is 1.5 kW up.

    With the battery at its plan, the charger may go to 6 kW; with the battery charging 1.5 kW, only to its plan;
    with the battery discharging 2 kW, to 8 kW. A member the controller does not know counts at its plan.
    """
    rule = ReactionRule(
        reference=1.5,
        curve=((-6.5, 11.0), (4.5, 0.0)),
        groups=(GroupLimit("asset:12", (3, 4, 5), 4.5, -10.5, 1.5),),
    )
    assert group_bounds(rule, 3, 4.5, {4: 0.0}) == (-6.0, 6.0)
    assert group_bounds(rule, 3, 4.5, {4: 1.5})[1] == pytest.approx(4.5)
    assert group_bounds(rule, 3, 4.5, {4: -2.0})[1] == pytest.approx(8.0)
    assert group_bounds(rule, 3, 4.5, {})[1] == pytest.approx(6.0)
    # Its own departure does not count against itself.
    assert group_bounds(rule, 3, 4.5, {3: 5.0, 4: 0.0})[1] == pytest.approx(6.0)


def test_capping_to_a_group_moves_a_value_out_of_a_hole_within_the_room():
    from flexmeasures_client.reaction import cap_to_bounds

    modes = [(0.0, 0.0), (1.4, 7.4), (9.0, 11.0)]
    assert cap_to_bounds(10.0, -math.inf, 8.0, modes) == pytest.approx(7.4)
    assert cap_to_bounds(10.0, -math.inf, 9.5, modes) == pytest.approx(9.5)
    assert cap_to_bounds(5.0, -math.inf, 1.0, modes) == pytest.approx(0.0)
    assert cap_to_bounds(5.0, -math.inf, 6.0, modes) == pytest.approx(5.0)


def test_groups_are_parsed_and_converted_with_null_sides():
    from flexmeasures_client.reaction import convert_reaction_units, parse_reaction

    served = [
        {
            "reference": 1500.0,
            "curve": [[-6500.0, 11000.0], [4500.0, 0.0]],
            "groups": [
                {
                    "group": {"asset": 12},
                    "members": [{"sensor": 3}, {"sensor": 4}],
                    "reference": 4500.0,
                    "range": [None, 1500.0],
                }
            ],
        }
    ]
    converted = convert_reaction_units(
        served, lambda values: [value / 1000 for value in values]
    )
    (rule,) = parse_reaction({"values": [4.5], "reaction": converted})
    (group,) = rule.groups
    assert group.group == "asset:12"
    assert group.members == (3, 4)
    assert group.reference == pytest.approx(4.5)
    assert group.low == -math.inf
    assert group.high == pytest.approx(1.5)


def test_a_breach_priced_group_gives_way_as_far_as_its_curve_goes():
    """A battery behind a feeder with a breach-priced limit 1 kW above its plan.

    The feeder's curve keeps it at its plan for small deviations, and takes it past its limit only beyond 2 kW more sun,
    where breaching it costs less than the export the connection cannot take: the group's room widens with the curve (which the server keeps within the hard capacity).
    """
    rule = parse_reaction(
        {
            "values": [2.0],
            "reaction": [
                {
                    "reference": -2.0,
                    "curve": [[-9.0, 10.0], [2.0, 0.0]],
                    "groups": [
                        {
                            "group": {"sensor": 5},
                            "members": [{"sensor": 1}],
                            "reference": 2.0,
                            "range": [-102.0, 1.0],
                            "curve": [[-6.0, 4.0], [-2.0, 0.0], [2.0, -2.0]],
                        }
                    ],
                }
            ],
        }
    )[0]
    (group,) = rule.groups
    assert group.group == "sensor:5"
    # Small deviations: the breach-priced range holds.
    assert group_bounds(rule, 1, 2.0, {}, deviation=-1.0)[1] == pytest.approx(3.0)
    # 5 kW more sun: the curve takes the feeder 3 kW up, past its 1 kW range.
    assert group_bounds(rule, 1, 2.0, {}, deviation=-5.0)[1] == pytest.approx(5.0)
    # Without the deviation (a client that does not know it), the range holds as before.
    assert group_bounds(rule, 1, 2.0, {})[1] == pytest.approx(3.0)


def test_group_members_must_be_sensor_references():
    """A group's members are served as sensor references; bare sensor IDs are refused."""
    reaction = {
        "values": [2.0],
        "reaction": [
            {
                "reference": -2.0,
                "curve": [[-9.0, 10.0], [2.0, 0.0]],
                "groups": [
                    {
                        "group": {"asset": 5},
                        "members": [1],
                        "reference": 2.0,
                        "range": [None, 1.0],
                    }
                ],
            }
        ],
    }
    with pytest.raises(InvalidReactionError, match="sensor references"):
        parse_reaction(reaction)


THIRD = 1 / 3


def _three_phase_groups(battery_range=(-8.75, 2.75)):
    """The groups that FlexMeasures serves for a three-phase battery (sensor 1), next to a single-phase charger (sensor 3) on the first phase, with 5.75 kW per phase.

    The battery is planned at 3 kW and the charger at 2 kW, so the first phase is planned at 3 kW and the others at 1 kW.
    """
    battery = {"sensor": 1, "share": 0.3333333333333333}
    return [
        {
            "group": {"sensor": 11},
            "members": [battery, {"sensor": 3}],
            "reference": 3.0,
            "range": list(battery_range),
        },
        *(
            {
                "group": {"sensor": sensor},
                "members": [battery],
                "reference": 1.0,
                "range": [-6.75, 4.75],
            }
            for sensor in (12, 13)
        ),
    ]


def _rule_with_groups(groups, plan):
    (rule,) = parse_reaction(
        {
            "values": [plan],
            "reaction": [
                {
                    "reference": 0.0,
                    "curve": [[-20.0, plan + 20.0], [20.0, plan - 20.0]],
                    "groups": groups,
                }
            ],
        }
    )
    return rule


def test_a_members_share_is_parsed_and_one_that_counts_in_full_has_none():
    rule = _rule_with_groups(_three_phase_groups(), plan=3.0)
    first, second, _ = rule.groups
    assert first.members == (1, 3)
    assert first.shares == pytest.approx((THIRD, 1.0))
    assert first.share(1) == pytest.approx(THIRD)
    assert first.share(3) == 1.0
    # A device that is not a member counts in full, as one without a known sensor does.
    assert first.share(99) == first.share(None) == 1.0
    assert second.shares == pytest.approx((THIRD,))
    # Without shares, a group is what it was.
    group = _three_phase_groups()[0]
    group["members"] = [{"sensor": 1}, {"sensor": 3, "share": 1}]
    assert _rule_with_groups([group], plan=3.0).groups[0].shares == ()


@pytest.mark.parametrize(
    "charger_departure, expected",
    [
        # The charger keeps to its plan: 2.75 kW is left on the first phase, which is 8.25 kW for the battery.
        (0.0, (3 - 20.25, 3 + 8.25)),
        # The charger takes 1 kW more: 5.25 kW is left for the battery.
        (1.0, (3 - 20.25, 3 + 5.25)),
        # The charger stops, 2 kW less: 14.25 kW is left by the first phase, and by the others too.
        (-2.0, (3 - 20.25, 3 + 14.25)),
        # The charger takes 4 kW more, so the first phase is 1.25 kW over: the battery has to give way by three times that.
        (4.0, (3 - 20.25, 3 - 3.75)),
    ],
)
def test_the_room_left_in_a_group_is_divided_by_the_devices_own_share(
    charger_departure, expected
):
    """The battery stays within the tightest of its phases, and moves each phase by a third of its own move."""
    rule = _rule_with_groups(_three_phase_groups(), plan=3.0)
    bounds = group_bounds(rule, 1, 3.0, {3: charger_departure})
    assert bounds == pytest.approx(expected)


@pytest.mark.parametrize(
    "battery_departure, room", [(0.0, 2.75), (3.0, 1.75), (-3.0, 3.75)]
)
def test_other_members_count_for_their_share_whichever_way_they_move(
    battery_departure, room
):
    """A three-phase battery that discharges 3 kW more makes 1 kW of room for the charger on its phase, not 3 kW."""
    rule = _rule_with_groups(_three_phase_groups()[:1], plan=2.0)
    _, high = group_bounds(rule, 3, 2.0, {1: battery_departure})
    assert high == pytest.approx(2.0 + room)
    # At its bound, the charger fills the phase exactly.
    flow = 3.0 + battery_departure * THIRD + (high - 2.0)
    assert flow == pytest.approx(5.75)


def test_members_that_move_in_opposite_directions_count_for_their_own_shares():
    """A device with half its power in the group charges 4 kW more and one with a quarter discharges 6 kW more: together they add 0.5 kW, not take off 2 kW."""
    group = {
        "group": {"asset": 7},
        "members": [
            {"sensor": 1, "share": 0.5},
            {"sensor": 2, "share": 0.25},
            {"sensor": 3, "share": 0.8},
        ],
        "reference": 1.0,
        "range": [-2.0, 2.0],
    }
    rule = _rule_with_groups([group], plan=0.0)
    bounds = group_bounds(rule, 3, 0.0, {1: 4.0, 2: -6.0})
    assert bounds == pytest.approx((-2.5 / 0.8, 1.5 / 0.8))


def test_a_side_without_a_limit_stays_without_one_for_a_device_with_a_share():
    rule = _rule_with_groups(_three_phase_groups((None, 2.75))[:1], plan=3.0)
    assert group_bounds(rule, 1, 3.0, {3: 1.0}) == pytest.approx((-math.inf, 8.25))


def test_a_breach_priced_group_gives_way_in_its_own_flow():
    """The group's curve is in the group's flow, as its range is, so the room it gives is divided by the device's share too."""
    group = {
        "group": {"sensor": 5},
        "members": [{"sensor": 1, "share": 0.5}],
        "reference": 1.0,
        "range": [-10.0, 1.0],
        "curve": [[-6.0, 4.0], [-2.0, 0.0]],
    }
    rule = _rule_with_groups([group], plan=2.0)
    assert group_bounds(rule, 1, 2.0, {}, deviation=-1.0)[1] == pytest.approx(4.0)
    assert group_bounds(rule, 1, 2.0, {}, deviation=-5.0)[1] == pytest.approx(8.0)


def test_shares_stay_as_they_are_when_the_units_are_converted():
    entry = {
        "reference": 0.0,
        "curve": [[0.0, 3.0]],
        "groups": _three_phase_groups(),
    }
    (converted,) = convert_reaction_units(
        [entry], lambda values: [value * 1000 for value in values]
    )
    (rule,) = parse_reaction({"values": [3000.0], "reaction": [converted]})
    assert rule.groups[0].shares == pytest.approx((THIRD, 1.0))
    assert group_bounds(rule, 1, 3000.0, {3: 1000.0})[1] == pytest.approx(8250.0)


@pytest.mark.parametrize("share", [0, -0.5, 1.5, "1/3", True, math.nan])
def test_a_share_that_is_no_number_above_0_and_up_to_1_is_refused(share):
    group = _three_phase_groups()[0]
    group["members"] = [{"sensor": 1, "share": share}, {"sensor": 3}]
    with pytest.raises(InvalidReactionError, match="share of sensor 1"):
        _rule_with_groups([group], plan=3.0)


def test_a_group_needs_a_share_for_each_member_or_none():
    with pytest.raises(InvalidReactionError, match="1 shares for 2 members"):
        GroupLimit("sensor:11", (1, 3), 3.0, shares=(0.5,))


def test_a_curve_wins_over_the_react_and_band_served_next_to_it():
    """FlexMeasures v1.2.0 serves react and band derived from the curve too; the client follows the curve, and takes its band from what the curve reaches."""
    rule = parse_reaction(
        {
            "values": [0],
            "reaction": [
                {
                    "reference": -7.5,
                    "curve": CURVE,
                    "react": 1,
                    "band": [[0, 0], [1.4, 7.4], [9, 11]],
                }
            ],
        }
    )[0]
    assert rule.curve is not None
    assert rule.band == [(0, 0), (1.4, 7.4), (9, 11)]
    # Absorbing one to one within the band would give 1.4; the curve keeps the charger idle until -2.5.
    assert react(rule, 0.0, -2.0, current=(0.0, 0.0)) == 0


def test_a_rule_made_from_a_curve_takes_its_band_and_whether_it_reacts_from_the_curve():
    """A rule as a v1.2.0 server serves it, a reference and a curve, has the ranges the curve reaches as its band, one per operation mode."""
    rule = ReactionRule(
        reference=-4.4, curve=[[-3, 7.4], [3, 1.4], [3.7, 1.4], [3.7, 0]]
    )
    assert rule.curve == ((-3.0, 7.4), (3.0, 1.4), (3.7, 1.4), (3.7, 0.0))
    assert rule.band == [(0.0, 0.0), (1.4, 7.4)]
    assert rule.reacts
    assert rule.react_to(p=4.4, residual=2.0) == pytest.approx(2.4)
    assert rule.react_to(p=4.4, residual=4.0) == 0.0
    # A flat curve follows the plan.
    assert not ReactionRule(reference=0.0, curve=[[-1, 2.0], [1, 2.0]]).reacts


@pytest.mark.parametrize("curve", [[], [[1, 2.0], [0, 1.0]]])
def test_a_rule_refuses_a_curve_without_points_or_with_descending_deviations(curve):
    with pytest.raises(InvalidReactionError, match="ReactionRule.curve"):
        ReactionRule(reference=0.0, curve=curve)


def test_what_the_setpoint_falls_short_of_the_curve_is_left_over_in_the_residuals_direction():
    """A setpoint held short of the curve's value (by the mode policy, or what the device can do now) leaves the difference for the exit gate, and an overshoot leaves nothing."""
    rule = ReactionRule(reference=0.0, curve=[(-5.4, 7.4), (0.6, 1.4), (0.6, 0.0)])
    # 3 kW of extra sun asks 5 kW; a car that takes 3.7 kW leaves 1.3 kW of export.
    assert unabsorbed(rule, p=2.0, residual=-3.0, setpoint=3.7) == pytest.approx(-1.3)
    assert unabsorbed(rule, p=2.0, residual=-3.0, setpoint=5.0) == pytest.approx(0.0)
    # Moving further than asked, in the residual's direction, leaves nothing over.
    assert unabsorbed(rule, p=2.0, residual=-3.0, setpoint=6.0) == 0.0
    # Beyond the curve's ends, and held short of its value too.
    assert unabsorbed(rule, p=2.0, residual=-7.0, setpoint=6.4) == pytest.approx(-2.6)


def test_at_a_jump_at_exactly_zero_deviation_the_device_keeps_its_plan_in_either_sign_convention():
    """A jump at zero deviation has no side of zero, so the setpoint nearest the plan applies, as FlexMeasures evaluates it, whichever of the jump's points comes first."""
    # A charger planned in its first mode, with the jump between idle and that mode at zero deviation.
    consumption_positive = ReactionRule(
        reference=0.0, curve=[(-3.0, 7.4), (0.0, 1.4), (0.0, 0.0), (5.0, 0.0)]
    )
    # The same curve served production-positive: both axes negated and the points reversed, so the jump's points come in the other order.
    production_positive = ReactionRule(
        reference=0.0, curve=[(-5.0, -0.0), (0.0, -0.0), (0.0, -1.4), (3.0, -7.4)]
    )
    assert react(consumption_positive, 1.4, 0.0) == pytest.approx(1.4)
    assert react(production_positive, -1.4, 0.0) == pytest.approx(-1.4)
    # Planned idle, it stays idle.
    assert react(consumption_positive, 0.0, 0.0, current=(0.0, 0.0)) == 0.0
    assert react(production_positive, 0.0, 0.0, current=(0.0, 0.0)) == 0.0
    # Off zero, the side of zero deviation still decides.
    assert react(production_positive, -1.4, 0.01) == pytest.approx(
        -1.4 - 6.0 * 0.01 / 3.0
    )
    assert react(production_positive, -1.4, -0.01) == 0.0


def test_a_curve_on_one_side_of_zero_leaves_over_only_what_lies_beyond_zero_on_the_other_side():
    """Where both ends of the curve lie on one side of zero deviation, a deviation to the other side is left over from zero, not from the far end."""
    # Lets imports pass up to 5.5 kW, then absorbs them; cannot take up a production surprise.
    rule = ReactionRule(reference=0.0, curve=[(5.5, 0.0), (10.5, -5.0)])
    assert unabsorbed(rule, 0.0, -0.25, 0.0) == pytest.approx(-0.25)
    assert unabsorbed(rule, 0.0, 0.25, 0.0) == 0.0
    assert unabsorbed(rule, 0.0, 12.0, -5.0) == pytest.approx(1.5)


def test_a_device_that_does_not_react_leaves_over_the_whole_residual_wherever_its_single_point_lies():
    """FlexMeasures serves a flat curve as a single point, at a deviation of its own choosing; a device that does not react absorbs nothing, in either direction."""
    for deviation in (0.0, 1014.8, -1014.8):
        rule = ReactionRule(reference=0.0, curve=[(deviation, 7.4)])
        assert unabsorbed(rule, 7.4, -0.03, 7.4) == pytest.approx(-0.03)
        assert unabsorbed(rule, 7.4, 0.03, 7.4) == pytest.approx(0.03)


@pytest.mark.parametrize("noise", [-1e-14, 0, 1e-14])
@pytest.mark.parametrize(
    "jump, expected",
    [
        (-9.9, 7.4),  # inside the curve
        (-2.5, 0),  # at its end
        (2.5, 0),  # at its start, coming from above zero
    ],
)
def test_a_rounding_error_does_not_decide_the_side_of_a_jump(jump, expected, noise):
    """A device earlier in the chain may move just enough to keep the residual right at a jump, over a whole range of loads: a solar panel curtailed at the site's capacity, say."""
    curve = [(-d, s) for d, s in CURVE[::-1]] if jump > 0 else CURVE
    assert curve_at(curve, jump + noise) == expected
