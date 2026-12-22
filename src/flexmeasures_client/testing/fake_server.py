"""An in-memory stand-in for a FlexMeasures server, served over HTTP, for testing adapters and the client.

It serves the endpoints the :class:`~flexmeasures_client.adapters.AdapterHost` and a control loop use:
authentication, users and accounts, asset types, assets, sensors, posted sensor data, schedules (with an optional ``reaction`` array) and job status,
whose result lists the sensors the schedule records on under ``outputs``, as FlexMeasures does.
It keeps what is created and posted in memory, so a test can check what reached FlexMeasures.
Schedules are seeded by the test rather than computed.
It is not a FlexMeasures server: it checks only what a test of an adapter needs, and accepts much a real server would refuse.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pandas as pd
from aiohttp import web
from aiohttp.test_utils import TestServer

from flexmeasures_client.reaction import convert_reaction_units
from flexmeasures_client.units import POWER_UNITS, as_quantity, to_unit

__all__ = ["FakeFlexMeasures", "SensorPost", "DEFAULT_ASSET_TYPE_NAMES"]

DEFAULT_ASSET_TYPE_NAMES: tuple[str, ...] = (
    "solar",
    "wind",
    "one-way_evse",
    "two-way_evse",
    "battery",
    "building",
    "process",
    "heat-storage",
)
"""The asset types FlexMeasures creates by default, which the fake server lists."""

_JSON_FIELDS = ("attributes", "flex_context", "flex_model", "sensors_to_show")


@dataclass(frozen=True)
class SensorPost:
    """Sensor data as posted to the fake server.

    :param sensor_id: The sensor posted to.
    :param start:     Start of the data.
    :param duration:  How long the data covers; zero for one instantaneous value.
    :param values:    The values posted.
    :param unit:      The unit of the values.
    :param prior:     The belief time posted, if any.
    :param posted_at: When the fake server got the post, by the event loop's clock (in seconds, as ``loop.time()``).
    """

    sensor_id: int
    start: datetime
    duration: timedelta
    values: tuple[float, ...]
    unit: str
    prior: datetime | None = None
    posted_at: float | None = field(default=None, compare=False)

    def values_in(self, unit: str) -> list[float]:
        """Return the values converted to another power unit."""
        return [to_unit(as_quantity(v, self.unit), unit) for v in self.values]


@dataclass
class _Schedule:
    start: datetime
    resolution: timedelta
    values: list[float]
    unit: str
    reaction: list[dict] | None = None


@dataclass
class FakeFlexMeasures:
    """An in-memory FlexMeasures stand-in on a local HTTP port.

    Use it as an async context manager, and get a client for it with :meth:`client`::

        async with FakeFlexMeasures() as fm:
            client = fm.client()
            ...

    :param email:          The user's email address, which the client logs in with.
    :param password:       The user's password.
    :param version:        The FlexMeasures version the server reports.
    :param account_id:     The id of the user's organisation account.
    :param asset_types:    The names of the asset types it lists.
    """

    email: str = "adapter@example.com"
    password: str = "fake-password"
    version: str = "1.2.0"
    account_id: int = 1
    asset_types: Sequence[str] = DEFAULT_ASSET_TYPE_NAMES
    #: Whether the server is down: every request is answered with 503 Service Unavailable.
    offline: bool = False
    #: Called with ``(kind, id, payload)`` on each scheduling trigger, before its job is made,
    #: so that a test can seed the schedules that trigger gets, as a scheduler would compute them (see :meth:`seed_schedule`).
    planner: Callable[[str, int, dict], None] | None = None
    #: Called with ``(kind, id, payload)`` on each scheduling trigger, after the planner, for the sensors to list under ``outputs`` in the job's result,
    #: such as a device scheduled by a flex-model stored on the server.
    #: By default, the sensors in the trigger's flex-model (or the one sensor triggered) with a seeded schedule, in the flex-model's order.
    outputs: Callable[[str, int, dict], list[int]] | None = None
    assets: dict[int, dict] = field(default_factory=dict, init=False)
    sensors: dict[int, dict] = field(default_factory=dict, init=False)
    posts: list[SensorPost] = field(default_factory=list, init=False)
    #: The schedules triggered, as ``(kind, id, payload)``, where kind is ``"asset"`` or ``"sensor"``.
    triggers: list[tuple[str, int, dict]] = field(default_factory=list, init=False)
    #: Every request served, as ``(method, path)``.
    requests: list[tuple[str, str]] = field(default_factory=list, init=False)
    _schedules: dict[int, _Schedule] = field(default_factory=dict, init=False)
    _jobs: dict[str, dict] = field(default_factory=dict, init=False)
    _server: TestServer | None = field(default=None, init=False, repr=False)
    _next_id: int = field(default=1, init=False, repr=False)
    _token: str = field(default_factory=lambda: uuid.uuid4().hex, init=False)

    # Running it

    async def start(self) -> FakeFlexMeasures:
        """Start serving on a free local port."""
        if self._server is None:
            self._server = TestServer(self._app(), host="127.0.0.1")
            await self._server.start_server()
        return self

    async def close(self) -> None:
        """Stop serving."""
        if self._server is not None:
            await self._server.close()
            self._server = None

    async def __aenter__(self) -> FakeFlexMeasures:
        return await self.start()

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    @property
    def host(self) -> str:
        """The ``host:port`` to point a client at."""
        if self._server is None or self._server.port is None:
            raise RuntimeError(
                "The fake FlexMeasures server is not running; start it first."
            )
        return f"127.0.0.1:{self._server.port}"

    def client(self, **kwargs):
        """Return a :class:`FlexMeasuresClient` logged in to this server, with fast retries; call it within a running event loop.

        Keyword arguments are passed on to the client, overriding these defaults.
        """
        from flexmeasures_client.client import FlexMeasuresClient

        settings: dict[str, Any] = dict(
            email=self.email,
            password=self.password,
            host=self.host,
            max_request_attempts=2,
            request_retry_interval=0.01,
            request_retry_timeout=10.0,
            request_timeout=5.0,
            job_polling_interval=0.01,
        )
        settings.update(kwargs)
        return FlexMeasuresClient(**settings)

    # Seeding and reading back

    def add_asset(self, name: str, **fields: Any) -> dict:
        """Create an asset directly, as a test's starting point, and return it."""
        asset: dict[str, Any] = dict(
            id=self._new_id(),
            name=name,
            account_id=self.account_id,
            generic_asset_type_id=1,
            parent_asset_id=None,
            attributes={},
            flex_context={},
            flex_model={},
            sensors_to_show=[],
        )
        asset.update(fields)
        self.assets[asset["id"]] = asset
        return asset

    def add_sensor(
        self,
        name: str,
        asset_id: int,
        unit: str = "kW",
        event_resolution: str = "PT15M",
        **fields: Any,
    ) -> dict:
        """Create a sensor directly, as a test's starting point, and return it."""
        sensor: dict[str, Any] = dict(
            id=self._new_id(),
            name=name,
            unit=unit,
            event_resolution=event_resolution,
            generic_asset_id=asset_id,
            timezone="UTC",
            attributes={},
        )
        sensor.update(fields)
        self.sensors[sensor["id"]] = sensor
        return sensor

    def seed_schedule(
        self,
        sensor_id: int,
        start: datetime,
        resolution: timedelta,
        values: Sequence[float],
        unit: str = "kW",
        reaction: Sequence[Mapping] | None = None,
    ) -> None:
        """Set the schedule the server hands out for a device's power sensor, with reaction rules per slot if given."""
        if unit not in POWER_UNITS:
            raise ValueError(
                f"A schedule's unit should be a power unit, but got {unit!r}."
            )
        if reaction is not None and len(reaction) != len(values):
            raise ValueError("Give one reaction rule per schedule value.")
        self._schedules[sensor_id] = _Schedule(
            start=start,
            resolution=resolution,
            values=[float(v) for v in values],
            unit=unit,
            reaction=(
                [dict(rule) for rule in reaction] if reaction is not None else None
            ),
        )

    def posts_to(self, sensor_id: int) -> list[SensorPost]:
        """Return what was posted to a sensor, in order of arrival."""
        return [post for post in self.posts if post.sensor_id == sensor_id]

    def assets_of(self, adapter: str) -> list[dict]:
        """Return the assets registered for an adapter's devices: those with a device key under the adapter's name."""
        return [
            asset
            for asset in self.assets.values()
            if isinstance(namespace := asset["attributes"].get(adapter), dict)
            and "device-key" in namespace
        ]

    def sensors_of(self, asset_id: int) -> dict[str, dict]:
        """Return an asset's sensors by name."""
        return {
            sensor["name"]: sensor
            for sensor in self.sensors.values()
            if sensor["generic_asset_id"] == asset_id
        }

    # Serving

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _app(self) -> web.Application:
        app = web.Application(middlewares=[self._middleware])
        v3 = "/api/v3_0"
        app.router.add_get("/api/", self._versions)
        app.router.add_post("/api/requestAuthToken", self._auth)
        app.router.add_get(f"{v3}/users", self._users)
        app.router.add_get(f"{v3}/accounts/{{id}}", self._account)
        app.router.add_get(f"{v3}/assets/types", self._asset_types)
        app.router.add_get(f"{v3}/assets", self._list_assets)
        app.router.add_post(f"{v3}/assets", self._create_asset)
        app.router.add_get(f"{v3}/assets/{{id}}", self._get_asset)
        app.router.add_patch(f"{v3}/assets/{{id}}", self._patch_asset)
        app.router.add_post(
            f"{v3}/assets/{{id}}/schedules/trigger", self._trigger_asset
        )
        app.router.add_get(f"{v3}/sensors", self._list_sensors)
        app.router.add_post(f"{v3}/sensors", self._create_sensor)
        app.router.add_get(f"{v3}/sensors/{{id}}", self._get_sensor)
        app.router.add_post(f"{v3}/sensors/{{id}}/data", self._post_data)
        app.router.add_get(f"{v3}/sensors/{{id}}/data", self._get_data)
        app.router.add_post(
            f"{v3}/sensors/{{id}}/schedules/trigger", self._trigger_sensor
        )
        app.router.add_get(f"{v3}/sensors/{{id}}/schedules/{{job}}", self._get_schedule)
        app.router.add_get(f"{v3}/jobs/{{job}}", self._job)
        return app

    @web.middleware
    async def _middleware(self, request: web.Request, handler):
        self.requests.append((request.method, request.path))
        if self.offline:
            response = web.json_response({}, status=503)
        elif (
            request.path.startswith("/api/v3_0/")
            and request.headers.get("Authorization") != self._token
        ):
            response = web.json_response({"message": "Not authenticated."}, status=401)
        else:
            try:
                response = await handler(request)
            except web.HTTPException as exc:
                response = web.json_response({"message": exc.reason}, status=exc.status)
        response.headers["FlexMeasures-Version"] = self.version
        return response

    @staticmethod
    def _serialized(item: dict) -> dict:
        """FlexMeasures sends JSON fields of assets and sensors as JSON strings."""
        return {
            key: json.dumps(value) if key in _JSON_FIELDS else value
            for key, value in item.items()
        }

    @staticmethod
    def _deserialized(fields: dict) -> dict:
        return {
            key: (
                json.loads(value)
                if key in _JSON_FIELDS and isinstance(value, str)
                else value
            )
            for key, value in fields.items()
        }

    def _lookup(self, table: dict[int, dict], request: web.Request, what: str) -> dict:
        try:
            return table[int(request.match_info["id"])]
        except (KeyError, ValueError):
            raise web.HTTPNotFound(reason=f"No {what} {request.match_info['id']}.")

    async def _versions(self, request: web.Request) -> web.Response:
        return web.json_response(
            {"versions": ["v3_0"], "flexmeasures_version": self.version}
        )

    async def _auth(self, request: web.Request) -> web.Response:
        body = await request.json()
        if body.get("email") != self.email or body.get("password") != self.password:
            return web.json_response({"message": "Wrong credentials."}, status=401)
        return web.json_response({"auth_token": self._token})

    async def _users(self, request: web.Request) -> web.Response:
        return web.json_response(
            [
                {
                    "id": 1,
                    "email": self.email,
                    "account_id": self.account_id,
                    "username": "adapter",
                }
            ]
        )

    async def _account(self, request: web.Request) -> web.Response:
        if request.match_info["id"] != str(self.account_id):
            raise web.HTTPNotFound(reason="No such account.")
        return web.json_response({"id": self.account_id, "name": "Test organisation"})

    async def _asset_types(self, request: web.Request) -> web.Response:
        return web.json_response(
            [
                {"id": i, "name": name, "description": name}
                for i, name in enumerate(self.asset_types, start=1)
            ]
        )

    async def _list_assets(self, request: web.Request) -> web.Response:
        return web.json_response([self._serialized(a) for a in self.assets.values()])

    async def _create_asset(self, request: web.Request) -> web.Response:
        fields = self._deserialized(await request.json())
        name = fields.pop("name")
        parent = fields.get("parent_asset_id")
        if any(
            a["name"] == name and a.get("parent_asset_id") == parent
            for a in self.assets.values()
        ):
            return web.json_response(
                {
                    "message": f"An asset named {name!r} already exists under this parent."
                },
                status=422,
            )
        asset = self.add_asset(name, **fields)
        return web.json_response(self._serialized(asset), status=201)

    async def _get_asset(self, request: web.Request) -> web.Response:
        return web.json_response(
            self._serialized(self._lookup(self.assets, request, "asset"))
        )

    async def _patch_asset(self, request: web.Request) -> web.Response:
        asset = self._lookup(self.assets, request, "asset")
        asset.update(self._deserialized(await request.json()))
        return web.json_response(self._serialized(asset))

    async def _list_sensors(self, request: web.Request) -> web.Response:
        asset_id = request.query.get("asset_id")
        sensors = [
            s
            for s in self.sensors.values()
            if asset_id is None or str(s["generic_asset_id"]) == asset_id
        ]
        return web.json_response([self._serialized(s) for s in sensors])

    async def _create_sensor(self, request: web.Request) -> web.Response:
        fields = self._deserialized(await request.json())
        if int(fields["generic_asset_id"]) not in self.assets:
            return web.json_response({"message": "No such asset."}, status=422)
        sensor = self.add_sensor(
            fields.pop("name"), asset_id=int(fields.pop("generic_asset_id")), **fields
        )
        return web.json_response(self._serialized(sensor), status=201)

    async def _get_sensor(self, request: web.Request) -> web.Response:
        return web.json_response(
            self._serialized(self._lookup(self.sensors, request, "sensor"))
        )

    async def _post_data(self, request: web.Request) -> web.Response:
        sensor = self._lookup(self.sensors, request, "sensor")
        body = await request.json()
        unit = body.get("unit")
        if unit not in POWER_UNITS:
            return web.json_response(
                {"message": f"Unit {unit!r} is not a power unit."}, status=422
            )
        duration = pd.Timedelta(body["duration"]).to_pytimedelta()
        values = body["values"]
        if duration == timedelta(0) and len(values) != 1:
            return web.json_response(
                {"message": "Cannot save multiple instantaneous values that overlap."},
                status=422,
            )
        prior = body.get("prior")
        self.posts.append(
            SensorPost(
                sensor_id=sensor["id"],
                start=pd.Timestamp(body["start"]).to_pydatetime(),
                duration=duration,
                values=tuple(float(v) for v in values),
                unit=unit,
                prior=pd.Timestamp(prior).to_pydatetime() if prior else None,
                posted_at=asyncio.get_running_loop().time(),
            )
        )
        return web.json_response(
            {"message": "Request has been processed.", "status": "PROCESSED"}
        )

    async def _get_data(self, request: web.Request) -> web.Response:
        """Serve a sensor's data per slot: the value of the latest post covering the slot's start, or null."""
        sensor = self._lookup(self.sensors, request, "sensor")
        unit = request.query.get("unit", sensor["unit"])
        if unit not in POWER_UNITS:
            return web.json_response(
                {"message": f"Unit {unit!r} is not a power unit."}, status=422
            )
        start = pd.Timestamp(request.query["start"]).to_pydatetime()
        duration = pd.Timedelta(request.query["duration"]).to_pytimedelta()
        resolution = pd.Timedelta(request.query["resolution"]).to_pytimedelta()
        posts = self.posts_to(sensor["id"])
        values: list[float | None] = []
        moment = start
        while moment < start + duration:
            value = None
            for post in posts:
                if (
                    not post.start
                    <= moment
                    < post.start + max(post.duration, timedelta(microseconds=1))
                ):
                    continue
                step = post.duration / len(post.values)
                index = int((moment - post.start) / step) if step else 0
                value = post.values_in(unit)[index]
            values.append(value)
            moment += resolution
        return web.json_response(
            {
                "values": values,
                "start": start.isoformat(),
                "duration": pd.Timedelta(duration).isoformat(),
                "unit": unit,
            }
        )

    def _new_job(self, kind: str, id: int, payload: dict) -> str:
        job = str(uuid.uuid4())
        sensors = (self.outputs or self._outputs)(kind, id, payload)
        outputs = []
        for sensor in sensors:
            schedule = self._schedules.get(sensor)
            count = len(schedule.values) if schedule is not None else 0
            outputs.append(
                {
                    "sensor": sensor,
                    "num-computed-beliefs": count,
                    "num-recorded-beliefs": count,
                }
            )
        self._jobs[job] = {
            "status": "FINISHED",
            "message": "Scheduling job finished.",
            "result": {"outputs": outputs},
        }
        return job

    def _outputs(self, kind: str, id: int, payload: dict) -> list[int]:
        """The sensors in the trigger's flex-model with a seeded schedule, in the flex-model's order."""
        if kind == "sensor":
            sensors = [id]
        else:
            flex_model = payload.get("flex-model") or []
            if isinstance(flex_model, Mapping):
                flex_model = [flex_model]
            sensors = [entry.get("sensor") for entry in flex_model]
        return [sensor for sensor in sensors if sensor in self._schedules]

    async def _trigger_asset(self, request: web.Request) -> web.Response:
        asset = self._lookup(self.assets, request, "asset")
        payload = await request.json()
        self.triggers.append(("asset", asset["id"], payload))
        if self.planner is not None:
            self.planner("asset", asset["id"], payload)
        return web.json_response(
            {
                "schedule": self._new_job("asset", asset["id"], payload),
                "message": "Request has been processed.",
            }
        )

    async def _trigger_sensor(self, request: web.Request) -> web.Response:
        sensor = self._lookup(self.sensors, request, "sensor")
        payload = await request.json()
        self.triggers.append(("sensor", sensor["id"], payload))
        if self.planner is not None:
            self.planner("sensor", sensor["id"], payload)
        return web.json_response(
            {
                "schedule": self._new_job("sensor", sensor["id"], payload),
                "message": "Request has been processed.",
            }
        )

    async def _get_schedule(self, request: web.Request) -> web.Response:
        sensor = self._lookup(self.sensors, request, "sensor")
        if request.match_info["job"] not in self._jobs:
            raise web.HTTPNotFound(reason="No such scheduling job.")
        schedule = self._schedules.get(sensor["id"])
        if schedule is None:
            return web.json_response(
                {"message": f"No schedule seeded for sensor {sensor['id']}."},
                status=400,
            )
        unit = request.query.get("unit", schedule.unit)

        def convert(numbers: list[float]) -> list[float]:
            return [to_unit(as_quantity(v, schedule.unit), unit) for v in numbers]

        values = convert(schedule.values)
        body: dict[str, Any] = dict(
            values=values,
            start=schedule.start.isoformat(),
            duration=pd.Timedelta(schedule.resolution * len(values)).isoformat(),
            unit=unit,
        )
        if schedule.reaction is not None:
            # As FlexMeasures does, the rules come in the unit of the values.
            body["reaction"] = convert_reaction_units(schedule.reaction, convert)
        return web.json_response(body)

    async def _job(self, request: web.Request) -> web.Response:
        job = self._jobs.get(request.match_info["job"])
        if job is None:
            raise web.HTTPNotFound(reason="No such job.")
        return web.json_response(job)
