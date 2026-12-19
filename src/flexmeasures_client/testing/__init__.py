"""A test harness for adapters: a fake FlexMeasures server, a simulated site, and the conformance tests every adapter should pass.

- :class:`FakeFlexMeasures`: an in-memory FlexMeasures stand-in on a local HTTP port, which records what reaches it.
- :class:`SimulatedSite`: base load, PV and the devices' power, adding up to the site meter.
- :class:`AdapterConformance`: the base class of the conformance tests, for an adapter package to subclass.
- :class:`DummyAdapter`: a trivial adapter with simulated devices, as an example.

The pytest plugin :mod:`flexmeasures_client.testing.plugin` offers these as fixtures named ``fm_*``, which a test uses only by asking for them.
:class:`AdapterConformance` needs ``pytest`` and ``pytest-asyncio``, so it is imported only when it is asked for.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flexmeasures_client.testing.dummy import DummyAdapter
from flexmeasures_client.testing.fake_server import FakeFlexMeasures, SensorPost
from flexmeasures_client.testing.site import SimulatedSite

if TYPE_CHECKING:
    from flexmeasures_client.testing.conformance import AdapterConformance, eventually

__all__ = [
    "AdapterConformance",
    "DummyAdapter",
    "FakeFlexMeasures",
    "SensorPost",
    "SimulatedSite",
    "eventually",
]


def __getattr__(name: str) -> Any:
    if name in ("AdapterConformance", "eventually"):
        from flexmeasures_client.testing import conformance

        return getattr(conformance, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
