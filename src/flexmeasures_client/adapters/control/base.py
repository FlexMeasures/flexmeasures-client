"""What every part of the site loop builds on: its settings and state, and its devices."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from logging import Logger, getLogger
from typing import TYPE_CHECKING

from flexmeasures_client.adapters.control.gates import FailsafeGate, TriggerBudget
from flexmeasures_client.adapters.control.state import _DeviceState
from flexmeasures_client.units import to_unit

if TYPE_CHECKING:
    from flexmeasures_client.adapters.host import AdapterHost

_LOGGER = getLogger("flexmeasures_client.adapters.control")


class _LoopBase:
    """What every part of the site loop builds on: its settings and state, and its devices."""

    if TYPE_CHECKING:
        # What a part calls that the loop itself defines.

        async def tick(self, now: datetime) -> None: ...

    def __init__(
        self,
        host: AdapterHost,
        *,
        site_asset_id: int,
        chain: Sequence[str],
        flex_model: Sequence[Mapping] | None = None,
        flex_context: Mapping | None = None,
        horizon: timedelta = timedelta(hours=12),
        unit: str = "kW",
        failsafe: FailsafeGate | None = None,
        failsafes: Mapping[str, FailsafeGate] | None = None,
        replan_every: timedelta = timedelta(minutes=30),
        retry_every: timedelta = timedelta(minutes=5),
        budget: TriggerBudget | None = None,
        failsafe_span: timedelta = timedelta(hours=24),
        now: Callable[[], datetime] | None = None,
        logger: Logger | None = None,
    ):
        if not chain:
            raise ValueError("A site loop needs at least one device in its chain.")
        if len(set(chain)) != len(chain):
            raise ValueError(f"The chain names a device twice: {list(chain)}.")
        to_unit(f"1 {unit}", "W", "unit")
        self.host = host
        self.site_asset_id = site_asset_id
        self.chain = list(chain)
        self.flex_context = dict(flex_context) if flex_context is not None else None
        self.horizon = horizon
        self.unit = unit
        self.failsafe = failsafe or FailsafeGate()
        self.failsafes = dict(failsafes or {})
        unknown = set(self.failsafes) - set(self.chain)
        if unknown:
            raise ValueError(
                f"failsafes names devices that are not in the chain: {sorted(unknown)}."
            )
        shortest = min(
            gate.max_age for gate in (self.failsafe, *self.failsafes.values())
        )
        if replan_every >= shortest:
            raise ValueError(
                f"replan_every ({replan_every}) should be shorter than every failsafe's max_age (the shortest is {shortest}), "
                "or the rules go stale before the next schedule is asked for."
            )
        self.replan_every = replan_every
        self.retry_every = retry_every
        self._last_request_at: datetime | None = None
        self.budget = budget or TriggerBudget()
        self.failsafe_span = failsafe_span
        self._clock = now or (lambda: datetime.now(timezone.utc))
        self.logger = logger or _LOGGER
        self._flex_model = [dict(entry) for entry in flex_model] if flex_model else None
        self._devices: dict[str, _DeviceState] = {}
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._pending: set[str] = set()
        #: How many scheduling requests are in flight; a direct :meth:`replan`, such as the one at the start, counts too.
        self._in_flight = 0
        self._running = False
        #: Why each scheduling request went out, with when, in order.
        self.requests: list[tuple[datetime, str]] = []
        #: How many scheduling requests failed.
        self.failures = 0

    def _setup_devices(self) -> None:
        for key in self.chain:
            handle = self.host.devices.get(key)
            state = self._devices.get(key)
            if state is not None:
                if handle is not None and handle.info != state.info:
                    # Registered again with other details, such as a lower capacity: its limits go out again, within those.
                    state.info = handle.info
                    state.following = False
                    state.failsafe = None
                continue
            if handle is None:
                raise KeyError(f"No device {key!r} is registered with the host.")
            self._devices[key] = _DeviceState(
                key=key,
                sensor_id=handle.sensors["power"],
                info=handle.info,
                gate=self.failsafes.get(key, self.failsafe),
            )
        sensors = [self._devices[key].sensor_id for key in self.chain]
        if self._flex_model is None:
            self._flex_model = [{"sensor": sensor} for sensor in sensors]
        elif [entry.get("sensor") for entry in self._flex_model] != sensors:
            raise ValueError(
                f"The flex-model should list the devices' power sensors {sensors}, in chain order."
            )
