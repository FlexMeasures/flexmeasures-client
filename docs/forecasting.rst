.. _forecasting:

Forecasting
===========

The FlexMeasures Client supports the forecasting API endpoints introduced in
FlexMeasures v0.31.0:

- ``POST /sensors/<id>/forecasts/trigger`` — queue a forecasting job
- ``GET  /jobs/<uuid>``                    — inspect the job (v0.33.0+)
- ``GET  /sensors/<id>/forecasts/<uuid>``  — retrieve the result

These are exposed through three client methods:

- :meth:`trigger_forecast` — trigger and return the job UUID
- :meth:`get_forecast` — retrieve results, with legacy result polling when needed
- :meth:`trigger_and_get_forecast` — trigger, wait, and retrieve

To refresh the forecasts a schedule rests on just before triggering it, use
:meth:`refresh_forecasts` (see :ref:`refresh_forecasts_short` below).

.. note::

    Forecasting requires a FlexMeasures server of version **0.31.0** or above.
    The generic job status endpoint is available from **v0.33.0**.


Basic example
-------------

Forecast the next 24 hours for a sensor, using server-side defaults for the
training window:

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

        forecast = await client.trigger_and_get_forecast(
            sensor_id=1,
            duration="PT24H",
        )
        print(forecast)
        # e.g. {"values": [1.2, 1.5, 1.8, ...], "start": "...", "duration": "PT24H", "unit": "kW"}

        await client.close()

    asyncio.run(main())


Specifying a forecast window
-----------------------------

Use ``start`` and ``end`` (or ``start`` and ``duration``) to define the exact
period to forecast:

.. code-block:: python

    forecast = await client.trigger_and_get_forecast(
        sensor_id=1,
        start="2025-01-15T00:00:00+01:00",
        end="2025-01-17T00:00:00+01:00",
    )


Controlling the training window
---------------------------------

Pass training parameters inside a nested structure via the ``train_start``,
``train_period``, and ``retrain_frequency`` keyword arguments:

.. code-block:: python

    forecast = await client.trigger_and_get_forecast(
        sensor_id=1,
        start="2025-01-15T00:00:00+01:00",
        duration="PT48H",
        # Training configuration
        train_start="2025-01-01T00:00:00+01:00",  # historical data start
        train_period="P14D",                        # use 14 days of history
        retrain_frequency="PT24H",                  # retrain every 24 h
    )


Using regressors
----------------

You can improve forecast accuracy by supplying regressor sensor IDs:

.. code-block:: python

    forecast = await client.trigger_and_get_forecast(
        sensor_id=1,
        duration="PT24H",
        # Sensors whose *forecasts* matter (e.g. weather forecasts)
        future_regressors=[10, 11],
        # Sensors whose *measurements* matter (e.g. price history)
        past_regressors=[20],
    )


Step-by-step usage
-------------------

Trigger and retrieve separately to handle the job UUID yourself:

.. code-block:: python

    # Step 1 – enqueue the forecasting job
    forecast_id = await client.trigger_forecast(
        sensor_id=1,
        start="2025-01-15T00:00:00+01:00",
        end="2025-01-17T00:00:00+01:00",
    )
    print(f"Job queued: {forecast_id}")

    # Step 2 – wait for the job itself to finish (FlexMeasures v0.33.0+)
    await client.wait_for_job(forecast_id)

    # Step 3 – retrieve the forecast values
    forecast = await client.get_forecast(
        sensor_id=1,
        forecast_id=forecast_id,
    )
    print(forecast)


.. _refresh_forecasts_short:

Refreshing forecasts before a schedule
--------------------------------------

A schedule rests on the forecasts recorded for its inflexible sensors, such as a house's load.
``refresh_forecasts`` forecasts a list of sensors afresh from now and waits until the forecasts are recorded,
so that a schedule triggered next takes the latest measurements into account.
It is experimental: FlexMeasures may come to refresh the forecasts itself when a schedule is triggered, so it may still change in a minor release, without a deprecation period.
For example:

.. code-block:: python

    await client.post_sensor_data(...)  # the latest measurements first
    outcomes = await client.refresh_forecasts([586, 587, 588], horizon="PT2H")
    schedule = await client.trigger_and_get_schedule(...)

It returns, per sensor, ``"refreshed"``, ``"skipped: budget"``, ``"skipped: server limit"``,
``"failed: <reason>"`` or ``"timed out"``, and never raises for a forecast that did not work out,
so trigger the schedule afterwards in any case.

A server limits the triggers of an account, schedules and forecasts together (FlexMeasures: 10 per 5 minutes by default).
The client counts the triggers it made itself within ``budget_period`` and always keeps one of ``budget`` for the schedule that follows.
Triggers made by other clients or processes on the same account are not counted, so lower ``budget`` to leave room for them.
``timeout`` (default 60 s) bounds the whole refresh, triggers and waits together.
Leave out sensors whose measurements follow their own forecast, which would feed the forecast back into itself.
See :ref:`refresh_forecasts` in the scheduling guide for why a retrigger needs fresh forecasts.


Waiting and legacy polling
--------------------------

On FlexMeasures v0.33.0 and newer, ``trigger_and_get_forecast`` waits through
``GET /jobs/<uuid>`` and fetches the forecast values only after the job has
finished. Its job wait uses exponential backoff and the following client
defaults:

- ``job_polling_interval`` (default 2 s) — delay before a repeated status check
- ``job_polling_max_interval`` (default 30 s) — maximum delay between checks
- ``job_polling_timeout`` (default 600 s) — total job wait budget

Set these defaults when constructing the client. The convenience method's
``polling_interval``, ``max_polling_interval``, and ``timeout`` arguments can
override them for one forecast:

For example:

.. code-block:: python

    client = FlexMeasuresClient(
        ...,
        job_polling_interval=5.0,
        job_polling_timeout=1800.0,
    )

    forecast = await client.trigger_and_get_forecast(
        sensor_id=1,
        duration="PT24H",
        max_polling_interval=60.0,
    )

``get_forecast`` still polls the result endpoint when it is called directly,
and ``trigger_and_get_forecast`` retains that behaviour for servers older than
v0.33.0. This legacy polling uses the client's general HTTP request settings.
Those settings also apply to authentication, API discovery, asset and sensor
operations, data transfer, trigger calls, result retrieval, and each individual
job-status lookup:

- ``request_timeout`` (default 40 s) — timeout for one HTTP attempt
- ``request_retry_interval`` (default 10 s) — initial wait between retries
- ``request_retry_timeout`` (default 200 s) — total request/retry budget
- ``max_request_attempts`` (default 10) — maximum attempts in that loop

They do not control the cadence or total lifetime of a background-job wait;
the ``job_polling_*`` settings above do that.

Configure those settings at client construction time:

.. code-block:: python

    client = FlexMeasuresClient(
        ...,
        request_retry_interval=5.0,  # retry after 5 seconds
        request_retry_timeout=300.0,  # allow retries for up to 5 minutes
    )
