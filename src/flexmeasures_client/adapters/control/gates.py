"""When a schedule is too old to follow, and when the loop may ask for a new one."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from flexmeasures_client.reaction import ReactionSchedule

DEFAULT_MAX_AGE = timedelta(hours=2)
"""How long rules are followed after the schedule that carries them was asked for, unless a newer one arrives."""


@dataclass
class FailsafeGate:
    """Decides when a device's schedule is missing or too old to follow, so that it falls back on its safe limit.

    A schedule counts as missing when there is none, or when the moment lies outside it.
    It counts as stale from ``max_age`` after it was asked for:
    FlexMeasures keeps the rules with the scheduling job, which expires,
    and a loop that could not get a newer schedule in that time (FlexMeasures unreachable, or a job that keeps failing) should not keep steering on an old view of the site.
    A device is then given its safe limit, never its last band.

    A schedule served without reaction rules is not missing:
    FlexMeasures serves rules for storage schedules only, so a device of another kind follows its plan without reacting, until its schedule goes stale.

    :param max_age: How long after asking for a schedule it is followed; 2 hours by default.
    """

    max_age: timedelta = DEFAULT_MAX_AGE

    def __post_init__(self) -> None:
        if self.max_age <= timedelta(0):
            raise ValueError(f"max_age should be positive, but got {self.max_age}.")

    def reason(
        self,
        now: datetime,
        schedule: ReactionSchedule | None,
        fetched_at: datetime | None,
    ) -> str | None:
        """Return why the rules cannot be followed at ``now``, or None when they can.

        :param now:        The moment, timezone-aware.
        :param schedule:   The device's schedule, if any.
        :param fetched_at: When that schedule was asked for.
        :returns:          ``"no schedule"``, ``"no rule for this slot"`` (``"no plan for this slot"`` for a schedule without rules),
                           ``"stale rules"`` (``"stale plan"``) or None.
        """
        if schedule is None or fetched_at is None:
            return "no schedule"
        what = "rule" if schedule.has_rules else "plan"
        if not schedule.start <= now < schedule.end:
            return f"no {what} for this slot"
        if now - fetched_at >= self.max_age:
            return "stale rules" if schedule.has_rules else "stale plan"
        return None

    def fresh_until(
        self, schedule: ReactionSchedule | None, fetched_at: datetime | None
    ) -> datetime | None:
        """Return until when a schedule may be followed, or None when it may not be followed at all."""
        if schedule is None or fetched_at is None:
            return None
        return min(schedule.end, fetched_at + self.max_age)


@dataclass
class TriggerBudget:
    """Keeps the loop's scheduling requests within a rate limit.

    A FlexMeasures server limits how many triggers an account makes, schedules and forecasts together (10 per 5 minutes by default),
    and the client's :meth:`~flexmeasures_client.client.FlexMeasuresClient.refresh_forecasts` keeps one of those for the schedule that follows.
    The budget counts the loop's own triggers on the loop's clock, and adds the least time between two of them,
    so that a gate that keeps firing cannot spend the account's whole budget.
    The client still waits out a server's 429 answers by itself.

    :param min_interval: The least time between two triggers.
    :param budget:       How many triggers the loop may make within ``period``; set it to the server's limit or less.
    :param period:       The period of the budget.
    """

    min_interval: timedelta = timedelta(minutes=1)
    budget: int = 10
    period: timedelta = timedelta(minutes=5)
    _sent: list[datetime] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        if self.budget < 1:
            raise ValueError(f"budget should be at least 1, but got {self.budget}.")

    def allows(self, now: datetime, urgent: bool = False) -> bool:
        """Return whether a trigger may go out at ``now``; an urgent one need not wait out ``min_interval``, but counts against the budget all the same."""
        self._sent = [moment for moment in self._sent if now - moment < self.period]
        if not urgent and self._sent and now - self._sent[-1] < self.min_interval:
            return False
        return len(self._sent) < self.budget

    def spend(self, now: datetime) -> None:
        """Count a trigger that went out at ``now``."""
        self._sent.append(now)
