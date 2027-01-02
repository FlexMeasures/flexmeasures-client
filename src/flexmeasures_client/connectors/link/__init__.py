"""The connector link: pair a connector daemon with a FlexMeasures server by a one-time installation code, and let FlexMeasures manage it by way of the connector's check-ins.

FlexMeasures is always the server and the connector always calls it, so a connector behind a home router needs no open port.

- ``pairing``: the challenge-response by which the connector proves it knows the installation code, without sending it.
- ``store``: where the connector keeps its access token, and a renewed one until FlexMeasures confirms it.
- ``connection``: ``ConnectorLink``, which pairs when needed, renews the token per session and checks in every few seconds,
  answering FlexMeasures' admin requests through a dispatcher.
- ``devices``: what FlexMeasures decided on a device which the connector announced.
- ``dispatch``: what a dispatcher is, and one onto the admin routes of a connector's own ASGI app.
- ``transport``: the HTTP rules all of this keeps to, such as HTTPS with verified certificates, and no redirects.
- ``errors``: which failures pass by themselves, and which end the link.

This package needs ``aiohttp`` only, and nothing of the daemon it serves, whatever protocol that speaks.
"""

from flexmeasures_client.connectors.link.connection import ConnectorLink
from flexmeasures_client.connectors.link.devices import AnnouncedDevice
from flexmeasures_client.connectors.link.dispatch import Dispatcher, asgi_dispatcher
from flexmeasures_client.connectors.link.errors import (
    ConnectorRevoked,
    LinkError,
    LinkStopped,
    LinkUnavailable,
    PairingRefused,
    PairingRequired,
)
from flexmeasures_client.connectors.link.store import TokenStore

__all__ = [
    "AnnouncedDevice",
    "ConnectorLink",
    "ConnectorRevoked",
    "Dispatcher",
    "LinkError",
    "LinkStopped",
    "LinkUnavailable",
    "PairingRefused",
    "PairingRequired",
    "TokenStore",
    "asgi_dispatcher",
]
