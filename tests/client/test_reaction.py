"""Tests for parsing reaction rules and evaluating them, without a server."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from flexmeasures_client.reaction import (
    InvalidReactionError,
    ModePolicy,
    ReactionRule,
    ReactionSchedule,
    clip_to_band,
    convert_reaction_units,
    parse_reaction,
    react,
    residuals,
    unabsorbed,
)

MODES_BAND = [(-0.0074, -0.0014), (0.0, 0.0), (0.0014, 0.0074)]


def one_to_one(p: float, band: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """The curve of a device that absorbs a deviation one to one from its plan ``p``, within its band.

    Across a hole, it jumps to the next mode's edge at the deviation where it leaves a mode, and stays there until the line reaches that mode.
    """
    points: list[tuple[float, float]] = []
    for low, high in sorted(band, reverse=True):
        if points:
            points.append((points[-1][0], high))
        points.append((p - high, high))
        points.append((p - low, low))
    return points


def make_schedule(values, reaction=None, **overrides) -> dict:
    schedule = {
        "values": values,
        "start": "2026-11-30T00:00:00+01:00",
        "duration": "PT1H",
        "unit": "MW",
    }
    if reaction is not None:
        schedule["reaction"] = reaction
    return schedule | overrides


def test_parse_reaction_absent_is_none():
    assert parse_reaction(make_schedule([1.0, 2.0])) is None


def test_parse_reaction_one_rule_per_value():
    rules = parse_reaction(
        make_schedule(
            [1.0, 2.0],
            [
                {"reference": 0.4, "curve": [[-5.4, 7.4], [9.4, -7.4]]},
                {"reference": 0, "curve": [[0, 2]]},
            ],
        )
    )
    assert rules == [
        ReactionRule(reference=0.4, curve=[(-5.4, 7.4), (9.4, -7.4)]),
        ReactionRule(reference=0.0, curve=[(0.0, 2.0)]),
    ]
    assert all(isinstance(rule.reference, float) for rule in rules)
    assert [rule.band for rule in rules] == [[(-7.4, 7.4)], [(2.0, 2.0)]]
    assert [rule.reacts for rule in rules] == [True, False]


def test_parse_reaction_length_mismatch_rejected():
    schedule = make_schedule([1.0, 2.0], [{"reference": 0, "curve": [[0, 1.0]]}])
    with pytest.raises(InvalidReactionError, match="1 entries for 2 values"):
        parse_reaction(schedule)
    with pytest.raises(ValueError):
        ReactionSchedule.from_schedule(schedule)


@pytest.mark.parametrize(
    ("reaction", "match"),
    [
        ("not a list", "to be a list"),
        ([42], "should be an object"),
        ([{"curve": [[0, 1]]}], "misses reference"),
        ([{"reference": "0", "curve": [[0, 1]]}], "reference"),
        ([{"reference": 0, "curve": [[1, 2, 3]]}], "pair"),
        ([{"reference": 0, "curve": [[1, 0], [0, 1]]}], "ascending deviations"),
        ([{"reference": 0, "curve": [["1", 2]]}], "deviation"),
    ],
)
def test_parse_reaction_rejects_malformed_entries(reaction, match):
    with pytest.raises(InvalidReactionError, match=match):
        parse_reaction(make_schedule([1.0], reaction))


@pytest.mark.parametrize("curve", [None, "absent"])
def test_parse_reaction_refuses_an_entry_without_a_curve(curve):
    """A rule as FlexMeasures v1.2.0rc3 and earlier served it, a react share and a band without a curve, is refused."""
    entry = {"reference": 0.4, "react": 1, "band": [[-7.4, 7.4]]}
    if curve is None:
        entry["curve"] = None
    with pytest.raises(
        InvalidReactionError,
        match="entry 0 misses its curve; FlexMeasures serves one from v1.2.0 on",
    ):
        parse_reaction(make_schedule([1.0], [entry]))


@pytest.mark.parametrize("sign_convention", [None, "consumption-positive"])
def test_parse_reaction_reads_a_consumption_positive_response(sign_convention):
    """A response that states consumption positive, or states nothing (a server before v1.2.0), is read as it is."""
    overrides = {} if sign_convention is None else {"sign-convention": sign_convention}
    rules = parse_reaction(
        make_schedule([2.0], [{"reference": 0.4, "curve": [[0, 2]]}], **overrides)
    )
    assert rules == [ReactionRule(reference=0.4, curve=[(0.0, 2.0)])]


@pytest.mark.parametrize("sign_convention", ["production-positive", "wysiwyg", 1])
def test_parse_reaction_refuses_another_sign_convention(sign_convention):
    """The rules assume consumption positive, so a response in another sign convention is refused rather than misread."""
    schedule = make_schedule(
        [2.0],
        [{"reference": 0.4, "curve": [[0, 2]]}],
        **{"sign-convention": sign_convention},
    )
    with pytest.raises(InvalidReactionError, match="sign-convention"):
        parse_reaction(schedule)


def test_a_schedule_without_reaction_is_not_refused_for_its_sign_convention():
    """Without reaction rules there is nothing to misread."""
    schedule = make_schedule([2.0], **{"sign-convention": "production-positive"})
    assert parse_reaction(schedule) is None


def test_parse_reaction_ignores_a_served_react_band_and_headroom():
    """FlexMeasures v1.2.0 still serves a react share and a band derived from the curve, for older clients; the rule follows the curve alone."""
    curve = [[-5.4, 7.4], [9.4, -7.4]]
    (rule,) = parse_reaction(
        make_schedule(
            [2.0],
            [
                {
                    "reference": 0.4,
                    "curve": curve,
                    "react": 0,
                    "band": [[-100, 100]],
                    "headroom": [None, 5],
                }
            ],
        )
    )
    assert rule == ReactionRule(reference=0.4, curve=curve)
    assert rule.band == [(-7.4, 7.4)] and rule.reacts
    assert react(rule, 2.0, 1.0) == pytest.approx(1.0)
    assert react(rule, 2.0, 20.0) == -7.4


def test_parse_reaction_refuses_a_plan_outside_its_band():
    rules = [
        {"reference": 0.4, "curve": one_to_one(4.4, [(1.4, 7.4)])},
        {"reference": 0.4, "curve": one_to_one(2.0, THREE_MODES)},
    ]
    with pytest.raises(
        InvalidReactionError, match="entry 0: the plan value 0.8 lies outside its band"
    ):
        parse_reaction(make_schedule([0.8, 2.0], rules, unit="kW"))
    with pytest.raises(
        InvalidReactionError, match="entry 1: the plan value 0.7 lies outside"
    ):
        parse_reaction(make_schedule([2.0, 0.7], rules, unit="kW"))
    # A plan with a flat curve must lie in its band too, as the rule rests on the plan being feasible.
    rules[0]["curve"] = [[0, 1.4]]
    with pytest.raises(InvalidReactionError, match="entry 0"):
        parse_reaction(make_schedule([0.8, 2.0], rules, unit="kW"))


@pytest.mark.parametrize(
    ("unit", "just_outside", "too_far"),
    [
        ("kW", 0.0004, 0.0006),
        ("W", 0.4, 0.6),
        ("MW", 4e-7, 6e-7),
        ("%", 0.0004, 0.0006),
    ],
)
def test_parse_reaction_allows_half_a_watt_of_rounding(unit, just_outside, too_far):
    rules = [{"reference": 0.0, "curve": [[-1.0, 2.0], [0.0, 1.0]]}]
    (rule,) = parse_reaction(make_schedule([1.0 - just_outside], rules, unit=unit))
    assert rule.band == [(1.0, 2.0)]
    (rule,) = parse_reaction(make_schedule([2.0 + just_outside], rules, unit=unit))
    with pytest.raises(InvalidReactionError, match="lies outside its band"):
        parse_reaction(make_schedule([1.0 - too_far], rules, unit=unit))
    with pytest.raises(InvalidReactionError, match="lies outside its band"):
        parse_reaction(make_schedule([2.0 + too_far], rules, unit=unit))


def test_reaction_schedule_without_reaction_follows_the_plan():
    schedule = ReactionSchedule.from_schedule(
        make_schedule([1.0, 2.0, 3.0, 4.0], duration="PT1H", sensor=8)
    )
    assert schedule.rules is None
    assert not schedule.has_rules
    assert schedule.sensor == 8
    assert schedule.resolution == timedelta(minutes=15)
    assert schedule.start == datetime(2026, 11, 29, 23, tzinfo=timezone.utc)
    assert len(schedule) == 4
    assert [rule for _, _, rule in schedule] == [None] * 4
    at = datetime(2026, 11, 30, 0, 20, tzinfo=timezone(timedelta(hours=1)))
    assert schedule.slot(at) == 1
    assert schedule.react_at(at, residual=5.0) == 2.0


def test_reaction_schedule_with_rules():
    schedule = ReactionSchedule.from_schedule(
        make_schedule(
            [1.0, 2.0],
            [
                {"reference": 0.4, "curve": one_to_one(1.0, [(0, 3)])},
                {"reference": 0.4, "curve": [[0, 2.0]]},
            ],
        )
    )
    assert schedule.has_rules
    assert schedule.resolution == timedelta(minutes=30)
    assert schedule.end == schedule.start + timedelta(hours=1)
    first_slot = schedule.start + timedelta(minutes=10)
    second_slot = schedule.start + timedelta(minutes=40)
    assert schedule.react_at(first_slot, residual=0.5) == 0.5
    assert schedule.react_at(second_slot, residual=0.5) == 2.0
    with pytest.raises(IndexError):
        schedule.slot(schedule.end)
    with pytest.raises(ValueError, match="timezone-aware"):
        schedule.slot(datetime(2026, 11, 30))
    slots = list(schedule)
    assert slots[1] == (second_slot - timedelta(minutes=10), 2.0, schedule.rules[1])


def test_reaction_schedule_empty_values():
    schedule = ReactionSchedule.from_schedule(make_schedule([], []))
    assert schedule.rules == []
    assert len(schedule) == 0
    assert schedule.resolution == timedelta(hours=1)


@pytest.mark.parametrize("band", [[(0.0, 7.4)], MODES_BAND, [(-7.4, -1.4), (1.4, 7.4)]])
@pytest.mark.parametrize("p", [-0.0074, -0.002, 0.0, 0.0014, 0.003, 0.0074])
def test_zero_residual_returns_the_plan(band, p):
    if any(low <= p <= high for low, high in band):
        rule = ReactionRule(reference=0.0, curve=one_to_one(p, band))
        assert react(rule, p, 0.0) == pytest.approx(p)
        assert rule.react_to(p, 0.0) == pytest.approx(p)


def test_a_flat_curve_returns_the_plan_whatever_the_residual():
    rule = ReactionRule(reference=0.0, curve=[(-1.0, 1.5), (1.0, 1.5)])
    assert not rule.reacts
    for residual in (-10.0, -1.0, 0.0, 1.0, 10.0):
        assert react(rule, 1.5, residual) == 1.5
    # Even a plan outside the band is returned as is, since a device that does not react follows its plan.
    assert react(rule, 5.0, 1.0) == 5.0


def test_a_one_to_one_curve_absorbs_the_residual():
    rule = ReactionRule(reference=0.0, curve=one_to_one(3.0, [(0.0, 7.4)]))
    assert react(rule, 3.0, 0.5) == 2.5
    assert react(rule, 3.0, -0.5) == 3.5


def test_clipping_to_band_edges():
    rule = ReactionRule(reference=0.0, curve=one_to_one(3.0, [(0.0, 7.4)]))
    assert react(rule, 3.0, 10.0) == 0.0
    assert react(rule, 3.0, -10.0) == 7.4
    assert react(rule, 3.0, -4.4) == 7.4


def test_null_curve_points_are_rejected():
    """A device's power capacity always bounds its curve, so a null is a contract violation, not an open end."""
    schedule = {
        "values": [1.0],
        "reaction": [{"reference": 0.0, "curve": [[None, 7.4]]}],
    }
    with pytest.raises(InvalidReactionError, match="Expected a number"):
        parse_reaction(schedule)


@pytest.mark.parametrize(
    "entry",
    [
        {"reference": 0.0, "curve": [[0.0, float("inf")]]},
        {"reference": 0.0, "curve": [[float("-inf"), 7.4]]},
        {"reference": float("nan"), "curve": [[0.0, 7.4]]},
        {"reference": float("inf"), "curve": [[0.0, 7.4]]},
    ],
)
def test_non_finite_numbers_are_rejected(entry):
    """Python's json, and so aiohttp, reads NaN and Infinity; the contract has finite numbers only.

    A NaN reference would otherwise make every residual NaN, and the rule fail at meter speed instead of at parsing.
    """
    schedule = {"values": [1.0], "reaction": [entry]}
    with pytest.raises(InvalidReactionError, match="finite number"):
        parse_reaction(schedule)


def test_a_value_in_a_hole_is_never_returned():
    p = 0.003
    rule = ReactionRule(reference=0.0, curve=one_to_one(p, MODES_BAND))
    assert rule.band == MODES_BAND
    for step in range(-2000, 2001):
        residual = step / 100_000
        setpoint = react(rule, p, residual)
        assert rule.contains(setpoint), (residual, setpoint)
        continuous = p - residual
        if rule.contains(continuous):
            assert setpoint == pytest.approx(continuous)


def test_hole_resolves_to_the_edge_on_the_side_of_the_current_mode():
    charging, discharging = (0.0014, 0.0074), (-0.0074, -0.0014)
    # A device charging between 0.0014 and 0.0074: a raw value in the hole below rounds up to 0.0014, nearer to 0 or not.
    assert clip_to_band(0.0005, MODES_BAND, current=charging) == 0.0014
    assert clip_to_band(0.0009, MODES_BAND, current=charging) == 0.0014
    # A raw value in the next hole down rounds to that hole's upper edge, idle.
    assert clip_to_band(-0.0005, MODES_BAND, current=charging) == 0.0
    # Past the outermost edges, the outermost edge.
    assert clip_to_band(-0.097, MODES_BAND, current=charging) == -0.0074
    assert clip_to_band(0.103, MODES_BAND, current=charging) == 0.0074
    # From the discharging side the same holes round the other way.
    assert clip_to_band(-0.0005, MODES_BAND, current=discharging) == -0.0014
    assert clip_to_band(0.0005, MODES_BAND, current=discharging) == 0.0


def test_the_documented_operation_modes_examples():
    band = [(-7.4, -1.4), (0.0, 0.0), (1.4, 7.4)]
    assert clip_to_band(0.8, band, current=(1.4, 7.4)) == 1.4
    assert clip_to_band(0.6, band, current=(1.4, 7.4)) == 1.4
    # The edge of that hole on the charging side.
    assert clip_to_band(-0.5, band, current=(1.4, 7.4)) == 0.0
    assert clip_to_band(0.8, band, current=(0.0, 0.0)) == 0.0
    assert clip_to_band(-0.5, band, current=(-7.4, -1.4)) == -1.4
    # The charger of the scheduling guide, planned at 4.4 kW: its curve jumps from its lowest charging power to idle.
    rule = ReactionRule(
        reference=-4.4, curve=[[-3, 7.4], [3, 1.4], [3.7, 1.4], [3.7, 0]]
    )
    assert rule.band == [(0.0, 0.0), (1.4, 7.4)] and rule.reacts
    assert rule.react_to(p=4.4, residual=0.0) == pytest.approx(4.4)
    assert rule.react_to(p=4.4, residual=2.0) == pytest.approx(2.4)
    assert rule.react_to(p=4.4, residual=3.5) == 1.4
    assert rule.react_to(p=4.4, residual=4.0) == 0.0


def test_a_value_inside_another_range_passes_the_pure_function():
    band = [(-7.4, -1.4), (0.0, 0.0), (1.4, 7.4)]
    assert clip_to_band(-2.0, band, current=(1.4, 7.4)) == -2.0
    rule = ReactionRule(0.0, one_to_one(2.0, band))
    assert react(rule, 2.0, 4.0, current=(1.4, 7.4)) == pytest.approx(-2.0)


def test_without_a_current_range_the_nearest_edge_wins_and_ties_go_towards_the_plan():
    band = [(0.0, 0.0), (0.0014, 0.0074)]
    assert clip_to_band(0.0005, band) == 0.0
    assert clip_to_band(0.0009, band) == 0.0014
    # 0.0007 is equally far from 0 and from 0.0014.
    assert clip_to_band(0.0007, band, towards=0.003) == 0.0014
    assert clip_to_band(0.0007, band, towards=0.0) == 0.0
    assert clip_to_band(0.0007, band) == 0.0
    assert clip_to_band(0.0007, band, towards=0.0007) == 0.0
    assert clip_to_band(0.0, [(-5.0, -1.0), (1.0, 5.0)], towards=2.0) == 1.0
    assert clip_to_band(0.0, [(-5.0, -1.0), (1.0, 5.0)], towards=-2.0) == -1.0


def test_clip_to_band_ignores_range_order():
    band = [(1.4, 7.4), (0.0, 0.0), (-7.4, -1.4)]
    assert clip_to_band(0.0005, band, towards=3.0) == 0.0
    assert clip_to_band(0.0005, band, current=(1.4, 7.4)) == 1.4
    assert clip_to_band(100.0, band) == 7.4
    assert clip_to_band(3.0, band) == 3.0


def test_a_current_range_the_band_lacks_falls_back_to_the_nearest_edge():
    """A caller's stale mode, say from the previous slot, leaves no edge on its side: the nearest edge, instead of an error."""
    assert clip_to_band(11.0, [(2.0, 10.0)], current=(12.0, 15.0)) == 10.0
    assert clip_to_band(-1.0, [(2.0, 10.0)], current=(-5.0, -3.0)) == 2.0


def test_empty_band_leaves_the_value():
    assert clip_to_band(5.0, []) == 5.0


def test_residuals_walk_the_chain():
    plans = {"battery": -2.0, "charger": 7.4, "pv": -3.0, "heat pump": 1.0}
    realized = {"battery": -1.5, "charger": 7.4, "pv": -2.0, "heat pump": 0.0}
    surprise = 0.8
    # The heat pump does not react this slot, so it sits outside the chain and its deviation is handed to everyone.
    chain = ["battery", "charger", "pv"]
    result = residuals(surprise, chain, plans, realized)
    assert list(result) == chain
    outside = realized["heat pump"] - plans["heat pump"]
    assert result["battery"] == pytest.approx(surprise + outside)
    assert result["charger"] == pytest.approx(surprise + outside + 0.5)
    assert result["pv"] == pytest.approx(surprise + outside + 0.5 + 0.0)


def test_a_deviation_beyond_the_setpoint_goes_to_every_other_device_in_the_chain():
    """A curtailed PV, last in the chain, gets 1 kW less sun than its setpoint allows (-2 kW realized against -3 kW commanded).

    That shortfall is not the PV's reaction, so the battery before it is handed it too, while the PV is not handed its own shortfall.
    A move the PV was commanded stays its reaction, which the battery before it is not handed.
    Without setpoints, the PV's whole deviation from its plan counts as its reaction, as before.
    """
    plans = {"battery": 0.0, "pv": -3.0}
    realized = {"battery": 0.0, "pv": -2.0}
    chain = ["battery", "pv"]
    assert residuals(0.0, chain, plans, realized, setpoints={"pv": -3.0}) == (
        pytest.approx({"battery": 1.0, "pv": 0.0})
    )
    assert residuals(0.0, chain, plans, realized) == pytest.approx(
        {"battery": 0.0, "pv": 0.0}
    )
    # Commanded to curtail to -2 kW and realizing it: a reaction, not handed to the battery before it.
    assert residuals(0.0, chain, plans, realized, setpoints={"pv": -2.0}) == (
        pytest.approx({"battery": 0.0, "pv": 0.0})
    )
    # The battery, first, falls 0.5 kW short of its setpoint: the PV after it is handed that once, as before.
    realized = {"battery": 0.5, "pv": -3.0}
    setpoints = {"battery": 1.0, "pv": -3.0}
    assert residuals(0.0, chain, plans, realized, setpoints=setpoints) == (
        pytest.approx({"battery": 0.0, "pv": 0.5})
    )


@pytest.mark.parametrize("chain", [["battery", "pv"], ["pv"]], ids=["chain", "alone"])
def test_a_shortfall_beyond_the_setpoint_settles_without_swinging(chain):
    """A PV planned at -3 kW gets only 2 kW of sun, sample after sample, with the house as forecast.

    With a battery before it, the battery covers the 1 kW shortfall and the PV keeps its setpoint: no swing between the two.
    Alone, the PV keeps its setpoint too, rather than raising its cap to chase sun it does not get.
    Each sample, every device reacts to the setpoints and realized powers of the sample before.
    """
    rules = {
        "battery": ReactionRule(reference=0.0, curve=one_to_one(0.0, [(-5.0, 5.0)])),
        "pv": ReactionRule(reference=0.0, curve=one_to_one(-3.0, [(-5.0, 0.0)])),
    }
    plans = {"battery": 0.0, "pv": -3.0}
    plans = {device: plans[device] for device in chain}
    setpoints = dict(plans)
    realized = dict(plans)
    history = []
    for _ in range(8):
        given = residuals(0.0, chain, plans, realized, setpoints=setpoints)
        setpoints = {
            device: react(rules[device], plans[device], given[device])
            for device in chain
        }
        realized = {
            device: (
                max(setpoints[device], -2.0) if device == "pv" else setpoints[device]
            )
            for device in chain
        }
        history.append(tuple(setpoints[device] for device in chain))
    expected = (-1.0, -3.0) if len(chain) == 2 else (-3.0,)
    assert history[1:] == [pytest.approx(expected)] * 7


def test_residuals_with_every_device_on_its_plan_equal_the_deviation():
    plans = {"a": 1.0, "b": 2.0}
    assert residuals(0.3, ["a", "b"], plans, dict(plans)) == {"a": 0.3, "b": 0.3}
    assert residuals(0.3, [], plans, dict(plans)) == {}


def test_residuals_missing_realized_power_is_an_error():
    with pytest.raises(KeyError):
        residuals(0.0, ["a"], {"a": 1.0}, {})


def test_convert_reaction_units_moves_reference_and_curve():
    reaction = [
        {"reference": 0.4, "curve": [[-7.0, 7.4], [7.8, -7.4]]},
        {"reference": -0.1, "curve": [[0, 1.4]]},
    ]
    converted = convert_reaction_units(reaction, lambda xs: [x * 1000 for x in xs])
    assert converted == [
        {"reference": 400.0, "curve": [[-7000.0, 7400.0], [7800.0, -7400.0]]},
        {"reference": -100.0, "curve": [[0, 1400.0]]},
    ]
    # The served entries are left alone.
    assert reaction[0]["reference"] == 0.4
    assert reaction[0]["curve"] == [[-7.0, 7.4], [7.8, -7.4]]


#: A battery planned at -1.137 kW, 0.637 kW below a site limit, within [-5, 5] kW: its curve lets a rise pass up to the limit, and absorbs what lies beyond it, and every drop.
BATTERY_BELOW_LIMIT = [(-6.137, 5.0), (0.0, -1.137), (0.637, -1.137), (4.5, -5.0)]


def test_a_flat_stretch_of_the_curve_lets_a_rise_pass():
    """A battery 0.637 kW below a site limit lets a rise pass up to the limit, absorbs what lies beyond it, and every drop."""
    rule = ReactionRule(reference=1.5, curve=BATTERY_BELOW_LIMIT)
    p = -1.137
    assert react(rule, p, 0.5) == pytest.approx(p)
    assert react(rule, p, 2.0) == pytest.approx(p - (2.0 - 0.637))
    assert react(rule, p, -2.0) == pytest.approx(p + 2.0)
    # Beyond the band, what the band cannot take is left over, and only that.
    assert react(rule, p, 10.0) == -5.0
    assert unabsorbed(rule, p, 10.0, -5.0) == pytest.approx(10.0 - 0.637 - 3.863)
    assert unabsorbed(rule, p, 0.5, p) == 0.0
    assert unabsorbed(rule, p, 2.0, react(rule, p, 2.0)) == pytest.approx(0.0)


def test_an_overshoot_into_a_mode_leaves_nothing_for_the_exit_gate():
    """An idle charger (modes: idle, or 1.4 to 7.4 kW) whose curve jumps to 1.4 kW once the surplus passes 0.2 kW charges at 1.4 kW for 0.7 kW of surplus.

    It moves 0.9 kW further than the surplus beyond 0.2 kW; that is not left over, so the exit gate gets 0, not the opposite sign.
    For 2.2 kW of surplus, it takes 2 kW, and for 9.2 kW, it leaves what lies past its 7.4 kW edge.
    """
    charger = ReactionRule(
        reference=0.0,
        curve=[(-7.6, 7.4), (-1.6, 1.4), (-0.2, 1.4), (-0.2, 0.0), (0.0, 0.0)],
    )
    setpoint = react(charger, 0.0, -0.7, current=(1.4, 7.4))
    assert setpoint == pytest.approx(1.4)
    assert unabsorbed(charger, 0.0, -0.7, setpoint) == 0.0
    assert unabsorbed(charger, 0.0, -2.2, react(charger, 0.0, -2.2)) == pytest.approx(
        0.0
    )
    assert unabsorbed(charger, 0.0, -9.2, react(charger, 0.0, -9.2)) == pytest.approx(
        -1.6
    )
    # Nothing asked, nothing left over, even where the device sits away from its plan.
    assert unabsorbed(charger, 0.0, -0.1, 1.4) == 0.0


@pytest.mark.parametrize(
    "deviation, expected_setpoints, expected_connection_change",
    [
        # Within the flat stretch: neither battery moves, and the connection takes the whole rise.
        (0.5, [-1.137, 0.0], 0.5),
        # Beyond it, within the first battery's band: the first absorbs what lies beyond, the second nothing.
        (2.0, [-1.137 - 1.363, 0.0], 0.637),
        # Beyond the first battery's band: the second absorbs what the first could not.
        (5.0, [-5.0, -0.5], 0.637),
        # Beyond both bands: the connection crosses the limit by what neither could take.
        (12.0, [-5.0, -5.0], 12.0 - 3.863 - 5.0),
        # Towards the price kink, the first absorbs it all.
        (-2.0, [-1.137 + 2.0, 0.0], 0.0),
    ],
)
def test_a_chain_absorbs_together_what_lies_beyond_the_limit(
    deviation, expected_setpoints, expected_connection_change
):
    """Two batteries in series, each with a curve that lets a rise up to a site limit pass, applied to the residual each is given.

    The site imports 0.637 kW below a limit: the first battery plans -1.137 kW and the second 0 kW, each with the band [-5, 5] kW.
    The first absorbs the deviation beyond the limit; the second is given the deviation minus what the first moved,
    which lies beyond the limit by what the first could not absorb.
    """
    rules = {
        "first": ReactionRule(reference=1.5, curve=BATTERY_BELOW_LIMIT),
        "second": ReactionRule(
            reference=1.5, curve=[(-5.0, 5.0), (0.0, 0.0), (0.637, 0.0), (5.637, -5.0)]
        ),
    }
    plans = {"first": -1.137, "second": 0.0}
    realized = dict(plans)
    for device in rules:
        given = residuals(deviation, list(rules), plans, realized)[device]
        realized[device] = react(rules[device], plans[device], given)
    assert [realized[d] for d in rules] == pytest.approx(expected_setpoints)
    connection_change = deviation + sum(realized[d] - plans[d] for d in rules)
    assert connection_change == pytest.approx(expected_connection_change)
    # What the last device leaves past its band is what crossed the limit.
    last = residuals(deviation, list(rules), plans, realized)["second"]
    assert unabsorbed(rules["second"], 0.0, last, realized["second"]) == (
        pytest.approx(max(connection_change - 0.637, 0.0))
    )


T0 = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
THREE_MODES = [(-7.4, -1.4), (0.0, 0.0), (1.4, 7.4)]
FIXTURE_BANDS = [
    MODES_BAND,
    THREE_MODES,
    [(0.0, 0.0), (1.4, 7.4)],
    [(1.4, 7.4)],
    [(0.0, 0.0)],
    [(-7.4, 7.4)],
    [(-3.5, -1.4), (0.0, 0.0), (1.4, 7.4)],
]


def _feed(policy: ModePolicy, values: list[float], start: int = 0) -> list[float]:
    return [
        policy.observe(T0 + timedelta(seconds=start + i), v)
        for i, v in enumerate(values)
    ]


@pytest.mark.parametrize("band", FIXTURE_BANDS)
def test_the_plan_is_the_setpoint_at_zero_residual_in_every_mode(band):
    policy = ModePolicy()
    for low, high in band:
        for p in (low, (low + high) / 2, high):
            rule = ReactionRule(reference=0.4, curve=one_to_one(p, band))
            assert react(rule, p, 0.0) == p
            assert rule.react_to(p, 0.0) == p
            policy.start_slot(p, band)
            assert policy.observe(T0, p) == p


def test_the_default_policy_holds_the_plan_mode_for_the_slot():
    policy = ModePolicy()
    policy.start_slot(2.0, THREE_MODES)
    assert policy.current == (1.4, 7.4)
    # Every raw value outside the charging mode, in a hole, on idle or beyond the band, clips to the mode's nearer edge.
    assert _feed(policy, [0.8, 0.6, -0.5, 0.0, 3.0, 9.0]) == [
        1.4,
        1.4,
        1.4,
        1.4,
        3.0,
        7.4,
    ]
    # Inside the discharging mode, however long: still the charging mode's edge.
    assert _feed(policy, [-2.0] * 600 + [-10.0], start=6) == [1.4] * 601
    assert policy.current == (1.4, 7.4) and policy.switches == 0


def test_while_holding_a_raw_value_inside_another_range_clips_to_the_current_edge():
    policy = ModePolicy(dwell=timedelta(hours=1))
    policy.start_slot(2.0, THREE_MODES)
    assert _feed(policy, [-2.0, -10.0, 0.0, 0.5]) == [1.4, 1.4, 1.4, 1.4]
    policy.start_slot(-3.0, THREE_MODES)
    assert _feed(policy, [2.0, 10.0, 0.0, -0.5], start=4) == [-1.4, -1.4, -1.4, -1.4]
    policy.start_slot(0.0, THREE_MODES)
    assert _feed(policy, [2.0, -2.0, 0.7], start=8) == [0.0, 0.0, 0.0]
    assert policy.switches == 0


def test_a_short_excursion_into_another_mode_does_not_switch():
    policy = ModePolicy(dwell=timedelta(seconds=5))
    policy.start_slot(2.0, THREE_MODES)
    assert _feed(policy, [-2.0, 2.0, 2.0]) == [1.4, 2.0, 2.0]
    assert _feed(policy, [-2.0] * 4 + [2.0], start=3) == [1.4] * 4 + [2.0]
    assert policy.current == (1.4, 7.4) and policy.switches == 0


def test_a_lasting_excursion_switches_after_the_dwell_and_back_the_same_way():
    policy = ModePolicy(dwell=timedelta(seconds=5))
    policy.start_slot(2.0, THREE_MODES)
    # Five seconds after the first sample inside the discharging mode, the policy switches.
    assert _feed(policy, [-2.0] * 7) == [1.4] * 5 + [-2.0, -2.0]
    assert policy.current == (-7.4, -1.4) and policy.switches == 1
    # The plan's mode is now the other mode: a raw value in it is held at this mode's edge until the dwell has passed again.
    assert _feed(policy, [2.0] * 7, start=7) == [-1.4] * 5 + [2.0, 2.0]
    assert policy.current == (1.4, 7.4) and policy.switches == 2
    # A new slot starts in the plan's mode again, candidate forgotten.
    policy.start_slot(-3.0, THREE_MODES)
    assert policy.current == (-7.4, -1.4)


def test_the_margin_keeps_a_value_just_inside_another_mode_from_counting():
    two_modes = [(-7.4, -1.4), (1.4, 7.4)]
    policy = ModePolicy(dwell=timedelta(seconds=2), margin="0.2 kW", unit="kW")
    policy.start_slot(2.0, two_modes)
    # -1.5 is 0.1 past the hole into the discharging mode: not enough.
    assert _feed(policy, [-1.5] * 5) == [1.4] * 5
    assert policy.switches == 0
    # -1.7 is 0.3 past the hole: enough, and the dwell runs from the first qualifying sample.
    assert _feed(policy, [-1.7] * 4, start=5) == [1.4, 1.4, -1.7, -1.7]
    assert policy.switches == 1
    # With idle in between, the same -1.5 counts for idle, which has no margin to be past.
    policy = ModePolicy(dwell=timedelta(seconds=2), margin="0.2 kW", unit="kW")
    policy.start_slot(2.0, THREE_MODES)
    assert _feed(policy, [-1.5] * 5) == [1.4, 1.4, 0.0, 0.0, 0.0]
    assert policy.current == (0.0, 0.0) and policy.switches == 1


def test_idle_is_reached_only_through_a_switch_and_never_with_the_default_policy():
    policy = ModePolicy()
    policy.start_slot(2.0, THREE_MODES)
    assert _feed(policy, [0.0] * 10 + [-0.5]) == [1.4] * 11
    assert policy.switches == 0
    policy = ModePolicy(dwell=timedelta(seconds=1))
    policy.start_slot(2.0, THREE_MODES)
    assert _feed(policy, [0.0] * 3) == [1.4, 0.0, 0.0]
    assert policy.current == (0.0, 0.0) and policy.switches == 1
    # Back out of idle takes the dwell too.
    assert _feed(policy, [3.0] * 3, start=3) == [0.0, 3.0, 3.0]
    assert policy.current == (1.4, 7.4) and policy.switches == 2


def test_a_raw_value_inside_the_current_mode_asks_for_nothing():
    policy = ModePolicy(dwell=timedelta(seconds=1))
    policy.start_slot(-3.0, THREE_MODES)
    assert _feed(policy, [1.9] * 3) == [-1.4, 1.9, 1.9]
    assert policy.current == (1.4, 7.4) and policy.switches == 1
    # Charging now, with idle on the far side of the hole below: a raw value inside charging never counts for idle.
    assert _feed(policy, [1.9] * 100, start=3) == [1.9] * 100
    assert policy.current == (1.4, 7.4) and policy.switches == 1


def test_a_raw_value_beyond_idle_counts_for_idle_unless_a_wider_mode_takes_it():
    policy = ModePolicy(dwell=timedelta(seconds=1))
    policy.start_slot(2.0, THREE_MODES)
    # In the hole beyond idle: idle it is.
    assert _feed(policy, [-0.5] * 3) == [1.4, 0.0, 0.0]
    assert policy.current == (0.0, 0.0)
    policy.start_slot(2.0, THREE_MODES)
    # Inside the discharging mode: that mode, not idle.
    assert _feed(policy, [-2.0] * 3, start=3) == [1.4, -2.0, -2.0]
    assert policy.current == (-7.4, -1.4)


def test_the_policy_without_a_band_or_a_plan_in_the_band_falls_back():
    policy = ModePolicy()
    policy.start_slot(5.0, [])
    assert policy.observe(T0, 123.0) == 123.0
    policy.start_slot(0.7, THREE_MODES)  # a plan in a hole: no current mode
    assert policy.current is None
    assert policy.observe(T0, 0.6) == 0.0  # the nearest edge
    assert policy.observe(T0, 0.9) == 1.4


def test_policy_samples_out_of_order_are_refused():
    policy = ModePolicy(dwell=timedelta(seconds=5))
    policy.start_slot(2.0, THREE_MODES)
    policy.observe(T0 + timedelta(seconds=1), -2.0)
    with pytest.raises(ValueError):
        policy.observe(T0, -2.0)
