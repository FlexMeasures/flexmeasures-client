.. _scheduling:

Scheduling
==========

The FlexMeasures Client supports the scheduling API endpoints:

- ``POST /assets/<id>/schedules/trigger`` — queue a scheduling job
- ``GET  /jobs/<uuid>``                   — inspect the job (v0.33.0+)
- ``GET  /sensors/<id>/schedules/<uuid>`` — retrieve a sensor's schedule

These are exposed through three client methods:

- :meth:`trigger_schedule` — trigger and return the schedule UUID
- :meth:`get_schedule` — retrieve one sensor's result, with legacy polling
- :meth:`trigger_and_get_schedule` — trigger, wait, and retrieve

.. note::

    The asset trigger endpoint requires FlexMeasures **v0.27.0** or above and
    the generic job status endpoint is available from **v0.33.0**. Scheduling
    also needs
    a worker listening on the ``scheduling`` queue::

        flexmeasures jobs run-worker --queue scheduling


Basic example
-------------

Schedule a single storage device against an electricity price.  ``sensor_id``
is the device's power sensor; the client resolves the asset that owns it and
adds the sensor to the flex model sent to the asset endpoint:

.. code-block:: python

    import asyncio
    from flexmeasures_client import FlexMeasuresClient

    async def main():
        client = FlexMeasuresClient(
            host="localhost:5000",
            ssl=False,
            email="user@example.com",
            password="password",
        )

        schedule = await client.trigger_and_get_schedule(
            sensor_id=8,
            start="2026-09-05T08:00:00+02:00",
            duration="PT12H",
            flex_context={
                "consumption-price": {"sensor": 7},
            },
            flex_model={
                "soc-unit": "kWh",
                "soc-at-start": 50,
                "soc-min": 10,
                "soc-max": 100,
                "power-capacity": "20 kW",
                "soc-targets": [
                    {
                        "value": 80,
                        "datetime": "2026-09-05T18:00:00+02:00",
                    },
                ],
            },
            unit="kW",
        )
        print(schedule)
        # e.g. {"values": [...], "start": "...", "duration": "PT12H", "unit": "kW"}

        await client.close()

    asyncio.run(main())


Scheduling multiple devices
---------------------------

Pass the ID of the common parent asset and one flex-model entry per power
sensor to optimize several devices together.  Every referenced sensor must
belong to that asset or one of its descendants:

.. code-block:: python

    schedules = await client.trigger_and_get_schedule(
        asset_id=3,
        start="2026-09-05T08:00:00+02:00",
        duration="PT12H",
        flex_context={
            "consumption-price": {"sensor": 7},
        },
        flex_model=[
            {
                "sensor": 8,
                "soc-unit": "kWh",
                "soc-at-start": 50,
                "soc-min": 10,
                "soc-max": 100,
                "power-capacity": "20 kW",
            },
            {
                "sensor": 9,
                "consumption-capacity": "0 kW",
                "production-capacity": {"sensor": 9},
            },
        ],
        unit="kW",
    )

    for schedule in schedules:
        print(schedule["sensor"], schedule["values"])

The convenience method returns one schedule dictionary for ``sensor_id`` and
a list of dictionaries for ``asset_id``.  Each item in the latter is tagged
with its ``sensor`` ID.


Using stored flexibility
------------------------

Flex context and flex models may already be configured on the server's asset
tree.  The ``flex_context`` and ``flex_model`` arguments can be omitted to use
that configuration, or supplied to add to or override it for one request.

When using ``asset_id``, :meth:`trigger_and_get_schedule` needs a ``flex_model``
list to know which sensor schedules to retrieve.  If you rely entirely on
stored flex models, trigger first and then retrieve the known power sensors
explicitly, as shown below.


Step-by-step usage
------------------

Trigger and retrieve separately to keep the schedule UUID or to fetch several
output sensors, such as both power and state of charge:

.. code-block:: python

    # Step 1 – enqueue one joint scheduling job
    schedule_id = await client.trigger_schedule(
        asset_id=3,
        start="2026-09-05T08:00:00+02:00",
        duration="PT12H",
        flex_model=[{"sensor": 8}, {"sensor": 9}],
    )
    print(f"Job queued: {schedule_id}")

    # Step 2 – wait once for the joint job (FlexMeasures v0.33.0+)
    await client.wait_for_job(schedule_id)

    # Step 3 – retrieve a result for each relevant sensor
    battery_power = await client.get_schedule(
        sensor_id=8,
        schedule_id=schedule_id,
        duration="PT12H",
        unit="kW",
    )
    battery_soc = await client.get_schedule(
        sensor_id=10,
        schedule_id=schedule_id,
        duration="PT12H",
        unit="kWh",
    )


Belief time and repeated scheduling
-----------------------------------

Set ``prior`` to restrict the scheduler to sensor data recorded before that
time.  Supplying it also asks the server to create a new job rather than reuse
a cached schedule for the same window:

.. code-block:: python

    schedule = await client.trigger_and_get_schedule(
        sensor_id=8,
        start="2026-09-05T08:00:00+02:00",
        duration="PT12H",
        prior="2026-09-05T07:55:00+02:00",
    )

This is useful for rolling or simulated scheduling, where each run represents
a new information horizon.


Selecting a custom scheduler
----------------------------

Pass ``scheduler`` together with ``asset_id`` to select a server-side custom
scheduler:

.. code-block:: python

    schedule_id = await client.trigger_schedule(
        asset_id=3,
        start="2026-09-05T08:00:00+02:00",
        duration="PT12H",
        scheduler="MyCustomScheduler",
    )

The client implements this by updating the asset's ``custom-scheduler``
attribute before triggering.  This is a persistent asset update, not merely a
field on this scheduling request.


Units
-----

Pass ``unit`` to :meth:`get_schedule` or :meth:`trigger_and_get_schedule` to
request the desired output unit.  FlexMeasures v0.32.0 and newer perform this
conversion server-side.  For older servers, the client converts between
``W``, ``kW`` and ``MW`` locally; other client-side conversions raise
``NotImplementedError``.


Reaction rules: handling surprises between schedules
----------------------------------------------------

With reaction rules, a device can follow a surprise at the connection within seconds, such as a passing cloud or a kettle,
without waiting for a new schedule, as far as that pays and the plan allows.
FlexMeasures (v1.2.0 or later) serves them, per device and slot, as a reference and a response curve: the device's setpoint for each deviation from what the plan assumed.
What the server serves, why, and how a controller applies the curves of several devices and groups,
is explained in `reaction rules <https://flexmeasures.readthedocs.io/latest/concepts/reacting.html>`_ in the FlexMeasures documentation.
This section shows how to use them from this client, with :mod:`flexmeasures_client.reaction`.

Reaction rules are experimental, on the server and in this client: their format and :mod:`flexmeasures_client.reaction` may still change in a minor release, without a deprecation period.
A schedule requested without them is served, and read by the client, exactly as before.
They carry the economic intent of the plan and are not a protection function (see the FlexMeasures documentation):
the helpers in :mod:`flexmeasures_client.reaction` are provided as they are, without warranty (see the license),
and a controller that uses them keeps the installation's own protection and load balancing in place.

Opt in with ``react: true`` on the flex-model of each device that is to react:

.. code-block:: python
    :emphasize-lines: 14

    schedule = await client.trigger_and_get_schedule(
        sensor_id=8,
        start="2026-11-30T00:00:00+01:00",
        duration="P1D",
        flex_context={
            "consumption-price": {"sensor": 7},
        },
        flex_model={
            "soc-unit": "kWh",
            "soc-at-start": 20,
            "soc-min": 10,
            "soc-max": 60,
            "power-capacity": "7.4 kW",
            "react": True,
        },
        unit="kW",
    )

The client sends the flex-model and flex-context as given, so a field the server adds later needs no client release.
The schedule then carries a ``reaction`` list next to its ``values``, with one entry per value,
in the same unit as the values:

.. code-block:: python

    {
        "start": "2026-11-30T00:00:00+01:00",
        "duration": "P1D",
        "unit": "kW",
        "sign-convention": "consumption-positive",
        "values": [4.4, ...],
        "reaction": [{"reference": -4.4, "curve": [[-3, 7.4], [3, 1.4], [3.7, 1.4], [3.7, 0]]}, ...],
    }

The rules come in the sign convention of the values, which the schedule states as ``sign-convention``.
The client asks for FlexMeasures' default, consumption positive, so below consumption is positive,
and at the connection import is positive and export is negative.
:func:`~flexmeasures_client.reaction.parse_reaction` reads the rules as consumption positive only: a schedule that states another ``sign-convention`` is refused with an ``InvalidReactionError`` rather than misread.

Per slot, ``reference`` is the uncontrolled power the plan is balanced against, and ``curve`` the device's setpoint per deviation from it, as ``[deviation, setpoint]`` pairs with ascending deviations:
linear between two points, flat beyond the first and last, and a repeated deviation is a jump between two operation modes (right at it, the side of zero deviation applies; at a jump at exactly zero deviation, the device keeps its plan).
The power ranges the curve reaches, one per operation mode, are the device's band (``ReactionRule.band``), which the client takes from the curve,
as it does whether the device reacts at all (``ReactionRule.reacts``), which a flat curve does not.
A rule is made from a reference and a curve, as in ``ReactionRule(reference=..., curve=...)``, with the device's ``groups`` where it has any.

A single reacting device
~~~~~~~~~~~~~~~~~~~~~~~~

With one reacting device, the residual it is given is the deviation from the balance point:
the net power at the connection, minus the device's realized power, minus the reference.
``flexmeasures_client.reaction`` parses the rules and evaluates them with pure functions, with no state and no I/O.
Next to them it offers four controller-side helpers that hold the little state a live loop needs between samples,
``ExitGate`` (the current excursion outside the band), ``DriftGate`` (the energy absorbed since the last plan),
``Smoother`` (the window of recent samples) and ``ModePolicy`` (the operation mode the device is in),
which the sections below introduce in turn:

.. code-block:: python

    from flexmeasures_client.reaction import ReactionSchedule

    plan = ReactionSchedule.from_schedule(schedule)
    if not plan.has_rules:
        print("The server served no reaction rules.")

    # At meter speed:
    now = ...
    slot = plan.slot(now)
    deviation = (meter_power - charger_power) - plan.rules[slot].reference
    setpoint = plan.react_at(now, residual=deviation)

The setpoint is the curve's value at the deviation (:func:`flexmeasures_client.reaction.curve_at`), kept in the band.
When the house behaves as forecast, the deviation is zero and the setpoint is the plan.

Take a battery planned to discharge 1.137 kW of its 5 kW, on a site that imports 11.363 kW in that slot,
with the price kink at 0 kW and a breach-priced import limit at 12 kW.
Between the two, every kWh costs the same import price, so absorbing a deviation there gains nothing:
the curve is flat at the plan from a deviation of -11.363 kW (the site at the kink) to 0.637 kW (the site at its limit),
and beyond each end the battery absorbs one to one, until it reaches its power capacity:

.. code-block:: python

    from flexmeasures_client.reaction import ReactionRule

    # The reference: 1.5 kW of base load plus an EV, without react, planned at 11 kW.
    curve = ((-17.5, 5.0), (-11.363, -1.137), (0.637, -1.137), (4.5, -5.0))
    rule = ReactionRule(reference=12.5, curve=curve)
    rule.react_to(p=-1.137, residual=2.0)  # 1.363 kW beyond the limit: -2.5, so the site imports 12 kW
    rule.react_to(p=-1.137, residual=0.5)  # within the flat stretch: -1.137, the plan; the site imports 11.863 kW
    rule.react_to(p=-1.137, residual=-2.0)  # far from the price kink: -1.137; the site imports 9.363 kW

Devices with operation modes
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A charger that delivers nothing between zero and 1.4 kW in either direction declares that in its flex-model,
so that neither the plan nor the curve lands in that dead zone:

.. code-block:: python

    flex_model = {
        "power-capacity": "7.4 kW",
        "react": True,
        "operation-modes": [
            {"production-range": ["1.4 kW", "7.4 kW"]},
            {"consumption-range": ["0 kW", "0 kW"]},
            {"consumption-range": ["1.4 kW", "7.4 kW"]},
        ],
    }

Where moving further would take the device into a hole between two modes, its curve jumps across it:
the same deviation appears twice, with the edge of one mode and then the next mode.
Take the rule served above, for a charger planned at 4.4 kW: it charges more when the house uses less than forecast,
less when it uses more, down to its lowest charging power of 1.4 kW, and stops beyond a deviation of 3.7 kW:

.. code-block:: python

    from flexmeasures_client.reaction import ReactionRule

    rule = ReactionRule(reference=-4.4, curve=[[-3, 7.4], [3, 1.4], [3.7, 1.4], [3.7, 0]])
    rule.band  # [(0.0, 0.0), (1.4, 7.4)]: idle, and charging
    rule.reacts  # True: the curve moves; a flat curve follows the plan
    rule.react_to(p=4.4, residual=0.0)  # as forecast: 4.4, the plan
    rule.react_to(p=4.4, residual=2.0)  # 2 kW more load than forecast: 2.4
    rule.react_to(p=4.4, residual=3.5)  # 1.4, its lowest charging power
    rule.react_to(p=4.4, residual=4.0)  # past the jump: 0.0, idle

Drawn, next to the battery of the previous section (``examples/reaction_rules_curves.py``):

.. image:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/flexmeasures-client/reaction-rules-curves.png
    :alt: Two panels with a setpoint per deviation: a battery curve, flat between the price kink and the import limit and absorbing one to one beyond them, and a charger curve that falls to its lowest charging power and then jumps to idle across its dead zone.
    :width: 100%

Which mode the device is in is state, and switching modes is the slow, wearing transition on a real charger,
so :class:`flexmeasures_client.reaction.ModePolicy` keeps that state next to the pure function.
``start_slot(p, rule.band)`` puts the device in the mode that contains the plan; ``observe(when, raw)`` takes the curve's value at the residual
(``curve_at(rule.curve, residual)``) and returns the setpoint, held to the current mode.
By default the policy never switches within a slot: it holds the plan's mode, and every raw value outside that mode,
in a hole, inside another mode or beyond the band, is clipped to the mode's nearer edge (1.4 kW for a charging car asked to idle or to discharge).
Crossing to idle is a mode change like any other, and happens only through a switch.
With a ``dwell``, the policy switches once the raw value has lain inside another mode, at least ``margin`` past the hole, for that long;
switching back obeys the same dwell and margin.
A raw value counts as inside idle when it lies on idle or beyond it, seen from the current mode, and the margin does not apply to idle,
since there is nothing to be past; so when a cloud lasts, a charging car goes idle after the dwell.
A lasting deviation the policy will not follow leaves a residual the device does not absorb;
that is what the exit gate below is for, which the policy leaves unchanged.
Deadbands on commands and the device's own settle time are left to the device drivers in the controller.

Rather than tuning the policy by hand, start from a switching profile for the kind of device:
``switching_profile("ev-charger").mode_policy(unit="kW")`` gives a policy that rounds a value in a hole to the plan's side,
switches only when the raw value lies at least the margin past an edge (a hysteresis on both sides),
leaves at least ``min_gap`` between any two switches, and keeps its mode at a slot start while the new band allows it,
so that a switch just before a slot start is not undone just after it.
Where the new band no longer allows that mode, such as when a battery got empty, the device still stays in it until its timing limits let it leave,
as a device that enforces those limits would refuse the switch anyway; ``kept_at`` tells which value a later slot will get for that reason.
Replayed on four days of a one-directional dead-zone charger, the ``ev-charger`` profile (230 W, 120 s) switched about a quarter as often as the plain rule,
for about a tenth of the reacting energy not absorbed;
holding the plan's mode for the whole slot (``hold-plan-mode``, the policy's default) switched least but left most of the energy unabsorbed.
The other profiles in :data:`flexmeasures_client.reaction.SWITCHING_PROFILES` (``v2g-charger``, ``battery-inverter``, ``on-off`` and ``curtailable-pv``) are starting points, not fitted on data.
A profile has two halves. The device half, the least times on, off and between directions and whether the device may reverse without passing idle,
is what S2 states in its FRBC transitions and timers, so with an S2 device it comes from those messages through ``with_device_limits``,
which keeps the stricter of the two. The tuning half, the margin, the least gap and the ``deadband`` on commands within a mode (see ``needs_command``), has no S2 source.
A device may refuse or delay a switch, so tell the policy what it actually does with ``realized(when, power)``, or better ``realized(when, mode=...)``
with the operation mode the device reports (with S2, its active operation mode):
within the profile's ``settle`` time of a switch a report of the old mode is ignored, since the device is still carrying the switch out;
after it, the old mode means the switch was refused or is slower than that, and the policy returns to it and to its timing,
trying again only after ``min_gap`` (at least ``settle``), which counts in ``retries`` rather than ``switches``.
Zero power in a powered mode counts as a pause (a full car), not as idle, unless the device reports idle as its mode.
A timer the device is already running, such as an S2 timer that blocks a transition out of the current mode, goes to ``hold_until(moment, to=mode)``;
without ``to`` it holds every switch.
Modes are told apart by their range, not only by their side, so a charger that switches between one phase and three has two charging modes,
and ``needs_command(previous, setpoint, unit, band=band)`` sends a command for a change between them however small.

The helpers' powers and energies are best given with their unit, as strings: ``ModePolicy(margin="230 W", unit="kW")``,
``ExitGate(dwell=..., min_energy="100 Wh", tolerance="50 W", unit="kW")`` and ``DriftGate(threshold="500 Wh", unit="kW")``.
``unit`` names the unit of the values the helper is fed, normally the schedule's unit, and each parameter is converted to it once, when the helper is made.
The exit gate's defaults carry a unit too, so the gate needs its ``unit``.
A quantity of the wrong kind, such as an energy for a tolerance, or a unit outside W, kW, MW, Wh, kWh and MWh, is refused with an error naming the parameter;
units are case-sensitive, so that a megawatt is never read as a milliwatt.
A bare number is refused, since its unit would only be implied.
:func:`flexmeasures_client.units.to_unit` (also importable from ``flexmeasures_client.reaction``) does the conversion, with the client's own small table rather than a units library.

Several reacting devices
~~~~~~~~~~~~~~~~~~~~~~~~

The devices with reaction rules form the chain, in the order in which the flex-model lists them (see `applying the curves in series <https://flexmeasures.readthedocs.io/latest/concepts/reacting.html#applying-the-curves-in-series>`_ in the FlexMeasures documentation).
They react in series: instead of the whole deviation at the meter, each device is given a residual,
which is that deviation, plus how far the devices outside the chain deviate from their plans,
plus how far the devices before it in the chain deviate from theirs.
:func:`residuals` computes these from the plans and the realized powers of the devices that got reaction rules, whether or not their curve moves them in the slot.
A flexible device without ``react`` belongs in none of these, nor in the power subtracted from the meter: its plan is part of the reference already.
So the controller needs to know every device that set ``react``, and their order, which the flex-model it sent says.
Where ``react`` is set in a flex-model stored on the server instead, those devices are the sensors in the finished job's ``outputs`` (as ``wait_for_job`` returns it) whose schedule comes with a ``reaction`` array,
in the order of the stored flex-model.
A controller that cannot measure one of them, or knows no plan for it, cannot compute the deviation, and should follow the plan.

.. code-block:: python

    from flexmeasures_client.reaction import residuals

    given = residuals(
        deviation=-3.0,  # 3 kW more export than forecast
        chain=["battery", "charger"],  # the devices that react, in order
        # every device that got reaction rules, also the pv, which does not react this slot
        plans={"battery": 0.0, "charger": 4.4, "pv": -5.0},
        realized={"battery": 3.0, "charger": 4.4, "pv": -5.0},
    )
    # given == {"battery": -3.0, "charger": 0.0}: the battery took the whole deviation

Pass the setpoints last commanded as well, as ``setpoints={...}``: how far a device deviates beyond its setpoint, such as a curtailed PV that gets less sun than its setpoint allows,
or an EV that stops charging early, is then handed to every other device in the chain, also to those before it, as it is a deviation rather than that device's reaction.
The device itself reacts neither to its own deviation beyond its setpoint, which it cannot make up for, nor to the devices before it making up for it,
so a battery covering a PV's shortfall does not make the PV curtail against that cover.
Without them, a device's whole deviation from its plan counts as its reaction, which only the devices after it are handed.
Each device then evaluates its own rule with the residual it is given, in place of the deviation.
The server draws each device's curve for its place in the chain, so the next device is given the deviation minus what the first moved,
and its curve starts to move where the first device's curve stops.
So together the chain absorbs what would cross a kink or a site capacity, as far as their curves reach.
What the last device leaves, :func:`flexmeasures_client.reaction.unabsorbed`, is what goes to the exit gate [#live]_:
a deviation beyond the curve's end on its side of zero (counted from zero where the curve lies on the other side; all of it for a device that does not react), and how far the setpoint fell short of the curve's value, as when the mode policy holds the device in its mode; a flat stretch the curve lets pass is no band exit.
``examples/reaction_rules.py`` triggers a schedule with these fields and walks the day sample by sample through the local loop,
with the real pieces: the deviation at the meter goes through the smoother, the rule gives the setpoint, what the device could not absorb is the residual,
and the exit gate says when a retrigger is due, which the probe only marks (after ``--turnaround`` seconds the gate is told the plan arrived and the same rules continue).
It prints the setpoint per slot, every band exit with the energy past the band, and a summary with the counts;
it exits with status 2 when the server served no rules, so it doubles as a smoke test.
The loop's knobs are options with the classes' defaults, each with its unit, as in ``--dwell '21 s'`` or ``--tolerance '50 W'`` (``--window``, ``--median``, ``--dwell``, ``--min-energy``, ``--tolerance``),
and a recorded deviation replaces the scripted one with ``--deviation-csv`` (``--surprise-csv`` still works), a CSV with a header and the columns ``time`` (ISO 8601 with an offset)
and ``deviation`` (or ``surprise``; in ``--deviation-unit``, kW by default), walked in time order against the slot each sample falls in; samples outside the schedule are skipped and counted.
So a day's recording can be replayed against a real schedule with different knobs, to see how many exits and retriggers each setting gives.
Every retrigger is printed as it happens, with the reason the gate gave (``band exit``, ``drift``, ``drift in target window`` or ``drift before target``).
``--log PATH`` writes one CSV row per sample, flushed at once so the file can be watched while the probe runs:
the raw and the smoothed deviation, the slot start, the plan, whether the device reacts (1 or 0), the raw and the commanded setpoint, the residual,
whether it is outside the band, the exit gate's energy past the band, the drift, the operation mode, the event (``retrigger`` or ``plan arrived``), the reason and whether a request is in flight.
Powers are in kW and energies in kWh whatever the schedule's unit, as the column names say (``plan_kw``, ``drift_kwh``).
For a live test next to a recorder that appends to the CSV, ``--follow`` keeps reading it as it grows:
the rows present are walked, then every ``--poll`` seconds (1 by default) the rows appended since, until Ctrl-C or until the wall clock passes ``--until``,
after which the summary and the exit code are as usual.
Rows must come in time order: a row before the previous one is refused with a warning, and a last line without its newline waits for the next poll.
The schedule stays the one fetched at the start, unless ``--refetch`` is given, such as ``--refetch '15 min'``:
then a new schedule is triggered every so many minutes with the same window and flex-model,
since a scheduling job's schedule never changes, so fetching the first job again would bring nothing new;
it is used from the next sample on, and both gates are told the plan arrived;
a refetch that fails or comes back without rules leaves the current schedule in use.

Groups of devices
~~~~~~~~~~~~~~~~~

Some devices share a capacity of their own, below the site's, such as a battery and solar panels behind one hybrid inverter.
A device's rule then also says which groups it belongs to, and how far each group's flow may deviate from its plan,
and the controller keeps every group within that while it moves its devices along their curves (see `groups of devices <https://flexmeasures.readthedocs.io/latest/concepts/reacting.html#groups-of-devices>`_ in the FlexMeasures documentation).
The client reads them from the rule's ``groups``, as :class:`flexmeasures_client.reaction.GroupLimit`:
each with its ``group`` (as referenced in the flex-model), its ``members`` (sensor references), its ``reference`` (the group's planned flow),
its ``range`` (how far that flow may deviate from it, a ``null`` side being unlimited) and, for a group whose limit is breach-priced, its ``curve``.
:func:`flexmeasures_client.reaction.group_bounds` gives the setpoints that keep each of the device's groups within its range, given what the other members do;
for a group with a curve, that range is widened as far as the curve goes at the deviation (:meth:`flexmeasures_client.reaction.GroupLimit.room`),
and :func:`flexmeasures_client.reaction.cap_to_bounds` caps a setpoint to them without landing in a hole.
The groups are experimental on the server: their design may still change.

A member may count towards a group for a share of its power only, such as a three-phase battery on one phase of a connection.
The server then serves that ``share`` with the member, as in ``{"sensor": 1, "share": 0.3333333333333333}`` (see `devices in several groups <https://github.com/FlexMeasures/flexmeasures/pull/3103>`_),
and the client keeps it in :attr:`GroupLimit.shares <flexmeasures_client.reaction.GroupLimit.shares>`; a member without a ``share`` counts in full.
:func:`~flexmeasures_client.reaction.group_bounds` counts what the other members do for their shares, and divides the room that is left by the device's own share:
with 2 kW left on a phase, a balanced three-phase battery may charge 6 kW more, and a single-phase charger 2 kW more.
Give it the departures in each device's own power, not multiplied by a share.
The server recognises clients before v0.12.0, which ignore shares, by the version that the client sends along.
It gives them a flat curve and no groups for a device in a group with shares, so that the device keeps to its schedule.
Development versions and pre-releases of v0.12.0 count as older too.

Phases of a connection
~~~~~~~~~~~~~~~~~~~~~~

The curves respond to the site's total power, so they do not notice when a single phase is overloaded:
an oven that switches on at L2, and is covered by a three-phase battery, leaves the total on plan and L2 with two thirds of the oven's load.
:func:`flexmeasures_client.reaction.phase_bounds` bounds a device's setpoint by the flow measured on each phase of the connection.
It needs no reaction rule and no plan, only the limits, the measurements and the device's share on each phase,
so it also covers loads that FlexMeasures does not know about, and keeps working when the schedule is outdated.

.. warning::

    This replaces neither a fuse nor hardware load balancing.
    It acts only as fast as the controller measures, commands and gets a response, and not at all when the controller is down.
    Keep the installation's own protection in place.

Walk the devices in the order in which they react, cap the setpoint of each after its curve,
and count its move with :func:`flexmeasures_client.reaction.phase_flows_after` before going to the next:

.. code-block:: python

    from flexmeasures_client.reaction import (
        cap_to_bounds,
        phase_bounds,
        phase_flows_after,
    )

    # All in kW, consumption positive.
    # A pair, such as (-3.7, 5.75), sets the lowest and highest flow where export and import differ.
    limits = {"L1": 5.75, "L2": 5.75, "L3": 5.75}
    # The oven is on, the battery covers it, and the car charges: L2 is 0.43 kW over its limit.
    measured = {"L1": -1.0, "L2": 6.18, "L3": -1.0}
    power = {"battery": -3.0, "car": 3.68}
    shares = {"battery": {"L1": 1 / 3, "L2": 1 / 3, "L3": 1 / 3}, "car": {"L2": 1}}
    # Every power the device can run at, including off.
    bands = {"battery": [(-3.6, 3.6)], "car": [(0, 0), (1.38, 7.36)]}
    # What the curve of each device asks for (or its plan, for a device that does not react).
    wanted = {"battery": -3.0, "car": 3.68}

    setpoints = {}
    flows = measured
    for device in ["battery", "car"]:
        low, high = phase_bounds(limits, flows, power[device], shares[device])
        if low <= high:
            setpoint = cap_to_bounds(wanted[device], low, high, bands[device])
        else:  # the phases conflict: see below
            setpoint = cap_to_bounds(power[device], high, low, bands[device])
        flows = phase_flows_after(flows, setpoint - power[device], shares[device])
        setpoints[device] = setpoint
    # The battery goes to its limit of -3.6 kW, which takes 0.2 kW off L2, and the car gives up the other 0.23 kW.

The device that comes first gives way first, and also gets the room there is first.
Relieving 1 kW on a phase takes 1 kW from a device on that phase alone, but 3 kW from a balanced three-phase device.

What to give it:

- **The device's full range.** The band given to :func:`~flexmeasures_client.reaction.cap_to_bounds` should hold every power the device can run at, including off.
  With only the rule's ``band``, which is what its curve reaches in the slot, a device whose curve is flat would never give way.
- **Shares per phase of the connection.** Installers rotate the phases between chargers, so the L1 of a device is often not the L1 of the connection.
  With the device's own phase names, the guard relieves the wrong phase.
- **Amperes, if you can.** A fuse limits current, and 5.75 kW equals 25 A only at 230 V and without reactive power.
  The functions work in either, as long as limits and measured flows share a unit.
  A share is how much the phase's flow changes for each unit of setpoint:
  1/3 per phase for a balanced three-phase device in kilowatts, but 1 per phase for a charger whose setpoint is in amperes per phase.
  Many meters report current without a sign: make it negative where the phase exports.
  With power measurements only, or with currents that are out of phase with each other, set the limits lower to leave a margin.
- **Measurements from the same moment.** The device's power is part of the flow measured on its phases.
  If the device has moved between the two measurements, that move counts twice, or not at all.
  Give what the device runs at, not its setpoint: a device that has yet to respond then gets the same bounds as before.

**When phases conflict**, ``low`` is above ``high``: one phase needs the device to go down, another needs it to go up, and no setpoint of this device solves both.
This happens when one phase is over its import limit and another is at or near its export limit, for a device that is on both.
Check for it, as in the example, because :func:`~flexmeasures_client.reaction.cap_to_bounds` does not: it would follow ``high`` and leave the exporting phase to be overloaded further.
Capping the device's present power to the bounds the other way around relieves one phase as far as the other has room,
and keeps the device where it is when both are over their limits already.
If that lands in a hole of the band, as with a charger below its minimum power, the device goes to an edge of the hole instead.
That can take the other phase over its limit, but for a balanced device never by more than the worst overload there was.
Devices on fewer phases, later in the walk, can then solve the rest.
If a phase is still over its limit after the last device (check ``flows``), this walk cannot solve it: raise an alarm.
The same check and answer apply after combining the bounds with those of :func:`~flexmeasures_client.reaction.group_bounds` (the highest ``low`` and the lowest ``high``).

The functions keep no state, and leave the following to the controller:

- **Timing.** Cap at once, but release slowly: raise a setpoint again only once the room has been there for a while, and in steps, so that devices do not switch back and forth.
  Set the limits somewhat below the real ones, as a margin for what happens between two measurements.
- **Minimum power.** Where a charger's minimum does not fit, :func:`~flexmeasures_client.reaction.cap_to_bounds` stops it, provided that off, ``(0, 0)``, is in the band.
  Without it, the charger stays at its minimum and the phase stays overloaded. Keep a charger that was stopped off for some minutes.
- **Asking for a new plan.** Give :func:`~flexmeasures_client.reaction.unabsorbed` the setpoint from before the guard's cap, unlike a cap for what the device can do now [#live]_.
  The server does not know what the guard holds back, so a new plan would ask for the same again, and the exit gate would keep requesting plans.
  The drift gate, which is given the realized power, still notices the energy that the device misses.
- **Missing or stale measurements.** A missing or NaN flow on one of the device's phases raises a ``ValueError``, but the functions cannot see how old a number is, so check that first.
  For a short gap, do not let the device move to a higher consumption or production than it had.
  If it lasts, fall back to a setpoint that is safe without measurements:
  take ``high`` from :func:`~flexmeasures_client.reaction.phase_bounds` with a ``power`` of 0 and the highest flow to be expected from everything else on each phase as ``measured``,
  and ``low`` with the lowest flow to be expected. If you cannot tell what to expect, stop the device.
  With several devices, everything else includes the other devices at their highest and lowest power.
- **Shares that change.** A charger may choose its number of phases itself, so take its shares from what it reports, or from a measurement, each time.
  Leave out phases with only a trace of the device's power: a tiny share asks for a huge move.
- **Devices that set their own power**, such as an inverter in a self-consumption mode, do not follow a setpoint.
  Leave such a device out of the walk, as its flow is in the measurements already, and limit other devices or change its mode.
  Likewise, count a move of 0 for a device that turns out not to follow its setpoint, or the devices after it count on relief that never comes.

A day after net metering ends
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Until the end of 2026, Dutch households net exported energy against imported energy (net metering),
so a kilowatt-hour is worth the same whichever way it crosses the meter and a schedule that is a little off costs nothing.
From 2027 an exported kilowatt-hour earns the feed-in price, far below the import price and negative in some hours.
A schedule is then only as good as the forecast it was built on, and a household's forecast is wrong within minutes.

``examples/reaction_rules_saldering.py`` simulates one such day for a bidirectional charger, offline:
a forecast of everything behind the meter, the actual with a cloud, a sunny spell and the oven,
the plan a scheduler would make under the forecast, and the reaction rules that would come with it.
The rules are evaluated with ``flexmeasures_client.reaction.react``.
It needs matplotlib for the pictures (``uv sync --group examples``); the numbers print without it.

.. image:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/flexmeasures-client/reaction-rules-day.png
    :alt: Four rows over one day: the house against its forecast, the net power at the connection with a plain schedule and with reaction rules, the charger's plan and setpoint, and the charger's curve at three moments.
    :width: 100%

Following the plan blindly, the charger keeps charging at the planned rate through the cloud, so the house imports,
and keeps the planned rate through the sunny spell, so the surplus is exported at a negative price;
in the evening it discharges as planned while the oven pushes the house into the peak price.
With reaction rules the charger charges less during the cloud, more during the sunny spell and discharges harder during the oven,
along its curve, and the connection stays where the plan put it.
The bottom row shows the curve served for each of these three moments, and where the charger is on it.

.. image:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/flexmeasures-client/reaction-rules-cost.png
    :alt: Four bars with the cost of the same day: under net metering, the plan as expected, a plain schedule after net metering, and reaction rules after net metering.
    :width: 100%

The plain schedule costs about a euro more on this day than the planner expected; reaction rules save 0.87 EUR of that and bring the day back to within a few cents of what it cost under net metering,
though still 0.40 EUR above what the planner expected.

Past the curve's end, second by second
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A rule can only absorb as far as its curve reaches. When more is left over for long enough, the controller asks for a new plan,
and ``examples/reaction_rules_retrigger.py`` shows how, at the meter's sampling rate.
The car must keep energy for the morning, so it can discharge only 1.5 kW more than planned.
First the kettle adds 3 kW for two minutes: the rule takes the charger to the end of its curve at once and 1.5 kW are left over,
but two minutes of that is 50 Wh, a few cents, and not worth a scheduling run, so nothing fires.
Then the oven adds 4.5 kW and stays: 3 kW are left over, and after the gate's dwell and 100 Wh past the band one retrigger fires with fresh meter data.
Nothing else fires while the request is in flight, even when the oven's element cycles off for a moment,
and the new plan arrives half a minute later with a curve that reaches further and a plan that closes the residual.

.. image:: https://raw.githubusercontent.com/FlexMeasures/screenshots/main/flexmeasures-client/reaction-rules-retrigger.png
    :alt: Five panels: over seven minutes, the surprise with a kettle and an oven, the charger held at the end of its curve until a new plan comes with a curve that reaches further, the residual, and the energy past the curve's end with the threshold at which the retrigger fires; and the installed and the new curve.
    :width: 100%

The gate is :class:`flexmeasures_client.reaction.ExitGate`, a stateful piece next to the pure functions:
it is fed every sample's residual and says when a retrigger is due, needing both a dwell (the slowest commanded device's settle time plus one sample,
so a residual only counts once every device has had the chance to land) and a minimum energy past the band;
after ``request_sent()`` nothing fires until ``plan_arrived()``.
Its thresholds are parameters of the gate, not settings of the client, because the controller that runs the loop owns them
and measures the settle times they rest on.
The gate sees what the rule and the mode policy left over: a deviation the device will not follow into another mode shows up here as a residual.
Next to the gate, :class:`flexmeasures_client.reaction.Smoother` takes the noise out of the per-sample deviation before it reaches the rule:
a median over a few samples kills one-second spikes and a mean over a window of a few seconds takes out the jitter of a meter and a charger polled at different moments,
at the price of about half a window of lag. Smooth the deviation and feed the smoothed residual to the gate; never smooth the controller's own load balancing, which these rules do not replace. The timings in the picture are placeholders, except the scheduling round trip,
which takes 20 to 30 seconds in practice.

.. _refresh_forecasts:

Fresh forecasts before a trigger
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A new plan made from the same forecasts is the same plan: the reference of a slot is what the forecasts of the inflexible sensors said.
So a retrigger helps most when those forecasts take the latest measurements into account.
Post the latest measurements of the inflexible sensors, then let :meth:`~flexmeasures_client.client.FlexMeasuresClient.refresh_forecasts` forecast them afresh,
and trigger the schedule:

.. code-block:: python

    outcomes = await client.refresh_forecasts([586, 587, 588], horizon="PT2H")
    schedule = await client.trigger_and_get_schedule(...)

The forecasts are recorded as usual, so the plan stays traceable to them.
:meth:`~flexmeasures_client.client.FlexMeasuresClient.refresh_forecasts` is experimental: FlexMeasures may come to refresh the forecasts itself when a schedule is triggered, so it may still change in a minor release, without a deprecation period.
The refresh never holds the schedule back for long and never fails it. A server limits triggers per account, schedules and forecasts together
(FlexMeasures: 10 per 5 minutes by default), so the client counts the triggers it made and skips a forecast that would use the last one, which is left for the schedule
(set ``budget`` to the server's trigger limit), as it skips one the server refuses for its limit; one that fails or takes longer than ``timeout`` is reported per sensor.
Leave out sensors whose measurements follow their own forecast, such as a simulated panel, since that would feed the forecast back into itself.
On a staging server, re-running the forecaster with the last 15 minutes of measurements cut the error of the next 30 minutes of a house's load by about a third.

Retriggering after absorbing
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The exit gate only sees what went past the band; what a device absorbs inside its band never reaches it.
Yet absorbing moves the device's state of charge away from the plan, and nothing in the rules gives it back:
what the device absorbs is what would cross a kink, which tends to lie on one side, so the drift even accumulates in one direction.
A deviation on a flat stretch of the curve is not absorbed, so it causes no drift and no retrigger.
The rule is therefore: a controller that follows the rules retriggers after absorbing,
once the state of charge has drifted by a set amount from the plan, and in any case before a target.

That is :class:`flexmeasures_client.reaction.DriftGate`, a separate gate because it answers a different question:
the exit gate asks whether the rule could not cope, the drift gate whether the device has left its plan.
It integrates realised minus planned power (in its ``unit``, kW without one) since the last plan into a drift in kWh,
and fires once the drift reaches ``threshold`` in either direction,
or, given a ``lead``, when one of its ``targets`` is that close and the drift reaches ``min_drift_before_target``, at most once per target.
Choose the threshold relative to the room the device has left before its next target; 500 Wh is a first default.
A target is a moment or a window, given as a ``(start, end)`` pair, for a target that may fall due any time within it, such as a departure between 07:00 and 08:00;
a moment is stored as a window of one moment.
The lead counts towards the window's start, and a window is past only after its end, so a window that has started still fires once on some drift.
While a sample lies inside a target window, ``threshold_in_window`` (in kWh) replaces ``threshold`` when it is set,
since a device that may be asked to deliver at any moment has less room to drift.
It shares the exit gate's protocol: ``observe(when, realized, planned)`` per sample, ``request_sent()``,
and ``plan_arrived()``, which resets the drift, because the new plan starts from the measured state of charge.
Keep one request in flight for both gates, whichever fires first, and tell both when it goes out and when the plan arrives.
Each gate records why it fired in ``reason``, until ``plan_arrived()`` clears it:
``"band exit"`` for the exit gate, and ``"drift"``, ``"drift in target window"`` or ``"drift before target"`` for the drift gate.
The exit gate also tells how long the current excursion has lasted, as ``outside_for``.

.. code-block:: python

    from datetime import timedelta

    from flexmeasures_client.reaction import DriftGate

    drift_gate = DriftGate(
        threshold="500 Wh",
        lead=timedelta(minutes=30),
        targets=[(earliest_departure, latest_departure)],
        threshold_in_window="100 Wh",
        unit="kW",  # the unit of the powers fed to observe
    )

    # Per sample, in the schedule's unit (here kW), next to the exit gate:
    if exit_gate.observe(now, residual) or drift_gate.observe(now, setpoint, p):
        exit_gate.request_sent()
        drift_gate.request_sent()
        ...  # request a new schedule; when it arrives, call plan_arrived() on both gates

The probe ``examples/reaction_rules.py`` feeds it the commanded setpoint against the plan, with the knobs ``--drift``, ``--drift-lead``, ``--target-at``,
``--target-window START/END`` (two ISO 8601 moments with offsets) and ``--drift-in-window``.

Waiting, legacy polling, and errors
-----------------------------------

On FlexMeasures v0.33.0 and newer, ``trigger_and_get_schedule`` waits through
``GET /jobs/<uuid>`` once, then retrieves the requested sensor result or
results. Its job wait is controlled by the following client defaults:

- ``job_polling_interval`` (default 2 s) — delay before a repeated status check
- ``job_polling_max_interval`` (default 30 s) — maximum delay between checks
- ``job_polling_timeout`` (default 600 s) — total job wait budget

Set these defaults when constructing the client. The convenience method's
``polling_interval``, ``max_polling_interval``, and ``timeout`` arguments can
override them for one schedule:

.. code-block:: python

    client = FlexMeasuresClient(
        ...,
        job_polling_interval=5.0,
        job_polling_timeout=1800.0,
    )

    schedule = await client.trigger_and_get_schedule(
        sensor_id=8,
        start="2026-09-05T08:00:00+02:00",
        duration="PT12H",
        max_polling_interval=60.0,
    )

``get_schedule`` still polls the sensor result endpoint when called directly,
and ``trigger_and_get_schedule`` retains that behaviour for servers older than
v0.33.0. This legacy polling uses the client's general HTTP request settings.
Those settings also apply to authentication, API discovery, asset and sensor
operations, data transfer, trigger calls, result retrieval, and each individual
job-status lookup:

- ``request_timeout`` (default 40 s) — timeout for one HTTP attempt
- ``request_retry_interval`` (default 10 s) — initial wait between attempts
- ``request_retry_timeout`` (default 200 s) — total request/retry budget
- ``max_request_attempts`` (default 10) — maximum attempts in that loop

They do not control the cadence or total lifetime of a background-job wait;
the ``job_polling_*`` settings above do that.

Override them when constructing the client:

.. code-block:: python

    client = FlexMeasuresClient(
        ...,
        request_retry_interval=5.0,
        request_retry_timeout=300.0,
        max_request_attempts=12,
    )

With the jobs API, a job that ends as ``FAILED``, ``STOPPED``, or ``CANCELED``
raises :class:`JobFailedError`; exceeding the job wait budget raises
:class:`JobTimeoutError`. A trigger rejected before a job is queued raises
``ValueError``. Direct and legacy result polling can raise ``ValueError`` or
``ConnectionError``.

Schedule, forecast and report triggers share the server's computation rate
limit.  A server running simulations should use ``FLEXMEASURES_MODE = "play"``;
production deployments can configure the server-wide limit or assign the
account an appropriate plan.

.. rubric:: Footnotes

.. [#live] A band says what a device may do over the slot, as its flex-model allows; it cannot say what the device can do right now.
   A car whose onboard charger takes at most 3.7 kW, on a 7.4 kW charger, is one example; a full car, or a battery at its lowest state of charge, are others.
   So clip the setpoint to what the device can do now, command that, and pass it to ``unabsorbed``,
   so that what the device cannot take reaches the exit gate:

   .. code-block:: python

       from flexmeasures_client.reaction import ReactionRule, unabsorbed

       # A charger planned at 2 kW, idle or charging 1.4 to 7.4 kW, absorbing extra sun one to one.
       rule = ReactionRule(reference=0.0, curve=[(-5.4, 7.4), (0.6, 1.4), (0.6, 0.0)])
       asked = rule.react_to(p=2.0, residual=-3.0)  # 3 kW of extra sun: 5.0
       unabsorbed(rule, p=2.0, residual=-3.0, setpoint=asked)  # 0.0: the gate is told the car took it all
       setpoint = min(asked, 3.7)  # the car takes no more than 3.7 kW
       unabsorbed(rule, p=2.0, residual=-3.0, setpoint=setpoint)  # -1.3: 1.3 kW of export the plan did not foresee

   The deviation subtracts the charger's measured power, so it stays at -3 kW for as long as the extra sun lasts;
   without the clip, the gate would never fire, and the site would export 1.3 kW more than planned until something else asked for a new plan.
   In a chain, :func:`residuals` hands the car's shortfall to the devices after it whether or not the setpoint was clipped, as a deviation from its plan.

   Few devices state what they can do now.
   It can be learnt from a shortfall instead: a device that realizes less than it was commanded, towards zero, can do no more than what it realizes,
   so clip the setpoint to the realized power before taking its shortfall.
   That works only once the device has been asked for more than it can do, so the first sample after a change still passes the full setpoint.
   While a device falls short, there is also little use in commanding it further in the same direction:
   a PV under a cloud is not asked to produce more, nor a car to charge harder, than it was commanded already.
