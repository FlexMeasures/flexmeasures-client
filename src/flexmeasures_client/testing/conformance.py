"""The conformance tests every adapter should pass, as a base class an adapter package subclasses.

Subclass :class:`AdapterConformance` in a test module, give it a ``make_adapter`` fixture, and implement :meth:`AdapterConformance.held_limits`::

    import pytest
    from flexmeasures_client.testing import AdapterConformance

    class TestMyAdapter(AdapterConformance):
        @pytest.fixture
        def make_adapter(self):
            return lambda: MyAdapter(simulated=True)

        async def held_limits(self, adapter, key):
            return adapter.device(key).limits

The tests run the adapter in an :class:`AdapterHost` against a :class:`FakeFlexMeasures`, so they need no FlexMeasures server.
They need ``pytest-asyncio``.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import pytest_asyncio

from flexmeasures_client.adapters.base import Adapter, Limit, check_safe_limit
from flexmeasures_client.adapters.host import SENSOR_ROLES, AdapterHost
from flexmeasures_client.testing.fake_server import FakeFlexMeasures
from flexmeasures_client.units import as_quantity

__all__ = ["ADAPTER_NAME_PATTERN", "AdapterConformance", "eventually"]

ADAPTER_NAME_PATTERN = r"[a-z][a-z0-9_-]*"
"""The form of an adapter's name: the protocol it speaks, in lowercase, such as ``ocpp``."""


async def eventually(
    predicate: Callable[[], bool], timeout: float, interval: float = 0.02
) -> bool:
    """Wait until ``predicate()`` holds, for at most ``timeout`` seconds, and return whether it did."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(interval)
    return True


class _Run:
    """An adapter running in a host, against a fake server."""

    def __init__(
        self, fm: FakeFlexMeasures, adapter: Adapter, host_options: dict, timeout: float
    ):
        self.fm = fm
        self.adapter = adapter
        self.client = fm.client()
        self.host = AdapterHost(self.client, **host_options)
        self.timeout = timeout

    async def start(self) -> _Run:
        await _within(self.host.start(self.adapter), self.timeout, "start")
        return self

    async def close(self) -> None:
        try:
            await _within(self.host.stop(), self.timeout, "stop")
        finally:
            await self.client.close()


async def _within(awaitable: Awaitable, timeout: float, what: str) -> Any:
    """Await something the adapter does, failing the test when it takes longer than ``timeout`` seconds, rather than hanging it."""
    loop = asyncio.get_running_loop()
    began = loop.time()
    try:
        result = await asyncio.wait_for(awaitable, timeout)
    except asyncio.TimeoutError:
        pytest.fail(f"The adapter did not {what} within {timeout} s.")
    # An adapter that swallows the cancellation of a timed-out call returns normally, yet too late.
    if loop.time() - began >= timeout:
        pytest.fail(f"The adapter did not {what} within {timeout} s.")
    return result


class AdapterConformance:
    """Base class of the conformance tests; see the module's docstring for how to use it.

    A subclass provides:

    - a ``make_adapter`` fixture, returning a function that makes a new adapter, ready to start;
    - :meth:`held_limits`, reading back the limits a device holds.

    It may override :meth:`provoke_reports`, and the class attributes below.
    """

    #: Seconds to wait for devices to appear, and for their reports to reach FlexMeasures.
    report_timeout: float = 5.0
    #: Seconds to watch for reports after the adapter is stopped.
    quiet_period: float = 0.3
    #: Seconds to watch the forecasts the adapter's devices send, for how often they are posted and when they are believed.
    forecast_watch_period: float = 3.0
    #: Seconds the adapter gets to start or stop.
    start_stop_timeout: float = 10.0
    #: The fewest devices the adapter is expected to register.
    min_devices: int = 1
    #: Whether the adapter's devices report measurements, and forecasts.
    reports_measurements: bool = True
    reports_forecasts: bool = True
    #: Keyword arguments for the :class:`AdapterHost` the adapter runs in.
    host_options: dict[str, Any] = {}

    async def held_limits(self, adapter: Any, key: str) -> Sequence[Limit]:
        """Return the limits the adapter's device ``key`` holds now, as :class:`Limit` objects."""
        raise NotImplementedError(
            "Implement held_limits(adapter, key) in your AdapterConformance subclass."
        )

    async def provoke_reports(self, adapter: Any) -> None:
        """Make the adapter's devices report their power and forecast soon; by default, the tests just wait for them to."""

    # Fixtures

    @pytest_asyncio.fixture
    async def conformance_fm(self) -> AsyncIterator[FakeFlexMeasures]:
        """A fake FlexMeasures server for the conformance tests."""
        async with FakeFlexMeasures() as fm:
            yield fm

    @pytest_asyncio.fixture
    async def conformance_run(
        self, conformance_fm, make_adapter
    ) -> AsyncIterator[_Run]:
        """A new adapter, started in a host with its devices registered."""
        run = _Run(
            conformance_fm,
            make_adapter(),
            dict(self.host_options),
            self.start_stop_timeout,
        )
        try:
            await run.start()
            registered = await eventually(
                lambda: len(run.host.devices) >= self.min_devices, self.report_timeout
            )
            assert registered, (
                f"The adapter registered {len(run.host.devices)} devices within {self.report_timeout} s, "
                f"where at least {self.min_devices} are expected."
            )
            yield run
        finally:
            await run.close()

    # Helpers

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc).replace(second=0, microsecond=0)

    @staticmethod
    def _assert_same(held: Sequence[Limit], applied: Sequence[Limit], key: str) -> None:
        held = list(held)
        assert len(held) == len(applied) and all(
            isinstance(h, Limit) and h.same_as(a) for h, a in zip(held, applied)
        ), f"Device {key!r} holds {held}, where {list(applied)} was applied."

    # The tests

    @pytest.mark.asyncio
    async def test_adapter_has_a_name_and_a_safe_limit(self, make_adapter):
        adapter = make_adapter()
        assert isinstance(
            adapter, Adapter
        ), "The adapter lacks start, apply, stop, name or safe_limit."
        assert isinstance(adapter.name, str) and adapter.name.strip()
        assert re.fullmatch(ADAPTER_NAME_PATTERN, adapter.name), (
            f"The adapter's name {adapter.name!r} should be the name of the protocol it speaks, in lowercase, such as 'ocpp': "
            "the host keeps each device's details under it, and FlexMeasures lists the protocols' names as attribute namespaces by default."
        )
        check_safe_limit(adapter.safe_limit, "safe_limit")

    @pytest.mark.asyncio
    async def test_devices_are_registered_with_their_sensors(self, conformance_run):
        run = conformance_run
        assets = run.fm.assets_of(run.adapter.name)
        assert len(assets) == len(run.host.devices)
        for key, handle in run.host.devices.items():
            assert handle.asset_id in run.fm.assets
            assert (
                run.fm.assets[handle.asset_id]["attributes"][run.adapter.name][
                    "device-key"
                ]
                == key
            )
            assert set(run.fm.sensors_of(handle.asset_id)) >= set(SENSOR_ROLES)

    @pytest.mark.asyncio
    async def test_registration_is_idempotent_across_restarts(
        self, conformance_run, conformance_fm, make_adapter
    ):
        first = {
            key: (h.asset_id, dict(h.sensors))
            for key, h in conformance_run.host.devices.items()
        }
        assets, sensors = len(conformance_fm.assets), len(conformance_fm.sensors)
        await conformance_run.close()
        again = _Run(
            conformance_fm,
            make_adapter(),
            dict(self.host_options),
            self.start_stop_timeout,
        )
        try:
            await again.start()
            await eventually(
                lambda: len(again.host.devices) >= len(first), self.report_timeout
            )
            second = {
                key: (h.asset_id, dict(h.sensors))
                for key, h in again.host.devices.items()
            }
            assert second == first
            assert (len(conformance_fm.assets), len(conformance_fm.sensors)) == (
                assets,
                sensors,
            )
        finally:
            await again.close()

    @pytest.mark.asyncio
    async def test_limits_are_applied_and_replaced(self, conformance_run):
        run = conformance_run
        start = self._now()
        for key, handle in run.host.devices.items():
            low, high = handle.info.capacity_in("W")
            middle = as_quantity((low + high) / 2, "W")
            plan = [
                Limit(
                    start, start + timedelta(minutes=15), as_quantity(low, "W"), middle
                ),
                Limit(
                    start + timedelta(minutes=15),
                    start + timedelta(minutes=30),
                    as_quantity(low, "W"),
                    as_quantity(high, "W"),
                ),
            ]
            await run.host.apply(key, plan)
            self._assert_same(await self.held_limits(run.adapter, key), plan, key)
            replacement = [
                Limit(
                    start, start + timedelta(minutes=5), middle, middle, reason="react"
                )
            ]
            await run.host.apply(key, replacement)
            self._assert_same(
                await self.held_limits(run.adapter, key), replacement, key
            )

    @pytest.mark.asyncio
    async def test_failsafe_limit_is_applied(self, conformance_run):
        run = conformance_run
        start = self._now()
        for key in run.host.devices:
            failsafe = [run.host.failsafe_limit(key, start, start + timedelta(hours=1))]
            await run.host.apply(key, failsafe)
            self._assert_same(await self.held_limits(run.adapter, key), failsafe, key)

    @pytest.mark.asyncio
    async def test_unknown_device_is_refused(self, conformance_run):
        start = self._now()
        with pytest.raises(KeyError):
            await conformance_run.adapter.apply(
                "no-such-device",
                [Limit(start, start + timedelta(minutes=15), "0 W", "0 W")],
            )

    async def _assert_reported(self, run: _Run, role: str) -> None:
        await self.provoke_reports(run.adapter)
        sensors = {key: h.sensors[role] for key, h in run.host.devices.items()}
        reached = await eventually(
            lambda: all(run.fm.posts_to(sensor) for sensor in sensors.values()),
            self.report_timeout,
        )
        missing = [
            key for key, sensor in sensors.items() if not run.fm.posts_to(sensor)
        ]
        assert (
            reached
        ), f"No {role} reached FlexMeasures within {self.report_timeout} s for devices {missing}."

    @pytest.mark.asyncio
    async def test_measurements_reach_the_host(self, conformance_run):
        """Each device's measured power reaches the host, which passes it to the control loop at once.

        The host records it on FlexMeasures per slot, as the mean over it, once the slot is over (see :meth:`AdapterHost.post_measurement`),
        so a post to FlexMeasures would take up to a slot to show; whether the adapter reports is told by the host's latest measurements.
        """
        run = conformance_run
        if not self.reports_measurements:
            pytest.skip("This adapter's devices report no measurements.")
        await self.provoke_reports(run.adapter)
        keys = set(run.host.devices)
        reached = await eventually(
            lambda: keys <= set(run.host.last_measurements), self.report_timeout
        )
        missing = sorted(keys - set(run.host.last_measurements))
        assert (
            reached
        ), f"No measured power reached the host within {self.report_timeout} s for devices {missing}."

    @pytest.mark.asyncio
    async def test_forecasts_reach_flexmeasures(self, conformance_run):
        if not self.reports_forecasts:
            pytest.skip("This adapter's devices report no forecasts.")
        await self._assert_reported(conformance_run, "power forecast")

    @pytest.mark.asyncio
    async def test_forecasts_are_posted_at_most_once_a_second_and_never_ahead_of_the_clock(
        self, conformance_run
    ):
        """Over a few seconds, each device's forecasts are posted to FlexMeasures at most once a second, and none is believed ahead of the host's clock.

        Each forecast posted is a new set of beliefs in FlexMeasures, and one believed ahead of the clock is not seen by a schedule triggered now.
        The host keeps to this for any adapter (see :meth:`AdapterHost.post_forecast`), unless it is given a shorter ``forecast_min_interval``.
        """
        run = conformance_run
        if not self.reports_forecasts:
            pytest.skip("This adapter's devices report no forecasts.")
        await self.provoke_reports(run.adapter)
        sensors = {
            h.sensors["power forecast"]: key for key, h in run.host.devices.items()
        }
        loop = asyncio.get_running_loop()
        watch_until = loop.time() + self.forecast_watch_period
        ahead: list[tuple[str, datetime, datetime]] = []
        while loop.time() < watch_until and not ahead:
            # Checked as the posts come in, as the host's clock catches up with a belief time ahead of it soon enough.
            now = run.host._now()
            ahead = [
                (sensors[post.sensor_id], post.prior, now)
                for post in run.fm.posts
                if post.sensor_id in sensors
                and post.prior is not None
                and post.prior > now
            ]
            await asyncio.sleep(0.05)
        assert (
            not ahead
        ), f"Device {ahead[0][0]!r} had a forecast believed at {ahead[0][1]}, ahead of the host's clock ({ahead[0][2]})."
        for sensor, key in sensors.items():
            times = sorted(
                post.posted_at
                for post in run.fm.posts_to(sensor)
                if post.posted_at is not None
            )
            # A little leeway, as the time a post takes to reach the server varies.
            sooner = [
                later - earlier
                for earlier, later in zip(times, times[1:])
                if later - earlier < 0.9
            ]
            assert (
                not sooner
            ), f"Device {key!r} had {len(sooner) + 1} forecasts posted more than once a second (the closest {min(sooner):.3f} s apart)."

    @pytest.mark.asyncio
    async def test_stop_ends_reporting(self, conformance_run):
        run = conformance_run
        await _within(run.adapter.stop(), self.start_stop_timeout, "stop")
        # Let a report already under way land.
        await asyncio.sleep(self.quiet_period)
        posts = len(run.fm.posts)
        # Measured power reaches FlexMeasures only once its slot is over, so whether the adapter still measures shows in the host.
        measured = dict(run.host.last_measurements)
        await asyncio.sleep(self.quiet_period)
        assert (
            len(run.fm.posts) == posts
        ), "The adapter kept reporting after it was stopped."
        assert (
            run.host.last_measurements == measured
        ), "The adapter kept measuring after it was stopped."
        # Stopping again, as the host does when the run closes, is harmless.
        await _within(run.adapter.stop(), self.start_stop_timeout, "stop again")
