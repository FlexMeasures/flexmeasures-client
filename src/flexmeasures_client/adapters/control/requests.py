"""Asking FlexMeasures for new schedules, how often, and taking the ones that arrive."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime

import pandas as pd

from flexmeasures_client.adapters.control.base import _LoopBase
from flexmeasures_client.adapters.control.state import (
    _REQUEST_FAILURES,
    _DeviceState,
    _in_unit,
)
from flexmeasures_client.reaction import InvalidReactionError, ReactionSchedule


class _Requests(_LoopBase):
    """Asking FlexMeasures for new schedules, how often, and taking the ones that arrive."""

    def request(self, reason: str) -> None:
        """Ask for new schedules, through the path the loop's own requests take.

        Use it where something the loop cannot see calls for a new plan, such as a new forecast, a car that arrives or an operator's request,
        rather than :meth:`replan`, which asks at once, whatever is in flight and whatever the budget says.
        The request goes out on a task of its own, one at a time and within the :class:`TriggerBudget`:
        every request made before it goes out joins it, so two quick requests cost one trigger,
        and one made while another is in flight, or while the budget holds back, waits for a later tick (:meth:`tick`).
        A request that fails is asked again later.
        Before the loop runs, a request waits until it does.

        :param reason: Why, as :attr:`requests` will list it, such as ``"sun forecast"``; without ``", "``, which separates the reasons of one request.
        :raises ValueError: For an empty reason, or one with ``", "`` in it.
        """
        if not reason or ", " in reason:
            raise ValueError(
                f"A reason should be a non-empty text without ', ', but got {reason!r}."
            )
        now = self._clock()
        self._pending.add(reason)
        self._maybe_replan(now)

    def _maybe_replan(self, now: datetime) -> None:
        if not self._pending or not self._running:
            return
        if self._in_flight or (self._task is not None and not self._task.done()):
            return
        if not self.budget.allows(now):
            return
        self._task = asyncio.create_task(self._replan_guarded(now))

    async def _replan_guarded(self, now: datetime) -> None:
        # The reasons are taken once the request goes out, so that a request made in the meantime joins it.
        if not self._pending:
            return
        reason = ", ".join(sorted(self._pending))
        self._pending.clear()
        try:
            arrived = await self.replan(now, reason)
            if not arrived and reason != "periodic":
                # Ask again later, within the budget; the failsafe covers the meantime.
                self._pending.update(reason.split(", "))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: B902 - a failed replan must not stop the loop
            self.failures += 1
            self.logger.exception(f"Replanning failed: {exc}")

    def _renewal_due(self, now: datetime, states: Sequence[_DeviceState]) -> str | None:
        """Return why the schedules should be renewed, for missing rules or for their age, or None."""
        since_request = (
            None if self._last_request_at is None else now - self._last_request_at
        )
        ages = [state.fetched_at for state in states if state.fetched_at is not None]
        if len(ages) < len(states) or any(state.failsafe for state in states):
            if since_request is None or since_request >= self.retry_every:
                lacking = [
                    state.key
                    for state in states
                    if state.fetched_at is None or state.failsafe
                ]
                self.logger.info(
                    f"Asking for new schedules, as these devices have no fresh rules: {', '.join(lacking)}."
                )
                return "missing rules"
            return None
        if now - min(ages) >= self.replan_every and (
            # After a failed periodic request, the next one waits as long as a retry for missing rules does.
            since_request is None
            or since_request >= min(self.retry_every, self.replan_every)
        ):
            return "periodic"
        return None

    async def replan(self, now: datetime, reason: str) -> bool:
        """Ask FlexMeasures for new schedules and install them; returns whether they arrived.

        A request that fails is logged and counted in :attr:`failures`; the devices keep their limits, and the failsafe takes over once the rules go stale.
        """
        self._setup_devices()
        self.requests.append((now, reason))
        self._last_request_at = now
        self.budget.spend(now)
        self._in_flight += 1
        try:
            served = await self._fetch(now)
        except _REQUEST_FAILURES as exc:
            self.failures += 1
            self.logger.warning(
                f"Could not get new schedules ({reason}): {exc}; keeping the current ones until they go stale."
            )
            return False
        finally:
            self._in_flight -= 1
        schedules = self._parse(served)
        await self.install(
            schedules,
            fetched_at=now,
            now=self._clock(),
        )
        return True

    async def _fetch(self, now: datetime) -> list[dict]:
        """Trigger a schedule for the site, and return the schedule per device."""
        client = self.host.client
        assert self._flex_model is not None
        schedule_id = await client.trigger_schedule(
            asset_id=self.site_asset_id,
            start=pd.Timestamp(now).floor(self.host.resolution).to_pydatetime(),
            duration=self.horizon,
            flex_model=self._flex_model,
            flex_context=self.flex_context,
            # FlexMeasures hands back an earlier job for a trigger message it has seen, without looking at the sensor data the message names,
            # so the request time goes along: each request then gets a new job, which uses what was known at that time.
            prior=now,
        )
        if client._supports_job_status_api():
            await client.wait_for_job(schedule_id)
        served = []
        sent = [entry["sensor"] for entry in self._flex_model]
        for sensor in sent:
            schedule = await client.get_schedule(
                sensor_id=sensor,
                schedule_id=schedule_id,
                duration=self.horizon,
                unit=self.unit,
            )
            schedule["sensor"] = sensor
            served.append(schedule)
        return served

    def _parse(self, served) -> dict[str, ReactionSchedule | None]:
        """The schedule per device key from what FlexMeasures served."""
        by_sensor = {}
        for item in served if isinstance(served, list) else [served]:
            if isinstance(item, Mapping) and "sensor" in item:
                by_sensor[item["sensor"]] = item
        schedules: dict[str, ReactionSchedule | None] = {}
        for key, state in self._devices.items():
            item = by_sensor.get(state.sensor_id)
            if item is None:
                schedules[key] = None
                continue
            try:
                schedules[key] = _in_unit(
                    ReactionSchedule.from_schedule(item), self.unit
                )
            except InvalidReactionError as exc:
                self.logger.warning(
                    f"The rules served for device {key!r} are invalid ({exc}); it falls back on its safe limit."
                )
                schedules[key] = None
        return schedules

    async def install(
        self,
        schedules: Mapping[str, ReactionSchedule | None],
        fetched_at: datetime,
        now: datetime,
    ) -> None:
        """Take new schedules, and give every device the limits they bring.

        :param schedules:     The schedule per device key; a device left out or given None falls back on its safe limit.
        :param fetched_at:    When the schedules were asked for, from which their age counts.
        :param now:           The moment the limits start.
        """
        self._setup_devices()
        async with self._lock:
            for key, state in self._devices.items():
                state.schedule = schedules.get(key)
                state.fetched_at = fetched_at
                state.failsafe = None
                state.following = False
        await self.tick(now)
