"""A simulated site: base load, PV and the devices' power, adding up to what the site meter shows."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Union

from flexmeasures_client.adapters.quantities import Quantity, as_quantity, to_unit

if TYPE_CHECKING:
    from flexmeasures_client.adapters.host import AdapterHost

__all__ = ["SimulatedSite", "Profile"]

Profile = Union[Quantity, Callable[[datetime], Quantity]]
"""A power over time: one quantity string throughout, or a function from a moment to a quantity string."""


def _at(profile: Profile, when: datetime, name: str) -> float:
    value = profile(when) if callable(profile) else profile
    return to_unit(value, "W", name)


class SimulatedSite:
    """A site behind one meter, with a base load, PV production and the devices of an adapter.

    The meter shows consumption as positive: base load plus the devices' power, minus what the PV produces.

    :param base_load: The uncontrolled consumption, such as ``"400 W"``, or a function of time giving it.
    :param pv:        The uncontrolled PV production, as a positive power, or a function of time giving it.
    """

    def __init__(self, base_load: Profile = "0 W", pv: Profile = "0 W"):
        for name, profile in (("base_load", base_load), ("pv", pv)):
            if not callable(profile):
                to_unit(profile, "W", name)
        self.base_load = base_load
        self.pv = pv
        self._devices: dict[str, float] = {}

    def set_device_power(self, key: str, power: Quantity) -> None:
        """Set what a device draws now (negative when it produces)."""
        self._devices[key] = to_unit(power, "W", f"power of {key!r}")

    def device_power(self, key: str) -> Quantity:
        """Return what a device draws now; zero for a device whose power was never set."""
        return as_quantity(self._devices.get(key, 0.0), "W")

    def meter(self, when: datetime) -> Quantity:
        """Return what the site meter shows at a moment."""
        total = (
            _at(self.base_load, when, "base_load")
            - _at(self.pv, when, "pv")
            + sum(self._devices.values())
        )
        return as_quantity(total, "W")

    async def feed(self, host: AdapterHost, when: datetime) -> Quantity:
        """Pass the meter's sample at a moment to the host, and return it."""
        sample = self.meter(when)
        await host.observe_meter(when, sample)
        return sample
