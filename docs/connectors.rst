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
