"""The connector's side of pairing with FlexMeasures by an installation code.

1. Send the code's lookup and a random challenge; FlexMeasures answers ``HMAC(K, "server" || challenge || origin)`` and a challenge of its own.
2. Check that answer, with the origin this connector dialled.
   A server which does not know the code, or a relay at another origin, fails here and learns nothing,
   since nothing derived from the code's secret was sent yet.
3. Answer ``HMAC(K, "client" || server challenge || origin)``, and receive the access token.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets

import aiohttp

from flexmeasures_client.connectors.link.errors import LinkUnavailable, PairingRefused
from flexmeasures_client.connectors.link.transport import call, describe, token_from

#: Characters of an installation code: no 0/O or 1/I/L, so that a code read aloud or typed is not misread.
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_PREFIX = "FMC"
LOOKUP_LENGTH = 6
SECRET_LENGTH = 20
CHALLENGE_BYTES = 32
MIN_CHALLENGE_BYTES = 16

#: What FlexMeasures answers when this installation code will never work (again).
REFUSALS = ("no_valid_installation_code", "verification_failed")


def split_installation_code(code: str) -> tuple[str, str]:
    """Split an installation code into its lookup and its secret, ignoring case, dashes and spaces.

    :param code:        The installation code, as the FlexMeasures admin handed it out.
    :returns:           The lookup, which may be sent, and the secret, which may not.
    :raises ValueError: When this is not an installation code; the message does not hold what was given.

    Example::

        >>> split_installation_code("fmc-k7m2qx-9trb4-wz8hn-3pjdk-v6fac")
        ('K7M2QX', '9TRB4WZ8HN3PJDKV6FAC')
    """
    compact = re.sub(r"[\s-]", "", code).upper()
    if compact.startswith(CODE_PREFIX):
        compact = compact[len(CODE_PREFIX) :]
    if len(compact) != LOOKUP_LENGTH + SECRET_LENGTH or any(
        c not in CODE_ALPHABET for c in compact
    ):
        raise ValueError(
            "Not an installation code, which looks like FMC-XXXXXX-XXXXX-XXXXX-XXXXX-XXXXX."
        )
    return compact[:LOOKUP_LENGTH], compact[LOOKUP_LENGTH:]


def installation_key(secret: str) -> bytes:
    """The HMAC key which both sides derive from the secret of an installation code."""
    return hashlib.sha256(b"fm-connector-installation:" + secret.encode()).digest()


def pairing_proof(key: bytes, role: str, challenge: bytes, origin: str) -> bytes:
    """The proof that this role knows the key; the role keeps one side's proof from being replayed as the other's."""
    return hmac.new(
        key, role.encode() + challenge + origin.encode(), hashlib.sha256
    ).digest()


async def pair(
    session: aiohttp.ClientSession,
    origin: str,
    code: str,
    connector: dict | None = None,
) -> str:
    """Pair with an installation code.

    :param session:          An HTTP session from ``open_session``.
    :param origin:           The server's origin, from ``origin_of``.
    :param code:             The installation code.
    :param connector:        What the connector says about itself: its ``kind`` and ``version``.
    :returns:                The access token.
    :raises PairingRefused:  When FlexMeasures refuses the code, or cannot prove that it knows it.
    :raises LinkUnavailable: When FlexMeasures cannot pair now, but may later.
    """
    lookup, secret = split_installation_code(code)
    key = installation_key(secret)
    challenge = secrets.token_bytes(CHALLENGE_BYTES)
    body = await _step(
        session,
        origin,
        "/pairing/request",
        {
            "installation": lookup,
            "client-challenge": base64.b64encode(challenge).decode(),
        },
    )
    try:
        server_response = base64.b64decode(body["server-response"], validate=True)
        server_challenge = base64.b64decode(body["server-challenge"], validate=True)
    except (KeyError, TypeError, ValueError) as exc:
        raise LinkUnavailable("FlexMeasures sent no proof.") from exc

    def proves(for_origin: str) -> bool:
        expected = pairing_proof(key, "server", challenge, for_origin)
        return hmac.compare_digest(server_response, expected)

    if not proves(origin):
        claimed = body.get("origin")
        if isinstance(claimed, str) and proves(claimed):
            raise PairingRefused(
                f"The FlexMeasures server which knows this installation code is at {claimed[:200]!r}, not at {origin}. "
                "Connect to that address, or have the server's FLEXMEASURES_CONNECTOR_LINK_ORIGIN corrected."
            )
        raise PairingRefused(
            f"{origin} could not prove that it knows this installation code."
        )
    if len(server_challenge) < MIN_CHALLENGE_BYTES:
        raise PairingRefused(f"{origin} sent a challenge which is too short.")
    body = await _step(
        session,
        origin,
        "/pairing/finalize",
        {
            "installation": lookup,
            "client-response": base64.b64encode(
                pairing_proof(key, "client", server_challenge, origin)
            ).decode(),
            "connector": connector or {},
        },
    )
    return token_from(body, "access-token")


async def _step(
    session: aiohttp.ClientSession, origin: str, path: str, json: dict
) -> dict:
    status, body = await call(session, origin, path, json=json)
    if status == 200:
        return body
    if body.get("error") in REFUSALS:
        raise PairingRefused(
            f"FlexMeasures refused the installation code ({describe(status, body)}). "
            "It may have expired or been used; ask the FlexMeasures admin for a new one."
        )
    raise LinkUnavailable(f"pairing was answered with {describe(status, body)}")
