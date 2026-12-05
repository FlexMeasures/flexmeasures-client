"""Quantity strings in the adapter interface: read with the reaction rules' to_unit, written back with as_quantity."""

import pytest

from flexmeasures_client import reaction
from flexmeasures_client.adapters import quantities
from flexmeasures_client.adapters.quantities import as_quantity, is_power, to_unit


def test_to_unit_is_the_reaction_rules_one():
    assert quantities.to_unit is reaction.to_unit
    assert quantities.Quantity is reaction.Quantity


def test_power_units_are_those_to_unit_converts():
    for unit in quantities.POWER_UNITS:
        assert to_unit(f"1 {unit}", "W") > 0


def test_as_quantity_round_trips():
    assert as_quantity(11, "kW") == "11 kW"
    assert as_quantity(-0.0, "W") == "0 W"
    assert to_unit(as_quantity(1234567.25, "W"), "W") == 1234567.25
    with pytest.raises(ValueError):
        as_quantity(1, "kWh")


def test_is_power():
    assert is_power("0 W")
    assert not is_power("1 kWh")
    assert not is_power(5)
