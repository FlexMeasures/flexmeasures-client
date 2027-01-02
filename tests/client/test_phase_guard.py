"""Bounding a device's setpoint by the measured flow on each phase of the connection."""

from __future__ import annotations

import math
import random
import re
import textwrap
from pathlib import Path

import pytest

from flexmeasures_client.reaction import cap_to_bounds, phase_bounds, phase_flows_after

SCHEDULING_GUIDE = Path(__file__).parents[2] / "docs" / "scheduling.rst"
PHASES = ("L1", "L2", "L3")
BALANCED = {"L1": 1 / 3, "L2": 1 / 3, "L3": 1 / 3}
FUSE_A = 25.0
FUSE_KW = 5.75  # 25 A at 230 V
HOUSEHOLD_KW = 0.5  # on L2
CAR_KW = 3.68  # 16 A on L2


def test_a_charger_using_three_phases_instead_of_one_is_bounded_by_the_busiest_phase():
    """The first example of the issue, in amperes: a charger planned on L1 only takes 16 A on all three phases, so L2 is at 34.2 A."""
    household = HOUSEHOLD_KW / 0.23
    measured = {"L1": 16.0, "L2": 16.0 + household + 16.0, "L3": 16.0}
    assert measured["L2"] == pytest.approx(34.2, abs=0.05)

    # In amperes per phase, a balanced device has a share of 1 on each phase.
    shares = {"L1": 1, "L2": 1, "L3": 1}
    low, high = phase_bounds(dict.fromkeys(PHASES, FUSE_A), measured, 16.0, shares)
    assert high == pytest.approx(FUSE_A - 16.0 - household)
    assert low == pytest.approx(16.0 - FUSE_A - 16.0)
    setpoint = cap_to_bounds(16.0, low, high, [(0, 0), (6, 16)])
    assert setpoint == pytest.approx(6.826, abs=1e-3)

    # The first charger gives way, so the car after it on L2 keeps its 16 A.
    flows = phase_flows_after(measured, setpoint - 16.0, shares)
    assert flows == pytest.approx({"L1": setpoint, "L2": FUSE_A, "L3": setpoint})
    _, car_high = phase_bounds(dict.fromkeys(PHASES, FUSE_A), flows, 16.0, {"L2": 1})
    assert car_high == pytest.approx(16.0)


def test_kilowatts_and_amperes_give_the_same_setpoint():
    amperes = {"L1": 16.0, "L2": 34.0, "L3": 16.0}
    kilowatts = {phase: 0.23 * flow for phase, flow in amperes.items()}
    in_amperes = phase_bounds(
        dict.fromkeys(PHASES, FUSE_A), amperes, 16.0, dict.fromkeys(PHASES, 1)
    )
    in_kilowatts = phase_bounds(
        dict.fromkeys(PHASES, FUSE_KW), kilowatts, 3 * 0.23 * 16.0, BALANCED
    )
    assert in_kilowatts == pytest.approx(tuple(3 * 0.23 * a for a in in_amperes))


@pytest.mark.parametrize(
    "battery_limit, expected_battery, expected_car",
    [
        # 0.43 kW over on L2 takes 1.29 kW from the balanced battery, and then nothing from the car.
        (10.0, -4.29, 3.68),
        # A battery that can add only 0.6 kW takes 0.2 kW off L2, and leaves 0.23 kW to the car.
        (3.6, -3.6, 3.45),
        # A battery that is at its limit already leaves all of it to the car.
        (3.0, -3.0, 3.25),
    ],
)
def test_a_battery_covering_an_oven_and_the_car_after_it_share_the_relief(
    battery_limit, expected_battery, expected_car
):
    """The second example of the issue: a 3 kW oven switches on at L2, and a three-phase battery covers it, so the total is on plan and L2 at 26.9 A."""
    limits = dict.fromkeys(PHASES, FUSE_KW)
    measured = {"L1": -1.0, "L2": HOUSEHOLD_KW + CAR_KW + 3.0 - 1.0, "L3": -1.0}
    assert measured["L2"] / 0.23 == pytest.approx(26.9, abs=0.05)

    low, high = phase_bounds(limits, measured, -3.0, BALANCED)
    battery = cap_to_bounds(-3.0, low, high, [(-battery_limit, battery_limit)])
    assert battery == pytest.approx(expected_battery)

    flows = phase_flows_after(measured, battery - -3.0, BALANCED)
    low, high = phase_bounds(limits, flows, CAR_KW, {"L2": 1})
    car = cap_to_bounds(CAR_KW, low, high, [(0, 0), (1.38, 7.36)])
    assert car == pytest.approx(expected_car)
    assert HOUSEHOLD_KW + 3.0 + car + battery / 3 == pytest.approx(FUSE_KW)


def test_the_example_in_the_scheduling_guide_does_what_it_says():
    blocks = re.findall(
        r"\.\. code-block:: python\n\n((?:    .*\n|\n)+)", SCHEDULING_GUIDE.read_text()
    )
    (example,) = [block for block in blocks if "phase_flows_after(" in block]
    namespace: dict = {}
    exec(textwrap.dedent(example), namespace)
    assert namespace["setpoints"] == pytest.approx({"battery": -3.6, "car": 3.45})
    assert namespace["flows"]["L2"] == pytest.approx(FUSE_KW)


def test_limits_may_differ_per_phase_and_per_direction():
    limits = {"L1": (-2.0, 6.0), "L2": 4.0, "L3": (-math.inf, math.inf)}
    measured = {"L1": 1.0, "L2": 1.0, "L3": 100.0}
    assert phase_bounds(limits, measured, 0.5, {"L1": 1}) == (-2.5, 5.5)
    assert phase_bounds(limits, measured, 0.5, {"L2": 1}) == (-4.5, 3.5)
    assert phase_bounds(limits, measured, 0.5, {"L3": 1}) == (-math.inf, math.inf)
    # On two phases, L2 bounds the way up and L1 the way down.
    assert phase_bounds(limits, measured, 0.0, {"L1": 0.5, "L2": 0.5}) == (-6.0, 6.0)


def test_phases_without_a_share_are_ignored_also_when_unknown():
    limits = {"L1": 5.0, "L2": 5.0}
    measured = {"L1": 1.0, "L2": 9.0, "L3": math.nan}
    shares = {"L1": 1, "L2": 0, "L3": 0.0, "N": 0}
    assert phase_bounds(limits, measured, 2.0, shares) == (-4.0, 6.0)
    flows = phase_flows_after(measured, 1.0, shares)
    assert (flows["L1"], flows["L2"]) == (2.0, 9.0)
    assert set(flows) == set(measured)


def test_counting_a_move_leaves_the_measurements_as_they_were():
    measured = {"L1": 1.0}
    assert phase_flows_after(measured, 2.0, {"L1": 1}) == {"L1": 3.0}
    assert measured == {"L1": 1.0}


def test_a_device_yet_to_respond_gets_the_same_bounds_as_after_it_moved():
    """Its own flow is part of the measured flow, so its own move does not shift its bounds."""
    limits = dict.fromkeys(PHASES, 5.0)
    measured = {"L1": 1.0, "L2": 7.0, "L3": 2.0}
    before = phase_bounds(limits, measured, 6.0, BALANCED)
    moved = phase_flows_after(measured, -4.0, BALANCED)
    assert phase_bounds(limits, moved, 2.0, BALANCED) == pytest.approx(before)


@pytest.mark.parametrize(
    "measured, power, expected",
    [
        # L1 is 5 over on import and L2 has 1 left on export: 1 per phase of relief, and no more.
        ({"L1": 30.0, "L2": -24.0}, 10.0, 9.0),
        # The other way around, going up.
        ({"L1": 24.0, "L2": -30.0}, 10.0, 11.0),
        # Both are over: any move makes one of them worse, so the device stays where it is.
        ({"L1": 30.0, "L2": -30.0}, 10.0, 10.0),
    ],
)
def test_conflicting_phases_are_recognisable_and_the_documented_answer_makes_none_worse(
    measured, power, expected
):
    low, high = phase_bounds({"L1": 25, "L2": 25}, measured, power, {"L1": 1, "L2": 1})
    assert low > high
    assert cap_to_bounds(power, high, low, [(-20, 20)]) == pytest.approx(expected)


def test_a_hole_in_the_band_never_makes_the_worst_overload_worse():
    """A charger with a minimum power cannot always stop where the other phase runs out of room, so it may take that phase over its limit, but not by more than the worst overload there was."""
    rng = random.Random(316)
    band = [(0, 0), (6, 16)]
    limits, shares = dict.fromkeys(PHASES, FUSE_A), dict.fromkeys(PHASES, 1)
    conflicts = pushed_over = 0
    for _ in range(3000):
        loads = {p: rng.uniform(-35, 35) for p in PHASES}
        power = rng.choice([0.0, rng.uniform(6, 16)])
        measured = {p: load + power for p, load in loads.items()}
        low, high = phase_bounds(limits, measured, power, shares)
        if low <= high:
            continue
        setpoint = cap_to_bounds(power, high, low, band)
        assert setpoint == 0 or 6 <= setpoint <= 16
        before = [max(abs(load + power) - FUSE_A, 0.0) for load in loads.values()]
        after = [max(abs(load + setpoint) - FUSE_A, 0.0) for load in loads.values()]
        assert max(after) <= max(before) + 1e-9
        conflicts += 1
        pushed_over += any(b == 0 and a > 1e-9 for b, a in zip(before, after))
    # The draws cover both cases often enough to mean something.
    assert min(conflicts - pushed_over, pushed_over) > 50


def test_capping_to_crossed_bounds_favours_the_highest():
    """What the documentation warns for: the cap does not refuse crossed bounds, but follows one of them."""
    for value in (-10.0, 4.0, 10.0):
        assert cap_to_bounds(value, 5.0, 3.0, []) == 3.0
        assert cap_to_bounds(value, 5.0, 3.0, [(-20, 20)]) == 3.0
    assert cap_to_bounds(10.0, 5.0, 3.0, [(0, 0), (4, 11)]) == 4


def test_the_band_decides_how_far_a_device_gives_way():
    """With only what a flat curve reaches, a charger does not give way; with its full range, it stops where its minimum does not fit."""
    low, high = phase_bounds({"L1": 25}, {"L1": 38.0}, 16.0, {"L1": 1})
    assert high == 3.0
    assert cap_to_bounds(16.0, low, high, [(16, 16)]) == 16
    assert cap_to_bounds(16.0, low, high, [(6, 16)]) == 6
    assert cap_to_bounds(16.0, low, high, [(0, 0), (6, 16)]) == 0


GOOD = {
    "limits": {"L1": 5.0},
    "measured": {"L1": 1.0},
    "power": 0.0,
    "shares": {"L1": 1},
}


@pytest.mark.parametrize(
    "bad, message",
    [
        ({"shares": {"L1": 1, "L2": -0.1}}, "negative"),
        ({"shares": {"L1": 1, "L2": math.nan}}, "finite number for the share"),
        ({"shares": {"L1": math.inf}}, "finite number for the share"),
        ({"shares": {"L1": None}}, "number for the share"),
        ({"shares": {"L1": 0}}, "at least one phase"),
        ({"shares": {}}, "at least one phase"),
        ({"shares": {"L1": 1, "L2": 1}, "limits": {"L1": 5, "L2": 5}}, "no measured"),
        ({"measured": {"L1": None}}, "number for the measured flow"),
        ({"measured": {"L1": math.nan}}, "finite number for the measured flow"),
        ({"measured": {"L1": -math.inf}}, "finite number for the measured flow"),
        ({"power": math.nan}, "finite number for the device's power"),
        ({"power": None}, "number for the device's power"),
        ({"power": True}, "number for the device's power"),
        ({"limits": {}}, "no limit"),
        ({"limits": {"L1": None}}, "limit on phase 'L1' should be a number"),
        ({"limits": {"L1": math.nan}}, "limit on phase 'L1' should be a number"),
        ({"limits": {"L1": (-5.0, math.nan)}}, "limit on phase 'L1' should be a num"),
        ({"limits": {"L1": (1.0, 2.0, 3.0)}}, "limit on phase 'L1' should be a num"),
        ({"limits": {"L1": -5.0}}, "should be 0 or more"),
        ({"limits": {"L1": (5.0, -5.0)}}, "lowest flow first"),
        ({"limits": {"L1": (math.inf, math.inf)}}, "lowest flow first"),
    ],
)
def test_bad_input_is_refused(bad, message):
    phase_bounds(**GOOD)
    with pytest.raises(ValueError, match=message):
        phase_bounds(**{**GOOD, **bad})


@pytest.mark.parametrize(
    "measured, move, shares, message",
    [
        ({"L1": 1.0}, math.nan, {"L1": 1}, "finite number for the device's move"),
        ({"L1": 1.0}, 1.0, {"L1": -1}, "negative"),
        ({"L1": 1.0}, 1.0, {"L2": 1}, "no measured flow"),
        ({"L1": math.nan}, 1.0, {"L1": 1}, "finite number for the measured flow"),
    ],
)
def test_bad_input_is_refused_when_counting_a_move(measured, move, shares, message):
    with pytest.raises(ValueError, match=message):
        phase_flows_after(measured, move, shares)


def _random_shares(rng: random.Random) -> dict[str, float]:
    """A device on one, two or three phases, balanced or not."""
    phases = rng.sample(PHASES, rng.randint(1, 3))
    weights = [1.0 if rng.random() < 0.5 else rng.uniform(0.1, 1) for _ in phases]
    return {phase: weight / sum(weights) for phase, weight in zip(phases, weights)}


def test_walking_random_devices_keeps_each_phase_within_its_limits():
    """After each device, each of its phases is within its limits, or, where its phases conflict, no further over than before.

    The flows are summed here from the loads and the devices, rather than taken from the function under test.
    A setpoint that was capped is right at the limit of one of the phases, so the guard takes no more than it needs.
    """
    rng = random.Random(315)
    capped = conflicts = relieved = 0
    for _ in range(3000):
        limits = {p: (-rng.uniform(3, 8), rng.uniform(3, 8)) for p in PHASES}
        loads = {p: rng.uniform(-9, 9) for p in PHASES}
        shares = [_random_shares(rng) for _ in range(3)]
        runs_at = [rng.uniform(-8, 8) for _ in shares]

        def actual() -> dict[str, float]:
            return {
                p: loads[p] + sum(s.get(p, 0) * d for s, d in zip(shares, runs_at))
                for p in PHASES
            }

        def excess(flows: dict[str, float]) -> dict[str, float]:
            return {
                p: max(limits[p][0] - flows[p], flows[p] - limits[p][1], 0.0)
                for p in PHASES
            }

        flows: dict[str, float] = actual()
        for i, device_shares in enumerate(shares):
            before = excess(actual())
            power, wanted = runs_at[i], rng.uniform(-20, 20)
            low, high = phase_bounds(limits, flows, power, device_shares)
            if low <= high:
                setpoint = cap_to_bounds(wanted, low, high, [])
            else:
                setpoint = cap_to_bounds(power, high, low, [])
            flows = phase_flows_after(flows, setpoint - power, device_shares)
            runs_at[i] = setpoint

            now = actual()
            assert flows == pytest.approx(now, abs=1e-9)
            after = excess(now)
            if low > high:
                conflicts += 1
                assert all(after[p] <= before[p] + 1e-9 for p in PHASES)
                continue
            assert all(after[p] <= 1e-9 for p in device_shares)
            relieved += any(before[p] > 0 for p in device_shares)
            if setpoint != wanted:
                capped += 1
                side = 1 if setpoint < wanted else 0
                assert any(
                    now[p] == pytest.approx(limits[p][side], abs=1e-9)
                    for p in device_shares
                )
    # The draws cover each case often enough to mean something.
    assert min(capped, conflicts, relieved) > 500
