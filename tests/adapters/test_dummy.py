"""The dummy adapter's reports: measurements every report interval, forecasts only when they change."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from flexmeasures_client.adapters import DeviceInfo, Limit
from flexmeasures_client.testing import DummyAdapter

EV = DeviceInfo(
    key="ev-1", name="Charger", kind="ev-charger", capacity=("0 W", "11 kW")
)
PV = DeviceInfo(
    key="pv-1", name="Roof", kind="curtailable-pv", capacity=("-5 kW", "0 W")
)


def _count_forecasts(host) -> dict[str, list]:
    """Count the forecasts the adapter sends the host, per device, with their values."""
    sent: dict[str, list] = {}
    post_forecast = host.post_forecast

    async def counting(key, start, durations, values, **kwargs):
        sent.setdefault(key, []).append(list(values))
        return await post_forecast(key, start, durations, values, **kwargs)

    host.post_forecast = counting
    return sent


@pytest.mark.asyncio
async def test_the_dummy_measures_every_report_interval_but_forecasts_only_when_its_power_changes(
    fm_host,
):
    """It sent its flat forecast on every report, 20 times a second, although its power changes only when a limit it holds starts or ends."""
    sent = _count_forecasts(fm_host)
    adapter = DummyAdapter(devices=[EV, PV], report_interval=0.02)
    await fm_host.start(adapter)
    await asyncio.sleep(1.5)
    assert {key: len(values) for key, values in sent.items()} == {"ev-1": 1, "pv-1": 1}
    # It measures as often as before.
    first = fm_host.last_measurements["ev-1"][0]
    await asyncio.sleep(0.2)
    assert fm_host.last_measurements["ev-1"][0] > first
    # A limit that lowers the charger's power: one more forecast, of the charger only.
    now = datetime.now(timezone.utc)
    await adapter.apply("ev-1", [Limit(now, now + timedelta(hours=1), "0 W", "2 kW")])
    await asyncio.sleep(0.5)
    assert {key: len(values) for key, values in sent.items()} == {"ev-1": 2, "pv-1": 1}
    assert sent["ev-1"][-1] == ["2000 W"]


@pytest.mark.asyncio
async def test_the_dummy_forecasts_again_once_per_slot(fm_host):
    """At constant power, it forecasts again when the clock enters the next slot of its forecast sensor's resolution, and not before."""
    sent = _count_forecasts(fm_host)
    clock = {"now": datetime(2026, 12, 7, 12, 14, 50, tzinfo=timezone.utc)}
    adapter = DummyAdapter(devices=[EV], report_interval=3600, now=lambda: clock["now"])
    await fm_host.start(adapter)
    # It reports once at the start.
    while not sent:
        await asyncio.sleep(0.01)
    for seconds in (5, 6):
        clock["now"] += timedelta(seconds=seconds)
        await adapter.report()
    assert len(sent["ev-1"]) == 2  # at 12:14:50, and at 12:15:01
