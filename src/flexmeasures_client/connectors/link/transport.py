"""How the connector link talks HTTP: over HTTPS with verified certificates, to one origin only, and never following a redirect."""

from __future__ import annotations

import ipaddress
import ssl
from typing import Any

import aiohttp
from yarl import URL

from flexmeasures_client.connectors.link.errors import LinkUnavailable

API = "/api/connector-link/v1"

#: How long opening a connection and one request over it may take together, in seconds.
REQUEST_TIMEOUT = 30


def origin_of(url: str, allow_plain_http: bool = False) -> str:
    """The origin of a FlexMeasures URL: its scheme and host, and its port if that is not the scheme's default one.

    This is the address the connector dials, and also what goes into the pairing proofs, so it is written in one way only:
    in lowercase, an internationalized host in its ASCII form, and without a path.

    :param url:              The URL of the FlexMeasures server.
    :param allow_plain_http: Whether to accept ``http://`` for a host other than this machine.
    :returns:                The origin.
    :raises ValueError:      When this is not the URL of a web server, holds credentials, or would send tokens unencrypted.

    Example::

        >>> origin_of("https://FM.example.com:443/")
        'https://fm.example.com'
        >>> origin_of("http://127.0.0.1:5000/some/path")
        'http://127.0.0.1:5000'
    """
    try:
        parsed = URL(url)
        host = parsed.raw_host
        port = parsed.port
    except (TypeError, ValueError):
        # A TypeError is for None, such as for a setting which was not set.
        parsed, host, port = URL(), None, None
    if parsed.scheme not in ("http", "https") or not host:
        # Without the URL itself, which may hold a password.
        raise ValueError(
            "Not the URL of a FlexMeasures server, such as https://flexmeasures.example.com."
        )
    if parsed.raw_user or parsed.raw_password:
        raise ValueError("The URL of the FlexMeasures server must hold no credentials.")
    host = host.lower()
    if parsed.scheme == "http" and not allow_plain_http and not _is_loopback(host):
        raise ValueError(
            f"The connector link needs https, as over http anyone on the way to {host} can read its tokens. "
            "Pass allow_plain_http=True only on a network you trust."
        )
    origin = (
        f"{parsed.scheme}://[{host}]" if ":" in host else f"{parsed.scheme}://{host}"
    )
    if port != {"http": 80, "https": 443}[parsed.scheme]:
        origin += f":{port}"
    return origin


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def open_session(ssl_context: ssl.SSLContext) -> aiohttp.ClientSession:
    """An HTTP session which verifies certificates as the TLS settings say, and opens a connection per request.

    An idle connection may be closed by the server just as the next check-in is sent, which aiohttp does not send again, as it is a POST.
    That happens over and over if the server keeps connections for as long as there is between check-ins.
    """
    return aiohttp.ClientSession(
        # Always a context, as older aiohttp versions take ``ssl=True`` for "do not verify".
        connector=aiohttp.TCPConnector(ssl=ssl_context, force_close=True),
        cookie_jar=aiohttp.DummyCookieJar(),
        timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
    )


async def call(
    session: aiohttp.ClientSession,
    origin: str,
    path: str,
    json: Any = None,
    token: str | None = None,
    method: str = "POST",
) -> tuple[int, dict]:
    """Send a request to the connector link API, and return the status and the JSON object answered (empty if there is none).

    :raises LinkUnavailable: On a redirect, as another server could then send admin requests.
    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with session.request(
        method, origin + API + path, json=json, headers=headers, allow_redirects=False
    ) as response:
        if 300 <= response.status < 400:
            raise LinkUnavailable(
                "FlexMeasures answered with a redirect, which the connector link does not follow; configure the address it redirects to."
            )
        try:
            body = await response.json(content_type=None)
        except ValueError:
            body = None
        return response.status, body if isinstance(body, dict) else {}


def token_from(body: dict, key: str) -> str:
    """The token under this key of an answer.

    :raises LinkUnavailable: When there is none, or it is not something to put in a header.
    """
    token = body.get(key)
    if (
        not isinstance(token, str)
        or not token
        or not token.isascii()
        or not token.isprintable()
    ):
        raise LinkUnavailable(f"FlexMeasures sent no usable {key}.")
    return token


def describe(status: int, body: dict) -> str:
    """What the server answered, for a log: its own words are quoted and cut short, so that they cannot pass for a log line."""
    message = body.get("message") or body.get("error")
    said = f"{status}: {str(message)[:200]!r}" if message else str(status)
    # Such as which field of an announced device is wrong.
    details = body.get("details")
    return f"{said} ({str(details)[:500]!r})" if details else said
