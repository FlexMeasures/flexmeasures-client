"""What a control loop steers an adapter's devices with, from the reaction rules FlexMeasures serves with a schedule (experimental).

This package is protocol-neutral: it turns schedules and their rules (see :mod:`flexmeasures_client.reaction`) into :class:`~flexmeasures_client.adapters.base.Limit` elements;
how a device holds them (an S2 power envelope, a Modbus register) is the adapter's part.

- :class:`SiteLoop` keeps the devices behind one meter on their schedules.
- :func:`band_limits` turns one slot's rule, plan value and setpoint into the single ``(lower, upper)`` range a device is asked to keep to.
- :func:`plan_limits` does so for every slot of a schedule, from now on.
- :func:`clip_to_site_limit` takes an excess over a grid limit from the devices, in chain order.
- :class:`FailsafeGate` decides when the rules are missing or too old to follow, so that a device falls back on its safe limit.
- :class:`TriggerBudget` keeps the requests for new schedules within a rate limit.

Numbers that come from a schedule (plan values, setpoints, band edges) are in the schedule's unit, as in :mod:`flexmeasures_client.reaction`;
every other power is a quantity string with its unit, such as ``"11 kW"``.
"""

from flexmeasures_client.adapters.control.gates import (
    DEFAULT_MAX_AGE,
    FailsafeGate,
    TriggerBudget,
)
from flexmeasures_client.adapters.control.limits import (
    band_limits,
    clip_to_site_limit,
    plan_limits,
)
from flexmeasures_client.adapters.control.loop import SiteLoop

__all__ = [
    "SiteLoop",
    "band_limits",
    "plan_limits",
    "clip_to_site_limit",
    "FailsafeGate",
    "TriggerBudget",
    "DEFAULT_MAX_AGE",
]
