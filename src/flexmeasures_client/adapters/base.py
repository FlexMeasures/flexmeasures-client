"""What an adapter is, what it reports about a device, and what the host asks of a device.

An adapter connects one kind of device protocol to FlexMeasures.
It talks to its devices, and to FlexMeasures only through the :class:`~flexmeasures_client.adapters.host.AdapterHost` it is started with.
All powers are quantity strings with their unit, such as ``"11 kW"`` (see :mod:`flexmeasures_client.units`);
consumption is positive and production negative.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol, runtime_checkable

from flexmeasures_client.units import Quantity, to_unit

if TYPE_CHECKING:
    from flexmeasures_client.adapters.host import AdapterHost

__all__ = [
    "Adapter",
    "Control",
    "DeviceHandle",
    "DeviceInfo",
    "Hold",
    "Limit",
    "LimitReason",
    "CONTROLS",
    "LIMIT_REASONS",
    "SafeLimit",
    "SiteLimitDirection",
    "SITE_LIMIT_DIRECTIONS",
    "check_safe_limit",
]

Control = Literal["limits", "profile"]
"""How a device is steered: within power limits it chooses its own power in (``"limits"``), or to the profile the limits narrow down to (``"profile"``)."""
CONTROLS: tuple[str, ...] = ("limits", "profile")

LimitReason = Literal[
    "plan", "react", "hold", "group-limit", "grid-limit", "ramp", "failsafe"
]
"""Why a limit was set: the schedule's plan, a live reaction to the meter, a mode the device's mode policy holds against what the reaction curve asks,
the room a group of devices it belongs to (a feeder) leaves it, a change of the site's grid limit, a ramp towards a higher command, or the failsafe when no fresh plan is there."""
LIMIT_REASONS: tuple[str, ...] = (
    "plan",
    "react",
    "hold",
    "group-limit",
    "grid-limit",
    "ramp",
    "failsafe",
)

SiteLimitDirection = Literal["consumption", "production", "both"]
"""Which way a site's grid limit applies: to consumption (import), to production (feed-in), or to both alike (a symmetric site power capacity)."""
SITE_LIMIT_DIRECTIONS: tuple[str, ...] = ("consumption", "production", "both")


SafeLimit = tuple[Quantity, Quantity]
"""The lowest and highest power a device may run at when no fresh plan is there, such as ``("0 W", "1.4 kW")``."""


def check_safe_limit(value: object, name: str) -> SafeLimit:
    """Return a safe limit as a ``(lower, upper)`` tuple of quantity strings, after checking it.

    :raises TypeError:  When it is no pair, or a side is not a string with its unit.
    :raises ValueError: When a side is not a power, or lower exceeds upper.
    """
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise TypeError(
            f"{name} should be a (lower, upper) pair of powers, such as ('0 W', '1.4 kW'), but got {value!r}."
        )
    lower = to_unit(value[0], "W", f"{name}[0]")
    upper = to_unit(value[1], "W", f"{name}[1]")
    if lower > upper:
        raise ValueError(f"{name} should run from lower to upper, but got {value!r}.")
    return (value[0], value[1])


def _require_aware(moment: datetime, name: str) -> None:
    if not isinstance(moment, datetime):
        raise TypeError(f"{name} should be a datetime, but got {moment!r}.")
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        raise ValueError(f"{name} should be timezone-aware, but got {moment!r}.")


@dataclass(frozen=True)
class DeviceInfo:
    """What an adapter reports when a device appears.

    :param key:        Stable id of the device within its adapter, such as an S2 resource manager's node id.
    :param name:       Human-readable name, used for the device's asset in FlexMeasures.
    :param kind:       Kind of device, such as ``"ev-charger"``, ``"battery-inverter"`` or ``"curtailable-pv"``,
                       named after the switching profiles of the reaction rules, and mapped to a FlexMeasures asset type by the host.
    :param capacity:   The lowest and highest power the device can run at, such as ``("0 W", "11 kW")``.
    :param control:    Whether the device is steered by power limits or follows a profile.
    :param safe_limit: The lowest and highest power the device may run at when no fresh plan is there, such as ``("0 W", "1.4 kW")``,
                       overriding the adapter's ``safe_limit``.
    :param attributes: Further details of the device, kept in its asset's attributes.
    """

    key: str
    name: str
    kind: str
    capacity: tuple[Quantity, Quantity]
    control: Control = "limits"
    safe_limit: SafeLimit | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        for name in ("key", "name", "kind"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"DeviceInfo.{name} should be a non-empty string, but got {value!r}."
                )
        if not isinstance(self.capacity, (tuple, list)) or len(self.capacity) != 2:
            raise ValueError(
                f"DeviceInfo.capacity should be a (lowest, highest) pair of powers, such as ('0 W', '11 kW'), but got {self.capacity!r}."
            )
        low = to_unit(self.capacity[0], "W", "DeviceInfo.capacity[0]")
        high = to_unit(self.capacity[1], "W", "DeviceInfo.capacity[1]")
        if low > high:
            raise ValueError(
                f"DeviceInfo.capacity should run from low to high, but got {self.capacity!r}."
            )
        object.__setattr__(self, "capacity", tuple(self.capacity))
        if self.control not in CONTROLS:
            raise ValueError(
                f"DeviceInfo.control should be one of {', '.join(CONTROLS)}, but got {self.control!r}."
            )
        if self.safe_limit is not None:
            object.__setattr__(
                self,
                "safe_limit",
                check_safe_limit(self.safe_limit, "DeviceInfo.safe_limit"),
            )
        # A read-only copy, so that a frozen DeviceInfo stays as it was reported.
        object.__setattr__(self, "attributes", MappingProxyType(dict(self.attributes)))

    def capacity_in(self, unit: str) -> tuple[float, float]:
        """Return the capacity as a ``(lowest, highest)`` pair of numbers in ``unit``."""
        return (
            to_unit(self.capacity[0], unit, "DeviceInfo.capacity[0]"),
            to_unit(self.capacity[1], unit, "DeviceInfo.capacity[1]"),
        )


@dataclass(frozen=True)
class Limit:
    """One element of what the host asks of a device: keep its power within ``[lower, upper]`` from ``start`` until ``end``.

    :param start:  Start of the element, timezone-aware.
    :param end:    End of the element, timezone-aware, after ``start``.
    :param lower:  The lowest power allowed, such as ``"0 W"``.
    :param upper:  The highest power allowed, such as ``"3.7 kW"``.
    :param reason: Why the limit was set.
    """

    start: datetime
    end: datetime
    lower: Quantity
    upper: Quantity
    reason: LimitReason = "plan"

    def __post_init__(self):
        _require_aware(self.start, "Limit.start")
        _require_aware(self.end, "Limit.end")
        if self.end <= self.start:
            raise ValueError(
                f"Limit.end should be after Limit.start, but got {self.start} to {self.end}."
            )
        lower = to_unit(self.lower, "W", "Limit.lower")
        upper = to_unit(self.upper, "W", "Limit.upper")
        if lower > upper:
            raise ValueError(
                f"Limit.lower should not exceed Limit.upper, but got {self.lower!r} and {self.upper!r}."
            )
        if self.reason not in LIMIT_REASONS:
            raise ValueError(
                f"Limit.reason should be one of {', '.join(LIMIT_REASONS)}, but got {self.reason!r}."
            )

    def bounds(self, unit: str) -> tuple[float, float]:
        """Return the limit as a ``(lower, upper)`` pair of numbers in ``unit``."""
        return (
            to_unit(self.lower, unit, "Limit.lower"),
            to_unit(self.upper, unit, "Limit.upper"),
        )

    def same_as(self, other: Limit) -> bool:
        """Return whether another limit covers the same time with the same bounds and reason, whatever units its powers are written in."""
        return (
            self.start == other.start
            and self.end == other.end
            and self.reason == other.reason
            and self.bounds("W") == other.bounds("W")
        )


@dataclass(frozen=True)
class Hold:
    """What a device reports when it keeps itself within a power range, against what the host asks, until a time: such as a pool pump whose minimum on time keeps it running.

    The control loop counts a held device at what it runs within its hold, and lets the other devices cover the difference with what it asked (see :meth:`AdapterHost.report_hold`).

    :param lower:  The lowest power the device may run at while held, such as ``"600 W"``.
    :param upper:  The highest power the device may run at while held, such as ``"1.5 kW"``.
    :param until:  When the hold ends (such as when the timer keeping it finishes), timezone-aware.
    :param reason: Why the device is held, for logs, such as ``"minimum on time"``.
    """

    lower: Quantity
    upper: Quantity
    until: datetime
    reason: str = ""

    def __post_init__(self):
        _require_aware(self.until, "Hold.until")
        lower = to_unit(self.lower, "W", "Hold.lower")
        upper = to_unit(self.upper, "W", "Hold.upper")
        if lower > upper:
            raise ValueError(
                f"Hold.lower should not exceed Hold.upper, but got {self.lower!r} and {self.upper!r}."
            )

    def bounds(self, unit: str) -> tuple[float, float]:
        """Return the hold as a ``(lower, upper)`` pair of numbers in ``unit``."""
        return (
            to_unit(self.lower, unit, "Hold.lower"),
            to_unit(self.upper, unit, "Hold.upper"),
        )


@dataclass(frozen=True)
class DeviceHandle:
    """A registered device: its info, its asset in FlexMeasures, and the ids of its sensors there.

    :param info:     What the adapter reported about the device.
    :param asset_id: Id of the device's asset.
    :param sensors:  Ids of the device's sensors, by role: ``"power"`` (planned power, where FlexMeasures writes schedules),
                     ``"measured power"`` (instantaneous measurements) and ``"power forecast"``.
    """

    info: DeviceInfo
    asset_id: int
    sensors: Mapping[str, int]

    @property
    def key(self) -> str:
        """The device's key within its adapter."""
        return self.info.key


@runtime_checkable
class Adapter(Protocol):
    """A connection between one kind of device protocol and FlexMeasures, through an :class:`AdapterHost`.

    An adapter registers each device it finds with :meth:`AdapterHost.register_device`,
    reports what the device measures and forecasts through the host,
    and keeps each device within the limits the host asks for in :meth:`apply`.
    It never talks to FlexMeasures directly.

    :cvar name:       Name of the adapter, as registered under the ``flexmeasures_client.adapters`` entry-point group:
                      the protocol it speaks, in lowercase, such as ``ocpp``.
                      The host keeps each device's details under it, in the attributes of the device's asset.
    :ivar safe_limit: The lowest and highest power a device may run at when no fresh plan is there, such as ``("0 W", "1.4 kW")``,
                      unless the device's :attr:`DeviceInfo.safe_limit` says otherwise.
    """

    name: ClassVar[str]
    safe_limit: SafeLimit

    async def start(self, host: AdapterHost) -> None:
        """Open connections to the devices, and register the devices found with the host."""
        ...

    async def apply(self, device: str, limits: Sequence[Limit]) -> None:
        """Replace what the device holds with these limits, in order of time.

        :raises KeyError: When the adapter has no device by that key.
        """
        ...

    async def stop(self) -> None:
        """Close connections, and stop reporting to the host."""
        ...
