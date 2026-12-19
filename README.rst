.. raw:: html

   <p align="center">
     <picture>
       <source media="(prefers-color-scheme: dark)" srcset="https://github.com/FlexMeasures/screenshots/blob/main/logo/flexmeasures-horizontal-dark.svg?raw=true">
       <source media="(prefers-color-scheme: light)" srcset="https://github.com/FlexMeasures/screenshots/blob/main/logo/flexmeasures-horizontal-color.svg?raw=true">
       <img alt="FlexMeasures Logo" src="https://github.com/FlexMeasures/screenshots/blob/main/logo/flexmeasures-horizontal-color.svg?raw=true">
     </picture>
   </p>

.. image:: https://img.shields.io/github/license/FlexMeasures/flexmeasures-client?color=blue
    :alt: License
    :target: https://github.com/FlexMeasures/flexmeasures-client/blob/main/LICENSE
.. image:: https://github.com/FlexMeasures/flexmeasures-client/actions/workflows/ci.yml/badge.svg
    :alt: Tests
    :target: https://github.com/FlexMeasures/flexmeasures-client/actions/workflows/ci.yml
.. image:: https://img.shields.io/pypi/v/flexmeasures-client.svg
    :alt: PyPI Version
    :target: https://pypi.python.org/pypi/flexmeasures-client
.. image:: https://img.shields.io/badge/python-3.10+-blue.svg
    :alt: Python 3.10+
    :target: https://www.python.org/downloads/
.. image:: https://img.shields.io/badge/code%20style-black-000000.svg
    :alt: Code style: black
    :target: https://github.com/psf/black
.. image:: https://coveralls.io/repos/github/FlexMeasures/flexmeasures-client/badge.svg
    :alt: Coverage
    :target: https://coveralls.io/github/FlexMeasures/flexmeasures-client

|

===================
FlexMeasures Client
===================


The FlexMeasures Client provides a Python package to connect to a `FlexMeasures <https://github.com/FlexMeasures/flexmeasures>`_ server to manage flexible assets.

The Flexmeasures Client package provides functionality for authentication, asset and sensor management, posting sensor data, and triggering and retrieving schedules from a FlexMeasures instance through the API.

*As the Flexmeasures Client is still in active development and on version 0.x it should be considered in beta.*


Installation
===============


We use `uv <https://docs.astral.sh/uv/>`_ to manage dependencies. First, `install uv <https://docs.astral.sh/uv/getting-started/installation/>`_.

Then add it to your project:

.. code-block:: bash

    uv add flexmeasures-client

The FlexMeasures Client can also run as an `S2 CEM <https://docs.s2standard.org/docs/concepts/common-concepts/>`_. To enable S2 features, you need to install extra requirements:

.. code-block:: bash

    uv add flexmeasures-client[s2]


Initialization and authentication
==================================

To get started with the FlexMeasures Client, first an account needs to be registered with a FlexMeasures instance.
To create a local instance of FlexMeasures, follow the `FlexMeasures documentation <https://flexmeasures.readthedocs.io/latest/index.html>`_.
Registering to a hosted FlexMeasures instance instead can be done through `Seita BV <https://seita.nl/>`_.

For an interactive session, create a client without credentials.
On the first request that needs authentication, it prompts for an email address and a password (without echoing the password):

.. code-block:: python

    from flexmeasures_client import FlexMeasuresClient

    client = FlexMeasuresClient(host="ems.seita.energy", ssl=True)
    # Use the client, then close its HTTP session:
    # await client.get_assets()
    # await client.close()

The prompt blocks the event loop while waiting for input,
so supply credentials or a refresh token (see below) in applications that need other async work to continue during authentication.

You can instead pass ``email`` and ``password`` to the constructor, including
for unattended programs:

.. code-block:: python

    client = FlexMeasuresClient(
        host="ems.seita.energy", ssl=True, email=email, password=password,
    )

``host="localhost:5000", ssl=False`` connects to a local development server.

With an existing refresh token, you can authenticate without a password:

.. code-block:: python

    client = FlexMeasuresClient(
        host="ems.seita.energy", ssl=True, refresh_token=saved_token,
    )

See `Refresh tokens and secret storage`_ for how to save and reuse tokens.


Retrieving available info
==========================

Retrieve user and account:

.. code-block:: python

   user = await client.get_user()
   account = await client.get_account()

The data will be returned as a dictionary.

Retrieve available assets and sensors:

.. code-block:: python

    assets = await client.get_assets()
    sensors = await client.get_sensors()

The data will be returned as (lists of) dictionaries.

.. note:: For `get_assets()` as well as `get_sensors()`, you can use various parameters which the API endpoints also support.


Sending data
=================

Post a measurement from a sensor:

.. code-block:: python

    await client.post_sensor_data(
        sensor_id=1,
        start="2023-03-26T10:00+02:00",  # ISO datetime
        duration="PT6H",  # ISO duration
        values=[1, 2, 3, 4],  # list
        unit="kWh",
    )


Here is a small but complete FlexMeasures Client script, which simply updates the flex context of an asset:

.. code-block:: python

    import asyncio

    from flexmeasures_client import FlexMeasuresClient

    usr = "xxxxxxxxxxxxxxxx"
    pwd = "xxxxxxxxxxxxxxxx"
    asset_id = 1


    async def main():
        client = FlexMeasuresClient(email=usr, password=pwd)

        asset = await client.update_asset(
            asset_id=asset_id,
            updates={
                "flex_context": {
                    "site-consumption-capacity": "110 kW",
                    "relax-constraints": True
                }
            },
        )

        print(asset)

        await client.close()


    asyncio.run(main())


For a slightly larger self-contained script, see `this script for sending data <https://github.com/FlexMeasures/flexmeasures-client/blob/main/examples/send_data_to_asset.py>`_.
It sets up an asset and sensor (checking if they exist first), and then sends data to it using `post_sensor_data()`.


Scheduling
===========


With FlexMeasures a schedule can be requested to optimize at what time the flexible assets can be activated to optimize for price of energy or emissions.

The calculation of a schedule can take some time. On FlexMeasures v0.33.0 and
newer, the convenience method waits on the generic job-status endpoint before
retrieving the schedule values. It falls back to result-endpoint polling on
older servers.

Trigger and retrieve a schedule for multiple devices:

.. code-block:: python

    schedules = await client.trigger_and_get_schedule(
        asset_id=3,
        start="2026-09-05T08:00+02:00",
        duration="PT12H",  # ISO duration
        flex_context={
            "consumption-price": {"sensor": 7},
        },
        flex_model=[
            # Example flex-model for an electric truck at a regular Charge Point
            {
                "sensor": 8,
                "power-capacity": "22 kVA",
                "production-capacity": "0 kW",
                "soc-at-start": "50 kWh",
                "soc-max": "400 kWh",
                "soc-min": "20 kWh",
                "soc-targets": [
                    {"value": "100 kWh", "datetime": "2026-09-05T18:00+02:00"},
                ],
            },
            # Example flex-model for curtailable solar panels
            {
                "sensor": 9,
                "power-capacity": "20 kVA",
                "consumption-capacity": "0 kW",
                "production-capacity": {"sensor": 9},
            },
        ],
    )

For triggering and retrieving a schedule for a single device, simply limit the flex-model to list a single device.
Alternatively, use a single-device flex-model (no list) and move the device's power sensor ID out of the flex-model and use it as the sensor ID in the call to ``trigger_and_get_schedule`` (and leave out the asset ID).

.. code-block:: python

    schedule = await client.trigger_and_get_schedule(
        sensor_id=8,
        start="2026-09-05T08:00+02:00",
        duration="PT12H",  # ISO duration
        flex_context={
            "consumption-price": {"sensor": 7},
        },
        flex_model={
            "soc-at-start": "50 kWh",
            "soc-max": "400 kWh",
            "soc-min": "20 kWh",
            "soc-targets": [
                {"value": "100 kWh", "datetime": "2026-09-05T18:00+02:00"},
            ],
        },
    )

A FlexMeasures server (v1.2.0 or later) serves reaction rules with the schedule of each device that opts in with ``react``, as a ``reaction`` array with one rule per slot:
a reference and a response curve, see `reaction rules <https://flexmeasures.readthedocs.io/latest/concepts/reacting.html>`_ in the FlexMeasures documentation.
``flexmeasures_client.reaction`` parses the rules and evaluates them with a pure ``react`` function, see `the scheduling guide <https://github.com/FlexMeasures/flexmeasures-client/blob/main/docs/scheduling.rst>`_ and `this example script <https://github.com/FlexMeasures/flexmeasures-client/blob/main/examples/reaction_rules.py>`_.

The trigger and get schedule function can also be separated to trigger the schedule first and later retrieve the schedule using the ``schedule_uuid``.

Trigger a schedule:

.. code-block:: python

    schedule_uuid = await client.trigger_schedule(
        **kwargs,  # same kwargs as previous example
    )

The ``trigger_schedule`` method returns a ``schedule_uuid``.
On FlexMeasures v0.33.0 and newer, wait for the job once before retrieving one
or more sensor results:

.. code-block:: python

    await client.wait_for_job(schedule_uuid)

    schedule = await client.get_schedule(
        sensor_id=8,
        schedule_id=schedule_uuid,
        duration="PT45M",  # ISO duration
    )

For the complete scheduling API, including multi-device results, job timeouts,
and compatibility with older servers, see :doc:`scheduling`.


Forecasting
===========

Trigger a forecast for a sensor and wait for the result:

.. code-block:: python

    forecast = await client.trigger_and_get_forecast(
        sensor_id=1,
        duration="PT24H",  # ISO duration – how far ahead to forecast
    )
    # Returns e.g. {"values": [1.2, 1.5, ...], "start": "...", "duration": "PT24H", "unit": "kW"}

On FlexMeasures v0.33.0 and newer, the client polls the generic job endpoint
until the forecasting job is complete, then retrieves its values. For more
advanced options (training window, regressors, forecast frequency, etc.) see
:doc:`forecasting`.


.. _refresh-token-storage:

Refresh tokens and secret storage
=================================

By default the client requests a refresh token at login.
It exchanges that for a new access and refresh token when an API request receives a 401 or ``get_access_token()`` is called.
Where the server reports the access token's lifetime, the client also does so before a request once the access token is about to expire: when less than 10% of its lifetime, or a minute, is left (at most half its lifetime).
If that fails because the server cannot be reached, the client goes on using the access token until it is rejected.
If the refresh token is rejected, it logs in again: supplied credentials are used if available, otherwise it prompts for missing credentials.
A process without an interactive terminal must provide credentials or a valid refresh token.
Older servers continue to use password login.
If the user has reached the server's limit of refresh-token families, the client logs a warning and logs in without a refresh token.
That fallback needs credentials at hand: it reuses a supplied password, or prompts for one when the process has a terminal, and without either that login fails, so a process that holds only a refresh token cannot fall back this way and should store its token.

To reuse a token across runs, an application can use `keyring <https://keyring.readthedocs.io/en/latest/>`_ and a configured system keyring.
Install ``keyring`` separately.
This example identifies the secret by server and account, so each account has its own entry:

.. code-block:: python

    import keyring
    from flexmeasures_client import FlexMeasuresClient

    service = "flexmeasures:ems.seita.energy"
    account = "email@example.com"  # keyring entry name, not a password
    saved_token = keyring.get_password(service, account)

    def save_token(token):
        if token is None:
            keyring.delete_password(service, account)
        else:
            keyring.set_password(service, account, token)

    client = FlexMeasuresClient(
        host="ems.seita.energy", ssl=True, email=account,
        refresh_token=saved_token,
        refresh_token_callback=save_token,
    )
    # Use the client, then await client.close().

If the entry is missing or rejected, the client prompts for the account password and the callback saves the resulting refresh token.
The email can also be omitted when using a token; both credentials are then requested if login is needed.
The callback receives the new token.
When the server rejects the refresh token, the callback receives ``None``, so that it can remove the stored token, as ``delete_password`` does here.
The callback runs synchronously after every issuance, rotation or rejection, and must replace the previous token.
If it raises, the client logs an error and raises a ``RefreshTokenCallbackError`` from it, and the new token remains on ``client.refresh_token`` for recovery: the client goes on using it.
If it raises on ``None``, the client logs an error and goes on to log in.
Select a secure keyring backend appropriate to your environment.

A stored refresh token is as good as the password for that account: whoever can read the keyring entry can use the account, so it belongs in the system keyring, not in a file or a shared script.

Set ``use_refresh_tokens=False`` when constructing the client to disable refresh tokens and use password authentication.
The client itself keeps credentials in memory and does not write them to disk.
Protect refresh tokens, use TLS, and do not share a refresh token between client instances or processes: concurrent exchanges can invalidate the token family.
The client coordinates concurrent requests within one instance only.

A refresh request whose response is lost may already have rotated the token.
The client retries a timed-out refresh once, with the same refresh token: if the server had rotated it, it rejects the reuse, and the client logs in again.
If the retry times out as well, the client raises a ``ConnectionError``.
A refresh answered with HTTP 503 is retried after the wait in its ``Retry-After`` header; without that header, the client raises a ``ConnectionError``.


Development
==============

We use `uv <https://docs.astral.sh/uv/>`_ to manage dependencies. First, `install uv <https://docs.astral.sh/uv/getting-started/installation/>`_.

To install the package with all development and testing dependencies:

.. code-block:: bash

    uv sync --group dev --group test

Moreover, if you need to work on S2 features, you need to install extra dependencies:

.. code-block:: bash

    uv sync --extra s2 --group dev --group test

.. note::

   If you prefer shorter commands during interactive development, you can activate the virtual environment (``source .venv/bin/activate``, or ``.venv\Scripts\activate`` on Windows) or run commands directly with ``uv run <command>``.




.. _pyscaffold-notes:


Making Changes & Contributing
=============================

.. note: Read more details in CONTRIBUTING.rst

Install the project locally (creating a virtual environment automatically):

.. code-block:: bash

    uv sync


Running tests locally is crucial as well:

.. code-block:: bash

    uv run poe test

For S2 features:

.. code-block:: bash

    uv sync --extra s2 --group test
    uv run poe test-s2

This project uses `pre-commit`_, please make sure to install it before making any
changes:

.. code-block:: bash

    uv tool install pre-commit
    cd flexmeasures-client
    pre-commit install

It is a good idea to update the hooks to the latest version:

.. code-block:: bash

    pre-commit autoupdate

Don't forget to tell your contributors to also install and use pre-commit.

.. _pre-commit: https://pre-commit.com/


New releases on PyPI are made by adding a tag and pushing it:

.. code-block:: bash

    git tag -s -a vX.Y.Z -m "Short summary"
    git push --tags

(of course you need the permissions to do so).
A maintainer then approves the release to PyPI, after FlexMeasures' QA has run with it; see the Releases section of ``CONTRIBUTING.rst``.

See releases in GitHub Actions at https://github.com/FlexMeasures/flexmeasures-client/deployments/release


===================
HEMS tutorial
===================

The FlexMeasures Client comes with a tutorial for creating a Home Energy Management System (HEMS) `See the Usage docs <https://github.com/FlexMeasures/flexmeasures-client/blob/main/docs/HEMS.rst>`_.


===================
S2 CEM
===================

The FlexMeasures Client can also be run as a local S2 Customer Energy Manager (CEM) using WebSocket communication. `See here for the docs <https://github.com/FlexMeasures/flexmeasures-client/blob/main/docs/CEM.rst>`_, which includes a docker-compose stack.
