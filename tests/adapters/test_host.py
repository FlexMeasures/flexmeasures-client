"""The adapter host, against a stand-in for the client's methods it calls."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from flexmeasures_client.adapters import AdapterHost, DeviceInfo, Hold, Limit

T0 = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
EV = DeviceInfo(
    key="ev-1", name="Charger", kind="ev-charger", capacity=("0 W", "11 kW")
)
PV = DeviceInfo(
    key="pv-1", name="Roof", kind="curtailable-pv", capacity=("-5 kW", "0 W")
)


class StubClient:
    """Keeps assets and sensors in memory, and records what is posted."""

    def __init__(self):
        self.assets: dict[int, dict] = {}
        self.sensors: dict[int, dict] = {}
        self.posts: list[dict] = []
        self.calls: list[str] = []
        self._next_id = 100
        #: Called right after the assets are listed, as another client changing them meanwhile.
        self.after_listing = None

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def get_assets(self, parse_json_fields=None):
        self.calls.append("get_assets")
        listing = copy.deepcopy(list(self.assets.values()))
        if self.after_listing is not None:
            self.after_listing()
        return listing

    async def get_account(self):
        return {"id": 1, "name": "Test organisation"}

    async def get_asset_types(self):
        return [
            {"id": 1, "name": "solar"},
            {"id": 2, "name": "one-way_evse"},
            {"id": 3, "name": "process"},
        ]

    async def add_asset(
        self,
        name,
        account_id,
        generic_asset_type_id,
        parent_asset_id=None,
        attributes=None,
        flex_model=None,
    ):
        self.calls.append("add_asset")
        asset = dict(
            id=self._id(),
            name=name,
            account_id=account_id,
            generic_asset_type_id=generic_asset_type_id,
            parent_asset_id=parent_asset_id,
            attributes=dict(attributes or {}),
            flex_model=dict(flex_model or {}),
        )
        self.assets[asset["id"]] = asset
        return asset

    async def get_asset(self, asset_id, parse_json_fields=None):
        self.calls.append("get_asset")
        return dict(self.assets[asset_id])

    async def update_asset(self, asset_id, updates, parse_json_fields=None):
        self.calls.append("update_asset")
        self.assets[asset_id].update(updates)
        return self.assets[asset_id]

    async def modify_asset_attribute_namespace(self, asset_id, namespace, fn):
        """Like the client, apply ``fn`` to what the namespace holds now, and write it alone."""
        self.calls.append("modify_asset_attribute_namespace")
        attributes = self.assets[asset_id]["attributes"]
        attributes[namespace] = fn(copy.deepcopy(attributes.get(namespace) or {}))
        return attributes[namespace], None

    async def get_sensors(self, asset_id=None, parse_json_fields=None):
        return [s for s in self.sensors.values() if s["generic_asset_id"] == asset_id]

    async def add_sensor(
        self,
        name,
        event_resolution,
        unit,
        generic_asset_id,
        timezone=None,
        attributes=None,
    ):
        self.calls.append("add_sensor")
        sensor = dict(
            id=self._id(),
            name=name,
            event_resolution=event_resolution,
            unit=unit,
            generic_asset_id=generic_asset_id,
            timezone=timezone,
        )
        self.sensors[sensor["id"]] = sensor
        return sensor

    async def get_sensor(self, sensor_id, parse_json_fields=None):
        # A sensor it did not make, such as a site meter, is instantaneous.
        return self.sensors.get(
            sensor_id, {"id": sensor_id, "event_resolution": "PT0M"}
        )

    async def post_sensor_data(self, sensor_id, **kwargs):
        self.posts.append(dict(sensor_id=sensor_id, **kwargs))
        return {}, 200


class RecordingAdapter:
    name = "recording"
    safe_limit = ("0 W", "1.4 kW")

    def __init__(self, devices=(EV,)):
        self.devices = devices
        self.applied: list[tuple[str, list[Limit]]] = []
        self.stopped = False

    async def start(self, host):
        for info in self.devices:
            await host.register_device(info)

    async def apply(self, device, limits):
        self.applied.append((device, list(limits)))

    async def stop(self):
        self.stopped = True


@pytest.fixture
def client():
    return StubClient()


@pytest.fixture
def host(client):
    return AdapterHost(client, parent_asset_id=7, now=lambda: T0)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_register_creates_asset_and_sensors(client, host):
    await host.start(RecordingAdapter())
    handle = host.devices["ev-1"]
    asset = client.assets[handle.asset_id]
    assert asset["name"] == "Charger"
    assert asset["parent_asset_id"] == 7
    assert asset["generic_asset_type_id"] == 2
    # All the attributes the host sets are kept under the adapter's name.
    assert asset["attributes"] == {
        "recording": {
            "device-key": "ev-1",
            "kind": "ev-charger",
            "control": "limits",
            "capacity": ["0 W", "11 kW"],
        }
    }
    assert asset["flex_model"] == {
        "consumption-capacity": "11 kW",
        "production-capacity": "0 kW",
    }
    sensors = {
        client.sensors[i]["name"]: client.sensors[i] for i in handle.sensors.values()
    }
    assert sensors["power"]["event_resolution"] == "PT15M"
    # Measured power is recorded per slot, as the mean over it.
    assert sensors["measured power"]["event_resolution"] == "PT15M"
    assert sensors["power forecast"]["unit"] == "kW"


@pytest.mark.parametrize(
    "site_account, chosen_account, expected", [(5, None, 5), (None, None, 1), (5, 3, 3)]
)
@pytest.mark.asyncio
async def test_a_device_belongs_to_the_organisation_of_its_site(
    client, site_account, chosen_account, expected
):
    """Whoever the host logs in as, such as a consultant, unless told otherwise; a public site has no organisation."""
    client.assets[7] = {"id": 7, "name": "Home", "account_id": site_account}
    host = AdapterHost(client, parent_asset_id=7, account_id=chosen_account)  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    asset = client.assets[host.devices["ev-1"].asset_id]
    assert asset["account_id"] == expected


@pytest.mark.asyncio
async def test_register_is_idempotent_across_restarts(client, host):
    await host.start(RecordingAdapter())
    first = host.devices["ev-1"]
    calls = len(client.calls)
    # Registering the same device again in the same run asks nothing of FlexMeasures.
    assert await host.register_device(EV) is first
    assert len(client.calls) == calls
    await host.stop()
    host_again = AdapterHost(client, parent_asset_id=7)  # type: ignore[arg-type]
    await host_again.start(RecordingAdapter())
    again = host_again.devices["ev-1"]
    assert again.asset_id == first.asset_id
    assert dict(again.sensors) == dict(first.sensors)
    assert client.calls.count("add_asset") == 1
    assert client.calls.count("add_sensor") == 3
    assert "update_asset" not in client.calls


@pytest.mark.asyncio
async def test_register_keeps_operator_attributes_and_refreshes_details(client, host):
    await host.start(RecordingAdapter())
    asset = client.assets[host.devices["ev-1"].asset_id]
    asset["attributes"]["note"] = "set by an operator"
    asset["attributes"]["recording"]["note"] = "set inside the namespace"
    asset["name"] = "Renamed by an operator"
    changed = DeviceInfo(
        key="ev-1", name="Charger", kind="ev-charger", capacity=("0 W", "7.4 kW")
    )
    await host.register_device(changed)
    assert asset["attributes"]["note"] == "set by an operator"
    assert asset["attributes"]["recording"]["note"] == "set inside the namespace"
    assert asset["attributes"]["recording"]["capacity"] == ["0 W", "7.4 kW"]
    assert asset["flex_model"]["consumption-capacity"] == "7.4 kW"
    assert asset["name"] == "Renamed by an operator"


@pytest.mark.asyncio
async def test_register_keeps_what_another_client_sets_meanwhile(client, host):
    await host.start(RecordingAdapter())
    asset = client.assets[host.devices["ev-1"].asset_id]

    def another_client_writes():
        asset["attributes"]["note"] = "set by another client"
        asset["attributes"]["recording"]["note"] = "set inside the namespace"

    # Another client changes the asset's attributes after the host has listed the assets, and before it writes.
    client.after_listing = another_client_writes
    changed = DeviceInfo(
        key="ev-1", name="Charger", kind="ev-charger", capacity=("0 W", "7.4 kW")
    )
    await host.register_device(changed)
    assert asset["attributes"]["note"] == "set by another client"
    assert asset["attributes"]["recording"]["note"] == "set inside the namespace"
    assert asset["attributes"]["recording"]["capacity"] == ["0 W", "7.4 kW"]


@pytest.mark.asyncio
async def test_register_makes_a_taken_name_unique(client, host):
    await client.add_asset("Charger", 1, 2, parent_asset_id=7)
    await host.start(RecordingAdapter())
    assert client.assets[host.devices["ev-1"].asset_id]["name"] == "Charger (ev-1)"


@pytest.mark.asyncio
async def test_register_needs_a_running_adapter(host):
    with pytest.raises(RuntimeError, match="start first"):
        await host.register_device(EV)


@pytest.mark.asyncio
async def test_measurements_are_recorded_as_the_mean_per_slot_once_it_is_over(client):
    """A device sampled every 5 s is posted once per quarter hour, not every 5 s: its mean, believed at the end of the slot."""
    clock = [T0]
    host = AdapterHost(client, parent_asset_id=7, now=lambda: clock[0])  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    for i in range(0, 15 * 60, 5):
        clock[0] = T0 + timedelta(seconds=i)
        await host.post_measurement("ev-1", clock[0], "3 kW" if i < 450 else "5 kW")
    await host.settle_recordings()
    assert client.posts == []  # the slot is not over yet
    clock[0] = T0 + timedelta(minutes=15)
    await host.post_measurement("ev-1", clock[0], "1 kW")
    await host.settle_recordings()
    (post,) = client.posts
    assert post["sensor_id"] == host.devices["ev-1"].sensors["measured power"]
    assert post["values"] == [4000]
    assert post["unit"] == "W"
    assert post["start"] == T0
    assert post["duration"] == timedelta(minutes=15)
    assert post["prior"] == T0 + timedelta(minutes=15)


@pytest.mark.asyncio
async def test_measurements_need_a_power_a_known_device_and_a_timezone(host):
    await host.start(RecordingAdapter())
    with pytest.raises(TypeError, match="string with its unit"):
        await host.post_measurement("ev-1", T0, 3700)  # type: ignore[arg-type]
    with pytest.raises(KeyError, match="pv-1"):
        await host.post_measurement("pv-1", T0, "1 kW")
    with pytest.raises(ValueError, match="timezone-aware"):
        await host.post_measurement("ev-1", T0.replace(tzinfo=None), "1 kW")


@pytest.mark.asyncio
async def test_forecasts_are_resampled_to_whole_slots(client, host):
    await host.start(RecordingAdapter())
    # From 12:05, 10 minutes at 2 kW, then 20 minutes at 5 kW, then 15 minutes at 1 kW: ends at 12:50.
    slots = await host.post_forecast(
        "ev-1",
        T0 + timedelta(minutes=5),
        [timedelta(minutes=10), timedelta(minutes=20), timedelta(minutes=15)],
        ["2 kW", "5000 W", "1 kW"],
    )
    # Only 12:15-12:30 and 12:30-12:45 are covered completely.
    assert slots == 2
    (post,) = client.posts
    assert post["sensor_id"] == host.devices["ev-1"].sensors["power forecast"]
    assert post["start"] == T0 + timedelta(minutes=15)
    assert post["duration"] == timedelta(minutes=30)
    # 12:30-12:45 is 5 minutes at 5 kW and 10 minutes at 1 kW.
    assert post["values"] == pytest.approx([5.0, (5 * 5 + 10 * 1) / 15])
    assert post["prior"] == T0


@pytest.mark.asyncio
async def test_a_forecast_can_be_believed_at_the_time_of_the_request_it_is_for(
    client, host
):
    await host.start(RecordingAdapter())
    request_time = T0 - timedelta(seconds=1)
    await host.post_forecast(
        "ev-1", T0, [timedelta(minutes=15)], ["2 kW"], prior=request_time
    )
    (post,) = client.posts
    assert post["prior"] == request_time


@pytest.mark.asyncio
async def test_forecast_without_a_whole_slot_posts_nothing(client, host):
    await host.start(RecordingAdapter())
    assert (
        await host.post_forecast(
            "ev-1", T0 + timedelta(minutes=1), [timedelta(minutes=20)], ["1 kW"]
        )
        == 0
    )
    assert client.posts == []
    with pytest.raises(ValueError, match="as many durations"):
        await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], [])
    with pytest.raises(ValueError, match="positive"):
        await host.post_forecast("ev-1", T0, [timedelta(0)], ["1 kW"])


@pytest.mark.asyncio
async def test_meter_samples_reach_listeners_and_sensor(client):
    host = AdapterHost(client, site_meter_sensor_id=42)  # type: ignore[arg-type]
    seen = []

    async def listener(when, power):
        seen.append((when, power))

    host.on_meter(listener)
    await host.observe_meter(T0, "4.2 kW")
    assert seen == [(T0, "4.2 kW")]
    assert host.last_meter == (T0, "4.2 kW")
    await host.settle_recordings()
    assert client.posts[0]["sensor_id"] == 42
    assert client.posts[0]["values"] == [4200]
    assert client.posts[0]["unit"] == "W"


@pytest.mark.asyncio
async def test_an_instantaneous_meter_sensor_gets_one_sample_per_slot(client):
    host = AdapterHost(client, site_meter_sensor_id=42)  # type: ignore[arg-type]
    for i in range(0, 30 * 60, 5):
        await host.observe_meter(T0 + timedelta(seconds=i), f"{i} W")
    await host.settle_recordings()
    assert [(p["start"], p["values"], p["prior"]) for p in client.posts] == [
        (T0, [0], T0),
        (T0 + timedelta(minutes=15), [900], T0 + timedelta(minutes=15)),
    ]


@pytest.mark.asyncio
async def test_site_limit_is_posted_and_announced(client):
    host = AdapterHost(client, site_capacity_sensor_id=43, now=lambda: T0, site_limit_horizon=timedelta(days=1))  # type: ignore[arg-type]
    seen = []

    async def listener(power, start, end, direction):
        seen.append((power, start, end, direction))

    host.on_site_limit(listener)
    await host.set_site_limit("6 kW", T0)
    assert seen == [("6 kW", T0, T0 + timedelta(days=1), "consumption")]
    (post,) = client.posts
    assert post["sensor_id"] == 43
    assert post["values"] == [6.0]
    assert post["duration"] == timedelta(days=1)
    with pytest.raises(TypeError):
        await host.set_site_limit(6000, T0)  # type: ignore[arg-type]


class UnreachableClient(StubClient):
    """A client whose posts and sensor lookups fail, as when FlexMeasures cannot be reached."""

    async def get_sensor(self, sensor_id, parse_json_fields=None):
        raise ConnectionError("FlexMeasures cannot be reached.")

    async def post_sensor_data(self, sensor_id, **kwargs):
        raise ConnectionError("FlexMeasures cannot be reached.")


@pytest.mark.asyncio
async def test_meter_samples_and_site_limits_reach_listeners_when_flexmeasures_is_unreachable():
    """Local control must not wait for FlexMeasures: the listeners run, and the failure to record is raised after them."""
    host = AdapterHost(UnreachableClient(), site_meter_sensor_id=42, site_capacity_sensor_id=43)  # type: ignore[arg-type]
    seen = []

    async def on_meter(when, power):
        seen.append(("meter", power))

    async def on_limit(power, start, end, direction):
        seen.append(("limit", power))

    host.on_meter(on_meter)
    host.on_site_limit(on_limit)
    with pytest.raises(ConnectionError):
        await host.observe_meter(T0, "4.2 kW")
    with pytest.raises(ConnectionError):
        await host.set_site_limit("6 kW", T0)
    assert seen == [("meter", "4.2 kW"), ("limit", "6 kW")]


@pytest.mark.asyncio
async def test_a_site_limit_that_could_not_be_recorded_is_recorded_later(client):
    host = AdapterHost(UnreachableClient(), site_capacity_sensor_id=43, now=lambda: T0)  # type: ignore[arg-type]
    with pytest.raises(ConnectionError):
        await host.set_site_limit("6 kW", T0, T0 + timedelta(hours=1))
    assert host.site_limit_unrecorded
    host.client = client  # type: ignore[assignment]
    assert await host.record_site_limit()
    (post,) = client.posts
    assert (post["sensor_id"], post["start"], post["values"]) == (43, T0, [6.0])
    assert not host.site_limit_unrecorded
    # Once recorded, it is not posted again.
    assert not await host.record_site_limit()
    assert len(client.posts) == 1


@pytest.mark.asyncio
async def test_a_curtailment_window_does_not_lose_the_standing_limit_on_its_sensor(
    client,
):
    """A standing limit and a curtailment for a window both reach the limit's sensor, the standing one first,
    so the curtailment overrides it only within its window, also when the standing limit could not be recorded before the curtailment came.
    A standing limit recorded later is followed by the curtailments still to come, so it does not overwrite them.
    """
    host = AdapterHost(UnreachableClient(), site_capacity_sensor_id=43, now=lambda: T0)  # type: ignore[arg-type]
    with pytest.raises(ConnectionError):
        await host.set_site_limit("10 kW", T0)
    with pytest.raises(ConnectionError):
        await host.set_site_limit(
            "1 kW", T0 + timedelta(seconds=30), T0 + timedelta(minutes=3, seconds=30)
        )
    host.client = client  # type: ignore[assignment]
    assert await host.record_site_limit()
    assert [(post["start"], post["values"]) for post in client.posts] == [
        (T0, [10.0]),
        (T0 + timedelta(seconds=30), [1.0]),
    ]
    await host.set_site_limit("8 kW", T0 + timedelta(seconds=10))
    assert [(post["start"], post["values"]) for post in client.posts[2:]] == [
        (T0 + timedelta(seconds=10), [8.0]),
        (T0 + timedelta(seconds=30), [1.0]),
    ]
    # Each later post on the sensor is believed later, so FlexMeasures lets it replace what it overlaps.
    priors = [post["prior"] for post in client.posts]
    assert all(later > earlier for earlier, later in zip(priors, priors[1:]))


@pytest.mark.asyncio
async def test_a_physical_change_of_the_connection_updates_the_stored_flex_context_and_applies_at_once():
    """A lasting change of the connection itself (the grid operator upsizing it, say) becomes the new ``site-power-capacity`` in the site's stored flex-context,
    leaving its other fields as they were, so that FlexMeasures records the change in the site's audit log and later schedules plan with it;
    the control loop hears of it at once, as of any grid limit.
    """
    client = StubClient()
    client.assets[4] = {
        "id": 4,
        "flex_context": {
            "site-power-capacity": "17 kW",
            "site-consumption-capacity": {"sensor": 9},
        },
    }
    host = AdapterHost(client, now=lambda: T0)  # type: ignore[arg-type]
    heard = []

    async def on_limit(power, start, end, direction):
        heard.append((power, direction))

    host.on_site_limit(on_limit)
    await host.set_connection_capacity(4, "25 kW")
    assert client.assets[4]["flex_context"] == {
        "site-power-capacity": "25 kW",
        "site-consumption-capacity": {"sensor": 9},
    }
    assert heard == [("25 kW", "both")]
    assert host.site_limits["both"][0] == "25 kW"


@pytest.mark.asyncio
async def test_a_connection_capacity_held_on_a_sensor_is_not_overwritten():
    """Where the site's power capacity comes from a sensor, that sensor is where a change belongs, so the flex-context is left alone."""
    client = StubClient()
    client.assets[4] = {
        "id": 4,
        "flex_context": {"site-power-capacity": {"sensor": 11}},
    }
    host = AdapterHost(client, now=lambda: T0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="sensor 11"):
        await host.set_connection_capacity(4, "25 kW")
    assert client.assets[4]["flex_context"] == {"site-power-capacity": {"sensor": 11}}


@pytest.mark.asyncio
async def test_a_grid_limit_is_recorded_over_every_slot_of_its_sensor_it_touches():
    """A limit from 12:22:52 to 12:37:52 on a sensor of 15-minute values is recorded from 12:15 to 12:45, the two quarter-hours it touches,
    rather than as one value from 12:22:52, which FlexMeasures would store as the quarter-hour 12:15–12:30 only, so that the plan would ignore it after 12:30.
    Locally it still applies from 12:22:52 to 12:37:52.
    """
    client = StubClient()
    client.sensors[43] = {"id": 43, "event_resolution": "PT15M"}
    start = datetime(2026, 12, 16, 12, 22, 52, tzinfo=timezone.utc)
    end = start + timedelta(minutes=15)
    host = AdapterHost(client, site_capacity_sensor_id=43, now=lambda: start)  # type: ignore[arg-type]
    await host.set_site_limit("3 kW", start, end)
    (post,) = client.posts
    assert post["start"] == datetime(2026, 12, 16, 12, 15, tzinfo=timezone.utc)
    assert post["duration"] == timedelta(minutes=30)
    assert host.site_limits["consumption"] == ("3 kW", start, end)


class RejectingClient(StubClient):
    """A client whose server refuses posts of a given duration, as FlexMeasures refuses a value whose duration does not fit the sensor's resolution."""

    def __init__(self, refused: timedelta):
        super().__init__()
        self.refused = refused

    async def post_sensor_data(self, sensor_id, **kwargs):
        if kwargs.get("duration") == self.refused:
            raise ValueError(
                "Request failed with status code 422: incompatible resolution"
            )
        return await super().post_sensor_data(sensor_id, **kwargs)


@pytest.mark.asyncio
async def test_a_grid_limit_the_server_refuses_does_not_block_the_limits_after_it():
    """A limit FlexMeasures refuses (a 10-minute curtailment on a 15-minute sensor, say) is dropped with a warning rather than retried,
    so the limits set after it still reach their sensor, and a scheduling request, which records the limits first, does not fail on it ever after.
    The limit still applies locally: the host keeps it as the site's limit.
    """
    client = RejectingClient(refused=timedelta(minutes=10))
    host = AdapterHost(client, site_capacity_sensor_id=43, now=lambda: T0)  # type: ignore[arg-type]
    await host.set_site_limit("7 kW", T0, T0 + timedelta(minutes=10))
    assert host.site_limits["consumption"] == ("7 kW", T0, T0 + timedelta(minutes=10))
    assert not host.site_limit_unrecorded
    await host.set_site_limit("12 kW", T0 + timedelta(minutes=10))
    assert [post["values"] for post in client.posts] == [[12.0]]
    assert not await host.record_site_limit()


class SlowClient(StubClient):
    """A client whose posts take a moment, as over a network, so that two recordings can overlap."""

    async def post_sensor_data(self, sensor_id, **kwargs):
        await asyncio.sleep(0.01)
        return await super().post_sensor_data(sensor_id, **kwargs)


@pytest.mark.asyncio
async def test_grid_limits_recorded_by_two_callers_at_once_are_each_posted_once():
    """A limit set while a scheduling request is recording the limits, as when a limit change and an urgent request come within a second,
    has both record the same queue at once: each limit is posted once, and neither fails.
    """
    client = SlowClient()
    host = AdapterHost(client, site_capacity_sensor_id=43, now=lambda: T0)  # type: ignore[arg-type]
    host._unrecorded_limits.append(("consumption", "10 kW", T0, T0 + timedelta(days=7)))
    await asyncio.gather(host.record_site_limit(), host.record_site_limit())
    assert [post["values"] for post in client.posts] == [[10.0]]
    assert not host.site_limit_unrecorded


@pytest.mark.asyncio
async def test_the_last_measurement_is_kept_even_when_posting_it_fails(client):
    host = AdapterHost(client)  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    await host.post_measurement("ev-1", T0, "3 kW")
    # An older sample arriving late does not replace a newer one.
    await host.post_measurement("ev-1", T0 - timedelta(seconds=5), "1 kW")
    assert host.last_measurements["ev-1"] == (T0, "3 kW")
    host.client = UnreachableClient()  # type: ignore[assignment]
    # Recording happens per slot in the background, so taking the sample does not wait for FlexMeasures.
    await host.post_measurement("ev-1", T0 + timedelta(seconds=5), "4 kW")
    assert host.last_measurements["ev-1"] == (T0 + timedelta(seconds=5), "4 kW")


def test_a_reported_hold_is_kept_logged_once_and_cleared(client, caplog):
    host = AdapterHost(client)  # type: ignore[arg-type]
    hold = Hold("600 W", "1.5 kW", T0 + timedelta(minutes=5), "minimum on time")
    with caplog.at_level("INFO"):
        host.report_hold("pump-1", hold)
        host.report_hold("pump-1", hold)
    assert host.holds == {"pump-1": hold}
    assert sum("holds itself" in r.message for r in caplog.records) == 1
    with caplog.at_level("INFO"):
        host.report_hold("pump-1", None)
        host.report_hold("pump-1", None)
    assert host.holds == {}
    assert sum("no longer holds itself" in r.message for r in caplog.records) == 1
    with pytest.raises(TypeError):
        host.report_hold("pump-1", ("600 W", "1.5 kW"))  # type: ignore[arg-type]


def test_a_hold_runs_from_lower_to_upper_until_an_aware_time():
    with pytest.raises(ValueError):
        Hold("1.5 kW", "600 W", T0)
    with pytest.raises(ValueError):
        Hold("0 W", "600 W", T0.replace(tzinfo=None))
    assert Hold("600 W", "1.5 kW", T0).bounds("kW") == (0.6, 1.5)


@pytest.mark.asyncio
async def test_apply_validates_and_forwards(host):
    adapter = RecordingAdapter()
    await host.start(adapter)
    limits = [
        Limit(T0, T0 + timedelta(minutes=15), "0 W", "3.7 kW"),
        Limit(T0 + timedelta(minutes=15), T0 + timedelta(minutes=30), "0 W", "11 kW"),
    ]
    await host.apply("ev-1", limits)
    assert adapter.applied == [("ev-1", limits)]
    with pytest.raises(ValueError, match="without overlap"):
        await host.apply("ev-1", limits[::-1])
    with pytest.raises(ValueError, match="at least one"):
        await host.apply("ev-1", [])
    with pytest.raises(KeyError):
        await host.apply("pv-1", limits)


@pytest.mark.asyncio
async def test_failsafe_limit_is_the_safe_limit_within_capacity(host):
    await host.start(RecordingAdapter(devices=(EV, PV)))
    ev = host.failsafe_limit("ev-1", T0, T0 + timedelta(hours=1))
    assert ev.bounds("W") == (0.0, 1400.0)
    assert ev.reason == "failsafe"
    # The adapter's safe limit, brought within a PV system's capacity, stops it producing.
    assert host.failsafe_limit("pv-1", T0, T0 + timedelta(hours=1)).bounds("W") == (
        0.0,
        0.0,
    )
    # A device's own safe limit overrides the adapter's, on both sides.
    free_pv = DeviceInfo(
        key="pv-2",
        name="Free roof",
        kind="curtailable-pv",
        capacity=("-5 kW", "0 W"),
        safe_limit=("-5 kW", "0 W"),
    )
    own = DeviceInfo(
        key="ev-2",
        name="Other",
        kind="ev-charger",
        capacity=("0 W", "11 kW"),
        safe_limit=("1 kW", "4.2 kW"),
    )
    wide = DeviceInfo(
        key="ev-3",
        name="Wide",
        kind="ev-charger",
        capacity=("0 W", "11 kW"),
        safe_limit=("-3 kW", "20 kW"),
    )
    for info in (free_pv, own, wide):
        await host.register_device(info)
    assert host.safe_limit("ev-2") == ("1 kW", "4.2 kW")
    assert host.failsafe_limit("pv-2", T0, T0 + timedelta(hours=1)).bounds("W") == (
        -5000.0,
        0.0,
    )
    assert host.failsafe_limit("ev-2", T0, T0 + timedelta(hours=1)).bounds("kW") == (
        1.0,
        4.2,
    )
    assert host.failsafe_limit("ev-3", T0, T0 + timedelta(hours=1)).bounds("kW") == (
        0.0,
        11.0,
    )


@pytest.mark.asyncio
async def test_start_and_stop(host):
    adapter = RecordingAdapter()
    await host.start(adapter)
    with pytest.raises(RuntimeError, match="already running"):
        await host.start(RecordingAdapter())
    await host.stop()
    assert adapter.stopped
    assert host.adapter is None
    assert dict(host.devices) == {}

    class Nameless(RecordingAdapter):
        name = ""

    with pytest.raises(TypeError, match="needs a name"):
        await host.start(Nameless())

    class SingleSafeLimit(RecordingAdapter):
        safe_limit = "1.4 kW"  # type: ignore[assignment]

    with pytest.raises(TypeError, match="pair of powers"):
        await host.start(SingleSafeLimit())

    class BareSafeLimit(RecordingAdapter):
        safe_limit = (0, 1400)  # type: ignore[assignment]

    with pytest.raises(TypeError, match="string with its unit"):
        await host.start(BareSafeLimit())
    assert host.adapter is None


def _running_clock():
    """A clock that starts at T0 and runs with the event loop's."""
    loop = asyncio.get_running_loop()
    began = loop.time()
    return lambda: T0 + timedelta(seconds=loop.time() - began)


@pytest.mark.asyncio
async def test_a_second_forecast_within_the_interval_is_posted_once_it_is_over_believed_then(
    client,
):
    """FlexMeasures keeps belief times to the second, so two forecasts for the same slots within one second would have the second replace the first, which it refuses.

    Such as a car that leaves and another that arrives right after: the later forecast is posted a second after the earlier one, believed then, so it is the newer belief.
    It used to be posted at once, believed a second ahead of the clock.
    """
    now = _running_clock()
    host = AdapterHost(client, now=now)  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["0 kW"])
    await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["11 kW"])
    assert len(client.posts) == 1
    await host.settle_recordings()
    first, second = client.posts
    assert first["prior"] - T0 < timedelta(seconds=0.5)
    assert timedelta(seconds=1) <= second["prior"] - first["prior"]
    assert second["prior"] <= now()
    assert second["values"] == [11.0]


@pytest.mark.asyncio
async def test_forecasts_in_quick_succession_are_coalesced_to_the_latest_at_most_once_per_interval(
    client, caplog
):
    """A device forecasting every 0.05 s had each forecast posted, believed a second after the previous one, ever further ahead of the clock."""
    now = _running_clock()
    host = AdapterHost(client, now=now)  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    for i in range(30):
        await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], [f"{i} kW"])
        await asyncio.sleep(0.05)
    await host.settle_recordings()
    priors = [post["prior"] for post in client.posts]
    # Over 1.5 s: one at once, one a second later, and the latest once the next second is over.
    assert len(priors) == 3
    assert all(
        later - earlier >= timedelta(seconds=1)
        for earlier, later in zip(priors, priors[1:])
    )
    assert all(prior <= now() for prior in priors)
    assert client.posts[-1]["values"] == [29.0]
    assert "ahead of the clock" not in caplog.text


@pytest.mark.asyncio
async def test_a_forecast_believed_ahead_of_the_clock_is_warned_about_once(
    client, caplog
):
    """Without an interval, each forecast within the second of the previous one is believed a second later, ahead of the clock, where schedules do not see it."""
    host = AdapterHost(client, now=lambda: T0, forecast_min_interval=timedelta(0))  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    for i in range(3):
        await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], [f"{i} kW"])
    assert [post["prior"] for post in client.posts] == [
        T0 + timedelta(seconds=s) for s in range(3)
    ]
    assert caplog.text.count("ahead of the clock") == 1


def test_a_negative_forecast_interval_is_refused(client):
    with pytest.raises(ValueError, match="forecast_min_interval"):
        AdapterHost(client, forecast_min_interval=timedelta(seconds=-1))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_stopping_the_host_posts_the_forecast_it_holds(client):
    host = AdapterHost(client, now=_running_clock(), forecast_min_interval=timedelta(seconds=0.2))  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["1 kW"])
    await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["2 kW"])
    await host.stop()
    assert [post["values"] for post in client.posts] == [[1.0], [2.0]]


AMSTERDAM = ZoneInfo("Europe/Amsterdam")
#: 02:10 in the second pass of the hour repeated when summer time ends in Amsterdam (01:10 UTC).
IN_THE_REPEATED_HOUR = datetime(2026, 10, 25, 2, 10, fold=1, tzinfo=AMSTERDAM)


@pytest.mark.asyncio
async def test_a_grid_limit_set_in_the_repeated_hour_of_a_dst_change_is_recorded_and_blocks_nothing():
    """Aligning 02:10 to a 15-minute sensor on the wall clock raised (02:00 is ambiguous), before the post, so the limit stayed first in line:
    every later limit, and every scheduling request recording the limits first, raised the same error.
    """
    client = StubClient()
    client.sensors[43] = {"id": 43, "event_resolution": "PT15M"}
    host = AdapterHost(client, site_capacity_sensor_id=43, now=lambda: IN_THE_REPEATED_HOUR)  # type: ignore[arg-type]
    # Python adds to a datetime on its wall clock, which would leave the repeated hour: add in UTC.
    end = IN_THE_REPEATED_HOUR.astimezone(timezone.utc) + timedelta(minutes=40)
    await host.set_site_limit("6 kW", IN_THE_REPEATED_HOUR, end)
    await host.set_site_limit("8 kW", T0, T0 + timedelta(hours=1))
    first, second = client.posts
    assert first["start"] == datetime(2026, 10, 25, 1, 0, tzinfo=timezone.utc)
    assert first["duration"] == timedelta(hours=1)
    assert second["start"] == T0
    assert not host.site_limit_unrecorded


@pytest.mark.asyncio
@pytest.mark.parametrize("fold", [0, 1])
async def test_a_forecast_starting_in_the_repeated_hour_of_a_dst_change_starts_at_the_next_slot(
    client, fold
):
    """On the wall clock, 02:50 in the first pass ceiled to 03:00, an hour later than the next quarter-hour (02:00 in the second pass), and 02:10 raised."""
    # Without an interval between forecasts, so that each is posted at once.
    host = AdapterHost(client, now=lambda: T0, forecast_min_interval=timedelta(0))  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    for minute in (10, 50):
        start = datetime(2026, 10, 25, 2, minute, fold=fold, tzinfo=AMSTERDAM)
        await host.post_forecast("ev-1", start, [timedelta(hours=1)], ["1 kW"])
        post = client.posts[-1]
        assert post["start"] - start.astimezone(timezone.utc) < timedelta(minutes=15)
        assert post["duration"] == timedelta(minutes=45)


LORD_HOWE = ZoneInfo("Australia/Lord_Howe")
#: Every 5 minutes across Lord Howe's half-hour DST changes of 2026, in local time:
#: on 5 April 01:30 is repeated (+11:00, then +10:30), and on 4 October the clock jumps from 02:00 to 02:30 (+10:30, then +11:00).
#: With hourly steps, +10:30 is no whole number of steps, so these are aligned on the wall clock.
AROUND_LORD_HOWE_DST_CHANGES = [
    (change + timedelta(minutes=minutes)).astimezone(LORD_HOWE)
    for change in (
        datetime(2026, 4, 4, 13, tzinfo=timezone.utc),
        datetime(2026, 10, 3, 14, tzinfo=timezone.utc),
    )
    for minutes in range(0, 180, 5)
]


@pytest.mark.asyncio
async def test_grid_limits_around_a_half_hour_dst_change_are_recorded_and_block_nothing():
    """Ceiled to an hourly sensor's slots on the wall clock, a limit ending between 01:00 and 02:00 on 4 October raised (02:00 does not exist there),
    before the post, so the limit stayed first in line, and so did every limit and scheduling request after it.
    """
    client = StubClient()
    client.sensors[43] = {"id": 43, "event_resolution": "PT1H"}
    host = AdapterHost(client, site_capacity_sensor_id=43, now=lambda: T0)  # type: ignore[arg-type]
    for start in AROUND_LORD_HOWE_DST_CHANGES:
        # Python adds to a datetime on its wall clock: add in UTC.
        end = (start.astimezone(timezone.utc) + timedelta(minutes=40)).astimezone(
            LORD_HOWE
        )
        await host.set_site_limit("6 kW", start, end)
        assert not host.site_limit_unrecorded, start
        post = client.posts[-1]
        # Python compares and adds datetimes of one timezone on its wall clock: compare in UTC.
        posted_start = post["start"].astimezone(timezone.utc)
        assert posted_start <= start.astimezone(timezone.utc)
        assert posted_start + post["duration"] >= end.astimezone(timezone.utc)
    assert await host.record_site_limit() is False


@pytest.mark.asyncio
async def test_a_grid_limit_that_cannot_be_aligned_is_dropped_with_a_warning_rather_than_blocking_the_queue(
    monkeypatch, caplog
):
    from flexmeasures_client.adapters import host as host_module

    client = StubClient()
    client.sensors[43] = {"id": 43, "event_resolution": "PT1H"}
    host = AdapterHost(client, site_capacity_sensor_id=43, now=lambda: T0)  # type: ignore[arg-type]
    align = host_module._align

    def unalignable(moment, step, how):
        if moment == T0:
            raise ValueError("cannot align")
        return align(moment, step, how)

    monkeypatch.setattr(host_module, "_align", unalignable)
    await host.set_site_limit("6 kW", T0, T0 + timedelta(hours=1))
    await host.set_site_limit("8 kW", T0 + timedelta(hours=1), T0 + timedelta(hours=2))
    assert [post["values"] for post in client.posts] == [[8.0]]
    assert not host.site_limit_unrecorded
    assert "refused the grid limit" in caplog.text


@pytest.mark.asyncio
async def test_forecasts_around_a_half_hour_dst_change_start_at_the_next_slot(client):
    host = AdapterHost(
        client,  # type: ignore[arg-type]
        resolution=timedelta(hours=1),
        now=lambda: T0,
        forecast_min_interval=timedelta(0),
    )
    await host.start(RecordingAdapter())
    for start in AROUND_LORD_HOWE_DST_CHANGES:
        await host.post_forecast("ev-1", start, [timedelta(hours=3)], ["1 kW"])
        post = client.posts[-1]
        ahead = post["start"].astimezone(timezone.utc) - start.astimezone(timezone.utc)
        # The slot from 01:00 to 03:00 on 4 October lasts an hour and a half, as 02:00 to 02:30 is skipped.
        assert timedelta(0) <= ahead <= timedelta(minutes=90), start


@pytest.mark.asyncio
async def test_a_forecast_equal_to_the_last_one_posted_is_not_posted_again(client):
    """Each one would be a new set of beliefs in FlexMeasures, for slots it already holds the same values for."""
    host = AdapterHost(client, now=_running_clock(), forecast_min_interval=timedelta(0))  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    for _ in range(3):
        assert (
            await host.post_forecast("ev-1", T0, [timedelta(minutes=30)], ["1 kW"]) == 2
        )
    assert len(client.posts) == 1
    # Another slot, or another value, is posted.
    await host.post_forecast("ev-1", T0, [timedelta(minutes=45)], ["1 kW"])
    await host.post_forecast("ev-1", T0, [timedelta(minutes=45)], ["2 kW"])
    assert len(client.posts) == 3


@pytest.mark.asyncio
async def test_a_forecast_equal_to_the_last_one_posted_still_moves_the_end_of_the_devices_own_forecast(
    client,
):
    host = AdapterHost(client, now=_running_clock(), forecast_min_interval=timedelta(0))  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["1 kW"], own=False)
    assert "ev-1" not in host.own_forecast_until
    await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["1 kW"])
    assert len(client.posts) == 1
    assert host.own_forecast_until["ev-1"] == T0 + timedelta(minutes=15)


@pytest.mark.asyncio
async def test_a_forecast_held_is_dropped_once_a_later_one_equals_the_last_one_posted(
    client,
):
    """A forecast that changed and changed back within the interval leaves FlexMeasures with what it holds already."""
    host = AdapterHost(client, now=_running_clock(), forecast_min_interval=timedelta(seconds=0.2))  # type: ignore[arg-type]
    await host.start(RecordingAdapter())
    await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["1 kW"])
    await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["2 kW"])
    await host.post_forecast("ev-1", T0, [timedelta(minutes=15)], ["1 kW"])
    await host.settle_recordings()
    assert [post["values"] for post in client.posts] == [[1.0]]
