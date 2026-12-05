"""Powers as strings with their unit, such as ``"11 kW"``, as the adapter interface takes them.

Reading a quantity is :func:`flexmeasures_client.reaction.to_unit`, the client's one conversion table, which refuses bare numbers.
This module adds only what the adapters need beyond it: writing a number back as a quantity, and telling whether a value is a power.
"""

from __future__ import annotations

from flexmeasures_client.reaction import Quantity, to_unit

__all__ = ["Quantity", "POWER_UNITS", "to_unit", "as_quantity", "is_power"]

POWER_UNITS: tuple[str, ...] = ("W", "kW", "MW")
"""The power units :func:`to_unit` converts between."""


def as_quantity(number: float, unit: str) -> Quantity:
    """Return a number in a power unit as a quantity string, such as ``"11 kW"``.

    :param number:      The number, in ``unit``.
    :param unit:        One of :data:`POWER_UNITS`.
    :raises ValueError: When the unit is not a power unit.
    """
    if unit not in POWER_UNITS:
        raise ValueError(
            f"Unsupported unit {unit!r}; use one of {', '.join(POWER_UNITS)}."
        )
    # Adding zero turns a negative zero into zero, so that no "-0 W" is written.
    return f"{float(number) + 0.0:.12g} {unit}"


def is_power(value: object) -> bool:
    """Return whether a value is a quantity string carrying a power unit."""
    try:
        to_unit(value, "W")  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return True
