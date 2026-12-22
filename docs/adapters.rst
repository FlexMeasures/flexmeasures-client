.. _adapters:

Writing an adapter
==================

An adapter connects one kind of device protocol to FlexMeasures.
It talks to its devices, and to FlexMeasures only through the ``AdapterHost`` it is started with,
which keeps each device's asset and sensors in FlexMeasures and passes on what the devices report.
Write an adapter as a package of its own, which depends on ``flexmeasures-client`` and registers itself under an entry point.


The interface
-------------

An adapter is a class with a ``name``, a ``safe_limit`` and three coroutines:

.. code-block:: python

    from flexmeasures_client.adapters import AdapterHost, DeviceInfo, Limit


    class MyDevicesAdapter:
        name = "mydevices"  # the protocol it speaks, in lowercase, such as "ocpp"
        safe_limit = ("0 W", "1.4 kW")  # the lowest and highest power while no fresh plan is there

        async def start(self, host: AdapterHost) -> None:
            self.host = host
            # Connect to the devices, and register each one found.
            await host.register_device(
                DeviceInfo(
                    key="charger-1",  # stable within this adapter
                    name="Charger",
                    kind="ev-charger",
                    capacity=("0 W", "11 kW"),  # consumption is positive
                )
            )

        async def apply(self, device: str, limits: list[Limit]) -> None:
            # Replace what the device holds with these limits; raise KeyError for an unknown device.
            ...

        async def stop(self) -> None:
            # Close connections and stop reporting; stopping twice should be harmless.
            ...

While it runs, the adapter reports through the host:

- ``host.post_measurement(key, when, "3.7 kW")``: a device's measured power, passed at once to the host's listeners, such as a control loop,
  and recorded on FlexMeasures in the background as the mean over each slot of the host's resolution, once the slot is over;
- ``host.post_forecast(key, start, durations, values)``: a device's own forecast, resampled to the resolution of its ``power forecast`` sensor,
  and posted at most once per ``forecast_min_interval`` (a second by default): a forecast sent sooner waits, and only the latest one waiting is posted;
  a forecast for the same slots with the same values as the last one posted is not posted again;
- ``host.observe_meter(when, "5.2 kW")``: a sample of the site meter, passed to the listeners too, and recorded as measured power is;
- ``host.set_site_limit("6 kW", start, end)``: a change of the site's grid limit, on consumption by default,
  or on feed-in with ``direction="production"``, or on both alike with ``direction="both"``.

Every power is a string with its unit, such as ``"11 kW"``; a bare number is refused, as its unit would be implied.
Datetimes are timezone-aware.
A ``Limit`` asks a device to keep its power within ``[lower, upper]`` from ``start`` until ``end``,
and says why: ``"plan"``, ``"react"``, ``"hold"``, ``"group-limit"``, ``"grid-limit"``, ``"ramp"`` or ``"failsafe"``.

Registering a device creates an asset for it, found again by the device's key,
with three sensors: ``power`` (where FlexMeasures writes the device's schedule), ``measured power`` and ``power forecast``.
Registering again, also after a restart, finds the same asset and sensors.
The host keeps the device's details in the asset's attributes under one attribute named after the adapter,
apart from the attributes FlexMeasures, users and other plugins set, which it leaves as they are:
its key (``device-key``), ``kind``, ``control`` and ``capacity``, and the ``attributes`` of its ``DeviceInfo``, such as ``{"s2": {"device-key": "…", "kind": "battery-inverter", "node-id": "…"}}``.
When registering again, it writes that attribute only (with ``modify_asset_attribute_namespace``),
so what other clients change meanwhile, inside it or next to it, is kept.
FlexMeasures shows such a namespace as a table of its own on the asset's page if its ``FLEXMEASURES_ATTRIBUTE_NAMESPACES`` setting lists it.
It lists ``s2``, ``ocpp``, ``matter``, ``eebus`` and ``modbus`` by default (FlexMeasures 1.3),
so name an adapter after the protocol it speaks, in lowercase; the conformance tests check that form.
An adapter for another protocol needs its name added to that setting by the host.


Registering the adapter
-----------------------

Register the adapter class under the ``flexmeasures_client.adapters`` entry-point group, in the package's ``pyproject.toml``:

.. code-block:: toml

    [project.entry-points."flexmeasures_client.adapters"]
    mydevices = "mydevices_adapter:MyDevicesAdapter"

The client then finds it by name:

.. code-block:: python

    from flexmeasures_client import adapters

    adapters.available()  # {"mydevices": EntryPoint(...), ...}
    adapter_class = adapters.load("mydevices")


Testing the adapter
-------------------

The client ships a test harness, ``flexmeasures_client.testing``, so an adapter is tested without a FlexMeasures server:

- ``FakeFlexMeasures``: an in-memory FlexMeasures stand-in on a local port, which records what reaches it and serves seeded schedules;
- ``SimulatedSite``: base load, PV and the devices' power, adding up to the site meter;
- ``AdapterConformance``: the conformance tests every adapter should pass.

Subclass ``AdapterConformance`` with a ``make_adapter`` fixture and a way to read back what a device holds:

.. code-block:: python

    import pytest

    from flexmeasures_client.testing import AdapterConformance
    from mydevices_adapter import MyDevicesAdapter


    class TestMyDevicesAdapter(AdapterConformance):
        @pytest.fixture
        def make_adapter(self):
            return lambda: MyDevicesAdapter(simulated=True)

        async def held_limits(self, adapter, key):
            return adapter.device(key).limits  # as Limit objects

The conformance tests check that devices are registered with their sensors, and found again after a restart;
that limits are applied, replaced, and refused for an unknown device; that the failsafe limit is applied;
that measurements reach the host and forecasts reach FlexMeasures;
that, over a few seconds, each device's forecasts are posted at most once a second, and none is believed ahead of the host's clock (``forecast_watch_period`` sets how long it watches);
and that a stopped adapter stops measuring and reporting.
Set ``reports_measurements = False`` or ``reports_forecasts = False`` on the subclass for devices that measure or forecast nothing,
and override ``provoke_reports`` to make devices report sooner than they would by themselves.
The tests need ``pytest-asyncio``.

For an adapter's own tests, the client's pytest plugin offers the fixtures ``fm_fake``, ``fm_client``, ``fm_host`` and ``fm_site``.
It is loaded automatically once the client is installed, and a test uses its fixtures only by asking for them.
Where plugins are not loaded automatically, add ``pytest_plugins = ["flexmeasures_client.testing.plugin"]`` to a ``conftest.py``.

``flexmeasures_client.testing.DummyAdapter`` is a complete, if trivial, adapter that passes the conformance tests.
