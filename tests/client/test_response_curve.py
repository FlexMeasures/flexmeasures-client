"""A reaction rule's curve: the setpoint for each deviation, across a device's holes and the site's kinks."""

from __future__ import annotations

import math

import pytest

from flexmeasures_client.reaction import (
    InvalidReactionError,
    ReactionRule,
    convert_reaction_units,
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


def _rule(curve=CURVE, headroom=(-1.1, 7.5)):
    """A rule as a server from before the curve serves it, with a curve next to it where given (an older spike server served both)."""
    entry = {
        "reference": -7.5,
        "react": 1,
        "band": CHARGER_BAND,
        "headroom": list(headroom),
    }
    if curve is not None:
        entry["curve"] = curve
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


def test_without_a_curve_the_old_rule_applies():
    """A rule served without a curve (an older server) keeps clip(p - react * excess, band)."""
    rule = _rule(curve=None)
    assert rule.curve is None
    # Excess 0.5 beyond the shrunk headroom lands in the hole, and is rounded to the current, idle side.
    assert react(rule, 0.0, -1.6, current=(0.0, 0.0)) == 0


def test_with_a_curve_only_what_lies_beyond_its_ends_is_left_over():
    """The band exit: a deviation beyond the curve's first or last point; anything within it the curve answered, including a flat stretch it lets pass."""
    rule = _rule()
    assert unabsorbed(rule, 0.0, -2.6, 1.4) == 0
    assert unabsorbed(rule, 0.0, 3.0, 0.0) == pytest.approx(3.0 - -2.5)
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


def test_a_curve_alone_derives_react_and_band():
    """A server that serves only the curve: react and band follow from it."""
    rule = parse_reaction(
        {"values": [0], "reaction": [{"reference": -7.5, "curve": CURVE}]}
    )[0]
    assert rule.react == 1
    assert rule.band == [(0, 0), (1.4, 7.4), (9, 11)]
    flat = parse_reaction(
        {"values": [3.2], "reaction": [{"reference": 0, "curve": [[0, 3.2]]}]}
    )[0]
    assert flat.react == 0
    assert react(flat, 3.2, -5.0) == 3.2


def test_a_curve_beyond_react_band_and_headroom_is_followed_point_by_point():
    """A battery whose slope changes within its band (a soft group limit and a stepped tariff): no react share, band and headroom give this."""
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
        "headroom": [-1.1, 7.5],
        "curve": CURVE,
    }
    converted = convert_reaction_units(
        [entry], lambda values: [v * 1000 for v in values]
    )[0]
    assert converted["curve"][0] == pytest.approx([-13500, 11000])
    assert converted["curve"][-1][1] == 0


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
                    "headroom": [-2.5, 7.5],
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
    from flexmeasures_client.reaction import GroupLimit, ReactionRule, group_bounds

    rule = ReactionRule(
        reference=1.5,
        react=1.0,
        band=[(0.0, 11.0)],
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


def test_a_rule_as_v1_2_0rc3_serves_it_is_followed_by_react_and_band():
    """FlexMeasures v1.2.0rc3 serves reference, react and band, without a curve, groups or headroom: the device absorbs the deviation one to one, within its band."""
    rule = parse_reaction(
        {
            "values": [3.0],
            "reaction": [{"reference": -2.0, "react": 1, "band": [[0, 0], [1.4, 7.4]]}],
        }
    )[0]
    assert rule.curve is None and rule.groups == () and rule.headroom == (0.0, 0.0)
    assert react(rule, 3.0, -1.5) == pytest.approx(4.5)
    # Beyond the band, the device stops at idle, the band's nearest point, and leaves the rest.
    assert react(rule, 3.0, 10.0) == 0
    assert unabsorbed(rule, 3.0, 10.0, 0.0) == pytest.approx(10.0 - 3.0)
    converted = convert_reaction_units(
        [{"reference": -2.0, "react": 1, "band": [[0, 0], [1.4, 7.4]]}],
        lambda values: [1000 * value for value in values],
    )
    assert converted[0]["band"] == [[0, 0], [1400, 7400]]
    assert "curve" not in converted[0] and "groups" not in converted[0]


def test_a_curve_wins_over_the_react_and_band_served_next_to_it():
    """A server with curves serves react and band derived from the curve too; the client follows the curve, and takes its band from what the curve reaches."""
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
    # The old rule would give clip(0 + 3.0, band) = 1.4; the curve keeps the charger idle until -2.5.
    assert react(rule, 0.0, -2.0, current=(0.0, 0.0)) == 0


def test_a_rule_made_from_a_curve_takes_its_band_and_react_from_the_curve():
    """A rule as a v1.2.0 server serves it, a reference and a curve, has the ranges the curve reaches as its band, one per operation mode."""
    rule = ReactionRule.from_curve(
        reference=-4.4, curve=[[-3, 7.4], [3, 1.4], [3.7, 1.4], [3.7, 0]]
    )
    assert rule.band == [(0.0, 0.0), (1.4, 7.4)]
    assert rule.react == 1.0
    assert rule.react_to(p=4.4, residual=2.0) == pytest.approx(2.4)
    assert rule.react_to(p=4.4, residual=4.0) == 0.0
    # A flat curve follows the plan.
    assert (
        ReactionRule.from_curve(reference=0.0, curve=[[-1, 2.0], [1, 2.0]]).react == 0.0
    )
