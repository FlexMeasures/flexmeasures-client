"""What the site loop keeps per device."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime

import aiohttp

from flexmeasures_client.adapters.base import DeviceInfo
from flexmeasures_client.adapters.control.gates import FailsafeGate
from flexmeasures_client.exceptions import (
    ContentTypeError,
    JobFailedError,
    JobTimeoutError,
)
from flexmeasures_client.reaction import ReactionRule, ReactionSchedule
from flexmeasures_client.units import to_unit

#: What a failed scheduling request may raise, which the loop survives.
_REQUEST_FAILURES: tuple[type[BaseException], ...] = (
    ConnectionError,
    ValueError,
    ContentTypeError,
    JobFailedError,
    JobTimeoutError,
    aiohttp.ClientError,
    asyncio.TimeoutError,
)


@dataclass
class _DeviceState:
    """What the loop keeps per device."""

    key: str
    sensor_id: int
    info: DeviceInfo
    gate: FailsafeGate
    schedule: ReactionSchedule | None = None
    fetched_at: datetime | None = None
    #: Whether the device holds the limits its schedule brings.
    following: bool = False
    #: Why the device fell back on its safe limit, while it does.
    failsafe: str | None = None
    #: When the safe limit it was given then runs out.
    failsafe_until: datetime | None = None


def _in_unit(schedule: ReactionSchedule, unit: str) -> ReactionSchedule:
    """Return a schedule with its values and rules in another power unit."""
    if schedule.unit == unit:
        return schedule
    factor = to_unit(f"1 {schedule.unit}", unit, "the schedule's unit")
    rules = None
    if schedule.rules is not None:
        rules = [
            ReactionRule(
                reference=rule.reference * factor,
                curve=[(d * factor, v * factor) for d, v in rule.curve],
                groups=[
                    replace(
                        group,
                        reference=group.reference * factor,
                        low=group.low * factor,
                        high=group.high * factor,
                        curve=(
                            tuple((d * factor, v * factor) for d, v in group.curve)
                            if group.curve is not None
                            else None
                        ),
                    )
                    for group in rule.groups
                ],
            )
            for rule in schedule.rules
        ]
    return ReactionSchedule(
        start=schedule.start,
        resolution=schedule.resolution,
        unit=unit,
        values=[value * factor for value in schedule.values],
        rules=rules,
        sensor=schedule.sensor,
    )
