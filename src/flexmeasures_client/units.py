"""Powers and energies as strings with their unit, such as ``"230 W"`` or ``"0.1 kWh"``, and their conversion to numbers.

The client keeps its own small conversion table, so that it does not depend on a units library.
Writing the unit with each quantity prevents conversion errors between W, kW and MW.
"""

from __future__ import annotations

import re

__all__ = ["Quantity", "to_unit"]


Quantity = str
"""A power or energy, as a string with its unit, such as ``"230 W"`` or ``"0.1 kWh"``."""


_UNITS: dict[str, tuple[str, float]] = {
    "W": ("power", 1.0),
    "kW": ("power", 1e3),
    "MW": ("power", 1e6),
    "Wh": ("energy", 1.0),
    "kWh": ("energy", 1e3),
    "MWh": ("energy", 1e6),
}
_QUANTITY = re.compile(
    r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([A-Za-z]+)\s*$"
)
_EXAMPLE = {"power": "230 W", "energy": "0.1 kWh"}


def to_unit(value: Quantity, unit: str, name: str = "value") -> float:
    """Return a power or energy as a number in ``unit``.

    A string carries its own unit, such as ``"230 W"`` or ``"0.1 kWh"``; it is converted, and must be of the same kind as ``unit``:
    a power for W, kW or MW, an energy for Wh, kWh or MWh.
    Units are case-sensitive, so that a megawatt (MW) is never read as a milliwatt.
    This is the client's own small conversion table, so that the client does not depend on a units library.

    :param value: The quantity, as a string with its unit.
    :param unit:  The unit to return the number in.
    :param name:  The parameter's name, for the error message.
    :raises ValueError: When the unit is unknown, or the quantity is of the wrong kind, such as an energy where a power is expected.
    :raises TypeError:  When the value is not a string, such as a bare number, whose unit would be implied.
    """
    if unit not in _UNITS:
        raise ValueError(
            f"Unsupported unit {unit!r} for {name}; use one of {', '.join(_UNITS)}."
        )
    kind, scale = _UNITS[unit]
    if not isinstance(value, str):
        raise TypeError(
            f"{name} should be a string with its unit, such as {_EXAMPLE[kind]!r}, but got {value!r}."
        )
    match = _QUANTITY.match(value)
    if match is None:
        raise ValueError(
            f"Cannot read {name} {value!r} as a quantity such as {_EXAMPLE[kind]!r}."
        )
    number, given = match.groups()
    if given not in _UNITS:
        raise ValueError(
            f"Unknown unit {given!r} in {name} {value!r}; use one of {', '.join(_UNITS)}."
        )
    given_kind, given_scale = _UNITS[given]
    if given_kind != kind:
        raise ValueError(
            f"{name} should be {'a' if kind == 'power' else 'an'} {kind}, such as {_EXAMPLE[kind]!r}, but got {value!r}."
        )
    return float(number) * given_scale / scale
