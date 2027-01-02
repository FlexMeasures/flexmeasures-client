"""What a device is asked to keep to: a slot's band, plan value and setpoint as one range, for one slot or a whole schedule, and the setpoints moved to keep the site within a grid limit."""

from __future__ import annotations

from collections.abc import Collection, Hashable, Mapping, Sequence
from datetime import datetime
from typing import TypeVar

from flexmeasures_client.adapters.base import (
    SITE_LIMIT_DIRECTIONS,
    Control,
    Limit,
    LimitReason,
    SiteLimitDirection,
)
from flexmeasures_client.reaction import (
    Range,
    ReactionRule,
    ReactionSchedule,
    clip_to_band,
)
from flexmeasures_client.units import Quantity, as_quantity, to_unit

Device = TypeVar("Device", bound=Hashable)


def _range_of(band: Sequence[Range], value: float) -> Range | None:
    """Return the range of a band that holds the value, or None."""
    for low, high in band:
        if low <= value <= high:
            return (low, high)
    return None


def _is_point(band: Sequence[Range]) -> bool:
    """Return whether a band allows one value only, as FlexMeasures serves it for a slot in which the device does not react."""
    return len(band) == 1 and band[0][0] == band[0][1]


def _check_control(control: str) -> None:
    if control not in ("limits", "profile"):
        raise ValueError(
            f"control should be 'limits' or 'profile', but got {control!r}."
        )


def _capacity_in(capacity: tuple[Quantity, Quantity], unit: str) -> tuple[float, float]:
    if not isinstance(capacity, (tuple, list)) or len(capacity) != 2:
        raise TypeError(
            f"capacity should be a (lowest, highest) pair of powers, such as ('0 W', '11 kW'), but got {capacity!r}."
        )
    return (
        to_unit(capacity[0], unit, "capacity[0]"),
        to_unit(capacity[1], unit, "capacity[1]"),
    )


def mode_range(
    rule: ReactionRule | None,
    setpoint: float,
    capacity: tuple[float, float],
) -> Range:
    """Return the one range of the band a device at ``setpoint`` is in, cut to its capacity.

    A band with holes (operation modes) maps to the range that holds the setpoint, never to their hull,
    so that a device is never asked to run in a hole.
    A band of a single point, which FlexMeasures serves for a slot in which the device does not react, says nothing about the device's room,
    so the capacity stands in for it, as does a missing rule.
    """
    low_cap, high_cap = capacity
    if rule is None or not rule.band or _is_point(rule.band):
        return (low_cap, high_cap)
    inside = _range_of(rule.band, setpoint)
    if inside is None:
        inside = _range_of(rule.band, clip_to_band(setpoint, rule.band))
    if inside is None:  # pragma: no cover - clip_to_band always lands on an edge
        return (setpoint, setpoint)
    low, high = max(inside[0], low_cap), min(inside[1], high_cap)
    if low > high:
        # The band and the capacity do not overlap; the capacity wins.
        value = min(max(setpoint, low_cap), high_cap)
        return (value, value)
    return (low, high)


def _is_producer(capacity: tuple[float, float]) -> bool:
    """Return whether a device can only produce, such as a PV panel, by its capacity in numbers."""
    return capacity[1] <= 0


def band_limits(
    rule: ReactionRule | None,
    plan: float,
    *,
    capacity: tuple[Quantity, Quantity],
    unit: str,
    control: Control = "limits",
    setpoint: float | None = None,
    curtail: bool = False,
    clipped: bool = False,
    room: float = 0.0,
) -> tuple[float, float]:
    """Return the ``(lower, upper)`` range a device is asked to keep to in one slot, in the schedule's unit.

    The range always lies within one range of the band, the one holding the setpoint (see :func:`mode_range`), and within the device's capacity.
    How much of that range the device gets depends on how it is steered:

    - ``"profile"``: the setpoint itself, ``(setpoint, setpoint)``; the device follows it.
    - ``"limits"``: a curtailment, from the setpoint towards zero: ``(max(mode low, 0), setpoint)`` for a setpoint at or above zero,
      and ``(setpoint, min(mode high, 0))`` below it.
      A device steered by limits chooses its own power within them, and such a device (a charger, a PV inverter) takes as much as it may;
      so the setpoint is its ceiling, and it may always do less, down to the edge of its mode (a charger's minimum current) or zero.
      The band's own floor stays, so a band that needs a device to charge at least so much (to reach a target) still says so.
    - ``"limits"``, for a producer (a device whose capacity reaches no higher than zero, such as a PV panel), unless ``curtail`` is set:
      ``(capacity low, setpoint)``, so that it produces all it can, and more sun than planned is not curtailed;
      only where the band has a range below the setpoint's, the low edge of the setpoint's range stays, so that the device is never asked to run in a hole.
      With ``curtail`` set, a producer is curtailed to its setpoint like any other device, ``(setpoint, min(mode high, 0))``;
      the control loop sets it where curtailment is needed.

    The hull of the band is never sent: the band reflects the device's own limits only, not the site's,
    so a greedy device given all of it would run past a grid limit the plan respects.
    A setpoint clipped to a grid limit (``clipped``) is not moved back into the band:
    the clip may take a device past its band's edge, such as below the floor a target sets, as the grid limit comes first.

    :param rule:     The slot's reaction rule, or None for a schedule without rules (the capacity then stands in for the band).
    :param plan:     The slot's plan value, in ``unit``.
    :param capacity: The device's lowest and highest power, such as ``("0 W", "11 kW")``.
    :param unit:     The schedule's unit, in which ``plan``, ``setpoint`` and the rule's numbers are given and the range is returned.
    :param control:  ``"limits"`` or ``"profile"``, as the device's :attr:`DeviceInfo.control`.
    :param setpoint: The setpoint, in ``unit``, after reacting; the plan value when not given.
    :param curtail:  Whether a producer steered by limits is held to its setpoint, rather than free to produce all it can.
    :param room:     For a curtailed producer, how much more it may produce than its setpoint, as the devices before it in the chain would take that up (see :class:`SiteLoop`).
    :param clipped:  Whether the setpoint is clipped to a grid limit, and so stays where the clip put it.
    :returns:        ``(lower, upper)``, in ``unit``.
    """
    _check_control(control)
    caps = _capacity_in(capacity, unit)
    value = plan if setpoint is None else setpoint
    value = min(max(value, caps[0]), caps[1])
    low, high = mode_range(rule, value, caps)
    if not clipped:
        value = min(max(value, low), high)
    if control == "profile":
        return (value, value)
    if _is_producer(caps) and not curtail:
        lower = caps[0]
        if rule is not None and not _is_point(rule.band):
            if any(caps[0] <= high < low for _, high in rule.band):
                lower = low
        return (min(lower, value), max(min(high, 0.0), value))
    if value >= 0:
        return (min(max(low, 0.0), value), value)
    if _is_producer(caps) and room > 0:
        return (max(caps[0], value - room), max(min(high, 0.0), value))
    return (value, max(min(high, 0.0), value))


def plan_limits(
    schedule: ReactionSchedule,
    *,
    start: datetime,
    until: datetime,
    capacity: tuple[Quantity, Quantity],
    control: Control = "limits",
    overrides: Mapping[int, tuple[float, LimitReason]] | None = None,
    curtail: Collection[int] = (),
    room: Mapping[int, float] | None = None,
) -> list[Limit]:
    """Return one limit per slot of a schedule, from ``start`` until ``until``, as :func:`band_limits` gives them.

    The first limit starts at ``start`` rather than at its slot's start, so that it can replace what a device holds now;
    the last ends at ``until`` or at the schedule's end, whichever comes first.
    The powers are written in the schedule's unit.

    :param schedule:  The schedule and its rules.
    :param start:     From when on, timezone-aware.
    :param until:     Until when, timezone-aware; normally when the rules go stale (see :meth:`FailsafeGate.fresh_until`).
    :param capacity:  The device's lowest and highest power, such as ``("0 W", "11 kW")``.
    :param control:   ``"limits"`` or ``"profile"``.
    :param overrides: Per slot index, a setpoint and a reason that replace the plan value and ``"plan"``,
                      such as the live reaction for the current slot or a clip to a grid limit.
    :param curtail:   The slot indices in which a producer steered by limits is held to its setpoint (see :func:`band_limits`).
    :param room:      Per curtailed slot index, how much more a producer may produce than its setpoint (see :func:`band_limits`).
    :returns:         The limits in order of time; empty when nothing lies between ``start`` and ``until``.
    """
    _check_control(control)
    overrides = overrides or {}
    limits: list[Limit] = []
    end = min(until, schedule.end)
    for index, (slot_start, plan, rule) in enumerate(schedule):
        slot_end = slot_start + schedule.resolution
        if slot_end <= start:
            continue
        if slot_start >= end:
            break
        setpoint, reason = overrides.get(index, (plan, "plan"))
        lower, upper = band_limits(
            rule,
            plan,
            capacity=capacity,
            unit=schedule.unit,
            control=control,
            setpoint=setpoint,
            curtail=index in curtail,
            clipped=reason in ("grid-limit", "ramp"),
            room=(room or {}).get(index, 0.0),
        )
        limits.append(
            Limit(
                start=max(slot_start, start),
                end=min(slot_end, end),
                lower=as_quantity(lower, schedule.unit),
                upper=as_quantity(upper, schedule.unit),
                reason=reason,
            )
        )
    return limits


def clip_to_site_limit(
    setpoints: Mapping[Device, float],
    floors: Mapping[Device, Sequence[float]],
    order: Sequence[Device],
    uncontrolled: float,
    limit: Quantity,
    unit: str,
    *,
    direction: SiteLimitDirection = "consumption",
    ceilings: Mapping[Device, Sequence[float]] | None = None,
) -> dict[Device, float]:
    """Return the setpoints moved, in chain order, until the site stays within a grid limit, towards the side that relieves it.

    The site's power is ``uncontrolled + Σ setpoints``, consumption positive.

    - ``"consumption"``: the excess ``site − limit`` is taken from the devices in ``order``, each lowered to its first floor (normally the low edge of the band range it is in);
      what is left is then taken down to each next floor in turn (normally its capacity low), again in order.
    - ``"production"``: the limit is on feed-in, given as a positive power, and the excess ``−site − limit`` is taken by raising the devices to their ``ceilings`` in the same way.
    - ``"both"``: a symmetric limit, on consumption and on feed-in alike.

    Setpoints that need no moving are returned as they are, and none is ever moved the other way.

    :param setpoints:    The setpoint per device, in ``unit``.
    :param floors:       Per device, the floors to lower it to, in turn, in ``unit``; a device without floors is not lowered.
    :param order:        The devices in the order they give way, normally the flex-model order.
    :param uncontrolled: The power at the meter that no device in ``setpoints`` accounts for, in ``unit``.
    :param limit:        The grid limit, as a positive power such as ``"8 kW"``.
    :param unit:         The unit of the numbers.
    :param direction:    Which way the limit applies: ``"consumption"``, ``"production"`` or ``"both"``.
    :param ceilings:     Per device, the ceilings to raise it to, in turn, in ``unit``; needed for a limit on production.
    :returns:            The setpoint per device.
    :raises ValueError:  For an unknown direction, or a limit on production without ceilings.
    """
    if direction not in SITE_LIMIT_DIRECTIONS:
        raise ValueError(
            f"direction should be one of {', '.join(SITE_LIMIT_DIRECTIONS)}, but got {direction!r}."
        )
    bound = to_unit(limit, unit, "limit")
    result = dict(setpoints)
    if direction in ("consumption", "both"):
        excess = uncontrolled + sum(result.values()) - bound
        _give_way(result, floors, order, excess, -1)
    if direction in ("production", "both"):
        if ceilings is None:
            raise ValueError("A limit on production needs the devices' ceilings.")
        excess = -(uncontrolled + sum(result.values())) - bound
        _give_way(result, ceilings, order, excess, +1)
    return result


def _give_way(
    result: dict[Device, float],
    steps: Mapping[Device, Sequence[float]],
    order: Sequence[Device],
    excess: float,
    sign: int,
) -> None:
    """Move the values in ``result`` towards their steps, in passes over the devices in order, until the excess is taken; lowering for sign -1, raising for +1."""
    passes = max((len(steps.get(device, ())) for device in order), default=0)
    for step in range(passes):
        for device in order:
            if excess <= 0:
                return
            device_steps = steps.get(device, ())
            if step >= len(device_steps):
                continue
            room = sign * (device_steps[step] - result[device])
            if room <= 0:
                continue
            taken = min(room, excess)
            result[device] += sign * taken
            excess -= taken
