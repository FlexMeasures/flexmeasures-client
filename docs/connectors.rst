.. _connectors:

Connector daemons
=================

A connector which holds connections to devices or to a broker runs as its own long-lived process or container,
such as ``flexmeasures-matter serve``, next to the devices.
It talks to FlexMeasures over its API only, with :class:`flexmeasures_client.FlexMeasuresClient`,
so the box it runs on needs this client but no FlexMeasures server.
``flexmeasures_client.connectors.daemon`` holds what every such daemon needs, whatever the protocol, using the standard library only:

- ``load_daemon_settings`` reads the daemon's settings from a config mapping under the connector's prefix (``MATTER_PORT`` for the ``port`` setting of a daemon named ``matter``), with command line options taking precedence;
- ``redacted_settings`` replaces every credential (a setting whose key contains ``password``, ``token``, ``secret``, ``key`` or ``code``, among others) with ``***``, also in nested settings and in URLs; ``ConnectorDaemon`` logs its settings through it at start-up, so log yours through it too;
- ``ShutdownSignal`` is a stop event which SIGTERM and SIGINT set, so that the daemon's loop ends cleanly, with an asyncio counterpart;
- ``Backoff``, ``retry_with_backoff`` and ``retry_with_backoff_async`` reconnect with exponentially growing delays, up to a cap and with jitter, until the daemon is told to stop;
- ``HealthFile`` is a small JSON file which the daemon beats and which a health check reads, such as a Docker ``HEALTHCHECK`` or a ``status`` command;
- ``ConnectorDaemon`` ties these together: it runs your ``serve`` method (or ``serve_async`` for a daemon built on asyncio), installs the signal handlers, beats the health file and removes it when the daemon stopped on purpose.
  The health file says ``starting`` until the first heartbeat (``heartbeat_interval``, 30 seconds by default), so give a Docker ``HEALTHCHECK`` a ``--start-period`` at least that long. A daemon built on asyncio beats from its event loop, so its health file goes stale when the loop hangs; a blocking ``serve`` gets a heartbeat thread, which shows only that the process lives. A blocking ``serve`` that wants a hang in its own loop to show calls ``beat`` from that loop and sets ``heartbeat_interval`` to None.

The daemon's ``app`` is anything with a ``config`` mapping.
A Flask app qualifies, so a connector can offer its commands both as a FlexMeasures plugin (``flexmeasures matter serve``) and standalone;
when the app has an ``app_context``, the daemon runs within it, and its ``instance_path`` is where the health file goes by default.

.. code-block:: python

    from flexmeasures_client.connectors.daemon import ConnectorDaemon

    class MatterDaemon(ConnectorDaemon):
        name = "matter"
        settings_defaults = {"server_url": "ws://127.0.0.1:5580/ws", "fm_api_password": None}

        async def serve_async(self):
            ...  # connect, then serve until the stop event
            await self.stop_async.wait()

    MatterDaemon(app, overrides={"server_url": server_url}).run()


Letting FlexMeasures manage a connector
---------------------------------------

With ``flexmeasures_client.connectors.link``, a FlexMeasures server can send a connector admin requests, such as asking for its health.
The connector checks in with FlexMeasures every few seconds over HTTPS, and answers what FlexMeasures asked, so it needs no open port, and works from behind a home router.
This needs a FlexMeasures server which has the connector link too.

An admin registers the connector in FlexMeasures and gets an installation code, such as ``FMC-XXXXXX-XXXXX-XXXXX-XXXXX-XXXXX``, which works once and for a short time.
Give the connector that code and the address of the server:

.. code-block:: python

    from flexmeasures_client.connectors.daemon import ConnectorDaemon
    from flexmeasures_client.connectors.link import ConnectorLink, TokenStore

    class MatterDaemon(ConnectorDaemon):
        name = "matter"
        settings_defaults = {
            "link_url": None,  # such as https://flexmeasures.example.com
            "installation_code": None,
            "link_store": "~/.local/state/flexmeasures-matter/link.json",
        }

        async def answer(self, method, path, body):
            if (method, path) == ("GET", "/health"):
                return 200, {"status": "ok"}
            return 404, {"error": "not_found"}

        async def serve_async(self):
            link = ConnectorLink(
                self.settings["link_url"],
                TokenStore(self.settings["link_store"]),
                self.answer,
                installation_code=self.settings["installation_code"],
                connector={"kind": "matter", "version": "1.0.0"},
            )
            await link.run(stop=self.stop_async)

``answer`` is the dispatcher: it gets each request's method, path and JSON body, and returns a status and a JSON body.
An answer can have up to 512 KiB of JSON; a larger one becomes a 500.
At each check-in, the link also reports what ``answer`` says to ``GET /health`` and to the other paths FlexMeasures wants to show, such as ``GET /devices``.
So these are called often: have them answer from memory.
A report which takes longer than 3 seconds counts as failed.
Any other request runs on its own, and its answer is sent as soon as it is there.

The server decides how often the connector checks in: by default every 10 seconds, and every second while somebody has the connector's page open or waits for it.
So FlexMeasures may have to wait that long before the connector hears of a request.
A connector which already has admin routes in an ASGI app, such as a FastAPI app, passes ``asgi_dispatcher(app, prefix="/admin")`` instead.
FlexMeasures can then call everything under that prefix, as if from the loopback address, and nothing else in the app.
The dispatcher does not run the app's startup (its lifespan), so if no web server runs the app, do yourself what its routes need.

``link.run`` pairs if needed, and tries again by itself when a check-in fails.
It ends when the ``stop`` event is set, and raises a ``LinkStopped`` when only a person can help:

- ``ConnectorRevoked``: FlexMeasures revoked the connector;
- ``PairingRequired``: there is no token (anymore) which FlexMeasures accepts, and no unused installation code.
  A connector which was offline for longer than the server allows (7 days by default) ends up here, as its token expired, and so does one whose user in FlexMeasures was deactivated;
- ``PairingRefused``: FlexMeasures refused the installation code, or could not prove that it knows it.

While FlexMeasures is out of reach, or the organisation's plan has no room for the connector's user, the link logs why, and tries again.

When it did stop, have a FlexMeasures admin hand out a new installation code (for a revoked connector, by adding it again), configure it, and start the connector again.
A daemon which should go on serving its devices without FlexMeasures catches ``LinkStopped``.

To call the FlexMeasures API as the connector's own user, have the link make the client:

.. code-block:: python

    client = link.flexmeasures_client()

It needs no email and password: before each request, it asks the link for a token (``link.api_token``), which the link renews before it expires.
While there is no token, as FlexMeasures is out of reach, the connector is not paired yet, or FlexMeasures revoked it, a call raises a ``ConnectionError``. Catch it, and try again in the next round.
The connector's user is a member of the organisation: it can read and create assets and sensors, post data and trigger schedules, but it cannot delete data or change sensors.

Some devices show up by themselves, such as a charge point which connects to an OCPP connector. Announce those, so that an admin can approve them on the connector's page in FlexMeasures:

.. code-block:: python

    async def use(device):
        if device.approved:
            start_recording(device.identifier, power_sensor_id=device.sensors["power"])

    link = ConnectorLink(..., on_device=use)

    link.announce(
        "ocpp",
        "CP001",
        template={
            "asset-type": "one-way_evse",
            "name": "Charge point CP001",
            "attributes": {"ocpp": {"device-key": "CP001"}},
            "sensors": [{"name": "power", "unit": "kW", "event-resolution": "PT15M"}],
        },
        details={"vendor": "ACME", "model": "Wallbox 11"},
    )

``announce`` returns at once, and the link sends the device with its next check-in, also after an outage.
Once an admin approves the device, FlexMeasures creates the asset and sensors of the template, and ``on_device`` gets their IDs.
It is called for each change, with a ``status`` of ``"approved"`` or ``"rejected"``, or of ``"pending"`` if the asset of an approved device was deleted.
Announce a device each time it shows up, so that FlexMeasures shows when it was last seen. ``link.devices`` holds the latest state of each device.
After a restart of the connector, ``on_device`` hears once more of every device which was approved or rejected before, also of one which did not show up again yet.
If ``on_device`` fails, the link logs that and does not call it again for the same decision, so try again there if it calls the FlexMeasures API, for example.
The asset type has to exist on the server. FlexMeasures refuses a template it cannot use, which the link logs as an error, with the reason.
With the attributes above, an ``AdapterHost`` for an adapter named ``ocpp`` recognises the asset as that of its device with the key ``CP001``.
Devices which are paired by a code, as with S2, need no announcement.

How the link is kept safe:

- The connector proves that it knows the installation code without sending it, and only after the server has proven the same for the address the connector dialled.
  An impostor, or a relay at another address, learns nothing.
- It takes ``https`` with a verified certificate. For a private certificate authority, pass an ``ssl_context`` which trusts it.
  Plain ``http`` is accepted for the machine itself, and otherwise only with ``allow_plain_http=True``.
- It does not follow redirects, and only calls the address it was given.
- The tokens are in the ``TokenStore`` file, which only its owner can read. They are not sent to any other server than the one which handed them out:
  after the server's address changes, the connector has to be paired again.
- The access token is replaced when the connector starts, once a day, and after a failed check-in. So give each connector a store of its own, and do not run a copy of it: the two would invalidate each other's tokens.


Keeping a connector's attributes under a namespace
--------------------------------------------------

A connector often keeps details about its devices in the attributes of their assets and sensors.
Keep them under one key of your own, a namespace, such as ``s2`` for the S2 connector,
so that they do not mix with what other connectors and users keep there.
A FlexMeasures host can list such namespaces in a server setting.

Asset and sensor PATCH replace the attributes as a whole,
so a connector that reads the attributes, changes its own part and writes them back can undo a change another client made in between.
The client's namespace helpers protect that read-modify-write with the namespace's ``ETag``, which goes from your read to your write:

.. code-block:: python

    def set_resource_id(details: dict) -> dict:
        return {**details, "resource-id": resource_id}

    await client.modify_asset_attribute_namespace(asset_id, "s2", set_resource_id)

``modify_asset_attribute_namespace`` reads the namespace with its ``ETag``, applies your function to it (to ``{}`` if there is nothing there yet),
and writes the result with that ``ETag`` in an ``If-Match`` header,
so that the server refuses the write with 412 (Precondition Failed) if another client changed the namespace after it was read.
It then reads the namespace again and applies your function to what it holds now, so both changes are kept,
up to three times in all (``max_tries``), and raises a ``flexmeasures_client.exceptions.ConcurrentUpdateError`` after that.
So your function may be called more than once, and should derive the new values from the ones it gets only.

To read and write in steps of your own, carry the ``ETag`` along yourself:

.. code-block:: python

    details, etag = await client.get_asset_attribute_namespace(asset_id, "s2")
    details["resource-id"] = resource_id
    details, etag = await client.update_asset_attribute_namespace(asset_id, "s2", details, etag)

``update_asset_attribute_namespace`` sends your ``ETag`` in ``If-Match``, and does not try again:
if another client changed the namespace since your read, it raises a ``flexmeasures_client.exceptions.StaleETagError`` (a ``ConcurrentUpdateError``) and writes nothing,
as only you know whether your change still holds; read again and redo it.
It returns the namespace as stored, with its new ``ETag``, for a next update.
With ``etag=None``, the write is unconditional.

``get_sensor_attribute_namespace``, ``update_sensor_attribute_namespace`` and ``modify_sensor_attribute_namespace`` do the same for a sensor.

From FlexMeasures 1.3 on, the helpers read and write the namespace alone, with the ``namespace`` parameter of the asset and sensor endpoints (``?namespace=s2``),
so the server keeps every other attribute and field as they are,
and the ``ETag`` is of the namespace alone, so a change to another namespace does not count.
Such a server sends an ``ETag`` with every namespace it serves; a server that reports 1.3 or newer but answers ``?namespace=`` without one
has ignored the parameter, and the helpers then read and write the whole attributes, as with an older server.

An older server gets the whole attributes: an update reads the asset or sensor again just before writing, and replaces only its own namespace in them, keeping every other key as just read.
Such a server sends no ``ETag``, so there the read-modify-write is **not** protected:
a change another client makes to the namespace between your read and your write is lost.
A proxy in front of the server that compresses its responses, such as nginx with gzip, marks the ``ETag`` weak (``W/"..."``);
the update sends it back as the strong ``ETag`` the server made, which every server matches (from FlexMeasures 1.3 on, the weak form matches too).

To send other headers, or to read the response headers of your own requests, use ``client.request(..., extra_headers={...})`` and ``client.request_with_headers(...)``,
which also returns the response headers.
