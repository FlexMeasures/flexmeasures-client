"""Adapters connect device protocols to FlexMeasures, through an :class:`AdapterHost` on top of the client.

An adapter is a class with a ``name``, a ``safe_limit`` and three coroutines, ``start``, ``apply`` and ``stop`` (see :class:`Adapter`).
Packages register their adapters under the ``flexmeasures_client.adapters`` entry-point group;
:func:`available` lists them, and :func:`load` imports one by name.
The importable test harness in :mod:`flexmeasures_client.testing` checks an adapter against this interface.
"""

from flexmeasures_client.adapters.base import (
    CONTROLS,
    LIMIT_REASONS,
    Adapter,
    Control,
    DeviceHandle,
    DeviceInfo,
    Limit,
    LimitReason,
)
from flexmeasures_client.adapters.discovery import (
    ENTRY_POINT_GROUP,
    AdapterNotFoundError,
    available,
    load,
)
from flexmeasures_client.units import Quantity

__all__ = [
    "Adapter",
    "AdapterNotFoundError",
    "Control",
    "CONTROLS",
    "DeviceHandle",
    "DeviceInfo",
    "Limit",
    "LimitReason",
    "LIMIT_REASONS",
    "Quantity",
    "ENTRY_POINT_GROUP",
    "available",
    "load",
]
