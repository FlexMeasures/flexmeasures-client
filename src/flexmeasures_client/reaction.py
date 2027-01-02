"""Reaction rules served with a schedule, the pure functions that evaluate them, and the controller-side helpers.

FlexMeasures v1.2.0 serves, next to a schedule's ``values``, a ``reaction`` array with one rule per slot for each device that opted in with ``react: true``:
a ``reference`` (the uncontrolled power the plan is balanced against) and a ``curve``, the device's setpoint per deviation from the reference,
as ``[deviation, setpoint]`` pairs, all in the schedule's unit (see FlexMeasures/flexmeasures#2965 and FlexMeasures/flexmeasures-client#297),
with the groups of devices the device belongs to (FlexMeasures/flexmeasures#2986, see :class:`GroupLimit`).
A home controller evaluates the curve locally at meter speed: ``setpoint = curve(deviation)`` (see :func:`curve_at`).
The curve is linear between two points and flat beyond its ends; a repeated deviation is a jump between two operation modes.
The deviation is what the uncontrolled part of the meter shows against the reference, ``(meter − Σ device power) − reference``,
the deviation from the balance point the plan rests on,
with ``Σ device power`` summed over the devices that got reaction rules (that set ``react``), and over no others:
a flexible device without ``react`` is part of the reference (its plan is in it), so it is uncontrolled as this rule sees it.
Signs are those of the schedule values: consumption positive, so import at the connection is positive.

This module is experimental, as the reaction rules are on the server: their format and this module's API may still change in a minor release, without a deprecation period.

The rule functions (:func:`parse_reaction`, :func:`react`, :func:`unabsorbed`, :func:`clip_to_band`, :func:`residuals`) are pure: no timers, no state, no I/O.
So are :func:`phase_bounds` and :func:`phase_flows_after`, which need no rule: they bound a setpoint by the live flow on each phase of the connection.
Four helpers hold the little state a live controller needs between samples, and nothing more:
:class:`ExitGate` the current excursion outside the band, :class:`DriftGate` the energy absorbed since the last plan,
:class:`Smoother` the window of recent samples, and :class:`ModePolicy` the operation mode the device is in.
None of them does I/O.
Their power and energy parameters carry a unit, as in ``"230 W"`` or ``"0.1 kWh"`` (see :func:`to_unit`),
converted once to the unit of the values they are fed.
Deadbands on commands and the devices' own settle times belong to the device drivers in the controller.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from numbers import Real
from typing import TypeVar

import pandas as pd

from flexmeasures_client.units import _EXAMPLE, _UNITS, Quantity, to_unit

__all__ = [
    "Range",
    "ReactionRule",
    "ReactionSchedule",
    "InvalidReactionError",
    "parse_reaction",
    "clip_to_band",
    "react",
    "unabsorbed",
    "residuals",
    "cap_to_bounds",
    "curve_at",
    "curve_slope",
    "group_bounds",
    "GroupLimit",
    "phase_bounds",
    "phase_flows_after",
    "convert_reaction_units",
    "ExitGate",
    "DriftGate",
    "TargetWindow",
    "Smoother",
    "ModePolicy",
    "SwitchingProfile",
    "SWITCHING_PROFILES",
    "switching_profile",
    "Quantity",
    "to_unit",
]

Range = tuple[float, float]
"""One allowed range of a band, as ``(low, high)``; both sides are finite numbers."""

Device = TypeVar("Device", bound=Hashable)
Phase = TypeVar("Phase", bound=Hashable)


#: The largest difference between two deviations of a curve that is still taken as one deviation: a jump, rather than a segment through a hole.
CURVE_JUMP_TOLERANCE = 1e-9


def _resolve(
    value: Quantity | None, unit: str | None, kind: str, owner: str, name: str
) -> float:
    """Return a parameter of a helper as a number in the unit of the values it is fed, or that unit times hours for an energy.

    The parameter is a string with its unit, converted with the helper's ``unit``; ``None`` is zero, which needs no unit.
    """
    if unit is not None and (unit not in _UNITS or _UNITS[unit][0] != "power"):
        raise ValueError(
            f"{owner}.unit should be a power unit (W, kW or MW), but got {unit!r}."
        )
    if value is None:
        return 0.0
    if not isinstance(value, str):
        raise TypeError(
            f"{owner}.{name} should be a string with its unit, such as {_EXAMPLE[kind]!r}, but got {value!r}."
        )
    if unit is None:
        raise ValueError(
            f"{owner}.{name} is given as {value!r}, so {owner} needs to know the unit of the values it is fed: "
            f"pass unit=..., normally the schedule's unit."
        )
    return to_unit(value, unit if kind == "power" else f"{unit}h", f"{owner}.{name}")


class InvalidReactionError(ValueError):
    """Raised when a schedule's ``reaction`` array does not match the contract."""


@dataclass(frozen=True)
class GroupLimit:
    """A group of devices that a device belongs to (a feeder, a hybrid inverter), with its own reference and range, for one schedule slot.

    :param group:     The group's reference in the flex-model, as a label, such as ``"asset:12"`` for ``{"asset": 12}``.
    :param members:   The power sensor IDs of the group's devices (served as sensor references, such as ``{"sensor": 15}``).
    :param reference: The group's planned flow, in the schedule's unit.
    :param low:       The lowest deviation of the group's flow from its reference (``-inf`` where it has no lower limit).
    :param high:      The highest deviation of the group's flow from its reference (``inf`` where it has no upper limit).
    :raises InvalidReactionError: When there are shares, but not one per member, each above 0 and up to 1.
    """

    group: str
    members: tuple[int, ...]
    reference: float
    low: float = -math.inf
    high: float = math.inf
    #: Where a breach-priced limit narrows the range: how far the group's flow pays to deviate per deviation of the uncontrolled power,
    #: as ``(deviation, group deviation)`` points read like a curve (see :func:`curve_at`), so the group gives way where breaching its limit pays (see :func:`group_bounds`).
    #: The server keeps the curve within the group's hard power capacity.
    curve: tuple[tuple[float, float], ...] | None = None
    #: The share of each member's power that counts towards the group, in the order of ``members``, such as a third for a three-phase device on one phase of a connection.
    #: Empty where every member counts in full.
    shares: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        if not self.shares:
            return
        if len(self.shares) != len(self.members):
            raise InvalidReactionError(
                f"Group {self.group} has {len(self.shares)} shares for {len(self.members)} members; expected one per member."
            )
        for member, share in zip(self.members, self.shares):
            if not 0 < share <= 1:
                raise InvalidReactionError(
                    f"Group {self.group}: the share of sensor {member} should be above 0 and up to 1, but got {share}."
                )

    def share(self, sensor_id: int | None) -> float:
        """The share of a device's power that counts towards the group, by its power sensor ID; 1 for a device that is not among the members."""
        if self.shares and sensor_id in self.members:
            return self.shares[self.members.index(sensor_id)]
        return 1.0

    def room(self, deviation: float | None = None) -> tuple[float, float]:
        """The range the group's flow may deviate within at a deviation of the uncontrolled power: its range, widened as far as its curve goes."""
        low, high = self.low, self.high
        if self.curve and deviation is not None:
            move = curve_at(self.curve, deviation, plan=0.0)
            high = max(high, move)
            low = min(low, move)
        return low, high


@dataclass(frozen=True)
class ReactionRule:
    """The reaction rule for one device and one schedule slot, as FlexMeasures v1.2.0 serves it.

    :param reference: The uncontrolled power the plan is balanced against, in the schedule's unit:
                      usually the forecast, and where the operation modes make the plan miss the kink, the balance point.
    :param curve:     The device's setpoint per deviation from the reference, as ``(deviation, setpoint)`` points with ascending deviations,
                      a repeated deviation being a jump between two operation modes (see :func:`curve_at`).
    :param groups:    The groups of devices the device belongs to, each to be kept within its range (see :func:`group_bounds`).
    :raises InvalidReactionError: When the curve is empty or its deviations do not ascend.

    Two fields are derived from the curve:
    ``band``, the setpoints the curve reaches, as sorted, disjoint ``(low, high)`` ranges, one per operation mode (a band with more than one range has holes);
    and ``reacts``, whether the curve moves at all, which a flat curve does not: such a device follows its plan.
    """

    reference: float
    curve: Sequence[tuple[float, float]]
    groups: Sequence[GroupLimit] = ()
    #: The setpoints the curve reaches, one range per operation mode.
    band: list[Range] = field(init=False)
    #: Whether the curve moves at all; a device whose curve is flat follows its plan.
    reacts: bool = field(init=False)

    def __post_init__(self) -> None:
        curve = _normalise_curve(
            [(float(d), float(s)) for d, s in self.curve], "ReactionRule.curve"
        )
        band = _curve_reach(curve)
        object.__setattr__(self, "reference", float(self.reference))
        object.__setattr__(self, "curve", curve)
        object.__setattr__(self, "groups", tuple(self.groups))
        object.__setattr__(self, "band", band)
        object.__setattr__(self, "reacts", band[0][0] != band[-1][1])

    def react_to(
        self, p: float, residual: float, current: Range | None = None
    ) -> float:
        """Return the setpoint for this slot, given the plan value and the residual handed to the device.

        See :func:`react`.
        """
        return react(self, p, residual, current)

    def contains(self, value: float) -> bool:
        """Return whether the value lies within one of the band's ranges."""
        return _contains(self.band, value)


@dataclass(frozen=True)
class ReactionSchedule:
    """A schedule paired with its reaction rules, as served by FlexMeasures.

    Build one with :meth:`from_schedule` from the dictionary that ``get_schedule`` returns.
    ``rules`` is ``None`` for a schedule served without rules, in which case every slot follows the plan.

    :param start:      Start of the first slot.
    :param resolution: Length of each slot.
    :param unit:       The unit of the values, references, band edges and curves.
    :param values:     The planned power per slot.
    :param rules:      The reaction rule per slot, or ``None`` when the schedule has none.
    :param sensor:     The sensor the schedule is for, when the schedule names it.
    """

    start: datetime
    resolution: timedelta
    unit: str
    values: list[float]
    rules: list[ReactionRule] | None = None
    sensor: int | None = None

    @classmethod
    def from_schedule(cls, schedule: Mapping) -> ReactionSchedule:
        """Parse a schedule dictionary, with or without a ``reaction`` array.

        :raises InvalidReactionError: When the ``reaction`` array is present but invalid.
        """
        values = [float(v) for v in schedule["values"]]
        duration = pd.Timedelta(schedule["duration"]).to_pytimedelta()
        # An empty schedule has no slots to divide the duration over, so the duration is kept as the resolution.
        resolution = duration / len(values) if values else duration
        return cls(
            start=pd.Timestamp(schedule["start"]).to_pydatetime(),
            resolution=resolution,
            unit=schedule["unit"],
            values=values,
            rules=parse_reaction(schedule),
            sensor=schedule.get("sensor"),
        )

    @property
    def has_rules(self) -> bool:
        """Return whether the server served reaction rules with this schedule."""
        return self.rules is not None

    @property
    def end(self) -> datetime:
        """Return the end of the last slot."""
        return self.start + self.resolution * len(self.values)

    def __len__(self) -> int:
        return len(self.values)

    def __iter__(self) -> Iterator[tuple[datetime, float, ReactionRule | None]]:
        """Yield ``(slot start, plan value, rule)`` per slot, with the rule ``None`` for a schedule without rules."""
        for index, value in enumerate(self.values):
            rule = self.rules[index] if self.rules is not None else None
            yield self.start + self.resolution * index, value, rule

    def slot(self, when: datetime) -> int:
        """Return the index of the slot that contains the given moment.

        :raises IndexError: When the moment falls outside the schedule.
        """
        if when.tzinfo is None or self.start.tzinfo is None:
            raise ValueError("Compare timezone-aware datetimes only.")
        if not self.start <= when < self.end:
            raise IndexError(f"{when.isoformat()} falls outside the schedule.")
        return int((when - self.start) // self.resolution)

    def react_at(
        self, when: datetime, residual: float, current: Range | None = None
    ) -> float:
        """Return the setpoint at the given moment, following the plan where the schedule has no rules.

        :param current: The range the device is in now; see :func:`react`.
        :raises IndexError: When the moment falls outside the schedule.
        """
        index = self.slot(when)
        p = self.values[index]
        if self.rules is None:
            return p
        return react(self.rules[index], p, residual, current)


def parse_reaction(schedule: Mapping) -> list[ReactionRule] | None:
    """Parse the ``reaction`` array of a schedule dictionary into one rule per slot.

    Every plan value must lie in its own band, within half a watt (a planner rounds its output),
    since the rule rests on the plan being feasible; an array where one does not is refused as a whole.
    Each entry needs its ``reference`` and its ``curve``;
    the ``react`` share and ``band`` that FlexMeasures v1.2.0 still serves for older clients follow from the curve, and are ignored.
    The rules are read as consumption positive, so a response whose ``sign-convention`` states another convention is refused rather than misread;
    a response without one (from a server before v1.2.0) is read as consumption positive.

    :param schedule: The dictionary that ``get_schedule`` returns, with ``values`` and possibly ``reaction``.
    :returns:        One rule per value, or ``None`` when the schedule carries no ``reaction``.
    :raises InvalidReactionError: When ``reaction`` is not a list with exactly one valid entry per value,
                                  when a plan value lies outside its band,
                                  or when the response states a sign convention other than ``consumption-positive``.
    """
    reaction = schedule.get("reaction")
    if reaction is None:
        return None
    sign_convention = schedule.get("sign-convention", "consumption-positive")
    if sign_convention != "consumption-positive":
        raise InvalidReactionError(
            f"The schedule states sign-convention {sign_convention!r}; reaction rules are read as consumption-positive only."
        )
    if not isinstance(reaction, (list, tuple)):
        raise InvalidReactionError(
            f"Expected the schedule's reaction to be a list, but got {type(reaction).__name__}."
        )
    values = schedule.get("values")
    if values is None:
        raise InvalidReactionError("A schedule with a reaction needs values.")
    if len(reaction) != len(values):
        raise InvalidReactionError(
            f"The schedule's reaction has {len(reaction)} entries for {len(values)} values; expected one per value."
        )
    rules = [_parse_rule(entry, index) for index, entry in enumerate(reaction)]
    tolerance = _plan_tolerance(schedule.get("unit"))
    for index, (value, rule) in enumerate(zip(values, rules)):
        if not any(
            low - tolerance <= value <= high + tolerance for low, high in rule.band
        ):
            raise InvalidReactionError(
                f"Reaction entry {index}: the plan value {value} lies outside its band {rule.band}."
            )
    return rules


PLAN_TOLERANCE_W = 0.5
"""How far a plan value may lie outside its band and still count as inside, in watts: the planner's rounding."""


def _plan_tolerance(unit: object) -> float:
    """Return the plan tolerance in the schedule's unit, half a watt, or 0.0005 schedule units for a unit that is not a power unit."""
    per_watt = {"W": 1.0, "kW": 1e-3, "MW": 1e-6}
    if isinstance(unit, str) and unit in per_watt:
        return PLAN_TOLERANCE_W * per_watt[unit]
    return 0.0005


def _parse_rule(entry: object, index: int) -> ReactionRule:
    """Parse one entry of the ``reaction`` array."""
    if not isinstance(entry, Mapping):
        raise InvalidReactionError(
            f"Reaction entry {index} should be an object, but got {type(entry).__name__}."
        )
    if "reference" not in entry:
        raise InvalidReactionError(f"Reaction entry {index} misses reference.")
    if entry.get("curve") is None:
        raise InvalidReactionError(
            f"Reaction entry {index} misses its curve; FlexMeasures serves one from v1.2.0 on."
        )
    # The band is what the curve reaches: a served band derived from it with float noise across a jump would merge two modes,
    # and the mode policy would then let the device switch between them at will.
    # So a served react and band are ignored, as is any other key.
    return ReactionRule(
        reference=_number(entry["reference"], f"reaction entry {index}: reference"),
        curve=_parse_curve(entry["curve"], index),
        groups=_parse_groups(entry.get("groups"), index),
    )


def _group_label(reference: object, position: int) -> str:
    """A group's reference, as the flex-model's ``group`` field gives it (such as ``{"asset": 8}``), as a label (``"asset:8"``) for logs."""
    if isinstance(reference, Mapping) and len(reference) == 1:
        ((kind, value),) = reference.items()
        return f"{kind}:{value}"
    return str(position if reference is None else reference)


def _parse_groups(groups: object, index: int) -> tuple[GroupLimit, ...]:
    """Parse the ``groups`` of a reaction entry: absent is no groups."""
    if groups is None:
        return ()
    if not isinstance(groups, (list, tuple)):
        raise InvalidReactionError(
            f"Reaction entry {index}: groups should be a list, but got {type(groups).__name__}."
        )
    result = []
    for position, group in enumerate(groups):
        where = f"reaction entry {index}: group {position}"
        if not isinstance(group, Mapping):
            raise InvalidReactionError(f"{where} should be an object.")
        span = group.get("range")
        if not isinstance(span, (list, tuple)) or len(span) != 2:
            raise InvalidReactionError(f"{where}: range should be a [low, high] pair.")
        low = -math.inf if span[0] is None else _number(span[0], f"{where}: low")
        high = math.inf if span[1] is None else _number(span[1], f"{where}: high")
        if low > high:
            raise InvalidReactionError(
                f"{where} has its low ({low}) above its high ({high})."
            )
        members = group.get("members") or []
        if not isinstance(members, (list, tuple)) or not all(
            isinstance(m, Mapping)
            and isinstance(m.get("sensor"), int)
            and not isinstance(m.get("sensor"), bool)
            for m in members
        ):
            raise InvalidReactionError(
                f'{where}: members should be sensor references, such as {{"sensor": 15}}.'
            )
        # A member that counts in full comes without a share.
        shares = tuple(
            (
                _number(m["share"], f"{where}: share of sensor {m['sensor']}")
                if m.get("share") is not None
                else 1.0
            )
            for m in members
        )
        curve = (
            _parse_curve(group["curve"], index)
            if group.get("curve") is not None
            else None
        )
        result.append(
            GroupLimit(
                group=_group_label(group.get("group"), position),
                members=tuple(m["sensor"] for m in members),
                reference=_number(group.get("reference"), f"{where}: reference"),
                low=low,
                high=high,
                curve=curve,
                shares=shares if any(share != 1 for share in shares) else (),
            )
        )
    return tuple(result)


def group_bounds(
    rule: ReactionRule,
    sensor_id: int | None,
    p: float,
    departures: Mapping[int, float],
    deviation: float | None = None,
) -> tuple[float, float]:
    """Return the lowest and highest setpoint that keeps each of the device's groups within its range, given what the group's other members do.

    Pure and stateless.
    A group's flow is its reference plus the departures of its members from their plans, each counting for its share (see :attr:`GroupLimit.shares`);
    so the device may depart from its own plan by the group's range less the shares of the other members' departures, divided by its own share.
    A member not in ``departures`` (a device the controller does not know) counts at its plan.

    :param rule:       The slot's reaction rule.
    :param sensor_id:  The device's own power sensor ID, which is no other member. A device that is not among a group's members counts in full there.
    :param p:          The device's plan for the slot.
    :param departures: Per power sensor ID, what the device runs (or is about to be commanded) less its plan.
    :param deviation:  The deviation of the uncontrolled power from the reference, for a group with a breach-priced limit, which gives way as far as its curve goes (see :meth:`GroupLimit.room`).
    :returns:          ``(low, high)``, infinite where no group limits the device that way.
    """
    low, high = -math.inf, math.inf
    for group in rule.groups:
        group_low, group_high = group.room(deviation)
        others = sum(
            group.share(member) * departures.get(member, 0.0)
            for member in group.members
            if member != sensor_id
        )
        own_share = group.share(sensor_id)
        low = max(low, p + (group_low - others) / own_share)
        high = min(high, p + (group_high - others) / own_share)
    return low, high


def cap_to_bounds(
    value: float, low: float, high: float, band: Sequence[Range]
) -> float:
    """Return the value capped to ``[low, high]``, and moved out of a hole of the band to the nearest edge within those bounds.

    Pure and stateless.
    Where no range of the band reaches within the bounds, the nearest point of the band to them is taken, so the device never runs in a hole.
    So the band decides how far a device can give way:
    pass every power the device can run at, including off, rather than only what its curve reaches (:attr:`ReactionRule.band`).

    Bounds with ``low`` above ``high`` leave no value that meets both, and are not refused here:
    the result is then ``high``, as if there were no ``low``, or an edge of the band where ``high`` lies in a hole.
    Check for them first, and see :func:`phase_bounds` for what to do instead.
    """
    if low <= value <= high and (not band or _contains(band, value)):
        return value
    capped = min(max(value, low), high)
    if not band or _contains(band, capped):
        return capped
    within = [
        (max(lo, low), min(hi, high)) for lo, hi in band if lo <= high and hi >= low
    ]
    if within:
        return min(
            (edge for r in within for edge in r), key=lambda edge: abs(edge - capped)
        )
    return min(
        (edge for r in band for edge in r),
        key=lambda edge: max(low - edge, edge - high, 0.0),
    )


def phase_bounds(
    limits: Mapping[Phase, float | Range],
    measured: Mapping[Phase, float],
    power: float,
    shares: Mapping[Phase, float],
) -> Range:
    """Return the lowest and highest setpoint of a device that keep each of its phases within its limits, given the flow measured on each phase of the connection.

    Pure and stateless.
    A phase's flow moves by the device's share on it for each unit that the device moves,
    so the room left on the phase, divided by the share, is how far the device may move:

        high = power + min over its phases of (highest flow − measured flow) / share
        low  = power + max over its phases of (lowest flow − measured flow) / share

    This needs no reaction rule and no plan, so it also covers loads that FlexMeasures does not know about.
    Give the result to :func:`cap_to_bounds`, after the curve, with every power the device can run at as the band.
    For several devices, see :func:`phase_flows_after`.

    It replaces neither a fuse nor hardware load balancing: it acts only as fast as the controller measures, commands and gets a response.

    **Conflicting phases.**
    When one phase needs the device to go down and another needs it to go up by more than there is room for, no setpoint keeps both within their limits,
    and ``low`` comes out above ``high``.
    Check for that before capping, as :func:`cap_to_bounds` would favour ``high``.
    The recommended answer is to cap the device's present power, rather than the curve's value, to the bounds the other way around::

        if low > high:
            setpoint = cap_to_bounds(power, high, low, band)

    That relieves one phase as far as the other has room, and keeps the device where it is when both are over their limits already,
    so it makes no phase worse (unless a hole in the band is in the way).
    What remains is for devices on fewer phases to solve.

    **Units and signs.**
    Consumption is positive, so import is positive and export negative, for flows, limits and the device alike.
    Any unit will do, such as amperes or kilowatts, as long as limits and measured flows share one,
    and ``power`` is in the unit of the setpoint, with ``shares`` in units of flow per unit of setpoint:

    - in kilowatts, a balanced three-phase device has a share of 1/3 on each phase, and a single-phase device a share of 1 on its phase;
    - in amperes, with a setpoint in amperes per phase, as chargers take it, a balanced three-phase device has a share of 1 on each phase.

    :param limits:      Per phase of the connection, the largest flow in either direction, or a ``(lowest, highest)`` pair where import and export differ; an infinite side does not limit.
    :param measured:    Per phase of the connection, the flow measured on it, of everything on the phase, including the device.
    :param power:       The device's own flow, from the same moment as ``measured``: what it runs at, not its setpoint.
    :param shares:      Per phase of the connection (which need not be the phase of that name at the device), how much its flow changes for each unit the device changes.
                        A phase with a share of 0, or left out, is ignored, also when its flow is unknown.
    :returns:           ``(low, high)``, with ``low`` above ``high`` when phases conflict.
    :raises ValueError: When a share is negative or no share is above 0, when a phase with a share lacks a limit or a measured flow,
                        or when a number is missing, NaN, or (except for a limit) infinite.
    """
    power = _finite(power, "the device's power")
    low, high = -math.inf, math.inf
    for phase, share in _used_shares(shares).items():
        lowest, highest = _phase_limit(limits, phase)
        flow = _phase_flow(measured, phase)
        low = max(low, power + (lowest - flow) / share)
        high = min(high, power + (highest - flow) / share)
    return low, high


def phase_flows_after(
    measured: Mapping[Phase, float], move: float, shares: Mapping[Phase, float]
) -> dict[Phase, float]:
    """Return the flow per phase once a device has made a move, to bound the next device with.

    Pure and stateless.
    Walk the devices in the order in which they react, and count each move just commanded before bounding the next device,
    so that no two devices take the same room, nor both make up for the same overload::

        flows = measured
        for device in order:
            low, high = phase_bounds(limits, flows, power[device], shares[device])
            ...  # the setpoint from the curve, capped to these bounds
            flows = phase_flows_after(flows, setpoint - power[device], shares[device])

    Start each walk from a new measurement, as the moves counted in the previous walk are in it once the devices have made them.
    Count a move of 0 for a device that does not follow its setpoints: relief that never comes would hide the overload from the devices after it.

    :param measured:    Per phase of the connection, the flow measured on it, or as returned for the previous device.
    :param move:        The device's setpoint less its own flow, as given to :func:`phase_bounds`.
    :param shares:      The device's share per phase of the connection, as for :func:`phase_bounds`.
    :returns:           A new mapping, with the phases without a share as they were.
    :raises ValueError: As for :func:`phase_bounds`.
    """
    move = _finite(move, "the device's move")
    flows = dict(measured)
    for phase, share in _used_shares(shares).items():
        flows[phase] = _phase_flow(measured, phase) + share * move
    return flows


def _finite(value: object, what: str) -> float:
    """Return a number given by the caller as a float, refusing a missing, NaN or infinite one."""
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"Expected a number for {what}, but got {value!r}.")
    if not math.isfinite(value):
        raise ValueError(f"Expected a finite number for {what}, but got {value!r}.")
    return float(value)


def _used_shares(shares: Mapping[Phase, float]) -> dict[Phase, float]:
    """Return the shares above 0, after checking all of them."""
    used = {}
    for phase, value in shares.items():
        share = _finite(value, f"the share on phase {phase!r}")
        if share < 0:
            raise ValueError(
                f"The share on phase {phase!r} should not be negative, but got {value!r}."
            )
        if share > 0:
            used[phase] = share
    if not used:
        # Without a phase, nothing would bound the device, which would silently switch the guard off.
        raise ValueError(
            "The device should have a share above 0 on at least one phase."
        )
    return used


def _phase_flow(measured: Mapping[Phase, float], phase: Phase) -> float:
    """Return the flow measured on a phase that the device is on."""
    if phase not in measured:
        raise ValueError(
            f"The device has a share on phase {phase!r}, which has no measured flow."
        )
    return _finite(measured[phase], f"the measured flow on phase {phase!r}")


def _phase_limit(limits: Mapping[Phase, float | Range], phase: Phase) -> Range:
    """Return the lowest and highest flow allowed on a phase that the device is on; either may be infinite."""
    if phase not in limits:
        raise ValueError(
            f"The device has a share on phase {phase!r}, which has no limit."
        )
    limit = limits[phase]
    sides = tuple(limit) if isinstance(limit, (tuple, list)) else (limit,)
    if len(sides) not in (1, 2) or any(
        isinstance(side, bool) or not isinstance(side, Real) or math.isnan(side)
        for side in sides
    ):
        raise ValueError(
            f"The limit on phase {phase!r} should be a number or a (lowest, highest) pair, but got {limit!r}."
        )
    low, high = (-sides[0], sides[0]) if len(sides) == 1 else sides
    if low > high or low == math.inf or high == -math.inf:
        raise ValueError(
            f"The limit on phase {phase!r} should be 0 or more, or a pair with the lowest flow first, but got {limit!r}."
        )
    return float(low), float(high)


def _parse_curve(curve: object, index: int) -> tuple[tuple[float, float], ...]:
    """Parse the ``curve`` of a reaction entry, or of one of its groups."""
    where = f"reaction entry {index}: curve"
    if not isinstance(curve, (list, tuple)) or not curve:
        raise InvalidReactionError(
            f"{where} should be a non-empty list of [deviation, setpoint] pairs."
        )
    points = []
    for i, point in enumerate(curve):
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise InvalidReactionError(
                f"{where}: point {i} should be a [deviation, setpoint] pair."
            )
        points.append(
            (
                _number(point[0], f"{where}: point {i}: deviation"),
                _number(point[1], f"{where}: point {i}: setpoint"),
            )
        )
    return _normalise_curve(points, where)


def _normalise_curve(
    points: list[tuple[float, float]], where: str
) -> tuple[tuple[float, float], ...]:
    """Check that a curve has points with ascending deviations, and return it with every jump's deviations made equal.

    :raises InvalidReactionError: When the curve is empty or its deviations do not ascend.
    """
    if not points:
        raise InvalidReactionError(
            f"{where} should have at least one (deviation, setpoint) point."
        )
    if any(b[0] < a[0] for a, b in zip(points, points[1:])):
        raise InvalidReactionError(f"{where} should have ascending deviations.")
    # Two points whose deviations differ by float noise are a jump: repeat the deviation, so that no segment runs through the hole between two modes.
    for i in range(1, len(points)):
        if points[i][0] - points[i - 1][0] <= CURVE_JUMP_TOLERANCE:
            points[i] = (points[i - 1][0], points[i][1])
    return tuple(points)


def _curve_reach(curve: Sequence[tuple[float, float]]) -> list[Range]:
    """Return the setpoints a curve reaches, as sorted, disjoint ranges."""
    ranges = [(s, s) for _, s in curve]
    for (d0, s0), (d1, s1) in zip(curve, curve[1:]):
        if d1 > d0:
            ranges.append((min(s0, s1), max(s0, s1)))
    merged: list[Range] = []
    for low, high in sorted(ranges):
        if merged and low <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], high))
        else:
            merged.append((low, high))
    return merged


def _number(value: object, where: str) -> float:
    """Return the value as a float, refusing anything that is not a plain number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidReactionError(f"Expected a number for {where}, but got {value!r}.")
    if not math.isfinite(value):
        # Python's json reads NaN and Infinity, which are no part of the contract.
        raise InvalidReactionError(
            f"Expected a finite number for {where}, but got {value!r}."
        )
    return float(value)


def _contains(band: Sequence[Range], value: float) -> bool:
    """Return whether the value lies within one of the band's ranges."""
    return _range_containing(band, value) is not None


def _range_containing(band: Sequence[Range], value: float) -> Range | None:
    """Return the range of the band that contains the value, or None."""
    for low, high in band:
        if low <= value <= high:
            return (low, high)
    return None


def _side(r: Range | None) -> int:
    """Return the side of zero a mode lies on: -1 for discharging, 1 for charging, 0 for a mode that holds zero (idle)."""
    if r is None:
        return 0
    low, high = r
    if low <= 0 <= high:
        return 0
    return 1 if low > 0 else -1


def _same_mode(a: Range | None, b: Range | None) -> bool:
    """Return whether two ranges are the same operation mode: on the same side of zero and overlapping, so that a mode survives a band whose edges moved."""
    if a is None or b is None:
        return False
    return _side(a) == _side(b) and a[0] <= b[1] and b[0] <= a[1]


def clip_to_band(
    value: float,
    band: Sequence[Range],
    current: Range | None = None,
    towards: float | None = None,
) -> float:
    """Clip a value to a band, which is a list of allowed ranges.

    A value inside one of the ranges is returned as is.
    A value in a hole between ranges becomes the edge of that hole on the side of the range the device is in now, ``current``:
    the device stays on its side of the dead zone rather than crossing it for a value that happens to lie nearer to the far edge.
    A value beyond the outermost edge becomes that edge.
    Without ``current``, or with one that leaves no edge on its side (a range the band does not have), the nearest edge wins, and when two edges are equally near the one on the side of ``towards``,
    which callers set to the plan value; without ``towards``, or with it equally far from both, the lower edge wins.
    An empty band leaves no room at all, so the value is returned as is.

    :param value:   The value to clip.
    :param band:    The allowed ranges.
    :param current: The range the device is in now, as ``(low, high)``; see :class:`ModePolicy` for keeping track of it.
    :param towards: Which side to prefer on a tie, when no current range is given.
    :returns:       The allowed value the value is rounded to.
    """
    if not band or _contains(band, value):
        return value
    if current is not None:
        low_c, high_c = current
        if value < low_c:
            edges = [low for low, _ in band if low > value]
            if edges:
                return min(edges)
        else:
            edges = [high for _, high in band if high < value]
            if edges:
                return max(edges)
        # A current range the band does not have (a stale mode) can leave no edge on its side: then the nearest edge wins.
    nearest: list[float] = []
    nearest_distance: float | None = None
    for low, high in band:
        if value < low:
            edge = low
        elif value > high:
            edge = high
        else:
            continue  # the value is inside this range
        distance = abs(edge - value)
        if nearest_distance is None or distance < nearest_distance:
            nearest, nearest_distance = [edge], distance
        elif distance == nearest_distance:
            nearest.append(edge)
    if not nearest:
        return value
    if len(nearest) == 1:
        return nearest[0]
    if towards is not None:
        preferred = [edge for edge in nearest if (edge - value) * (towards - value) > 0]
        if preferred:
            return min(preferred)
    return min(nearest)


def react(
    rule: ReactionRule, p: float, residual: float, current: Range | None = None
) -> float:
    """Return the setpoint for one device and slot: the curve's value at the residual, clipped to the band.

    Pure and stateless.
    A device whose curve is flat (see :attr:`ReactionRule.reacts`) follows its plan: the plan value is returned as is.
    A continuous answer in a hole of the band becomes the edge of that hole on the side of ``current``,
    the range the device is in now, which at the start of a slot is the range that contains ``p``;
    that is the default, so a stateless caller keeps the plan's side of every dead zone.
    Signs are those of the schedule values: consumption positive, so import at the connection is positive.

    :param rule:     The slot's reaction rule.
    :param p:        The slot's schedule value, in the rule's unit.
    :param residual: The deviation handed to this device, in the rule's unit; see :func:`residuals`.
                     With one reacting device, it is the deviation from the balance point itself: ``(meter − Σ device power) − reference``.
    :param current:  The range the device is in now, by default the one containing ``p``.
    :returns:        The setpoint, in the rule's unit.
    """
    if not rule.reacts:
        return p
    if current is None:
        current = _range_containing(rule.band, p)
    return clip_to_band(
        curve_at(rule.curve, residual, plan=p), rule.band, current, towards=p
    )


def curve_at(
    curve: Sequence[tuple[float, float]], residual: float, plan: float | None = None
) -> float:
    """Return the setpoint a curve gives for a residual: a pure function of the residual.

    Linear between two points, flat beyond the first and last; a repeated deviation is a jump, and right at it (within :data:`CURVE_JUMP_TOLERANCE`) the setpoint on the side of zero deviation applies.
    A jump at exactly zero deviation has no such side: there, the setpoint nearest the plan applies, so the device keeps to its plan, as FlexMeasures evaluates it.
    Without a plan, it is the first of the jump's points.
    Mode hysteresis is not the curve's: the device's :class:`ModePolicy` owns it (its dwell and timing limits).
    Curves of any number of points are evaluated alike, so a server may serve richer curves later.

    :param curve:    The curve, as ``(deviation, setpoint)`` points with ascending deviations.
    :param residual: The deviation handed to the device, after the devices before it in the chain (see :func:`residuals`).
    :param plan:     The device's schedule value, in the curve's unit; needed only for a jump at exactly zero deviation.
    :returns:        The setpoint.
    """
    # A device before this one may move just enough to keep the residual right at a jump, so a rounding error must not decide the side.
    at = [
        i for i, (d, _) in enumerate(curve) if abs(d - residual) <= CURVE_JUMP_TOLERANCE
    ]
    if len(at) > 1:
        residual = curve[at[0]][0]
    if residual < curve[0][0]:
        return curve[0][1]
    if residual > curve[-1][0]:
        return curve[-1][1]
    at = [i for i, (d, _) in enumerate(curve) if d == residual]
    if at:
        if residual == 0 and plan is not None:
            # A jump at exactly zero deviation: the point nearest the plan, whichever of the jump's points comes first.
            return min((curve[i][1] for i in at), key=lambda s: abs(s - plan))
        # Right at a jump, the setpoint on the side of zero deviation applies: the device moves only once it must.
        return curve[at[-1]][1] if residual < 0 else curve[at[0]][1]
    for (d0, s0), (d1, s1) in zip(curve, curve[1:]):
        if d0 < residual < d1:
            return s0 + (s1 - s0) * (residual - d0) / (d1 - d0)
    return curve[-1][1]


def curve_slope(curve: Sequence[tuple[float, float]], residual: float) -> float:
    """Return the curve's slope at a residual: how much of a further deviation the device absorbs there (negated), 0 where it lets it pass.

    Beyond the ends, and on a flat stretch, the slope is 0; right at a point, the slope of the segment on the side of zero deviation.
    """
    for (d0, s0), (d1, s1) in zip(curve, curve[1:]):
        if d1 <= d0:
            continue
        inside = d0 < residual < d1
        at_end = (residual == d1 and residual < 0) or (residual == d0 and residual >= 0)
        if inside or at_end:
            return (s1 - s0) / (d1 - d0)
    return 0.0


def unabsorbed(rule: ReactionRule, p: float, residual: float, setpoint: float) -> float:
    """Return what the device was asked to absorb and did not.

    Pure and stateless.
    This is what is left past the band, to feed to the :class:`ExitGate`:
    the part of the residual beyond the curve's end on its side of zero deviation (beyond zero, where the curve lies on the other side of it), plus how far the setpoint falls short of the curve's value,
    as when the mode policy holds the device in its mode, or the device cannot do what the curve asks right now.
    Within the curve's ends, and with the setpoint at the curve's value, nothing is left over, also on a flat stretch that lets a residual pass.
    A device that does not react absorbs nothing, so it leaves the whole residual over, wherever the single point of its flat curve lies.
    Only what is left in the residual's direction counts, so the result is 0 or has the residual's sign:
    a device that moves further than asked, such as an idle charger asked for 0.5 kW that starts at its 1.4 kW minimum,
    leaves nothing over: its overshoot is the price of its operation modes, which a new plan cannot take away.
    The next device in the chain is still given the whole residual minus what this device moved (see :func:`residuals`).

    :param rule:     The slot's reaction rule.
    :param p:        The slot's schedule value, in the rule's unit.
    :param residual: The deviation handed to this device, in the rule's unit.
    :param setpoint: The setpoint the device was commanded, in the rule's unit.
    :returns:        What the device left, in the rule's unit.
    """
    if rule.reacts:
        low, high = min(rule.curve[0][0], 0.0), max(rule.curve[-1][0], 0.0)
        asked = curve_at(rule.curve, residual, plan=p)
    else:
        low = high = 0.0
        asked = p
    left = (residual - min(max(residual, low), high)) + (setpoint - asked)
    if residual > 0:
        return max(left, 0.0)
    if residual < 0:
        return min(left, 0.0)
    return 0.0


def residuals(
    deviation: float,
    chain: Sequence[Device],
    plans: Mapping[Device, float],
    realized: Mapping[Device, float],
    setpoints: Mapping[Device, float] | None = None,
) -> dict[Device, float]:
    """Walk the devices in the order in which they react, and return the residual each device in the chain is given.

    Devices react in series.
    The residual for device ``i`` is the deviation at the meter plus every deviation from plan the chain did not cause,
    plus the deviations from plan of the devices before ``i`` in the chain:

        x_i = Δ + Σ_{j outside the chain}(d_j − p_j) + Σ_{j before i}(d_j − p_j) + Σ_{j after i}(d_j − s_j)
        r_i = the value closest to zero between x_i and x_i + (d_i − s_i)

    The chain is the devices that react in the slot (see :attr:`ReactionRule.reacts`), in the order in which they react;
    pass only those, as a device whose curve is flat sits outside the chain for the slot.
    A device in the chain deviates from its plan in two ways: by the move it was commanded (its setpoint ``s_j`` minus its plan),
    and by what it does beyond that, such as a curtailed PV that gets less sun than its setpoint allows, or an EV that stops charging early.
    Only the commanded move is the device's reaction, which the devices after it build on;
    what it does beyond its setpoint is a deviation like any other, handed to every other device in the chain, also to those before it.
    A device does not react to its own deviation beyond its setpoint, which it could not make up for itself,
    nor to the moves of the devices before it that make up for that deviation:
    of its residual with and without its own deviation beyond its setpoint, it is given the one closer to zero, or 0 where they lie on either side of it.
    So a battery that covers a PV's shortfall, with the PV after it, does not make the PV curtail against that cover,
    and a PV alone does not raise its setpoint without end to chase sun it does not get.
    That makes the residuals non-linear in the deviation where ``setpoints`` are given:
    pass the deviation in, rather than adding it to residuals computed for a deviation of 0.
    Without ``setpoints``, each device's realized power counts as its setpoint, so its whole deviation from its plan is its reaction.
    Each device applies its own curve to the residual it is given (see :func:`react`):
    the next is given the residual minus what the devices before it moved.

    :param deviation: Δ, the deviation of the uncontrolled part of the meter from the reference: ``(m − Σ d) − reference``.
    :param chain:    The devices that react, in order.
    :param plans:    The plan value per device that got reaction rules, chain or not.
                     Leave out flexible devices without ``react``: their plans are part of the reference, so passing them would count their deviations from plan twice.
    :param realized: The realized power per device in ``plans``.
    :param setpoints: The setpoint last commanded per device in the chain; a device left out counts its realized power as its setpoint.
    :returns:        The residual per device in the chain, in the chain's order.
    :raises KeyError: When a device in the chain or in ``plans`` lacks a plan or a realized power.
    """
    setpoints = setpoints or {}
    off_plan = {device: realized[device] - plan for device, plan in plans.items()}
    outside = sum(off for device, off in off_plan.items() if device not in chain)
    commanded = {
        device: setpoints.get(device, realized[device]) - plans[device]
        for device in chain
    }
    beyond = {device: off_plan[device] - commanded[device] for device in chain}
    result: dict[Device, float] = {}
    before = 0.0
    for device in chain:
        others_beyond = sum(beyond[other] for other in chain if other != device)
        without_own = deviation + outside + before + others_beyond
        with_own = without_own + beyond[device]
        low, high = min(without_own, with_own), max(without_own, with_own)
        result[device] = 0.0 if low <= 0 <= high else (low if low > 0 else high)
        before += commanded[device]
    return result


def convert_reaction_units(
    reaction: Sequence[Mapping], convert: Callable[[list[float]], list[float]]
) -> list[dict]:
    """Return the entries of a ``reaction`` array with reference, curve and groups converted.

    The same function converts the schedule's values,
    so that values, references and bands stay in one unit.

    :param reaction: The ``reaction`` array as served, one entry per slot.
    :param convert:  Converts a list of numbers from the served unit to the requested one.
    :returns:        New entries, with any other fields (such as a served ``react`` and ``band``, which :func:`parse_reaction` ignores) kept as they are.
    """
    converted = []
    for entry in reaction:
        new_entry = dict(entry)
        new_entry["reference"] = convert([entry["reference"]])[0]
        if entry.get("curve") is not None:
            deviations = convert([point[0] for point in entry["curve"]])
            setpoints = convert([point[1] for point in entry["curve"]])
            new_entry["curve"] = [list(point) for point in zip(deviations, setpoints)]
        if entry.get("groups"):
            new_entry["groups"] = [
                {
                    **group,
                    "reference": convert([group["reference"]])[0],
                    "range": [
                        None if side is None else convert([side])[0]
                        for side in group["range"]
                    ],
                    **(
                        {
                            "curve": [convert(list(point)) for point in group["curve"]],
                        }
                        if group.get("curve") is not None
                        else {}
                    ),
                }
                for group in entry["groups"]
            ]
        converted.append(new_entry)
    return converted


@dataclass
class ExitGate:
    """Decides when a residual left outside every band is worth a new plan.

    The reaction rule acts on every meter sample; this gate sits behind it and turns a residual
    that no device absorbed into at most one scheduling request per exit. It is the one piece of
    the loop that keeps state, so it lives here next to the pure functions, with its thresholds
    as plain parameters rather than as settings of the client: the controller that runs the loop
    constructs one gate per device chain and feeds it every sample.

    A retrigger is due when the residual has been outside the band, beyond ``tolerance``,
    for at least ``dwell`` (the slowest commanded device's settle time plus one sample,
    so a residual only counts once every device has had the chance to land) and the energy
    that went past the band meanwhile reaches ``min_energy``. The energy gate is what lets a
    kettle pass: a short peak costs a few cents, less than a scheduling run is worth,
    while an oven or a car that left still fires within minutes. Set ``min_energy`` to 0
    to fire on the dwell alone.

    After :meth:`request_sent` nothing fires until :meth:`plan_arrived` resets the gate,
    so at most one request is in flight, even when the residual wobbles. A residual back
    inside the band resets the exit; the next excursion starts counting from zero.

    :param dwell:      The settle time of the slowest commanded device plus one sample.
    :param min_energy: Energy past the band before a retrigger, such as ``"100 Wh"``.
    :param tolerance:  Residuals within this magnitude count as inside the band, such as ``"50 W"``.
    :param unit:       The unit of the residuals fed to :meth:`observe`, normally the schedule's unit;
                       needed, since ``min_energy`` and ``tolerance`` carry a unit.

    When :meth:`observe` returns True, ``reason`` says why, ``"band exit"``; :meth:`plan_arrived` clears it.
    """

    dwell: timedelta
    min_energy: Quantity = "100 Wh"
    tolerance: Quantity = "50 W"
    unit: str | None = None
    exited_at: datetime | None = None
    energy_outside: float = 0.0
    in_flight: bool = False
    reason: str | None = None
    _last_seen: datetime | None = None
    _min_energy: float = field(init=False, repr=False)
    _tolerance: float = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._min_energy = _resolve(
            self.min_energy, self.unit, "energy", "ExitGate", "min_energy"
        )
        self._tolerance = _resolve(
            self.tolerance, self.unit, "power", "ExitGate", "tolerance"
        )

    @property
    def outside_for(self) -> timedelta:
        """Return how long the current excursion has lasted as of the latest sample, or zero when the residual is inside the band."""
        if self.exited_at is None or self._last_seen is None:
            return timedelta(0)
        return self._last_seen - self.exited_at

    def observe(self, when: datetime, residual: float) -> bool:
        """Feed one meter sample; return True when a retrigger is due now.

        :param when:     The sample's time; samples must be fed in order.
        :param residual: What the chain left over, in the gate's ``unit``:
                         for the last device in the chain, what :func:`unabsorbed` returns,
                         so that a deviation the curve lets pass does not count as an exit.
        """
        if self._last_seen is not None and when < self._last_seen:
            raise ValueError("samples must be observed in order")
        hours = (
            (when - self._last_seen).total_seconds() / 3600
            if self._last_seen is not None
            else 0.0
        )
        self._last_seen = when
        if abs(residual) <= self._tolerance:
            self.exited_at = None
            self.energy_outside = 0.0
            return False
        if self.exited_at is None:
            self.exited_at = when
            self.energy_outside = 0.0
        else:
            self.energy_outside += abs(residual) * hours
        if self.in_flight:
            return False
        if (
            when - self.exited_at >= self.dwell
            and self.energy_outside >= self._min_energy
        ):
            self.reason = "band exit"
            return True
        return False

    def request_sent(self) -> None:
        """A scheduling request went out: nothing fires until the plan arrives."""
        self.in_flight = True

    def plan_arrived(self) -> None:
        """A new plan and its rules are installed: start afresh."""
        self.in_flight = False
        self.reason = None
        self.exited_at = None
        self.energy_outside = 0.0


TargetWindow = tuple[datetime, datetime]
"""A target as the window ``(start, end)`` within which it falls; a target at one moment ``t`` is ``(t, t)``."""


def _as_window(target: datetime | Sequence[datetime]) -> TargetWindow:
    """Return a target, given as a moment or as a ``(start, end)`` pair, as a window.

    :raises ValueError: When the window ends before it starts, or a moment is not timezone-aware.
    """
    if isinstance(target, datetime):
        start = end = target
    else:
        start, end = target
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("Targets must be timezone-aware.")
    if end < start:
        raise ValueError(
            f"The target window ends ({end.isoformat()}) before it starts ({start.isoformat()})."
        )
    return (start, end)


@dataclass
class DriftGate:
    """Decides when the energy a device absorbed inside its band has moved it far enough from its plan to ask for a new one.

    The :class:`ExitGate` only sees the residual past the band; energy the device absorbs inside its band never reaches it.
    Yet absorbing a deviation moves the device's state of charge away from the plan, and nothing in the rules gives it back:
    the device absorbs only what would cross a kink (its curve lets the rest pass), so a device that absorbed a surplus is not asked to give it back later,
    and the drift ratchets in one direction.
    The two gates answer two different questions, and so stay separate:
    the exit gate asks whether the rule could not cope, this gate asks whether the device has left its plan.
    The server's contract (FlexMeasures/flexmeasures#2894 and FlexMeasures/flexmeasures#2905) asks a controller that follows the rules to retrigger after absorbing,
    once the state of charge has drifted by a set amount from the plan, and in any case before a target.

    The drift is the integral of realised minus planned power since the last plan, in kWh,
    positive when the device took in more energy than planned.
    A retrigger is due when the drift reaches ``threshold`` in either direction,
    or when a target lies within ``lead`` of the sample and the drift reaches ``min_drift_before_target``;
    each target fires at most once, and any retrigger within the lead of a target counts for that target,
    since the plan it brings already steers towards the target.

    A target is a moment or a window, such as a car's departure that may come any time between 07:00 and 08:00.
    The lead counts towards the window's start, and a window stays due until its end:
    it is past only once its end has passed, so a target whose window has started still fires once on some drift.
    While the sample lies inside a target window, from its start to its end,
    the drift is held to ``threshold_in_window`` instead of ``threshold`` when that is set,
    since a device that may be asked to deliver at any moment has less room to drift.
    The threshold is best chosen relative to the room the device has left before its next target:
    500 Wh is a first default, a few minutes of charging that a car can easily make up for.

    After :meth:`request_sent` nothing fires until :meth:`plan_arrived`,
    which resets the drift to zero, because the new plan starts from the measured state of charge.
    The drift keeps integrating while a request is in flight.

    The drift is kept in kWh whatever the unit of the powers fed to it.

    :param threshold:               The drift that is worth a new plan, such as ``"500 Wh"``.
    :param lead:                    How long before a target to fire when there is drift; ``None`` fires on the threshold alone.
    :param min_drift_before_target: The drift needed to fire for a target, such as ``"50 Wh"``, so that a device on plan does not retrigger.
    :param targets:                 The device's targets, each a timezone-aware datetime or a ``(start, end)`` window of two;
                                    they are stored as windows, a moment ``t`` as ``(t, t)``.
    :param threshold_in_window:     The drift that is worth a new plan while inside a target window, such as ``"100 Wh"``;
                                    ``None`` keeps ``threshold``.
    :param unit:                    The unit of the powers fed to :meth:`observe`, normally the schedule's unit;
                                    ``None`` reads them in kW.

    When :meth:`observe` returns True, ``reason`` says why:
    ``"drift"`` for the threshold, ``"drift in target window"`` for the in-window threshold,
    and ``"drift before target"`` for a target within the lead; :meth:`plan_arrived` clears it.
    """

    threshold: Quantity = "500 Wh"
    lead: timedelta | None = None
    min_drift_before_target: Quantity = "50 Wh"
    targets: list[datetime | TargetWindow] = field(default_factory=list)
    threshold_in_window: Quantity | None = None
    unit: str | None = None
    drift: float = 0.0
    in_flight: bool = False
    reason: str | None = None
    _last_seen: datetime | None = None
    _targets_done: set[TargetWindow] = field(default_factory=set)
    _threshold: float = field(init=False, repr=False)
    _min_drift_before_target: float = field(init=False, repr=False)
    _threshold_in_window: float | None = field(init=False, repr=False)
    _to_kw: float = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.targets = list(self.windows)
        self._threshold = to_unit(self.threshold, "kWh", "DriftGate.threshold")
        self._min_drift_before_target = to_unit(
            self.min_drift_before_target, "kWh", "DriftGate.min_drift_before_target"
        )
        self._threshold_in_window = (
            None
            if self.threshold_in_window is None
            else to_unit(
                self.threshold_in_window, "kWh", "DriftGate.threshold_in_window"
            )
        )
        if self.unit is not None and (
            self.unit not in _UNITS or _UNITS[self.unit][0] != "power"
        ):
            raise ValueError(
                f"DriftGate.unit should be a power unit (W, kW or MW), but got {self.unit!r}."
            )
        self._to_kw = (
            1.0
            if self.unit is None
            else to_unit(f"1 {self.unit}", "kW", "DriftGate.unit")
        )

    @property
    def windows(self) -> list[TargetWindow]:
        """Return the targets as ``(start, end)`` windows."""
        return [_as_window(target) for target in self.targets]

    def observe(self, when: datetime, realized: float, planned: float) -> bool:
        """Feed one sample; return True when a retrigger is due now.

        The first sample only sets the clock;
        each later one adds ``(realized - planned)`` times the hours since the previous sample to the drift.
        Powers are in the gate's ``unit``, or in kW without one; the drift is in kWh.

        :param when:     The sample's time, timezone-aware; samples must be fed in order.
        :param realized: The power the device took, consumption positive (the commanded setpoint will do).
        :param planned:  The plan value for the moment.
        :raises ValueError: When the sample comes before the previous one.
        """
        if self._last_seen is not None and when < self._last_seen:
            raise ValueError("samples must be observed in order")
        if self._last_seen is not None:
            hours = (when - self._last_seen).total_seconds() / 3600
            self.drift += (realized - planned) * self._to_kw * hours
        self._last_seen = when
        if self.in_flight:
            return False
        due_targets = self._targets_within_lead(when)
        threshold, in_window = self._threshold, False
        if self._threshold_in_window is not None and self._in_window(when):
            threshold, in_window = self._threshold_in_window, True
        if abs(self.drift) >= threshold:
            self.reason = "drift in target window" if in_window else "drift"
        elif due_targets and abs(self.drift) >= self._min_drift_before_target:
            self.reason = "drift before target"
        else:
            return False
        self._targets_done.update(due_targets)
        return True

    def _in_window(self, when: datetime) -> bool:
        """Return whether the moment lies inside one of the target windows, ends included."""
        return any(start <= when <= end for start, end in self.windows)

    def _targets_within_lead(self, when: datetime) -> list[TargetWindow]:
        """Return the targets not fired for yet whose window starts by ``when + lead`` and has not ended by ``when``."""
        if self.lead is None:
            return []
        return [
            (start, end)
            for start, end in self.windows
            if (start, end) not in self._targets_done
            and when <= end
            and start <= when + self.lead
        ]

    def request_sent(self) -> None:
        """A scheduling request went out: nothing fires until the plan arrives."""
        self.in_flight = True

    def plan_arrived(self) -> None:
        """A new plan is installed, starting from the measured state of charge: the drift starts afresh."""
        self.in_flight = False
        self.reason = None
        self.drift = 0.0


@dataclass
class Smoother:
    """Smooths a per-sample series, such as the deviation at the meter, over a short rolling window.

    A meter samples once a second and a charger is polled every few seconds, so the instantaneous
    deviation carries their misalignment during a ramp, and a one-second spike (a kettle's inrush,
    a switching transient) would move the setpoint for one sample and back. Two stages remove both:
    a median over the last ``median_samples`` kills spikes, and a mean over ``window`` seconds of
    those medians takes out the jitter. The price is lag of about half the window.

    Smooth the deviation, computed per sample against the slot's reference, and feed the smoothed
    residual to the :class:`ExitGate`. Do not smooth what is about timing rather than noise:
    the controller's own load balancing, which these rules do not replace, must act within one sample, and the hand-over between commanded and realized
    device power must not be delayed.

    :param window:         The length of the mean, as a duration; samples older than this are dropped.
    :param median_samples: How many of the latest samples the median spans; 1 disables it.
    """

    window: timedelta = timedelta(seconds=5)
    median_samples: int = 3
    _raw: list[tuple[datetime, float]] = field(default_factory=list)
    _medians: list[tuple[datetime, float]] = field(default_factory=list)

    def update(self, when: datetime, value: float) -> float:
        """Feed one sample in order; return the smoothed value as of ``when``."""
        if self._raw and when < self._raw[-1][0]:
            raise ValueError("samples must be fed in order")
        if self.median_samples < 1:
            raise ValueError("median_samples must be at least 1")
        self._raw.append((when, value))
        del self._raw[: -self.median_samples]
        median = (
            sorted(v for _, v in self._raw)[len(self._raw) // 2]
            if len(self._raw) % 2
            else (
                sum(
                    sorted(v for _, v in self._raw)[
                        len(self._raw) // 2 - 1 : len(self._raw) // 2 + 1
                    ]
                )
                / 2
            )
        )
        self._medians.append((when, median))
        cutoff = when - self.window
        self._medians = [(t, v) for t, v in self._medians if t > cutoff]
        return sum(v for _, v in self._medians) / len(self._medians)

    def reset(self) -> None:
        """Forget every sample, for example when a new plan changes the reference."""
        self._raw.clear()
        self._medians.clear()


@dataclass
class ModePolicy:
    """Keeps the range (operation mode) a device is in, and holds setpoints to it.

    A device with operation modes has a band with holes. Which mode the device is in is state,
    so it lives here next to :class:`ExitGate` and :class:`Smoother`: call :meth:`start_slot` when a slot begins,
    and :meth:`observe` for every sample; :meth:`realized` corrects the mode when the device reports another one.

    Switching modes is the slow, wearing transition on a real charger (a contactor reversing the direction of the current,
    or stopping and starting it), so by default the policy never switches within a slot: it holds the plan's mode,
    and every raw value outside that mode, in a hole, inside another mode or beyond the band, is clipped to the mode's nearer edge
    (1.4 kW for a charging car asked to idle or to discharge). Crossing to idle is a mode change like any other,
    and happens only through a switch.

    With a ``dwell``, the policy switches once the raw value has lain inside another mode, at least ``margin`` past the hole,
    for at least that long; switching back obeys the same dwell and margin.
    With ``rounding="current"``, the default, a raw value counts as inside a single-value mode such as idle (``[0, 0]``) when it lies on that value or beyond it,
    seen from the current mode, and the margin does not apply to it, since there is nothing to be past;
    a raw value that also lies inside a wider mode past the margin counts for that wider mode.
    With ``rounding="plan"``, a raw value in a hole counts for the side of the plan's mode, as :func:`react` rounds it,
    and a switch needs the raw value to count for the new mode still when moved ``margin`` towards the current one: a hysteresis around every edge.

    By default a slot start puts the device in the plan's mode (``at_slot_start="plan"``);
    with ``at_slot_start="keep"`` it stays in its mode while the new band still has a mode on the same side (discharging, idle or charging),
    so that a switch just before a slot start is not undone just after it.
    A band without the current mode's side forces the plan's mode, whatever the timing limits below say,
    unless ``timing_at_slot_start`` is set: then the device stays in its mode, outside the new band, until the timing limits let it leave,
    since a device that enforces its own switching limits would refuse the switch anyway.

    Timing limits, on top of the dwell, all measured from mode changes of any cause, a slot start's included:
    ``min_gap`` between any two switches, ``min_on`` in a powered mode before leaving it, ``min_off`` idle before starting,
    and ``min_reversal`` from leaving one direction to entering the other.
    Without ``direct_reversal`` a switch between charging and discharging goes through idle first.
    These are the limits S2 expresses as FRBC transitions and timers; :class:`SwitchingProfile` keeps them together with the tuning.

    A lasting deviation the policy will not follow leaves a residual that the device does not absorb;
    that is what the :class:`ExitGate` is for, which is unchanged by this policy.

    :param dwell:           How long the raw value must lie in another mode before the policy switches to it; ``None`` never switches.
    :param margin:          How far past the hole the raw value must lie to count, such as ``"230 W"``, clamped to the mode's width;
                            ``None`` is no margin.
    :param unit:            The unit of the band and the raw values, normally the schedule's unit; needed when ``margin`` is given with a unit.
    :param rounding:        ``"current"`` or ``"plan"``: which side of a hole a raw value counts for, see above.
    :param at_slot_start:   ``"plan"`` or ``"keep"``: the mode at a slot start, see above.
    :param timing_at_slot_start: Whether a slot start (and so new rules) that would force another mode waits for the timing limits, see above; needs ``at_slot_start="keep"`` and a ``dwell``.
    :param min_gap:         The least time between two switches.
    :param min_on:          The least time in a powered mode before leaving it.
    :param min_off:         The least time idle before starting.
    :param min_reversal:    The least time from leaving one direction to entering the other.
    :param direct_reversal: Whether the device may switch between charging and discharging without passing idle;
                            with a ``min_reversal``, a reversal always passes idle.
    :param settle:          How long after a switch the device's reports may still show the old mode: the command's latency plus the switch itself
                            (with S2, the transition's ``transition_duration``); see :meth:`realized`.
    """

    dwell: timedelta | None = None
    margin: Quantity | None = None
    unit: str | None = None
    rounding: str = "current"
    at_slot_start: str = "plan"
    timing_at_slot_start: bool = False
    min_gap: timedelta = timedelta(0)
    min_on: timedelta = timedelta(0)
    min_off: timedelta = timedelta(0)
    min_reversal: timedelta = timedelta(0)
    direct_reversal: bool = True
    settle: timedelta = timedelta(0)
    current: Range | None = None
    switches: int = 0
    retries: int = 0
    slot_start_changes: int = 0
    _band: list[Range] = field(default_factory=list, repr=False)
    _plan_mode: Range | None = field(default=None, repr=False)
    _candidate: Range | None = field(default=None, repr=False)
    _candidate_since: datetime | None = field(default=None, repr=False)
    _changed_at: datetime | None = field(default=None, repr=False)
    _left_direction: int = field(default=0, repr=False)
    _left_direction_at: datetime | None = field(default=None, repr=False)
    _last_seen: datetime | None = field(default=None, repr=False)
    _pending_change: bool = field(default=False, repr=False)
    _pending_left: bool = field(default=False, repr=False)
    _holds: list = field(default_factory=list, repr=False)
    _retry_after: datetime | None = field(default=None, repr=False)
    _refused: Range | None = field(default=None, repr=False)
    _previous_band: list[Range] = field(default_factory=list, repr=False)
    _switching: tuple | None = field(default=None, repr=False)
    _outside_band: bool = field(default=False, repr=False)
    _margin: float = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._margin = _resolve(self.margin, self.unit, "power", "ModePolicy", "margin")
        if self.rounding not in ("current", "plan"):
            raise ValueError(
                f"ModePolicy.rounding should be 'current' or 'plan', but got {self.rounding!r}."
            )
        if self.at_slot_start not in ("plan", "keep"):
            raise ValueError(
                f"ModePolicy.at_slot_start should be 'plan' or 'keep', but got {self.at_slot_start!r}."
            )
        if self.timing_at_slot_start and (
            self.at_slot_start != "keep" or self.dwell is None
        ):
            raise ValueError(
                "ModePolicy.timing_at_slot_start needs at_slot_start='keep' and a dwell, as the device could not leave its mode within the slot otherwise."
            )

    def start_slot(self, p: float, band: Sequence[Range]) -> None:
        """Begin a slot with its plan value ``p`` and band: the device takes the plan's mode, or keeps its own with ``at_slot_start="keep"``.

        Keeping needs a range in the new band that overlaps the current mode on the same side,
        so a charger switched to three phases stays there while the new band still has a three-phase range.
        Otherwise the slot start puts the device in the plan's mode at once, whatever the timing limits say, since the band no longer allows another,
        unless ``timing_at_slot_start`` is set and the timing limits do not let the device leave its mode yet;
        such a change is counted in ``slot_start_changes``, and a device that refuses it says so through :meth:`realized`.
        """
        self._previous_band = self._band
        self._band = sorted((float(low), float(high)) for low, high in band)
        self._plan_mode = _range_containing(self._band, p)
        previous = self.current
        kept = None
        if self.at_slot_start == "keep" and previous is not None:
            kept = next((r for r in self._band if _same_mode(r, previous)), None)
        self._outside_band = False
        if (
            kept is None
            and self.timing_at_slot_start
            and previous is not None
            and self._plan_mode is not None
            and self._last_seen is not None
            and not self._timing_allows(self._last_seen, self._plan_mode)
        ):
            # The band has no range for the current mode, but the timing limits do not let the device leave it yet:
            # it stays in its mode, outside the band, until they do (see :meth:`observe`).
            kept, self._outside_band = previous, True
        self.current = kept if kept is not None else self._plan_mode
        if (
            previous is not None
            and self.current is not None
            and not _same_mode(previous, self.current)
        ):
            self.slot_start_changes += 1
            self._switching = None
            self._note_change(previous, None)
        self._candidate = None
        self._candidate_since = None

    def hold_until(self, moment: datetime, to: Range | None = None) -> None:
        """Allow no switch the policy chooses before ``moment``, for example while an S2 timer runs that blocks a transition out of the current mode.

        :param moment: Until when the hold lasts.
        :param to:     The mode the blocked transition leads to, so that switches to other modes stay free;
                       ``None`` holds every switch out of the current mode.
        """
        self._holds.append(
            (moment, None if to is None else (float(to[0]), float(to[1])))
        )

    def realized(
        self, when: datetime, power: float | None = None, mode: Range | None = None
    ) -> None:
        """Tell the policy what the device actually does, so that the mode it is in wins over the mode the policy chose.

        Give ``mode``, the range of the operation mode the device reports (with S2, the active operation mode), when it is known;
        otherwise ``power``, from which the mode is inferred, except that zero power in a powered mode is taken as the device pausing in that mode
        (a full car, or a car limiting its own current), not as a switch to idle.
        Within ``settle`` of a switch the policy chose, reports still showing the old mode are ignored, since the device is still carrying the switch out.
        After that, a report of the old mode means the device refused the switch, or is slower than ``settle``: the policy returns to the old mode and to its timing,
        and tries again only after ``min_gap`` (at least ``settle``) from that report; a new attempt at the same mode counts in ``retries``, not ``switches``.
        Any other mode reported is a switch the device made itself, from which the timing limits count.
        """
        if self.current is None or not self._band:
            return
        # A device that refused a change forced at a slot start reports a mode the new band no longer has, so the previous band counts too.
        known = self._band + [r for r in self._previous_band if r not in self._band]
        if mode is not None:
            actual = next(
                (r for r in known if _same_mode(r, (float(mode[0]), float(mode[1])))),
                None,
            )
        elif power is not None:
            actual = _range_containing(self._band, power) or _range_containing(
                self._previous_band, power
            )
            if (
                actual is not None
                and _side(actual) == 0
                and _side(self.current) != 0
                and self._switching is None
            ):
                return
        else:
            raise ValueError("realized needs the power or the mode the device runs at")
        if actual is None or _same_mode(actual, self.current):
            if (
                actual is not None
                and self._switching is not None
                and when >= self._switching[0]
            ):
                self._switching = None
            return
        if self._switching is not None:
            deadline, previous, changed_at, left_direction, left_direction_at = (
                self._switching
            )
            if when < deadline:
                return
            self._switching = None
            if _same_mode(actual, previous):
                # Refused, or slower than the settle time: back to the old mode and its timing,
                # and a retry only after the least gap (at least the settle time) from now, counted as a retry of the same switch.
                self._refused, self.current = self.current, previous
                self._changed_at, self._left_direction, self._left_direction_at = (
                    changed_at,
                    left_direction,
                    left_direction_at,
                )
                self._retry_after = when + max(self.min_gap, self.settle)
                return
        previous, self.current = self.current, actual
        self._note_change(previous, when)

    def observe(self, when: datetime, raw: float, decided: bool = False) -> float:
        """Feed the raw setpoint of one sample, the curve's value at the residual (:func:`curve_at`), and return the setpoint to command.

        :param when:    The sample's time; samples must be fed in order.
        :param raw:     The rule's answer before it is held to the device's mode: the curve's value at the residual.
        :param decided: Whether the raw value already chose its mode, as the curve's value does (see :func:`curve_at`):
                        then the mode holding it is asked for, without the margin (a distance past a hole, which a curve's value at a mode's edge never clears),
                        while the dwell and the timing limits, the policy's hysteresis, still apply.
        """
        if self._last_seen is not None and when < self._last_seen:
            raise ValueError("samples must be observed in order")
        self._last_seen = when
        if self._pending_change:
            # A change at a slot start takes the time of the slot's first sample, for every timing limit alike.
            self._changed_at, self._pending_change = when, False
            if self._pending_left:
                self._left_direction_at, self._pending_left = when, False
        if not self._band:
            return raw
        if self.current is None:
            return clip_to_band(raw, self._band)
        if self.dwell is None:
            target = None
        elif decided:
            # The curve chose the mode: the mode holding the value is asked for, without the margin; the dwell and timing limits still hold it.
            current = self.current
            target = next(
                (
                    r
                    for r in self._band
                    if r[0] <= raw <= r[1]
                    and not _same_mode(r, current)
                    and not current[0] <= raw <= current[1]
                ),
                None,
            )
        elif self.rounding == "plan":
            target = self._mode_by_plan_side(raw)
        else:
            target = self._mode_asked_for(raw)
        if target is None and self._outside_band and self.dwell is not None:
            # Held outside the band by the timing limits: leave for the band's mode nearest the raw value as soon as they allow.
            target = min(self._band, key=lambda r: max(r[0] - raw, raw - r[1], 0.0))
        if (
            target is not None
            and _side(target) == -_side(self.current) != 0
            and (not self.direct_reversal or self.min_reversal > timedelta(0))
        ):
            # A reversal that may not be direct, or that must wait, goes through idle first.
            target = next((r for r in self._band if _side(r) == 0), None)
        if target is None:
            self._candidate = None
            self._candidate_since = None
        else:
            if self._candidate != target:
                self._candidate, self._candidate_since = target, when
            if when - self._candidate_since >= self.dwell and self._timing_allows(when, target):  # type: ignore[operator]
                previous, self.current = self.current, target
                self._switching = (
                    when + self.settle,
                    previous,
                    self._changed_at,
                    self._left_direction,
                    self._left_direction_at,
                )
                if _same_mode(target, self._refused):
                    self.retries += 1
                else:
                    self.switches += 1
                self._refused = None
                self._outside_band = False
                self._note_change(previous, when)
                self._candidate = None
                self._candidate_since = None
        low, high = self.current
        return min(max(raw, low), high)

    def _note_change(self, previous: Range, when: datetime | None) -> None:
        """Record a mode change, for the timing limits; ``when`` is None at a slot start, which takes the next sample's time."""
        if _side(previous) != 0 and _side(previous) != _side(self.current):
            self._left_direction = _side(previous)
            self._left_direction_at = when
            self._pending_left = when is None
        if when is None:
            self._pending_change = True
            self._changed_at = self._last_seen
        else:
            self._changed_at = when

    def kept_at(self, when: datetime, value: float, band: Sequence[Range]) -> float:
        """Return a value for a later slot's band, starting at ``when``, as this policy will let the device run it: in its current mode where the timing limits do not let it leave that mode by then.

        A slot start keeps the device's mode only with ``at_slot_start="keep"``; otherwise the slot start puts it in the plan's mode anyway, and the value is returned as is.
        So an instruction that reaches ahead holds no mode change the policy would refuse at that moment.
        """
        if self.at_slot_start != "keep" or self.current is None:
            return value
        if not band:
            return value
        # The mode the value lands in once brought into the band: the range holding it, or the nearest one.
        target = min(band, key=lambda r: max(r[0] - value, value - r[1], 0.0))
        if _same_mode(target, self.current):
            return value
        kept = next((r for r in band if _same_mode(r, self.current)), None)
        if kept is None and self.timing_at_slot_start:
            kept = self.current
        if kept is None or self._timing_allows(when, target):
            return value
        return min(max(value, kept[0]), kept[1])

    def _timing_allows(self, when: datetime, target: Range) -> bool:
        """Return whether the timing limits let the device leave its current mode for ``target`` now."""
        if self._retry_after is not None and when < self._retry_after:
            return False
        for moment, to in self._holds:
            if when < moment and (to is None or _same_mode(to, target)):
                return False
        if self._changed_at is None:
            return True
        in_mode = when - self._changed_at
        needed = max(self.min_gap, self.min_on if _side(self.current) != 0 else self.min_off)  # type: ignore[arg-type]
        if in_mode < needed:
            return False
        reversing = _side(target) != 0 and _side(target) == -self._left_direction
        if (
            reversing
            and self._left_direction_at is not None
            and when - self._left_direction_at < self.min_reversal
        ):
            return False
        return True

    def _mode_by_plan_side(self, raw: float) -> Range | None:
        """Return the mode other than the current one that the raw value counts for, rounding a hole to the plan's side, with the margin as hysteresis."""
        assert self.current is not None
        target = self._round_to_plan_side(raw)
        if target is None or _same_mode(target, self.current):
            return None
        towards_current = 1.0 if self.current[0] > raw else -1.0
        held = self._round_to_plan_side(raw + towards_current * self._margin)
        return target if held is not None and _same_mode(held, target) else None

    def _round_to_plan_side(self, raw: float) -> Range | None:
        """Return the mode a raw value lies in, or for a value in a hole the neighbour on the side of the plan's mode, as :func:`react` rounds it."""
        inside = _range_containing(self._band, raw)
        if inside is not None:
            return inside
        below = [r for r in self._band if r[1] < raw]
        above = [r for r in self._band if r[0] > raw]
        if not below or not above:
            return (above or below)[0] if not below else below[-1]
        lower, upper = below[-1], above[0]
        plan = self._plan_mode
        if plan is None:
            return lower if raw - lower[1] < upper[0] - raw else upper
        return lower if plan[1] <= lower[1] else upper

    def _mode_asked_for(self, raw: float) -> Range | None:
        """Return the mode other than the current one that the raw value counts as inside, if any.

        A wider mode counts when the raw value lies inside it, at least the margin past the hole towards the current mode.
        A single-value mode counts when the raw value lies on it or beyond it, seen from the current mode;
        of several, the one nearest to the raw value.
        """
        assert self.current is not None
        low_c, high_c = self.current
        if low_c <= raw <= high_c:
            return None
        below = raw < low_c
        for low, high in self._band:
            if (low, high) == self.current or low == high or not low <= raw <= high:
                continue
            margin = min(self._margin, high - low)
            if (below and raw <= high - margin) or (not below and raw >= low + margin):
                return (low, high)
        points = [
            (low, high)
            for low, high in self._band
            if low == high
            and ((below and raw <= low < low_c) or (not below and raw >= low > high_c))
        ]
        if not points:
            return None
        return min(points, key=lambda point: abs(point[0] - raw))


@dataclass(frozen=True)
class SwitchingProfile:
    """How a kind of device may switch operation modes, and how eagerly it should; a factory for its :class:`ModePolicy`.

    A profile has two halves.
    The device half says what the device allows: the least time in a powered mode (``min_on``), idle (``min_off``),
    and from one direction to the other (``min_reversal``), and whether it may reverse without passing idle (``direct_reversal``).
    S2 sends these as FRBC transitions and timers, so with an S2 device they come from its messages: see :meth:`with_device_limits`.
    The tuning half has no S2 source and stays with the profile: the hysteresis ``margin`` against meter noise,
    the least time between any two switches (``min_gap``), and the ``deadband`` on commands within a mode (see :meth:`needs_command`).
    The operation modes themselves come with the band, which FlexMeasures builds from the device's modes.

    :param name:            The profile's name.
    :param min_on:          The least time in a powered mode before leaving it.
    :param min_off:         The least time idle before starting.
    :param min_reversal:    The least time from leaving one direction to entering the other.
    :param direct_reversal: Whether the device may switch between charging and discharging without passing idle.
    :param settle:          How long after a switch the device's reports may still show the old mode (with S2, the transition's duration plus latency).
    :param margin:          The hysteresis around every edge of a hole, such as ``"230 W"``.
    :param min_gap:         The least time between two switches, whatever caused the previous one.
    :param deadband:        The least change within a mode worth a new command, such as ``"230 W"``.
    :param switches:        Whether the policy switches modes within a slot at all; ``False`` holds the plan's mode for the slot.
    """

    name: str
    min_on: timedelta = timedelta(0)
    min_off: timedelta = timedelta(0)
    min_reversal: timedelta = timedelta(0)
    direct_reversal: bool = True
    settle: timedelta = timedelta(0)
    margin: str = "0 W"
    min_gap: timedelta = timedelta(0)
    deadband: str = "0 W"
    switches: bool = True

    def __post_init__(self) -> None:
        to_unit(self.margin, "W", f"SwitchingProfile({self.name!r}).margin")
        to_unit(self.deadband, "W", f"SwitchingProfile({self.name!r}).deadband")

    def mode_policy(self, unit: str) -> ModePolicy:
        """Return a fresh :class:`ModePolicy` for one device, fed raw setpoints and bands in ``unit``, normally the schedule's unit."""
        return ModePolicy(
            dwell=timedelta(0) if self.switches else None,
            margin=self.margin,
            unit=unit,
            rounding="plan",
            # A policy that never switches within a slot must take the plan's mode at each slot start, or it would never follow the plan.
            at_slot_start="keep" if self.switches else "plan",
            # A switching device keeps to its timing limits under new rules too: a device that enforces them would refuse the switch anyway.
            timing_at_slot_start=self.switches,
            min_gap=self.min_gap,
            min_on=self.min_on,
            min_off=self.min_off,
            min_reversal=self.min_reversal,
            direct_reversal=self.direct_reversal,
            settle=self.settle,
        )

    def with_device_limits(
        self,
        min_on: timedelta | None = None,
        min_off: timedelta | None = None,
        min_reversal: timedelta | None = None,
        direct_reversal: bool | None = None,
        settle: timedelta | None = None,
    ) -> SwitchingProfile:
        """Return this profile with the device half the device itself states, for example in S2 transitions and timers.

        Where both the profile and the device set a least time, the longer one holds, and reversing directly needs both to allow it;
        the device cannot be made to switch sooner than it says, and the profile's values stay a floor for a device that states less.
        This takes limits per kind of switch only. S2 can say more, which a caller maps or passes on otherwise:
        timers that differ per transition, which transitions exist at all, transitions for abnormal conditions only, and their costs.
        Timers that are already running go to the policy itself, through :meth:`ModePolicy.hold_until`.
        """
        return SwitchingProfile(
            name=self.name,
            min_on=max(self.min_on, min_on or timedelta(0)),
            min_off=max(self.min_off, min_off or timedelta(0)),
            min_reversal=max(self.min_reversal, min_reversal or timedelta(0)),
            direct_reversal=self.direct_reversal and (direct_reversal is not False),
            settle=max(self.settle, settle or timedelta(0)),
            margin=self.margin,
            min_gap=self.min_gap,
            deadband=self.deadband,
            switches=self.switches,
        )

    def needs_command(
        self,
        previous: float | None,
        setpoint: float,
        unit: str,
        band: Sequence[Range] | None = None,
    ) -> bool:
        """Return whether a new setpoint, in ``unit``, is worth a command after the ``previous`` one sent: a new mode, or a change of at least the deadband.

        With the slot's ``band``, a new mode is a new range, so a switch between two charging modes (one phase and three) always goes out;
        without it, only a change of side (charging, idle, discharging) counts as a new mode.
        Pass the last setpoint actually sent as ``previous``, not the last one computed.
        """
        if previous is None:
            return True
        if band:
            ranges = sorted((float(low), float(high)) for low, high in band)
            if _range_containing(ranges, previous) != _range_containing(
                ranges, setpoint
            ):
                return True
        elif _side((previous, previous)) != _side((setpoint, setpoint)):
            return True
        return abs(setpoint - previous) >= to_unit(
            self.deadband, unit, f"SwitchingProfile({self.name!r}).deadband"
        )


SWITCHING_PROFILES: dict[str, SwitchingProfile] = {
    profile.name: profile
    for profile in (
        # Fitted on 3.9 days of a one-directional dead-zone charger replayed under 1620 policies:
        # about a quarter of the switches for about a tenth of the reacting energy not absorbed. 230 W is one ampere on one phase;
        # the settle time is a placeholder for a command's latency plus the charger's ramp.
        SwitchingProfile(
            name="ev-charger",
            margin="230 W",
            min_gap=timedelta(seconds=120),
            deadband="230 W",
            settle=timedelta(seconds=30),
        ),
        # A starting point, not fitted: as the charger, and a contactor that reverses the current passes idle and needs a longer pause.
        SwitchingProfile(
            name="v2g-charger",
            margin="230 W",
            min_gap=timedelta(seconds=120),
            min_reversal=timedelta(minutes=5),
            direct_reversal=False,
            deadband="230 W",
            settle=timedelta(seconds=30),
        ),
        # A starting point: a battery inverter runs continuously through zero, so it has no modes to hold, only commands to spare.
        SwitchingProfile(name="battery-inverter", deadband="50 W"),
        # A starting point: a compressor wears with every start, so it keeps a few minutes on and off, with a wide margin.
        SwitchingProfile(
            name="on-off",
            margin="500 W",
            min_on=timedelta(minutes=5),
            min_off=timedelta(minutes=5),
            settle=timedelta(seconds=30),
        ),
        # Curtailing PV has no switching cost.
        SwitchingProfile(name="curtailable-pv"),
        # The plan's mode for the whole slot, as the policy did before profiles; it switches least and absorbs least.
        SwitchingProfile(name="hold-plan-mode", switches=False),
    )
}
"""Named switching profiles, by kind of device; only ``ev-charger`` is fitted on data, the others are starting points to override."""


def switching_profile(name: str) -> SwitchingProfile:
    """Return the named switching profile from :data:`SWITCHING_PROFILES`.

    :raises KeyError: When there is no profile by that name, naming the ones there are.
    """
    try:
        return SWITCHING_PROFILES[name]
    except KeyError:
        raise KeyError(
            f"No switching profile {name!r}; choose one of {', '.join(SWITCHING_PROFILES)}."
        ) from None
