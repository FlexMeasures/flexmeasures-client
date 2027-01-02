"""The host an adapter runs in: it keeps the adapter's devices in FlexMeasures, and passes on what they report.

Adapters never talk to FlexMeasures directly; the host does, through a :class:`~flexmeasures_client.client.FlexMeasuresClient`.
Each device gets its own asset, found again by the adapter's name and the device's key, so that registering a device twice changes nothing.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from logging import Logger, getLogger
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import pandas as pd

from flexmeasures_client.adapters.base import (
    SITE_LIMIT_DIRECTIONS,
    Adapter,
    DeviceHandle,
    DeviceInfo,
    Hold,
    Limit,
    SafeLimit,
    SiteLimitDirection,
    _require_aware,
    check_safe_limit,
)
from flexmeasures_client.exceptions import ContentTypeError
from flexmeasures_client.measurements import MeasurementRecorder
from flexmeasures_client.units import POWER_UNITS, Quantity, as_quantity, to_unit

if TYPE_CHECKING:
    from flexmeasures_client.client import FlexMeasuresClient

__all__ = [
    "AdapterHost",
    "DEVICE_KEY_ATTRIBUTE",
    "DEFAULT_ASSET_TYPES",
    "SENSOR_ROLES",
]

_LOGGER = getLogger(__name__)

DEVICE_KEY_ATTRIBUTE = "device-key"
"""The attribute holding the device's key within its adapter, in the namespace of the adapter's attributes.

A device's asset keeps all the attributes its adapter and the host set under one attribute named after the adapter,
such as ``{"s2": {"device-key": "…", "kind": "battery", "node-id": "…"}}``,
apart from the attributes FlexMeasures, users and other plugins set.
"""

DEFAULT_ASSET_TYPES: Mapping[str, str] = MappingProxyType(
    {
        "ev-charger": "one-way_evse",
        "v2g-charger": "two-way_evse",
        "battery-inverter": "battery",
        "curtailable-pv": "solar",
        "on-off": "process",
    }
)
"""The FlexMeasures asset type per kind of device, among the asset types FlexMeasures creates by default."""

SENSOR_ROLES: tuple[str, ...] = ("power", "measured power", "power forecast")
"""The sensors each device gets, by name: planned power at the host's resolution, instantaneous measurements, and the device's own forecast."""

MeterListener = Callable[[datetime, Quantity], Awaitable[None]]
SiteLimitListener = Callable[
    [Quantity, datetime, datetime, SiteLimitDirection], Awaitable[None]
]


class _CurrentClient:
    """The host's client as it is at each call, for the measurement recorder, so that a host given another client records with that one."""

    def __init__(self, host: AdapterHost):
        self._host = host

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host.client, name)


def _iso_duration(duration: timedelta) -> str:
    """Return a duration as a short ISO 8601 string, such as ``"PT15M"``."""
    seconds = int(duration.total_seconds())
    if seconds != duration.total_seconds() or seconds < 0:
        raise ValueError(
            f"A sensor resolution should be a whole number of seconds, but got {duration}."
        )
    if seconds and seconds % 3600 == 0:
        return f"PT{seconds // 3600}H"
    if seconds % 60 == 0:
        return f"PT{seconds // 60}M"
    return f"PT{seconds}S"


def _align(moment: datetime, step: timedelta, how: str) -> pd.Timestamp:
    """Return a moment floored (``how="floor"``) or ceiled (``how="ceil"``) to a step of the moment's own clock.

    Where the moment's UTC offset is a whole number of steps, as for 15-minute or hourly steps in most timezones,
    the step boundaries are the same in UTC, so it is aligned in UTC, and returned in UTC:
    in the repeated hour of an autumn DST change, aligning on the wall clock would raise (the boundary is ambiguous) or skip that hour's first pass,
    and Python subtracts two datetimes of one timezone on the wall clock.
    Otherwise (hourly steps where the offset is +05:30, say, or +10:30 in Lord Howe's standard time), it is aligned on the wall clock.
    A boundary there that is repeated is taken in the moment's own pass, and one that does not exist (skipped by a DST change) is shifted forward to where the clock resumes.
    """
    at = pd.Timestamp(moment)
    step = pd.Timedelta(step)
    offset = at.utcoffset()
    if offset is not None and offset % step == pd.Timedelta(0):
        return getattr(at.tz_convert("UTC"), how)(step)
    if at.tzinfo is None:
        return getattr(at, how)(step)
    return getattr(at, how)(step, ambiguous=bool(at.dst()), nonexistent="shift_forward")


def _same_forecast(
    forecast: tuple[str, datetime, timedelta, list[float]],
    other: tuple[str, datetime, timedelta, list[float]] | None,
) -> bool:
    """Whether two forecasts, as ``(key, start, resolution, values)``, cover the same slots with the same values.

    Their starts are compared in UTC, as Python compares two datetimes of one timezone on the wall clock, which repeats an hour when DST ends.
    """
    if other is None:
        return False
    return (
        forecast[1].astimezone(timezone.utc) == other[1].astimezone(timezone.utc)
        and forecast[2:] == other[2:]
    )


def _attributes(asset: Mapping) -> dict:
    attributes = asset.get("attributes")
    return dict(attributes) if isinstance(attributes, Mapping) else {}


def _namespace(asset: Mapping, adapter_name: str) -> dict:
    """Return the attributes kept under the adapter's name in an asset's attributes."""
    namespace = _attributes(asset).get(adapter_name)
    return dict(namespace) if isinstance(namespace, Mapping) else {}


class AdapterHost:
    """Runs one adapter on top of a :class:`FlexMeasuresClient`, and keeps its devices in FlexMeasures.

    :param client:                  The client to reach FlexMeasures with.
    :param parent_asset_id:         The asset (such as the site) under which device assets are created; top-level assets when ``None``.
    :param account_id:              The organisation account to create device assets in; by default, the one which owns the parent asset, or else the current user's.
    :param sensor_unit:             The power unit of the device sensors, and of the values posted to them.
    :param resolution:              The resolution of the devices' planned power and forecast sensors; forecasts are resampled to it.
    :param sensor_timezone:         The timezone given to new sensors.
    :param asset_types:             The FlexMeasures asset type per kind of device; defaults to :data:`DEFAULT_ASSET_TYPES`.
    :param default_asset_type:      The asset type for a kind of device missing from ``asset_types``.
    :param site_meter_sensor_id:    A sensor to record the site meter's samples on, if any, as measured power is recorded (see :meth:`post_measurement`).
    :param site_capacity_sensor_id: The sensor holding the site's grid limit on consumption in the flex-context (its ``site-consumption-capacity``), if any.
    :param site_production_capacity_sensor_id: The sensor holding the site's grid limit on production (feed-in) in the flex-context (its ``site-production-capacity``), if any.
    :param site_power_capacity_sensor_id: The sensor holding the site's symmetric grid limit in the flex-context (its ``site-power-capacity``), if any.
    :param site_limit_horizon:      How long a grid limit set without an end lasts on that sensor.
    :param measurement_history:     How long each device's measurements are kept in memory (see :meth:`measurements`), for the forecasts the control loop makes of devices it does not schedule.
    :param forecast_min_interval:   The least time between two forecasts posted to one device's forecast sensor; a forecast sent sooner waits, and is replaced by a later one (see :meth:`post_forecast`).
    :param now:                     The clock, for belief times; UTC wall time by default.
    :param logger:                  Where to log to.
    """

    def __init__(
        self,
        client: FlexMeasuresClient,
        *,
        parent_asset_id: int | None = None,
        account_id: int | None = None,
        sensor_unit: str = "kW",
        resolution: timedelta = timedelta(minutes=15),
        sensor_timezone: str = "UTC",
        asset_types: Mapping[str, str] | None = None,
        default_asset_type: str = "process",
        site_meter_sensor_id: int | None = None,
        site_capacity_sensor_id: int | None = None,
        site_production_capacity_sensor_id: int | None = None,
        site_power_capacity_sensor_id: int | None = None,
        site_limit_horizon: timedelta = timedelta(days=7),
        measurement_history: timedelta = timedelta(hours=1),
        forecast_min_interval: timedelta = timedelta(seconds=1),
        now: Callable[[], datetime] | None = None,
        logger: Logger | None = None,
    ):
        if sensor_unit not in POWER_UNITS:
            raise ValueError(
                f"sensor_unit should be one of {', '.join(POWER_UNITS)}, but got {sensor_unit!r}."
            )
        if resolution <= timedelta(0):
            raise ValueError(f"resolution should be positive, but got {resolution}.")
        if forecast_min_interval < timedelta(0):
            raise ValueError(
                f"forecast_min_interval should not be negative, but got {forecast_min_interval}."
            )
        self.client = client
        self.parent_asset_id = parent_asset_id
        self.account_id = account_id
        self.sensor_unit = sensor_unit
        self.resolution = resolution
        self.sensor_timezone = sensor_timezone
        self.asset_types = dict(
            DEFAULT_ASSET_TYPES if asset_types is None else asset_types
        )
        self.default_asset_type = default_asset_type
        self.site_meter_sensor_id = site_meter_sensor_id
        self.site_capacity_sensor_id = site_capacity_sensor_id
        self.site_production_capacity_sensor_id = site_production_capacity_sensor_id
        self.site_power_capacity_sensor_id = site_power_capacity_sensor_id
        self.site_limit_horizon = site_limit_horizon
        self.measurement_history = measurement_history
        self.forecast_min_interval = forecast_min_interval
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.logger = logger or _LOGGER
        self._adapter: Adapter | None = None
        self._devices: dict[str, DeviceHandle] = {}
        self._meter_listeners: list[MeterListener] = []
        self._site_limit_listeners: list[SiteLimitListener] = []
        self.last_meter: tuple[datetime, Quantity] | None = None
        #: The latest measured power per device key, as ``(when, power)``, kept even when posting it to FlexMeasures fails.
        self.last_measurements: dict[str, tuple[datetime, Quantity]] = {}
        #: Per device key, its measurements over the last ``measurement_history``, as ``(when, watts)``, in the order they arrived (see :meth:`measurements`).
        self._history: dict[str, deque[tuple[datetime, float]]] = {}
        #: Per device key, until when the latest forecast the device sent of its own reaches (see :meth:`post_forecast`).
        self.own_forecast_until: dict[str, datetime] = {}
        #: The resolution of each forecast sensor, as found on registering, to resample forecasts to (see :meth:`forecast_resolution`).
        self._forecast_resolutions: dict[int, timedelta] = {}
        #: The holds devices report, per device key: the power range a device keeps itself in against what it is asked, until a time (see :meth:`report_hold`).
        self.holds: dict[str, Hold] = {}
        #: The latest grid limit set, as ``(power, start, end)``, in any direction.
        self.site_limit: tuple[Quantity, datetime, datetime] | None = None
        #: The latest grid limit set per direction, as ``(power, start, end)``; the limit in force at a moment is the control loop's
        #: (see :meth:`SiteLoop.known_site_limits`), which stacks a temporary limit for a window on the standing one.
        self.site_limits: dict[str, tuple[Quantity, datetime, datetime]] = {}
        #: The grid limits still to be posted to their sensors, in the order they were set, as ``(direction, power, start, end)``.
        self._unrecorded_limits: list[tuple[str, Quantity, datetime, datetime]] = []
        #: The temporary grid limits per direction (set for a window shorter than ``site_limit_horizon``), as ``(power, start, end)``,
        #: posted again after a standing limit is, which would otherwise overwrite them on the sensor.
        self._temporary_limits: dict[str, list[tuple[Quantity, datetime, datetime]]] = (
            {}
        )
        #: Per limit sensor, the belief time of the latest limit posted to it, so a later one is believed at least a second later:
        #: FlexMeasures keeps belief times to the second, and would not let a limit at the same belief time replace one it overlaps.
        self._limit_priors: dict[int, datetime] = {}
        #: Lets one caller record the grid limits at a time: a limit set while a scheduling request records them would otherwise have both work the same queue.
        self._recording_limits = asyncio.Lock()
        #: Per forecast sensor, the belief time of the latest forecast posted to it, and a lock that keeps its posts in order (see :meth:`post_forecast`).
        self._forecast_priors: dict[int, datetime] = {}
        self._forecast_locks: dict[int, asyncio.Lock] = {}
        #: The forecast sensors with a forecast believed ahead of the clock, warned about once.
        self._forecasts_ahead: set[int] = set()
        #: Per forecast sensor, when (on the event loop's clock) a forecast was last posted to it, to keep ``forecast_min_interval`` between posts.
        self._forecast_posted_at: dict[int, float] = {}
        #: Per forecast sensor, the latest forecast waiting for ``forecast_min_interval`` to pass, as ``(key, start, resolution, values)``,
        #: and the task that posts it then.
        self._held_forecasts: dict[
            int, tuple[str, datetime, timedelta, list[float]]
        ] = {}
        self._forecast_tasks: dict[int, asyncio.Task] = {}
        #: Per forecast sensor, the last forecast posted to it, so that an equal one is not posted again.
        self._last_forecasts: dict[
            int, tuple[str, datetime, timedelta, list[float]]
        ] = {}
        #: Records measured power in the background, per slot rather than per sample (see :meth:`post_measurement`).
        self._recorder = MeasurementRecorder(
            _CurrentClient(self),  # type: ignore[arg-type]
            logger=self.logger,
            instantaneous_every=resolution,
        )

    # The adapter's lifetime

    @property
    def adapter(self) -> Adapter | None:
        """The adapter running in this host, if any."""
        return self._adapter

    @property
    def devices(self) -> Mapping[str, DeviceHandle]:
        """The registered devices, by key, as a read-only view."""
        return MappingProxyType(self._devices)

    async def start(self, adapter: Adapter) -> None:
        """Start an adapter in this host, which then registers its devices.

        :raises RuntimeError: When an adapter is already running in this host.
        :raises TypeError:    When the adapter lacks a name or a safe limit.
        """
        if self._adapter is not None:
            raise RuntimeError(
                f"Adapter {self._adapter.name!r} is already running in this host; stop it first."
            )
        name = getattr(adapter, "name", None)
        if not isinstance(name, str) or not name:
            raise TypeError(f"An adapter needs a name, but {adapter!r} has {name!r}.")
        check_safe_limit(getattr(adapter, "safe_limit", None), f"{name}.safe_limit")
        self._adapter = adapter
        try:
            await adapter.start(self)
        except BaseException:
            self._adapter = None
            self._devices.clear()
            raise

    async def stop(self) -> None:
        """Stop the running adapter, post the forecasts still waiting for their interval to pass, and forget its devices (their assets stay in FlexMeasures)."""
        adapter, self._adapter = self._adapter, None
        try:
            if adapter is not None:
                await adapter.stop()
        finally:
            try:
                await self._settle_forecasts()
            finally:
                self._devices.clear()

    def _require_adapter(self) -> Adapter:
        if self._adapter is None:
            raise RuntimeError("No adapter is running in this host; call start first.")
        return self._adapter

    def _require_device(self, key: str) -> DeviceHandle:
        try:
            return self._devices[key]
        except KeyError:
            raise KeyError(f"No device {key!r} is registered with this host.") from None

    # Listeners, for the control loop

    def on_meter(self, listener: MeterListener) -> None:
        """Call ``listener(when, power)`` with every site meter sample, after it is recorded."""
        self._meter_listeners.append(listener)

    def on_site_limit(self, listener: SiteLimitListener) -> None:
        """Call ``listener(power, start, end, direction)`` with every change of the site's grid limit, after it is recorded."""
        self._site_limit_listeners.append(listener)

    # Devices

    async def register_device(self, info: DeviceInfo) -> DeviceHandle:
        """Find or create the device's asset and sensors in FlexMeasures, and return its handle.

        The asset is found by the device's key in the attributes kept under the adapter's name, so registering again finds the same asset.
        Its name is set when it is created only, so a name an operator gives it later stays.
        Its attributes under the adapter's name are updated with the device's details, keeping attributes set by others,
        and its flex-model with the device's consumption and production capacity.
        """
        adapter = self._require_adapter()
        if not isinstance(info, DeviceInfo):
            raise TypeError(f"Expected a DeviceInfo, but got {info!r}.")
        known = self._devices.get(info.key)
        if known is not None and known.info == info:
            return known
        asset_id = await self._ensure_asset(adapter.name, info)
        sensors = await self._ensure_sensors(asset_id)
        handle = DeviceHandle(
            info=info, asset_id=asset_id, sensors=MappingProxyType(sensors)
        )
        self._devices[info.key] = handle
        self.logger.info(
            f"Registered device {info.key!r} of adapter {adapter.name!r} as asset {asset_id}."
        )
        return handle

    async def unregister_device(self, key: str) -> None:
        """Forget a device; its asset, sensors and data stay in FlexMeasures.

        :raises KeyError: When no device by that key is registered.
        """
        self._require_device(key)
        del self._devices[key]
        self.holds.pop(key, None)
        self._history.pop(key, None)
        self.own_forecast_until.pop(key, None)

    def _wanted_attributes(self, info: DeviceInfo) -> dict:
        """Return the attributes for the namespace of the device's adapter."""
        return {
            DEVICE_KEY_ATTRIBUTE: info.key,
            "kind": info.kind,
            "control": info.control,
            "capacity": list(info.capacity),
            **dict(info.attributes),
        }

    def _wanted_flex_model(self, info: DeviceInfo) -> dict:
        low, high = info.capacity_in(self.sensor_unit)
        return {
            "consumption-capacity": as_quantity(max(high, 0.0), self.sensor_unit),
            "production-capacity": as_quantity(max(-low, 0.0), self.sensor_unit),
        }

    async def _ensure_asset(self, adapter_name: str, info: DeviceInfo) -> int:
        assets = await self.client.get_assets(parse_json_fields=True)
        mine = sorted(
            (
                asset
                for asset in assets
                if _namespace(asset, adapter_name).get(DEVICE_KEY_ATTRIBUTE) == info.key
            ),
            key=lambda asset: asset["id"],
        )
        attributes = {adapter_name: self._wanted_attributes(info)}
        flex_model = self._wanted_flex_model(info)
        if not mine:
            name = info.name
            siblings = {
                asset.get("name")
                for asset in assets
                if asset.get("parent_asset_id") == self.parent_asset_id
            }
            if name in siblings:
                # Another asset under the same parent has this name already, and FlexMeasures keeps names unique per parent.
                name = f"{info.name} ({info.key})"
            asset = await self.client.add_asset(
                name=name,
                account_id=await self._account_id(assets),
                generic_asset_type_id=await self._asset_type_id(info.kind),
                parent_asset_id=self.parent_asset_id,
                attributes=attributes,
                flex_model=flex_model,
            )
            return asset["id"]
        if len(mine) > 1:
            self.logger.warning(
                f"Assets {[asset['id'] for asset in mine]} all belong to device {info.key!r} of adapter {adapter_name!r}; using the first."
            )
        asset = mine[0]
        wanted = attributes[adapter_name]
        if {**_namespace(asset, adapter_name), **wanted} != _namespace(
            asset, adapter_name
        ):
            # Write the adapter's namespace only, keeping what others set inside it and next to it,
            # also when another client changes it in between (FlexMeasures refuses a stale write with 412, after which this reads and merges again).
            await self.client.modify_asset_attribute_namespace(
                asset["id"], adapter_name, lambda namespace: {**namespace, **wanted}
            )
        existing_flex_model = asset.get("flex_model")
        existing_flex_model = (
            dict(existing_flex_model)
            if isinstance(existing_flex_model, Mapping)
            else {}
        )
        merged_flex_model = {**existing_flex_model, **flex_model}
        if merged_flex_model != existing_flex_model:
            await self.client.update_asset(
                asset["id"],
                updates={"flex_model": merged_flex_model},
                parse_json_fields=True,
            )
        return asset["id"]

    async def _account_id(self, assets: Sequence[Mapping]) -> int:
        """The organisation to create a device's asset in: that of the site it goes under, whoever this client logs in as."""
        if self.account_id is None:
            for asset in assets:
                if (
                    asset["id"] == self.parent_asset_id
                    and asset.get("account_id") is not None
                ):
                    # Not kept, as the site can move to another organisation.
                    return asset["account_id"]
            account = await self.client.get_account()
            if not account:
                raise ValueError(
                    "FlexMeasures returned no organisation account to create device assets in."
                )
            self.account_id = account["id"]
        return self.account_id

    async def _asset_type_id(self, kind: str) -> int:
        wanted = self.asset_types.get(kind, self.default_asset_type)
        asset_types = await self.client.get_asset_types()
        for asset_type in asset_types:
            if asset_type.get("name") == wanted:
                return asset_type["id"]
        if not asset_types:
            raise ValueError(
                "FlexMeasures lists no asset types to create a device asset with."
            )
        fallback = min(asset_types, key=lambda asset_type: asset_type["id"])
        self.logger.warning(
            f"FlexMeasures has no asset type named {wanted!r} for devices of kind {kind!r}; using {fallback.get('name')!r}."
        )
        return fallback["id"]

    async def _ensure_sensors(self, asset_id: int) -> dict[str, int]:
        existing = await self.client.get_sensors(
            asset_id=asset_id, parse_json_fields=True
        )
        by_name = {
            sensor["name"]: sensor["id"]
            for sensor in existing
            if sensor.get("generic_asset_id", asset_id) == asset_id
        }
        known_resolutions = {
            sensor["id"]: sensor.get("event_resolution")
            for sensor in existing
            if sensor.get("generic_asset_id", asset_id) == asset_id
        }
        # Measured power is recorded as the mean over each slot, as FlexMeasures plans in slots too;
        # a measured power sensor made instantaneous before stays so, and gets one sample per slot (see post_measurement).
        resolutions = {
            "power": self.resolution,
            "measured power": self.resolution,
            "power forecast": self.resolution,
        }
        sensors = {}
        for role in SENSOR_ROLES:
            if role not in by_name:
                sensor = await self.client.add_sensor(
                    name=role,
                    event_resolution=_iso_duration(resolutions[role]),
                    unit=self.sensor_unit,
                    generic_asset_id=asset_id,
                    timezone=self.sensor_timezone,
                )
                by_name[role] = sensor["id"]
                known_resolutions[sensor["id"]] = _iso_duration(resolutions[role])
            sensors[role] = by_name[role]
        forecast = sensors["power forecast"]
        if known_resolutions.get(forecast) is not None:
            self._forecast_resolutions[forecast] = pd.Timedelta(
                known_resolutions[forecast]
            ).to_pytimedelta()
        measured = sensors["measured power"]
        if known_resolutions.get(measured) is not None:
            self._recorder.know_resolution(
                measured, pd.Timedelta(known_resolutions[measured]).to_pytimedelta()
            )
        return sensors

    # What devices report

    async def post_measurement(self, key: str, when: datetime, power: Quantity) -> None:
        """Take a device's measured power at one moment, and record it on its measured power sensor in the background.

        It is kept in :attr:`last_measurements` first, for the control loop, which reacts on it locally and needs no FlexMeasures for it.
        FlexMeasures gets the mean over each slot of the sensor's resolution, once the slot is over, believed at its end,
        rather than each sample, as neither its schedules nor the control loop need more;
        on an instantaneous sensor (one made before measured power was recorded per slot), it gets the first sample in each slot of :attr:`resolution`.
        A post that fails is tried again later, and logged; it does not reach the caller.

        :raises KeyError: When no device by that key is registered.
        """
        handle = self._require_device(key)
        _require_aware(when, "when")
        watts = to_unit(power, "W", "power")
        previous = self.last_measurements.get(key)
        if previous is None or previous[0] <= when:
            self.last_measurements[key] = (when, power)
        history = self._history.setdefault(key, deque())
        history.append((when, watts))
        latest = max(when, previous[0]) if previous is not None else when
        while history and latest - history[0][0] > self.measurement_history:
            history.popleft()
        await self._recorder.add(
            handle.sensors["measured power"], when, watts, now=self._now()
        )

    def measurements(
        self, key: str, since: datetime | None = None, unit: str | None = None
    ) -> list[tuple[datetime, float]]:
        """Return a device's measurements kept in memory (the last ``measurement_history``), as ``(when, power)``, from ``since`` on, in ``unit`` (the sensor unit by default).

        They are what reached :meth:`post_measurement`, whether or not FlexMeasures recorded them; none are kept across a restart.

        :raises KeyError: When no device by that key is registered.
        """
        self._require_device(key)
        factor = to_unit("1 W", unit or self.sensor_unit, "unit")
        return [
            (when, watts * factor)
            for when, watts in self._history.get(key, ())
            if since is None or when >= since
        ]

    def forecast_resolution(self, key: str) -> timedelta:
        """The resolution of a device's ``power forecast`` sensor, which its forecasts are resampled to: as found on registering, else the host's resolution.

        :raises KeyError: When no device by that key is registered.
        """
        sensor = self._require_device(key).sensors["power forecast"]
        return self._forecast_resolutions.get(sensor, self.resolution)

    def report_hold(self, key: str, hold: Hold | None) -> None:
        """Take what a device reports of keeping itself within a power range against what it is asked, until a time, or that it no longer does (None).

        It is kept in :attr:`holds`, for the control loop, which counts the device at what it runs within its hold while the hold lasts.
        Each start and end of a hold is logged once.
        """
        if hold is not None and not isinstance(hold, Hold):
            raise TypeError(f"Expected a Hold or None, but got {hold!r}.")
        previous = self.holds.get(key)
        if hold is None:
            if previous is not None:
                del self.holds[key]
                self.logger.info(
                    f"Device {key!r} no longer holds itself at {previous.lower} to {previous.upper}."
                )
            return
        self.holds[key] = hold
        if previous is None or previous.bounds("W") != hold.bounds("W"):
            self.logger.info(
                f"Device {key!r} holds itself at {hold.lower} to {hold.upper} until {hold.until.isoformat()}"
                + (f": {hold.reason}." if hold.reason else ".")
            )

    async def settle_recordings(self) -> None:
        """Wait for the measured power being recorded in the background, including retries, and the forecasts waiting for their interval to pass, to reach FlexMeasures or be given up on."""
        await self._recorder.settle()
        await self._settle_forecasts()

    async def _settle_forecasts(self) -> None:
        while self._forecast_tasks:
            await asyncio.gather(
                *list(self._forecast_tasks.values()), return_exceptions=True
            )

    async def post_forecast(
        self,
        key: str,
        start: datetime,
        durations: Sequence[timedelta],
        values: Sequence[Quantity],
        *,
        prior: datetime | None = None,
        own: bool = True,
    ) -> int:
        """Record a device's own forecast of its power, believed at ``prior``, or now when not given.

        Pass the belief time of a scheduling request about to be triggered as ``prior``, so that its schedule sees this forecast:
        believed later than the request, it would not count.

        At most one forecast per device is posted per ``forecast_min_interval`` (a second by default).
        A forecast for the same slots with the same values as the last one posted is not posted again (only :attr:`own_forecast_until` is kept up to date),
        as FlexMeasures holds it already.
        A forecast sent sooner after the previous post is held, replacing one held already, and posted once the interval is over, believed then (not at ``prior``);
        so a device that forecasts many times a second has only its latest forecast posted, once a second, and never believed ahead of the clock.
        FlexMeasures keeps belief times to the second, so a forecast believed within the same second as the previous one (only with a ``prior``, or a shorter interval)
        is believed a second after it instead, with a warning if that is ahead of the clock, where schedules do not see it yet.
        :meth:`settle_recordings` waits for the forecasts held, and :meth:`stop` posts them.

        The forecast is a series of constant powers, ``values[i]`` for ``durations[i]``, back to back from ``start``.
        It is resampled to the resolution of the device's forecast sensor (see :meth:`forecast_resolution`), as the duration-weighted mean over each slot it covers completely;
        slots it covers only partly are left out.
        The end of a device's own forecast is kept in :attr:`own_forecast_until`, so that the control loop leaves the device with it (see :class:`~flexmeasures_client.adapters.forecasting.DeviceForecastPolicy`);
        pass ``own=False`` for a forecast the CEM made for the device instead.

        :returns:           The number of slots recorded, or to be recorded once the interval is over.
        :raises KeyError:   When no device by that key is registered.
        :raises ValueError: When durations and values differ in number, or a duration is not positive.
        """
        handle = self._require_device(key)
        _require_aware(start, "start")
        if prior is not None:
            _require_aware(prior, "prior")
        if len(durations) != len(values):
            raise ValueError(
                f"A forecast needs as many durations as values, but got {len(durations)} and {len(values)}."
            )
        numbers = [
            to_unit(v, self.sensor_unit, f"values[{i}]") for i, v in enumerate(values)
        ]
        segments = []
        edge = pd.Timestamp(start)
        for i, duration in enumerate(durations):
            if duration <= timedelta(0):
                raise ValueError(
                    f"durations[{i}] should be positive, but got {duration}."
                )
            segments.append((edge, edge + duration, numbers[i]))
            edge = edge + duration
        if not segments:
            return 0
        resolution = pd.Timedelta(self.forecast_resolution(key))
        first = _align(start, resolution, "ceil")
        end = segments[-1][1]
        slot_values = []
        slot = first
        index = 0
        while slot + resolution <= end:
            slot_end = slot + resolution
            total = 0.0
            while segments[index][1] <= slot:
                index += 1
            i = index
            while i < len(segments) and segments[i][0] < slot_end:
                seg_start, seg_end, number = segments[i]
                overlap = min(seg_end, slot_end) - max(seg_start, slot)
                total += number * (overlap / resolution)
                i += 1
            slot_values.append(total)
            slot = slot_end
        if not slot_values:
            self.logger.debug(
                f"The forecast for device {key!r} covers no {resolution} slot completely; nothing recorded."
            )
            return 0
        sensor = handle.sensors["power forecast"]
        forecast = (
            key,
            first.to_pydatetime(),
            resolution.to_pytimedelta(),
            slot_values,
        )
        # Decided under the sensor's lock, so that two forecasts sent at once are not both posted at once, and the posts to one sensor go out in order.
        async with self._forecast_locks.setdefault(sensor, asyncio.Lock()):
            if _same_forecast(forecast, self._last_forecasts.get(sensor)):
                # FlexMeasures holds these values for these slots already; a forecast held since is outdated by this one.
                self._held_forecasts.pop(sensor, None)
            elif sensor in self._forecast_tasks or self._forecast_wait(sensor) > 0:
                self._held_forecasts[sensor] = forecast
                if sensor not in self._forecast_tasks:
                    self._forecast_tasks[sensor] = asyncio.create_task(
                        self._post_held_forecast(sensor)
                    )
            else:
                await self._send_forecast(sensor, *forecast, prior=prior)
        if own:
            self.own_forecast_until[key] = (
                first + resolution * len(slot_values)
            ).to_pydatetime()
        return len(slot_values)

    def _forecast_wait(self, sensor: int) -> float:
        """Seconds left until a forecast may be posted to this sensor, ``forecast_min_interval`` after the previous one."""
        posted_at = self._forecast_posted_at.get(sensor)
        if posted_at is None:
            return 0.0
        return max(
            0.0,
            posted_at
            + self.forecast_min_interval.total_seconds()
            - asyncio.get_running_loop().time(),
        )

    async def _post_held_forecast(self, sensor: int) -> None:
        """Post the latest forecast held for this sensor, believed now, once ``forecast_min_interval`` has passed since the previous post."""
        lock = self._forecast_locks[sensor]
        try:
            while True:
                await asyncio.sleep(self._forecast_wait(sensor))
                async with lock:
                    if self._forecast_wait(sensor) > 0:
                        continue
                    forecast = self._held_forecasts.pop(sensor, None)
                    # Done before the post, under the lock, so that a forecast sent while it is under way is held for a new task, not left behind.
                    del self._forecast_tasks[sensor]
                    if forecast is None:
                        # Dropped, as a later forecast equals the last one posted.
                        return
                    try:
                        await self._send_forecast(sensor, *forecast, prior=None)
                    except (ConnectionError, ValueError, ContentTypeError) as exc:
                        self.logger.warning(
                            f"Could not post the latest forecast of device {forecast[0]!r}: {exc}"
                        )
                    return
        finally:
            # Cancelled, or failed otherwise: let a later forecast start a task of its own.
            if self._forecast_tasks.get(sensor) is asyncio.current_task():
                del self._forecast_tasks[sensor]

    async def _send_forecast(
        self,
        sensor: int,
        key: str,
        start: datetime,
        resolution: timedelta,
        values: list[float],
        *,
        prior: datetime | None,
    ) -> None:
        """Post a forecast now, believed at ``prior``, or now when not given; call under the sensor's lock."""
        now = self._now()
        believed = now if prior is None else prior
        # FlexMeasures keeps belief times to the second, so a second forecast for the same slots within one second would replace the first, which it refuses.
        previous = self._forecast_priors.get(sensor)
        if previous is not None and believed.replace(microsecond=0) <= previous.replace(
            microsecond=0
        ):
            believed = previous.replace(microsecond=0) + timedelta(seconds=1)
        if believed > now and sensor not in self._forecasts_ahead:
            self._forecasts_ahead.add(sensor)
            self.logger.warning(
                f"A forecast of device {key!r} is believed ahead of the clock (by {believed - now}), where schedules do not see it yet."
            )
        self._forecast_posted_at[sensor] = asyncio.get_running_loop().time()
        await self.client.post_sensor_data(
            sensor,
            start=start,
            duration=resolution * len(values),
            values=values,
            unit=self.sensor_unit,
            prior=believed,
        )
        self._forecast_priors[sensor] = believed
        self._last_forecasts[sensor] = (key, start, resolution, values)

    async def observe_meter(self, when: datetime, power: Quantity) -> None:
        """Take a sample of the site meter, which drives the control loop.

        It is passed to the listeners added with :meth:`on_meter`, and recorded on ``site_meter_sensor_id`` if one is set,
        in the background and per slot, as measured power is (see :meth:`post_measurement`).
        The listeners get the sample even when it cannot be taken for recording, such as when the sensor's resolution cannot be looked up,
        since local control must not wait for FlexMeasures; that failure is raised after them.
        """
        _require_aware(when, "when")
        watts = to_unit(power, "W", "power")
        self.last_meter = (when, power)
        try:
            if self.site_meter_sensor_id is not None:
                await self._recorder.add(
                    self.site_meter_sensor_id, when, watts, now=self._now()
                )
        finally:
            for listener in list(self._meter_listeners):
                await listener(when, power)

    def site_capacity_sensor(self, direction: SiteLimitDirection) -> int | None:
        """Return the flex-context sensor that holds the site's grid limit in a direction, if any."""
        return {
            "consumption": self.site_capacity_sensor_id,
            "production": self.site_production_capacity_sensor_id,
            "both": self.site_power_capacity_sensor_id,
        }[direction]

    @property
    def site_limit_unrecorded(self) -> bool:
        """Whether a grid limit still has to reach FlexMeasures, as recording it failed."""
        return bool(self._unrecorded_limits)

    async def set_site_limit(
        self,
        power: Quantity,
        start: datetime,
        end: datetime | None = None,
        *,
        direction: SiteLimitDirection = "consumption",
    ) -> None:
        """Set the site's grid limit from ``start`` until ``end``, or for ``site_limit_horizon`` when no end is given.

        The limit is a positive power, such as ``"8 kW"``, on consumption (import) by default,
        on production (feed-in) with ``direction="production"``, and on both alike with ``direction="both"``.
        It is recorded on the flex-context sensor for that direction (see :meth:`site_capacity_sensor`) if one is set,
        and then passed to the listeners added with :meth:`on_site_limit`.
        The listeners get the change even when recording it fails, so that devices are clipped locally whether FlexMeasures can be reached or not;
        the failure is raised after them.
        Retriggering the schedule and clipping devices until it arrives is the control loop's part.

        :raises ValueError: For an unknown direction, a negative limit, or an end before the start.
        """
        if direction not in SITE_LIMIT_DIRECTIONS:
            raise ValueError(
                f"direction should be one of {', '.join(SITE_LIMIT_DIRECTIONS)}, but got {direction!r}."
            )
        _require_aware(start, "start")
        if end is None:
            end = start + self.site_limit_horizon
        _require_aware(end, "end")
        if end <= start:
            raise ValueError(f"end should be after start, but got {start} to {end}.")
        if to_unit(power, self.sensor_unit, "power") < 0:
            raise ValueError(
                f"A grid limit is a positive power in its direction, but got {power!r}."
            )
        self.site_limit = (power, start, end)
        self.site_limits[direction] = (power, start, end)
        if end - start < self.site_limit_horizon:
            self._temporary_limits.setdefault(direction, []).append((power, start, end))
        if self.site_capacity_sensor(direction) is not None:
            self._unrecorded_limits.append((direction, power, start, end))
        try:
            await self.record_site_limit()
        finally:
            for listener in list(self._site_limit_listeners):
                await listener(power, start, end, direction)

    async def set_connection_capacity(
        self, site_asset_id: int, power: Quantity
    ) -> None:
        """Record a lasting, physical change of the site's connection, such as the grid operator upsizing it, as the new ``site-power-capacity`` in the site's stored flex-context.

        Only that field changes (read, then written back), so FlexMeasures records the change in the site's audit log and later schedules plan with it.
        A dynamic limit from the grid operator, also a temporary one on both sides, is a consumption or production limit instead (see :meth:`set_site_limit`).
        The control loop hears of the change at once, as of any grid limit.

        :raises ValueError: For a negative power, or where the site's power capacity comes from a sensor, which is then where a change belongs.
        """
        if to_unit(power, self.sensor_unit, "power") < 0:
            raise ValueError(
                f"A connection capacity is a positive power, but got {power!r}."
            )
        site = await self.client.get_asset(site_asset_id, parse_json_fields=True)
        context = dict(site.get("flex_context") or {})
        current = context.get("site-power-capacity")
        if isinstance(current, dict) and "sensor" in current:
            raise ValueError(
                f"The site's power capacity comes from sensor {current['sensor']}; record a change of the connection on that sensor instead."
            )
        context["site-power-capacity"] = str(power)
        await self.client.update_asset(
            site_asset_id, updates={"flex_context": context}, parse_json_fields=True
        )
        await self.set_site_limit(power, self._now(), direction="both")

    async def _limit_resolution(self, sensor_id: int) -> timedelta:
        """The resolution of a grid limit's sensor, fetched once (zero for an instantaneous sensor, or one that states none)."""
        cache = self.__dict__.setdefault("_limit_resolutions", {})
        if sensor_id not in cache:
            sensor = await self.client.get_sensor(sensor_id, parse_json_fields=True)
            resolution = (
                sensor.get("event_resolution") if isinstance(sensor, dict) else None
            )
            cache[sensor_id] = (
                pd.Timedelta(resolution).to_pytimedelta()
                if resolution
                else timedelta(0)
            )
        return cache[sensor_id]

    async def record_site_limit(self) -> bool:
        """Post the grid limits set to their flex-context sensors, in the order they were set, unless recorded already; returns whether any was posted now.

        A control loop calls this before each scheduling request, so that a limit set while FlexMeasures could not be reached is recorded once it can,
        and the schedule takes it into account.
        A standing limit is followed by the temporary limits of its direction still to end, posted again:
        posted later, the standing limit's values would otherwise replace theirs on the sensor within their windows.
        """
        async with self._recording_limits:
            return await self._record_site_limits()

    async def _record_site_limits(self) -> bool:
        posted = False
        now = self._now()
        while self._unrecorded_limits:
            direction, power, start, end = self._unrecorded_limits[0]
            sensor_id = self.site_capacity_sensor(direction)  # type: ignore[arg-type]
            assert sensor_id is not None
            prior = now
            last = self._limit_priors.get(sensor_id)
            if last is not None and prior < last + timedelta(seconds=1):
                prior = last + timedelta(seconds=1)
            # A sensor of slots (15-minute values, say) holds a limit over every slot it touches, from its start rounded down to its end rounded up:
            # a plan per slot cannot keep to part of one, and one value from a moment within a slot would be stored for that slot only.
            # Locally the limit still applies from its own start to its own end.
            step = await self._limit_resolution(sensor_id)
            posted_start, posted_end = start, end
            try:
                if step > timedelta(0):
                    posted_start = _align(start, step, "floor").to_pydatetime()
                    posted_end = _align(end, step, "ceil").to_pydatetime()
                await self.client.post_sensor_data(
                    sensor_id,
                    start=posted_start,
                    # In UTC, as Python subtracts two datetimes of one timezone on the wall clock, which is off by the shift across a DST change.
                    duration=posted_end.astimezone(timezone.utc)
                    - posted_start.astimezone(timezone.utc),
                    values=[to_unit(power, self.sensor_unit, "power")],
                    unit=self.sensor_unit,
                    prior=prior,
                )
            except ValueError as exc:
                # FlexMeasures refused it (such as a duration that does not fit the sensor's resolution), or it could not be aligned to the sensor's slots:
                # posting it again would be refused again,
                # and it would block the limits after it, and every scheduling request, which records the limits first.
                # It still applies locally, as the site's limit; only the schedule does not know it.
                self.logger.warning(
                    f"FlexMeasures refused the grid limit on {direction} of {power} from {start} to {end}, so schedules do not take it into account: {exc}"
                )
                self._unrecorded_limits.pop(0)
                continue
            self._limit_priors[sensor_id] = prior
            self._unrecorded_limits.pop(0)
            posted = True
            if end - start >= self.site_limit_horizon:
                again = [
                    (direction, *temporary)
                    for temporary in self._temporary_limits.get(direction, [])
                    if temporary[2] > now
                    and (direction, *temporary) not in self._unrecorded_limits
                ]
                self._unrecorded_limits[:0] = again
        for direction, temporaries in self._temporary_limits.items():
            self._temporary_limits[direction] = [t for t in temporaries if t[2] > now]
        return posted

    # What the host asks of devices

    async def apply(self, key: str, limits: Sequence[Limit]) -> None:
        """Have the adapter replace what a device holds with these limits.

        :raises KeyError:   When no device by that key is registered.
        :raises ValueError: When there are no limits, or they are out of order or overlap.
        """
        adapter = self._require_adapter()
        self._require_device(key)
        limits = list(limits)
        if not limits:
            raise ValueError(
                "Pass at least one limit; to fall back on a device's safe limit, apply failsafe_limit(...)."
            )
        for limit in limits:
            if not isinstance(limit, Limit):
                raise TypeError(f"Expected a Limit, but got {limit!r}.")
        for earlier, later in zip(limits, limits[1:]):
            if later.start < earlier.end:
                raise ValueError(
                    f"Limits should be in order of time without overlap, but one ending {earlier.end} is followed by one starting {later.start}."
                )
        await adapter.apply(key, limits)

    def safe_limit(self, key: str) -> SafeLimit:
        """Return the device's safe limit, as a ``(lower, upper)`` pair: its own, or else its adapter's."""
        handle = self._require_device(key)
        if handle.info.safe_limit is not None:
            return handle.info.safe_limit
        return check_safe_limit(self._require_adapter().safe_limit, "safe_limit")

    def failsafe_limit(self, key: str, start: datetime, end: datetime) -> Limit:
        """Return the limit a device falls back on when no fresh plan is there.

        It is the device's safe limit, each side brought within the device's capacity.

        :raises KeyError: When no device by that key is registered.
        """
        handle = self._require_device(key)
        low, high = handle.info.capacity_in("W")
        safe_lower, safe_upper = self.safe_limit(key)
        lower = min(max(to_unit(safe_lower, "W", "safe_limit[0]"), low), high)
        upper = min(max(to_unit(safe_upper, "W", "safe_limit[1]"), low), high)
        return Limit(
            start=start,
            end=end,
            lower=as_quantity(lower, "W"),
            upper=as_quantity(upper, "W"),
            reason="failsafe",
        )
