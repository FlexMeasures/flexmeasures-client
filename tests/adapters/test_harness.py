"""The test harness: the fake server through the real client, the simulated site, and the plugin's fixtures."""

from datetime import datetime, timedelta, timezone

import pytest

from flexmeasures_client.adapters import AdapterHost, DeviceInfo
from flexmeasures_client.testing import DummyAdapter, FakeFlexMeasures, SimulatedSite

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
    assert sensors["measured power"]["event_resolution"] == "PT0M"
    assert sensors["power"]["event_resolution"] == "PT15M"


@pytest.mark.asyncio
async def test_posts_reach_the_fake_server(fm_fake, fm_host):
    await fm_host.start(DummyAdapter(devices=[EV], report_interval=3600))
    await fm_host.post_measurement("ev-1", T0, "3.7 kW")
    await fm_host.post_forecast("ev-1", T0, [timedelta(minutes=30)], ["2 kW"])
    sensors = fm_fake.sensors_of(fm_host.devices["ev-1"].asset_id)
    # The dummy adapter reports once when it starts, at the wall clock's time.
    (measured,) = [
        p for p in fm_fake.posts_to(sensors["measured power"]["id"]) if p.start == T0
    ]
    assert measured.values_in("W") == [3700.0]
    assert measured.duration == timedelta(0)
    assert measured.prior == T0
    (forecast,) = [
        p for p in fm_fake.posts_to(sensors["power forecast"]["id"]) if p.start == T0
    ]
    assert forecast.values == (2.0, 2.0)


@pytest.mark.asyncio
async def test_offline_server_raises_connection_errors(fm_fake, fm_host):
    await fm_host.start(DummyAdapter(devices=[EV], report_interval=3600))
    fm_fake.offline = True
    with pytest.raises(ConnectionError):
        await fm_host.post_measurement("ev-1", T0, "1 kW")


@pytest.mark.asyncio
async def test_seeded_schedule_is_served_with_its_reaction_rules(fm_fake, fm_client):
    asset = fm_fake.add_asset("Battery")
    sensor = fm_fake.add_sensor("power", asset["id"])
    rules = [{"reference": 0.5, "react": 1.0, "band": [[-5, 5]]}] * 2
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
    # The rules are converted along with the values.
    assert (
        schedule["reaction"]
        == [{"reference": 500.0, "react": 1.0, "band": [[-5000.0, 5000.0]]}] * 2
    )
    assert fm_fake.triggers[0][:2] == ("asset", asset["id"])


@pytest.mark.asyncio
async def test_the_finished_job_lists_the_devices_that_got_reaction_rules_in_flex_model_order(
    fm_fake, fm_client
):
    """As FlexMeasures does, the job's result lists the power sensors of the devices with rules under reaction-sensors, in the flex-model's order."""
    from flexmeasures_client.reaction import reaction_sensors

    asset = fm_fake.add_asset("Site")
    battery, pv, heater = (
        fm_fake.add_sensor(name, asset["id"])["id"]
        for name in ("battery", "pv", "heater")
    )
    rules = [{"reference": 0.5, "react": 1.0, "band": [[-5, 5]]}]
    for sensor in (battery, pv):
        fm_fake.seed_schedule(sensor, T0, timedelta(minutes=15), [1.0], reaction=rules)
    fm_fake.seed_schedule(heater, T0, timedelta(minutes=15), [1.0])

    async def listed(sensors):
        job = await fm_client.trigger_schedule(
            asset_id=asset["id"],
            start=T0,
            duration="PT15M",
            flex_model=[{"sensor": sensor} for sensor in sensors],
        )
        return reaction_sensors(await fm_client.wait_for_job(job))

    assert await listed([pv, heater, battery]) == [pv, battery]
    # Without a device that got rules, the field is left out, as FlexMeasures does.
    assert await listed([heater]) is None
    # A test may list them otherwise, such as a device opted in by a flex-model stored on the server.
    fm_fake.reaction_sensors = lambda kind, id, payload: [battery, pv, 999]
    assert await listed([pv, battery]) == [battery, pv, 999]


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
