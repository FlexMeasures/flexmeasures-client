"""What can go wrong with the connector link: a failure which may pass by itself, or one which needs a person."""

from __future__ import annotations


class LinkError(Exception):
    """Base class of the connector link's errors; no message holds a code or a token."""


class LinkUnavailable(LinkError):
    """FlexMeasures cannot be used right now, such as while it restarts; the link tries again by itself."""


class LinkStopped(LinkError):
    """Trying again cannot help: someone has to act, so the link stops."""


class PairingRequired(LinkStopped):
    """The connector holds no token which FlexMeasures accepts, and no unused installation code to get one with."""


class PairingRefused(LinkStopped):
    """FlexMeasures refused the installation code, or could not prove that it knows it."""


class ConnectorRevoked(LinkStopped):
    """FlexMeasures revoked this connector."""
