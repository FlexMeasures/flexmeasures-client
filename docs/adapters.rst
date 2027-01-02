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


Following the schedules
-----------------------

A ``SiteLoop`` (in ``flexmeasures_client.adapters.control``, experimental) keeps the devices behind one meter on the schedules FlexMeasures makes for them.
It talks to the devices only through the host, so it works with any adapter:

.. code-block:: python

    from flexmeasures_client.adapters.control import FailsafeGate, SiteLoop

    loop = SiteLoop(
        host,
        site_asset_id=site_id,
        chain=["pv-1", "ev-1"],  # the flex-model order
        failsafe=FailsafeGate(max_age=timedelta(hours=2)),
        replan_every=timedelta(minutes=30),
    )
    await loop.run(interval=timedelta(seconds=10))

It triggers the site asset with a flex-model that lists the devices' power sensors in chain order,
waits for the scheduling job, fetches each device's schedule,
and gives every device, through ``host.apply``, one ``Limit`` per slot until the schedule goes stale, followed by the device's safe limit.
So a device whose adapter, loop or FlexMeasures goes away runs through its plan and then holds its safe limit by itself.

Each slot's limit lies within one range of the device's band: the one that holds its setpoint (``band_limits``).
A band with holes, as a device with operation modes has, is never sent as its hull, so a device is never asked to run in a hole.
How much of that range a device gets depends on its ``DeviceInfo.control``:

- ``"profile"``: the setpoint itself, as lower and upper limit;
- ``"limits"``: a curtailment, from the setpoint towards zero, such as ``[0 kW, 6 kW]`` for a charger at 6 kW,
  never below the edge of the device's mode (a charger's minimum current) or the band's own floor (a target that needs at least so much).
  A device steered by limits takes as much as it may, so its setpoint is its ceiling.

A producer steered by limits (a device whose capacity reaches no higher than zero, such as a PV panel) produces freely:
its lower limit is its capacity low, such as ``[-8 kW, 0 kW]`` for a PV panel planned at -2 kW, so more sun than forecast is used rather than curtailed.
That also goes for a plan that curtails it on purpose, such as when feeding in costs money: the loop does not hold the panel to that yet.

A device whose schedule is missing (none served, none for this slot) or stale (``FailsafeGate.max_age`` after it was asked for, two hours by default)
gets its safe limit, renewed for as long as that lasts.
The safe limit at the end of a plan covers ``failsafe_span`` (24 hours by default), for when the loop itself is gone.
A device that cannot be given its limits, as its adapter raises, is tried again on the next tick, and does not keep the others from theirs.
``SiteLoop(failsafes={"ev-1": FailsafeGate(max_age=timedelta(hours=1))})`` sets that age per device.

New schedules are asked for every ``replan_every`` (30 minutes by default), and every ``retry_every`` (5 minutes) while a schedule is missing;
one at a time, and within a ``TriggerBudget`` (by default at most 10 per 5 minutes, at least a minute apart).
Where something the loop cannot see calls for a new plan, such as a new forecast, a car that arrives or an operator's request, ask with ``SiteLoop.request(reason)``:

.. code-block:: python

    loop.request("sun forecast")

It goes out within the ``TriggerBudget`` too, and is asked again if it fails.
Requests made before one goes out join it, so two quick requests cost one trigger.
``SiteLoop.replan(now, reason)`` asks at once instead, whatever is in flight and whatever the budget says.

Each request asks FlexMeasures for a fresh computation:
it is triggered with ``prior`` set to the request time on the loop's clock, which makes the client ask for a new scheduling job (``force-new-job-creation``),
computed with what FlexMeasures knew at that time.
Without it, FlexMeasures would hand back the earlier job for a trigger message it has seen before, without looking at whether the sensor data the message names has changed;
and as the loop's flex-model and flex-context name sensors (a state of charge, a grid limit, a forecast), two requests in the same slot would send the same message.
Data the loop's schedule should take into account, such as a state of charge, is therefore best posted with a belief time no later than the request.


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
