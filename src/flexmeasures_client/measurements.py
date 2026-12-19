"""Record what a resource manager measures on FlexMeasures sensors.

Each sensor gets one value per step of its resolution.
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from datetime import datetime, timedelta
from logging import Logger, getLogger

import pandas as pd
from aiohttp import ClientResponseError

from flexmeasures_client.client import FlexMeasuresClient
from flexmeasures_client.exceptions import (
    ContentTypeError,
    InsufficientServerVersionError,
    JobFailedError,
    WrongAPIVersionError,
)
from flexmeasures_client.response_handling import parse_retry_after

_LOGGER = getLogger(__name__)

#: The unit of every power value in S2, including measured power.
S2_POWER_UNIT = "W"

#: How long a recorded step is remembered. A step that a resource manager sends again within this time is not recorded twice.
REMEMBERED_FOR = timedelta(days=7)

#: How many times to try recording a step before giving up, and how long to wait between tries.
ATTEMPTS = 3
RETRY_AFTER = timedelta(seconds=30)

#: How long a step is kept while the server cannot be reached at all: that is no refusal of the step, so it is not counted as a try.
#: A step answered with a 401 (an expired token, which the client renews) or a 429 (a rate limit) is kept the same way.
KEPT_WHILE_UNREACHABLE = timedelta(hours=24)

#: The answers that refuse the step itself, so that trying it again a few times is all that is worth doing.
REFUSING_STATUSES = frozenset({400, 403, 404, 422})

#: The exceptions a post can raise when there is no defect in this code.
POST_FAILURES = (
    ValueError,
    ConnectionError,
    ContentTypeError,
    JobFailedError,
    InsufficientServerVersionError,
    WrongAPIVersionError,
)


class MeasurementRecorder:
    """Record measured power on a sensor, as the average of the measurements in each step of its resolution.

    A step is recorded once it is over, according to the CEM's clock when the step's last measurement arrives.
    The recorded belief time is the moment the step ended.
    So a measurement is recorded as a belief formed at the end of the period it measures, not as a forecast of it.

    Each measurement is assigned to a step by its timestamp, not by its arrival time.
    This matters because resource managers send measurements in different ways.
    A co-simulation's resource manager sends a window's measurements together, once the window has passed.
    It stamps each one at the start of its quarter hour.
    A live resource manager sends each measurement when it is taken.
    In that case, a step is recorded when the first measurement after the step arrives.

    Recording happens in the background, so the resource manager does not wait for FlexMeasures before its measurement is acknowledged.
    Per sensor, only one post runs at a time.
    If a step could not be recorded, it is tried again a while later.
    After a few tries the server refused (a 400, 403, 404 or 422), it is given up on.
    While the server cannot be reached, or asks to wait (a 401 for an expired token, which the client renews, or a 429 for a rate limit),
    the step is kept, for up to a day; after a 429, nothing is posted on that sensor until the ``Retry-After`` the server sent is over.

    The server creates one recorder and hands it to each CEM.
    So the recorder outlives the reconnections of a resource manager, which a co-simulation makes every round.
    The recorder therefore remembers what it recorded.
    A step that is sent again is not recorded again, and the first value recorded for a step stands.
    Each sensor is meant to belong to one resource manager.
    If several resource managers share a sensor, their measurements are averaged together.

    On an instantaneous sensor, each measurement is its own reading, so each would be posted;
    with ``instantaneous_every``, only the first measurement in each step of that length is recorded, at its own moment,
    so that a device sampled every few seconds is not posted every few seconds.

    :param fm_client:           The client to post with.
    :param logger:              Where to log to.
    :param instantaneous_every: On an instantaneous sensor, record at most one measurement per step of this length; every one when not given.
    """

    def __init__(
        self,
        fm_client: FlexMeasuresClient,
        logger: Logger | None = None,
        instantaneous_every: timedelta | None = None,
    ):
        if instantaneous_every is not None and instantaneous_every <= timedelta(0):
            raise ValueError(
                f"instantaneous_every should be positive, but got {instantaneous_every}."
            )
        self._fm_client = fm_client
        self._logger = logger or _LOGGER
        self._instantaneous_every = instantaneous_every
        #: Per instantaneous sensor, the latest step of ``instantaneous_every`` a measurement was taken in.
        self._sampled: dict[int, datetime] = {}
        self._resolutions: dict[int, timedelta] = {}
        self._pending: dict[int, dict[datetime, list[float]]] = defaultdict(dict)
        self._attempts: dict[int, dict[datetime, int]] = defaultdict(dict)
        self._retrying: set[int] = set()
        #: Per sensor, until when (on the event loop's clock) the server asked not to post, with a rate limit (429 with ``Retry-After``).
        self._held_until: dict[int, float] = {}
        #: The recorded steps per sensor, in recording order, which is roughly chronological.
        self._recorded: dict[int, dict[datetime, None]] = defaultdict(dict)
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._tasks: set[asyncio.Task] = set()

    async def resolution(self, sensor_id: int) -> timedelta:
        """Return the sensor's resolution.

        The resolution is fetched from FlexMeasures only once, because it is fixed when the sensor is set up.
        A caller that takes several measurements at once should first call this for each sensor.
        Then, if any one sensor fails, no measurement is taken at all.
        """
        if sensor_id not in self._resolutions:
            sensor = await self._fm_client.get_sensor(sensor_id, parse_json_fields=True)
            resolution = (
                sensor.get("event_resolution") if isinstance(sensor, dict) else None
            )
            if resolution is None:
                raise ValueError(
                    f"Sensor {sensor_id} states no resolution, so its steps are unknown."
                )
            self._resolutions[sensor_id] = pd.Timedelta(resolution).to_pytimedelta()
        return self._resolutions[sensor_id]

    def know_resolution(self, sensor_id: int, resolution: timedelta) -> None:
        """Tell the recorder a sensor's resolution, as its owner knows it, so that it need not ask FlexMeasures."""
        self._resolutions[sensor_id] = resolution

    async def add(
        self, sensor_id: int, measured_at: datetime, watts: float, now: datetime
    ) -> None:
        """Take one measurement, then record every step of this sensor that is over by now, in the background."""
        resolution = await self.resolution(sensor_id)
        if not resolution and self._instantaneous_every is not None:
            sample_step = step_of(measured_at, self._instantaneous_every)
            latest = self._sampled.get(sensor_id)
            if latest is not None and sample_step <= latest:
                return
            self._sampled[sensor_id] = sample_step
        step = step_of(measured_at, resolution)
        if step in self._recorded[sensor_id]:
            self._logger.debug(
                "Not recording %s W on sensor %s for %s again.", watts, sensor_id, step
            )
        else:
            self._pending[sensor_id].setdefault(step, []).append(watts)
        self._in_background(self.record(sensor_id, now))

    async def record(self, sensor_id: int, now: datetime) -> None:
        """Record every pending step of this sensor that is over by now, each in its own request.

        Each step needs its own end as its belief time, and a single request for several steps cannot express that.
        Per sensor, only one call runs at a time.
        This way, a step is never posted twice, and no step is removed while a post for it is in flight.
        """
        async with self._locks[sensor_id]:
            resolution = await self.resolution(sensor_id)
            over = sorted(
                step for step in self._pending[sensor_id] if step + resolution <= now
            )
            # While the server's rate limit lasts, nothing is posted; the retry posts it afterwards.
            failed = self._held(sensor_id) > 0 and bool(over)
            if failed:
                over = []
            for step in over:
                samples = self._pending[sensor_id][step]
                try:
                    await self._fm_client.post_sensor_data(
                        sensor_id,
                        start=step,
                        duration=resolution,
                        values=[sum(samples) / len(samples)],
                        unit=S2_POWER_UNIT,
                        prior=step + resolution,
                    )
                except (ConnectionError, ValueError) as exc:
                    failed = True
                    status = _status(exc)
                    if status in REFUSING_STATUSES or (
                        isinstance(exc, ValueError) and status not in (401, 429)
                    ):
                        # The server answered, refusing the post (such as a 404 for a sensor deleted since, or a 422 with its message):
                        # a try like any other refusal.
                        if not self._count_attempt(sensor_id, step, samples, exc):
                            self._done_with(sensor_id, step)
                        continue
                    # The server cannot be reached, or asks to wait (an expired token or a rate limit):
                    # keep the step, and this sensor's later ones, until it can, within a day.
                    if status == 429:
                        wait = parse_retry_after(_header(exc, "Retry-After"))
                        if wait is not None:
                            self._held_until[sensor_id] = (
                                asyncio.get_running_loop().time() + wait
                            )
                    if step + resolution >= now - KEPT_WHILE_UNREACHABLE:
                        if step not in self._attempts[sensor_id]:
                            self._attempts[sensor_id][step] = 0
                            self._logger.warning(
                                "Could not record measured power on sensor %s for %s; trying again later, keeping it until FlexMeasures can be reached: %s",
                                sensor_id,
                                step,
                                exc,
                            )
                        break
                    self._logger.error(
                        "Giving up recording %s W of measured power on sensor %s for %s, as FlexMeasures could not be reached for %s: %s",
                        samples,
                        sensor_id,
                        step,
                        KEPT_WHILE_UNREACHABLE,
                        exc,
                    )
                except POST_FAILURES as exc:
                    failed = True
                    if self._count_attempt(sensor_id, step, samples, exc):
                        continue
                self._done_with(sensor_id, step)
            self._forget_before(sensor_id, now - REMEMBERED_FOR)
        # One retry per sensor at a time: while the server cannot be reached, every new measurement fails too, and each would start another.
        if failed and sensor_id not in self._retrying:
            self._retrying.add(sensor_id)
            self._in_background(self._retry(sensor_id, now))

    def _count_attempt(
        self, sensor_id: int, step: datetime, samples: list[float], exc: Exception
    ) -> bool:
        """Count a refused try to record a step; return whether to try again later, or else log that it is given up on."""
        attempts = self._attempts[sensor_id].get(step, 0) + 1
        if attempts < ATTEMPTS:
            self._attempts[sensor_id][step] = attempts
            self._logger.warning(
                "Could not record measured power on sensor %s for %s; trying again later: %s",
                sensor_id,
                step,
                exc,
            )
            return True
        self._logger.error(
            "Giving up recording %s W of measured power on sensor %s for %s after %s tries: %s",
            samples,
            sensor_id,
            step,
            attempts,
            exc,
        )
        return False

    def _done_with(self, sensor_id: int, step: datetime) -> None:
        """Forget a pending step, recorded or given up on, and remember it as recorded."""
        del self._pending[sensor_id][step]
        self._attempts[sensor_id].pop(step, None)
        self._recorded[sensor_id][step] = None

    def _held(self, sensor_id: int) -> float:
        """How many seconds are left of the wait the server asked for with its latest rate limit on this sensor."""
        until = self._held_until.get(sensor_id)
        if until is None:
            return 0.0
        left = until - asyncio.get_running_loop().time()
        if left <= 0:
            del self._held_until[sensor_id]
            return 0.0
        return left

    async def _retry(self, sensor_id: int, now: datetime) -> None:
        """Try again after the wait the server asked for, if it asked for one, and otherwise after ``RETRY_AFTER``."""
        await asyncio.sleep(self._held(sensor_id) or RETRY_AFTER.total_seconds())
        while self._held(sensor_id):
            await asyncio.sleep(self._held(sensor_id))
        self._retrying.discard(sensor_id)
        await self.record(sensor_id, now)

    async def settle(self) -> None:
        """Wait for every background recording to finish, including retries."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _in_background(self, recording) -> None:
        task = asyncio.create_task(recording)
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self._logger.error(
                "Recording measured power failed.", exc_info=task.exception()
            )

    def _forget_before(self, sensor_id: int, cutoff: datetime) -> None:
        """Forget recorded steps from before the cutoff.

        Steps are checked oldest first, so this costs little when no step is old.
        """
        recorded = self._recorded[sensor_id]
        while recorded:
            oldest = next(iter(recorded))
            if oldest >= cutoff:
                break
            del recorded[oldest]


def _status(exc: Exception) -> int | None:
    """The HTTP status of the answer a failed post got, or None if it got no answer, as far as the client's error tells.

    The client raises a ConnectionError caused by the ClientResponseError for an answer without a message,
    and a ValueError naming the status for one with a message.
    """
    cause = exc.__cause__
    if isinstance(cause, ClientResponseError):
        return cause.status
    if isinstance(exc, ValueError):
        named = re.match(r"Request failed with status code (\d{3})\b", str(exc))
        if named:
            return int(named.group(1))
    return None


def _header(exc: Exception, name: str) -> str | None:
    """A header of the answer a failed post got, if the client's error carries it."""
    cause = exc.__cause__
    if isinstance(cause, ClientResponseError) and cause.headers is not None:
        return cause.headers.get(name)
    return None


def step_of(moment: datetime, resolution: timedelta) -> datetime:
    """Return the start of the step that a moment falls in.

    The step start is in the moment's own timezone, floored the way FlexMeasures floors it.
    During the repeated hour of an autumn DST change, a step boundary occurs twice.
    The step then starts at the later of the two boundaries that is not after the moment.
    Flooring based only on which of the two passes the moment is in cannot always be done.
    """
    if not resolution:
        return moment
    at = pd.Timestamp(moment)
    candidates = [
        at.floor(resolution, ambiguous=first_pass, nonexistent="shift_forward")
        for first_pass in (True, False)
    ]
    return max(c for c in candidates if c <= at).to_pydatetime()
