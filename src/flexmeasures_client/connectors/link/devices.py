"""The devices which a connector announced to FlexMeasures, where an admin approves or rejects them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Optional

__all__ = ["AnnouncedDevice", "DeviceHandler"]


@dataclass(frozen=True)
class AnnouncedDevice:
    """What FlexMeasures decided on a device.

    :param protocol:   The protocol the device speaks, such as ``"ocpp"``.
    :param identifier: The device's identifier within that protocol, such as a charge point ID.
    :param status:     ``"pending"`` while an admin has to approve the device, and then ``"approved"`` or ``"rejected"``.
    :param asset_id:   The asset of an approved device.
    :param sensors:    The IDs of the sensors of an approved device, by name.
    """

    protocol: str
    identifier: str
    status: str = "pending"
    asset_id: int | None = None
    sensors: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "sensors", MappingProxyType(dict(self.sensors)))

    @property
    def approved(self) -> bool:
        return self.status == "approved"

    @classmethod
    def from_answer(cls, state: Any) -> AnnouncedDevice | None:
        """The device as FlexMeasures describes it, or None if this does not describe one."""
        if not isinstance(state, dict) or not all(
            isinstance(state.get(key), str)
            for key in ("protocol", "identifier", "status")
        ):
            return None
        sensors = state.get("sensors")
        return cls(
            protocol=state["protocol"],
            identifier=state["identifier"],
            status=state["status"],
            asset_id=state.get("asset-id"),
            sensors=sensors if isinstance(sensors, dict) else {},
        )


DeviceHandler = Callable[[AnnouncedDevice], Optional[Awaitable[None]]]
"""Called when a device which the connector announced is approved, rejected, or changed otherwise."""
