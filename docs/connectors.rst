.. _connectors:

Connector daemons
=================

A connector which holds connections to devices or to a broker runs as its own long-lived process or container,
such as ``flexmeasures-matter serve``, next to the devices.
It talks to FlexMeasures over its API only, with :class:`flexmeasures_client.FlexMeasuresClient`,
so the box it runs on needs this client but no FlexMeasures server.
``flexmeasures_client.connectors.daemon`` holds what every such daemon needs, whatever the protocol, using the standard library only:

- ``load_daemon_settings`` reads the daemon's settings from a config mapping under the connector's prefix (``MATTER_PORT`` for the ``port`` setting of a daemon named ``matter``), with command line options taking precedence;
- ``redacted_settings`` replaces every credential (a setting whose key contains ``password``, ``token``, ``secret`` or ``key``, among others) with ``***``, also in nested settings and in URLs; ``ConnectorDaemon`` logs its settings through it at start-up, so log yours through it too;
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
