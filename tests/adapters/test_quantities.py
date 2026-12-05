"""Quantity strings: conversion, refusal of bare numbers, and formatting."""

import pytest

from flexmeasures_client.units import as_quantity, is_power, to_unit


@pytest.mark.parametrize(
    "value, unit, expected",
    [
        ("11 kW", "W", 11_000.0),
        ("11kW", "kW", 11.0),
        ("-3.7 kW", "W", -3_700.0),
        ("250 W", "kW", 0.25),
        ("1.5 MW", "kW", 1_500.0),
        ("2 kWh", "Wh", 2_000.0),
        ("1e3 W", "kW", 1.0),
    ],
)
def test_to_unit_converts(value, unit, expected):
    assert to_unit(value, unit) == pytest.approx(expected)


@pytest.mark.parametrize("value", [11, 11.0, None])
def test_to_unit_refuses_bare_numbers(value):
    with pytest.raises(TypeError, match="string with its unit"):
        to_unit(value, "kW", "capacity")


@pytest.mark.parametrize(
    "value, unit, match",
    [
        ("11 kWh", "kW", "should be a power"),
        ("11 kW", "kWh", "should be an energy"),
        ("11 mw", "kW", "Unknown unit"),
        ("eleven kW", "kW", "Cannot read"),
        ("11 kW", "A", "Unsupported unit"),
    ],
)
def test_to_unit_refuses_wrong_quantities(value, unit, match):
    with pytest.raises(ValueError, match=match):
        to_unit(value, unit)


def test_as_quantity_round_trips():
    assert as_quantity(11, "kW") == "11 kW"
    assert as_quantity(-0.0, "W") == "0 W"
    assert to_unit(as_quantity(1234567.25, "W"), "W") == 1234567.25
    with pytest.raises(ValueError):
        as_quantity(1, "A")


def test_is_power():
    assert is_power("0 W")
    assert not is_power("1 kWh")
    assert not is_power(5)
