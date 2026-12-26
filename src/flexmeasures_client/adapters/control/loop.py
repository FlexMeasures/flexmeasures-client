"""The control loop itself."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from flexmeasures_client.adapters.control.failsafe import _Failsafe
from flexmeasures_client.adapters.control.limits import plan_limits
from flexmeasures_client.adapters.control.requests import _Requests
from flexmeasures_client.adapters.control.state import _DeviceState


class SiteLoop(_Failsafe, _Requests):
    """Keeps the devices behind one meter on the schedules FlexMeasures makes for them (experimental).

    The loop gets one schedule per device by triggering the site asset with a flex-model that lists the devices' power sensors, in chain order.
    The loop hands each device a list of limits through :meth:`AdapterHost.apply`: one per slot from now until the schedule goes stale, then the device's safe limit.
    So a device whose adapter, loop or FlexMeasures goes away runs through its plan and then falls back on its safe limit by itself.

    On every tick (:meth:`tick`):

    1. A device whose schedule is missing or stale (see :class:`FailsafeGate`) gets its safe limit, which is renewed for as long as that lasts.
    2. A device with a new schedule gets the limits that schedule brings.
    3. New schedules are asked for when they get old (``replan_every``) or are missing (``retry_every``).
       Requests go out one at a time, within the :class:`TriggerBudget`, and a request that is not allowed yet is retried on a later tick.
       Something the loop cannot see, such as a new forecast, asks through :meth:`request`, which takes the same path.

    A device that cannot be given its limits (its adapter raises, or it was unregistered) is tried again on the next tick, and does not keep the others from theirs.

    The devices follow their plans: the loop does not react to what the meter shows.

    :param host:               The adapter host the devices are registered with.
    :param site_asset_id:      The asset to trigger the schedule on, normally the site above the devices.
    :param chain:              The device keys, in the flex-model's order.
    :param flex_model:         The flex-model per device, in chain order, each with its power sensor as ``"sensor"``; by default just the sensor,
                               leaving the rest to what is stored on the assets.
    :param flex_context:       The flex-context to trigger with, if any; by default the one stored on the site asset.
    :param horizon:            How far ahead to schedule.
    :param unit:               The unit to ask schedules in, and in which the loop computes.
    :param failsafe:           The gate that decides when a device's schedule is too old or missing.
    :param failsafes:          A gate per device key, for devices whose schedule may be followed for longer or shorter than ``failsafe`` says.
    :param replan_every:       How long after asking for a schedule the next one is asked for, keeping the rules fresh; shorter than every failsafe's ``max_age``.
    :param retry_every:        How often to ask again while a device has no schedule to follow (none served, or stale), as long as that lasts.
    :param budget:             The rate limit of scheduling requests.
    :param failsafe_span:      How long the safe-limit element at the end of every list of limits lasts.
    :param now:                The loop's clock, for the background work; UTC wall time by default.
    :param logger:             Where to log to.
    """

    async def start(self) -> bool:
        """Ask for the first schedule.

        Until a schedule arrives, the devices are given their safe limits.

        :returns: Whether the first schedule arrived.
        """
        self._setup_devices()
        self._running = True
        now = self._clock()
        async with self._lock:
            await self._step(now)
        return await self.replan(now, "start")

    async def stop(self) -> None:
        """Stop the loop, and cancel a scheduling request in flight; the devices keep the limits they hold."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def run(self, interval: timedelta = timedelta(seconds=10)) -> None:
        """Start, then tick every ``interval`` until cancelled."""
        await self.start()
        try:
            while True:
                await asyncio.sleep(interval.total_seconds())
                await self.tick(self._clock())
        finally:
            await self.stop()

    async def wait_idle(self) -> None:
        """Wait for a scheduling request in flight, if any, to end."""
        while self._task is not None and not self._task.done():
            await asyncio.wait({self._task})

    async def tick(self, now: datetime) -> None:
        """Run the loop once at ``now``; see the class docstring for what happens."""
        self._setup_devices()
        async with self._lock:
            due = await self._step(now)
        if due:
            self._pending.add(due)
        self._maybe_replan(now)

    async def _step(self, now: datetime) -> str | None:
        """Give each device its safe limit, or the limits of its new schedule, where it does not hold them yet, and return why to ask for new schedules, if there is a reason to."""
        states = list(self._devices.values())
        failing: dict[str, str] = {}
        for state in states:
            reason = state.gate.reason(now, state.schedule, state.fetched_at)
            if reason is None:
                if not state.following:
                    await self._apply_plan(state, now)
            elif state.failsafe is None or (
                state.failsafe_until is not None
                and state.failsafe_until - now <= self.failsafe_span / 2
            ):
                # Not on its safe limit yet, or that runs out in a while: FlexMeasures may be away for longer than the failsafe span.
                failing[state.key] = reason
        await self._apply_failsafes(now, failing)
        return self._renewal_due(now, states)

    async def _apply_plan(self, state: _DeviceState, now: datetime) -> None:
        """Give a device one limit per slot of its schedule until that goes stale, and then its safe limit."""
        schedule = state.schedule
        assert schedule is not None
        until = state.gate.fresh_until(schedule, state.fetched_at)
        assert until is not None
        state.following = await self._apply(
            state.key,
            lambda: [
                *plan_limits(
                    schedule,
                    start=now,
                    until=until,
                    capacity=state.info.capacity,
                    control=state.info.control,
                ),
                self.host.failsafe_limit(state.key, until, until + self.failsafe_span),
            ],
        )
