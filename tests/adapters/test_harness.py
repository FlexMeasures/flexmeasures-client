"""The test harness: the fake server through the real client, the simulated site, and the plugin's fixtures."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from flexmeasures_client.adapters import AdapterHost, DeviceInfo
from flexmeasures_client.testing import (
    AdapterConformance,
    DummyAdapter,
    FakeFlexMeasures,
    SimulatedSite,
)

T0 = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
EV = DeviceInfo(
    key="ev-1", name="Charger", kind="ev-charger", capacity=("0 W", "11 kW")
)


@pytest.mark.asyncio
async def test_host_registers_through_the_client(fm_fake, fm_host):
    adapter = DummyAdapter(devices=[EV], report_interval=3600)
    await fm_host.start(adapter)
    handle = fm_host.devices["ev-1"]
    asset = fm_fake.assets[handle.asset_id]
    assert asset["parent_asset_id"] == fm_host.parent_asset_id
    assert (
        asset["generic_asset_type_id"] == 3
    )  # one-way_evse, third of the default asset types
    assert asset["flex_model"]["consumption-capacity"] == "11 kW"
    sensors = fm_fake.sensors_of(handle.asset_id)
    assert sensors["measured power"]["event_resolution"] == "PT15M"
    assert sensors["power"]["event_resolution"] == "PT15M"


@pytest.mark.asyncio
async def test_posts_reach_the_fake_server(fm_fake, fm_host):
    await fm_host.start(DummyAdapter(devices=[EV], report_interval=3600))
    # T0 lies in the past, so its slot is over, and its mean is recorded at once.
    await fm_host.post_measurement("ev-1", T0, "3.7 kW")
    await fm_host.settle_recordings()
    await fm_host.post_forecast("ev-1", T0, [timedelta(minutes=30)], ["2 kW"])
    # Within a second of the dummy's own forecast, it is held until that second is over.
    await fm_host.settle_recordings()
    sensors = fm_fake.sensors_of(fm_host.devices["ev-1"].asset_id)
    # The dummy adapter reports once when it starts, at the wall clock's time.
    (measured,) = [
        p for p in fm_fake.posts_to(sensors["measured power"]["id"]) if p.start == T0
    ]
    assert measured.values_in("W") == [3700.0]
    assert measured.duration == timedelta(minutes=15)
    assert measured.prior == T0 + timedelta(minutes=15)
    (forecast,) = [
        p for p in fm_fake.posts_to(sensors["power forecast"]["id"]) if p.start == T0
    ]
    assert forecast.values == (2.0, 2.0)


@pytest.mark.asyncio
async def test_offline_server_raises_connection_errors(fm_fake, fm_host):
    await fm_host.start(DummyAdapter(devices=[EV], report_interval=3600))
    fm_fake.offline = True
    with pytest.raises(ConnectionError):
        await fm_host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["1 kW"])


@pytest.mark.asyncio
async def test_seeded_schedule_is_served_with_its_reaction_rules(fm_fake, fm_client):
    asset = fm_fake.add_asset("Battery")
    sensor = fm_fake.add_sensor("power", asset["id"])
    rules = [{"reference": 0.5, "curve": [[-1.0, 5.0], [1.0, -5.0]]}] * 2
    fm_fake.seed_schedule(
        sensor["id"], T0, timedelta(minutes=15), [1.0, 2.0], reaction=rules
    )
    job = await fm_client.trigger_schedule(
        asset_id=asset["id"],
        start=T0,
        duration="PT30M",
        flex_model=[{"sensor": sensor["id"]}],
    )
    schedule = await fm_client.get_schedule(sensor["id"], job, unit="W")
    assert schedule["values"] == [1000.0, 2000.0]
    # The rules are converted along with the values: the reference and the curve's deviations and setpoints.
    assert (
        schedule["reaction"]
        == [{"reference": 500.0, "curve": [[-1000.0, 5000.0], [1000.0, -5000.0]]}] * 2
    )
    assert fm_fake.triggers[0][:2] == ("asset", asset["id"])


@pytest.mark.asyncio
async def test_the_finished_job_lists_the_sensors_the_schedule_records_on(
    fm_fake, fm_client
):
    """As FlexMeasures does, the job's result lists its outputs: by default, the flex-model's sensors with a seeded schedule, in its order."""
    asset = fm_fake.add_asset("Site")
    battery, pv, heater = (
        fm_fake.add_sensor(name, asset["id"])["id"]
        for name in ("battery", "pv", "heater")
    )
    for sensor in (battery, pv):
        fm_fake.seed_schedule(sensor, T0, timedelta(minutes=15), [1.0, 2.0])

    async def outputs():
        job = await fm_client.trigger_schedule(
            asset_id=asset["id"],
            start=T0,
            duration="PT30M",
            flex_model=[{"sensor": sensor} for sensor in (pv, heater, battery)],
        )
        status = await fm_client.wait_for_job(job)
        return [
            (output["sensor"], output["num-computed-beliefs"])
            for output in status["result"]["outputs"]
        ]

    assert await outputs() == [(pv, 2), (battery, 2)]
    # A test may list others, such as a device scheduled by a flex-model stored on the server.
    fm_fake.outputs = lambda kind, id, payload: [heater, battery]
    assert await outputs() == [(heater, 0), (battery, 2)]


@pytest.mark.asyncio
async def test_a_planner_seeds_the_schedule_each_trigger_gets(fm_fake, fm_client):
    asset = fm_fake.add_asset("Battery")
    sensor = fm_fake.add_sensor("power", asset["id"])
    triggered = []

    def planner(kind, id, payload):
        triggered.append((kind, id))
        fm_fake.seed_schedule(
            sensor["id"], T0, timedelta(minutes=15), [float(len(triggered))]
        )

    fm_fake.planner = planner
    for expected in (1000.0, 2000.0):
        job = await fm_client.trigger_schedule(
            asset_id=asset["id"],
            start=T0,
            duration="PT15M",
            flex_model=[{"sensor": sensor["id"]}],
        )
        schedule = await fm_client.get_schedule(sensor["id"], job, unit="W")
        assert schedule["values"] == [expected]
    assert triggered == [("asset", asset["id"])] * 2


@pytest.mark.asyncio
async def test_fake_server_refuses_unauthenticated_requests():
    async with FakeFlexMeasures() as fm:
        client = fm.client(password="wrong")
        try:
            with pytest.raises(ValueError, match="Wrong credentials"):
                await client.get_assets(parse_json_fields=True)
        finally:
            await client.close()


@pytest.mark.asyncio
async def test_simulated_site_feeds_the_meter(fm_client):
    site = SimulatedSite(
        base_load="400 W", pv=lambda when: "1.5 kW" if when.hour == 12 else "0 W"
    )
    site.set_device_power("ev-1", "3.7 kW")
    assert site.meter(T0) == "2600 W"
    assert site.meter(T0 + timedelta(hours=1)) == "4100 W"
    assert site.device_power("unknown") == "0 W"
    host = AdapterHost(fm_client)
    seen = []

    async def listener(when, power):
        seen.append(power)

    host.on_meter(listener)
    assert await site.feed(host, T0) == "2600 W"
    assert seen == ["2600 W"]
    with pytest.raises(TypeError):
        SimulatedSite(base_load=400)  # type: ignore[arg-type]


def test_plugin_site_fixture(fm_site):
    assert fm_site.meter(T0) == "0 W"


class LeakyAdapter(DummyAdapter):
    """Stops its reports when stopped, but its measurements run on, as an adapter whose measuring task is not cancelled."""

    async def start(self, host):
        await super().start(host)
        self._measuring = asyncio.create_task(self._measure(host))

    async def _measure(self, host):
        while True:
            for info in self.devices:
                await host.post_measurement(
                    info.key, datetime.now(timezone.utc), "1 kW"
                )
            await asyncio.sleep(0.02)

    async def stop(self):
        await super().stop()
        # (the measuring task is left running)

    async def close(self):
        self._measuring.cancel()


@pytest.mark.asyncio
async def test_the_conformance_tests_notice_an_adapter_that_keeps_measuring_after_it_is_stopped():
    """Measured power reaches FlexMeasures only once its slot is over, so watching the posts alone let such an adapter pass."""
    from flexmeasures_client.testing.conformance import _Run

    async with FakeFlexMeasures() as fm:
        adapter = LeakyAdapter(devices=[EV], report_interval=0.02)
        run = await _Run(fm, adapter, {}, timeout=5).start()
        try:
            with pytest.raises(AssertionError, match="kept measuring"):
                await AdapterConformance().test_stop_ends_reporting(run)
        finally:
            await adapter.close()
            await run.close()


class EagerForecaster(DummyAdapter):
    """Sends each device's forecast every 0.02 s, a little different each time, as the dummy adapter used to."""

    async def start(self, host):
        await super().start(host)
        self._forecasting = asyncio.create_task(self._forecast(host))

    async def _forecast(self, host):
        n = 0
        while True:
            n += 1
            now = datetime.now(timezone.utc)
            for info in self.devices:
                await host.post_forecast(
                    info.key, now, [timedelta(hours=1)], [f"{n} W"]
                )
            await asyncio.sleep(0.02)

    async def stop(self):
        self._forecasting.cancel()
        await super().stop()


@pytest.mark.asyncio
async def test_the_conformance_tests_notice_forecasts_posted_more_than_once_a_second():
    """A device forecasting every 0.02 s had every forecast posted, each believed a second after the previous one, ahead of the clock."""
    from flexmeasures_client.testing.conformance import _Run

    async with FakeFlexMeasures() as fm:
        adapter = EagerForecaster(devices=[EV], report_interval=3600)
        # A host that posts every forecast at once, as the host used to.
        run = await _Run(
            fm, adapter, {"forecast_min_interval": timedelta(0)}, timeout=5
        ).start()
        try:
            conformance = AdapterConformance()
            conformance.forecast_watch_period = 1.5
            with pytest.raises(
                AssertionError,
                match="more than once a second|ahead of the host's clock",
            ):
                await conformance.test_forecasts_are_posted_at_most_once_a_second_and_never_ahead_of_the_clock(
                    run
                )
        finally:
            await run.close()


@pytest.mark.asyncio
async def test_a_device_forecasting_eagerly_passes_the_conformance_test_in_a_host_that_coalesces_its_forecasts():
    from flexmeasures_client.testing.conformance import _Run

    async with FakeFlexMeasures() as fm:
        adapter = EagerForecaster(devices=[EV], report_interval=3600)
        run = await _Run(fm, adapter, {}, timeout=5).start()
        try:
            conformance = AdapterConformance()
            conformance.forecast_watch_period = 2.5
            await conformance.test_forecasts_are_posted_at_most_once_a_second_and_never_ahead_of_the_clock(
                run
            )
        finally:
            await run.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["OCPP", "my devices", "s2.cem", "2way"])
async def test_the_conformance_tests_notice_an_adapter_not_named_after_its_protocol_in_lowercase(
    name,
):
    """The host keeps each device's details under the adapter's name, which FlexMeasures lists as a namespace by default for known protocols."""

    class Misnamed(DummyAdapter):
        pass

    Misnamed.name = name
    with pytest.raises(AssertionError, match="in lowercase"):
        await AdapterConformance().test_adapter_has_a_name_and_a_safe_limit(Misnamed)
