"""Tests for the units of the reaction helpers' power and energy parameters."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from flexmeasures_client.reaction import DriftGate, ExitGate, ModePolicy, to_unit

T0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "value, unit, expected",
    [
        ("230 W", "kW", 0.23),
        ("230W", "W", 230.0),
        ("0.1 kWh", "Wh", 100.0),
        ("1.5 MW", "kW", 1500.0),
        ("-2 kW", "W", -2000.0),
        ("1e3 Wh", "kWh", 1.0),
    ],
)
def test_to_unit_converts_quantities(value, unit, expected):
    assert to_unit(value, unit) == pytest.approx(expected)


@pytest.mark.parametrize(
    "value, unit, message",
    [
        ("0.1 kWh", "kW", "should be a power"),
        ("230 W", "kWh", "should be an energy"),
        ("230 mW", "W", "Unknown unit 'mW'"),
        ("230 kw", "W", "Unknown unit 'kw'"),
        ("230", "W", "Cannot read"),
        ("230 W", "A", "Unsupported unit 'A'"),
    ],
)
def test_to_unit_refuses_wrong_kinds_and_unknown_units(value, unit, message):
    with pytest.raises(ValueError, match=message):
        to_unit(value, unit)


def test_exit_gate_converts_its_defaults_to_the_residuals_unit():
    in_w = ExitGate(dwell=timedelta(seconds=1), unit="W")
    in_kw = ExitGate(dwell=timedelta(seconds=1), unit="kW")
    # 0.05 kW tolerance: a residual of 60 W lies outside the band, whichever unit it is fed in.
    assert in_w.observe(T0, 60.0) is False and in_w.exited_at == T0
    assert in_kw.observe(T0, 0.06) is False and in_kw.exited_at == T0
    # 0.1 kWh of energy past the band: 1 kW for 6 minutes, in W as in kW.
    assert in_w.observe(T0 + timedelta(minutes=6), 1000.0) is True
    assert in_kw.observe(T0 + timedelta(minutes=6), 1.0) is True


def test_a_quantity_without_the_unit_of_the_values_fed_is_refused():
    with pytest.raises(ValueError, match="pass unit="):
        ExitGate(dwell=timedelta(seconds=1))
    with pytest.raises(ValueError, match="pass unit="):
        ModePolicy(margin="230 W")


def test_a_bare_number_is_refused_since_its_unit_would_be_implied():
    with pytest.raises(TypeError, match="should be a string with its unit"):
        to_unit(0.4, "kW")
    with pytest.raises(
        TypeError, match="ModePolicy.margin should be a string with its unit"
    ):
        ModePolicy(margin=230.0, unit="W")
    with pytest.raises(TypeError, match="ExitGate.tolerance"):
        ExitGate(dwell=timedelta(seconds=1), tolerance=0.05, unit="kW")
    with pytest.raises(TypeError, match="DriftGate.threshold"):
        DriftGate(threshold=0.5)
    # No margin needs no unit.
    assert ModePolicy().margin is None


def test_mode_policy_margin_is_read_in_the_bands_unit():
    band = [(-5.6, -1.4), (0.0, 0.0), (1.4, 5.6)]
    policy = ModePolicy(dwell=timedelta(0), margin="230 W", unit="kW")
    policy.start_slot(0.0, band)
    # 100 W past the edge is within the 230 W margin: the policy stays idle.
    assert policy.observe(T0, -1.5) == 0.0
    assert policy.observe(T0 + timedelta(seconds=10), -1.5) == 0.0
    # 300 W past the edge is beyond it: the policy switches to discharging.
    policy.observe(T0 + timedelta(seconds=20), -1.7)
    assert policy.observe(T0 + timedelta(seconds=30), -1.7) == pytest.approx(-1.7)


def test_drift_gate_reads_its_powers_in_its_unit():
    in_w = DriftGate(threshold="0.5 kWh", unit="W")
    in_w.observe(T0, 0.0, 0.0)
    # 1 kW too much, fed in W, for half an hour is 0.5 kWh.
    assert in_w.observe(T0 + timedelta(minutes=30), 1000.0, 0.0) is True
    assert in_w.drift == pytest.approx(0.5)


def test_drift_gate_thresholds_take_any_energy_unit():
    gate = DriftGate(
        threshold="500 Wh",
        threshold_in_window="0.1 kWh",
        min_drift_before_target="50 Wh",
    )
    assert (
        gate._threshold,
        gate._threshold_in_window,
        gate._min_drift_before_target,
    ) == pytest.approx((0.5, 0.1, 0.05))
    with pytest.raises(ValueError, match="should be an energy"):
        DriftGate(threshold="0.5 kW")


def test_units_live_in_their_own_module_and_reaction_reexports_them():
    from flexmeasures_client import reaction, units

    assert reaction.to_unit is units.to_unit
    assert reaction.Quantity is units.Quantity
    assert units.to_unit("1.4 kW", "W") == pytest.approx(1400.0)


def test_power_units_are_the_power_kind_of_the_one_table():
    from flexmeasures_client import units

    assert units.POWER_UNITS == ("W", "kW", "MW")
    for unit in units.POWER_UNITS:
        assert units._UNITS[unit][0] == "power"


def test_as_quantity_writes_a_power_back_as_a_quantity():
    from flexmeasures_client.units import as_quantity

    assert as_quantity(11, "kW") == "11 kW"
    assert as_quantity(-0.0, "W") == "0 W"
    assert to_unit(as_quantity(1234567.25, "W"), "W") == 1234567.25
    with pytest.raises(ValueError, match="Unsupported unit 'kWh'"):
        as_quantity(1, "kWh")


@pytest.mark.parametrize(
    "value, expected",
    [
        ("0 W", True),
        ("-1.4 kW", True),
        ("2 MW", True),
        ("1 kWh", False),
        ("1 kw", False),
        ("230", False),
        (5, False),
        (None, False),
    ],
)
def test_is_power_tells_power_quantities_apart(value, expected):
    from flexmeasures_client.units import is_power

    assert is_power(value) is expected
