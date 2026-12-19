"""A trivial adapter with simulated devices, as an example of the interface and to test the harness with.

Each device draws its demand, kept within the limit it holds at the moment, and reports that power to the host,
with a flat forecast of it whenever it changes, and otherwise once per slot.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from logging import getLogger
from typing import TYPE_CHECKING, ClassVar

import pandas as pd

from flexmeasures_client.adapters.base import DeviceInfo, Limit, SafeLimit
from flexmeasures_client.exceptions import ContentTypeError
from flexmeasures_client.units import Quantity, as_quantity, to_unit

if TYPE_CHECKING:
    from flexmeasures_client.adapters.host import AdapterHost

__all__ = ["DummyAdapter", "DEFAULT_DEVICES"]

_LOGGER = getLogger(__name__)

DEFAULT_DEVICES: tuple[DeviceInfo, ...] = (
    DeviceInfo(
        key="dummy-ev",
        name="Dummy charger",
        kind="ev-charger",
        capacity=("0 W", "11 kW"),
        attributes={"demand": "7.4 kW"},
    ),
    DeviceInfo(
        key="dummy-battery",
        name="Dummy battery",
        kind="battery-inverter",
        capacity=("-5 kW", "5 kW"),
        safe_limit=("0 W", "0 W"),
    ),
)
"""The devices a :class:`DummyAdapter` has unless it is given others."""


class DummyAdapter:
    """An adapter whose devices exist only in memory.

    A device's demand is the quantity in its ``demand`` attribute, or else its highest capacity.

    :param devices:         The devices to announce.
    :param report_interval: Seconds between measurements of each device's power.
                            A device's forecast is sent with a measurement only when its power changed (a limit it holds started or ended),
                            and otherwise once per slot of its forecast sensor's resolution (see :meth:`AdapterHost.forecast_resolution`),
                            as each forecast posted is a new set of beliefs in FlexMeasures.
    :param forecast_length: How far ahead each forecast reaches.
    :param now:             The clock; UTC wall time by default.
    """

    name: ClassVar[str] = "dummy"
    safe_limit: SafeLimit = ("0 W", "1.4 kW")

    def __init__(
        self,
        devices: Sequence[DeviceInfo] = DEFAULT_DEVICES,
        report_interval: float = 1.0,
        forecast_length: timedelta = timedelta(hours=1),
        now: Callable[[], datetime] | None = None,
    ):
        self.devices = tuple(devices)
        self.report_interval = report_interval
        self.forecast_length = forecast_length
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._held: dict[str, list[Limit]] = {}
        self._host: AdapterHost | None = None
        self._task: asyncio.Task | None = None
        #: Per device, the power and the slot of the latest forecast sent, so that the next is sent only once either changes.
        self._last_forecast: dict[str, tuple[Quantity, datetime]] = {}

    async def start(self, host: AdapterHost) -> None:
        """Register the devices, and start reporting their power."""
        self._host = host
        for info in self.devices:
            await host.register_device(info)
            self._held.setdefault(info.key, [])
        self._task = asyncio.create_task(self._report_loop())

    async def apply(self, device: str, limits: Sequence[Limit]) -> None:
        """Hold these limits for the device, instead of what it held."""
        if device not in self._held:
            raise KeyError(f"The dummy adapter has no device {device!r}.")
        self._held[device] = list(limits)

    async def stop(self) -> None:
        """Stop reporting; stopping twice is harmless."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._host = None

    def held(self, device: str) -> list[Limit]:
        """Return the limits a device holds."""
        return list(self._held[device])

    def power(self, info: DeviceInfo, when: datetime) -> Quantity:
        """Return what a device draws at a moment: its demand, within the limit it holds then, if any."""
        low, high = info.capacity_in("W")
        demand = info.attributes.get("demand")
        watts = to_unit(demand, "W", "demand") if demand is not None else high
        watts = min(max(watts, low), high)
        for limit in self._held.get(info.key, []):
            if limit.start <= when < limit.end:
                lower, upper = limit.bounds("W")
                watts = min(max(watts, lower), upper)
                break
        return as_quantity(watts, "W")

    async def report(self) -> None:
        """Report each device's power now to the host, with a flat forecast of it if the power changed or a new slot began since the last forecast."""
        host = self._host
        if host is None:
            return
        now = self._now()
        for info in self.devices:
            power = self.power(info, now)
            await host.post_measurement(info.key, now, power)
            slot = pd.Timestamp(now).floor(host.forecast_resolution(info.key))
            if self._last_forecast.get(info.key) == (power, slot):
                continue
            # Noted before it is sent, so that a report running alongside does not send it too; forgotten if it fails, so that the next report sends it.
            self._last_forecast[info.key] = (power, slot)
            try:
                await host.post_forecast(info.key, now, [self.forecast_length], [power])
            except BaseException:
                self._last_forecast.pop(info.key, None)
                raise

    async def _report_loop(self) -> None:
        while True:
            try:
                await self.report()
            except (ConnectionError, ValueError, ContentTypeError) as exc:
                _LOGGER.warning(f"The dummy adapter could not report: {exc}")
            await asyncio.sleep(self.report_interval)
