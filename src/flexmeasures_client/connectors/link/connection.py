"""``ConnectorLink``: keep a connector paired with FlexMeasures, and its channel open, answering FlexMeasures' admin requests.

The connector renews its access token at the start of every session:
it asks for a pending token, stores it, and confirms it, and only that confirmation invalidates the old token.
A connector which dies at any point keeps a token which works, because it tries the stored pending token before the access token.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import time
from typing import Any, Awaitable

import aiohttp

from flexmeasures_client.connectors.daemon import Backoff
from flexmeasures_client.connectors.link.dispatch import Dispatcher
from flexmeasures_client.connectors.link.errors import (
    ConnectorRevoked,
    LinkUnavailable,
    PairingRequired,
)
from flexmeasures_client.connectors.link.pairing import pair, split_installation_code
from flexmeasures_client.connectors.link.store import TokenStore
from flexmeasures_client.connectors.link.transport import (
    describe,
    open_session,
    origin_of,
    post,
    token_from,
)

_LOGGER = logging.getLogger(__name__)

#: Renew the API token once this share of its lifetime has passed.
API_TOKEN_RENEW_AFTER = 0.8
#: How long an access token lasts unused, in seconds, for a server which does not say so.
ACCESS_TOKEN_MAX_IDLE = 7 * 24 * 3600
#: Use the access token every time this share of that has passed, as a channel may stay open for longer.
KEEPALIVE_SHARE = 0.25
#: Seconds between the pings which find out that the connection is gone.
HEARTBEAT = 30

#: The errors with which FlexMeasures says that a token is of no use anymore.
#: Any other failure, such as a 503 or a proxy's own 401, says nothing about the token, so it is kept.
#: The first one with which FlexMeasures refuses any of the tokens is what the operator is told.
TOKEN_REFUSALS = {
    "access_token_expired": "The connector's token expired, as it was not used for too long.",
    "user_inactive": "The connector's user in FlexMeasures was deactivated or deleted.",
    "unauthorized": "FlexMeasures does not accept the connector's token anymore; the connector may have been revoked.",
}

#: FlexMeasures closes the channel on a frame larger than this many bytes.
MAX_FRAME_SIZE = 1024 * 1024

#: What may pass by itself, so that the link tries again.
RETRYABLE = (aiohttp.ClientError, OSError, asyncio.TimeoutError, LinkUnavailable)


class FrameTooLarge(Exception):
    """What the connector's handler answered does not fit in a frame."""


def _encode(frame: dict) -> str:
    text = json.dumps(frame)  # which is ASCII, so has as many bytes as characters.
    if len(text) >= MAX_FRAME_SIZE:
        raise FrameTooLarge(f"{len(text)} bytes, of at most {MAX_FRAME_SIZE}")
    return text


class ConnectorLink:
    """Pair when needed, then keep the channel to FlexMeasures open, reconnecting with backoff, until stopped or revoked.

    :param server_url:         The address of the FlexMeasures server, as the admin gave it with the installation code.
    :param store:              Where the tokens live between restarts.
    :param dispatcher:         Answers the admin requests, see ``flexmeasures_client.connectors.link.dispatch``.
    :param installation_code:  Used to pair when the store holds no token which works; a code which worked once is not tried again.
    :param connector:          What the connector says about itself on pairing, such as ``{"kind": "ocpp", "version": "1.0.0"}``.
    :param status_interval:    Seconds between status pushes (what the dispatcher answers to ``GET /health``), or 0 for one per session.
    :param ssl_context:        TLS settings, such as for a private certificate authority; by default, the system's authorities are trusted.
    :param allow_plain_http:   Whether to accept an ``http://`` address of another machine, which exposes the tokens to the network in between.
    :param backoff:            The delays between attempts; by default one second doubling up to a minute, with jitter.
    :param keepalive_interval: Seconds between renewals of the API token while the channel is open, which keep the access token from expiring, or 0 for none;
                               by default, a quarter of the time after which the server lets an unused token expire.
    :raises ValueError:        When the address or the installation code cannot be used.
    """

    def __init__(
        self,
        server_url: str,
        store: TokenStore,
        dispatcher: Dispatcher,
        installation_code: str | None = None,
        connector: dict | None = None,
        status_interval: float = 60,
        ssl_context: ssl.SSLContext | None = None,
        allow_plain_http: bool = False,
        backoff: Backoff | None = None,
        keepalive_interval: float | None = None,
    ):
        #: The server's origin, which is the only one this link connects to.
        self.origin = origin_of(server_url, allow_plain_http)
        self.store = store
        self.dispatcher = dispatcher
        self.connector = connector or {}
        self.status_interval = status_interval
        self.backoff = backoff or Backoff()
        self.keepalive_interval = keepalive_interval
        self._access_token_max_idle: float = ACCESS_TOKEN_MAX_IDLE
        #: Set while the channel is open.
        self.connected = asyncio.Event()
        #: Why FlexMeasures closed the last channel, such as ``"replaced"``; None if it did not say.
        self.close_reason: str | None = None
        self._code = installation_code or None
        self._lookup = split_installation_code(self._code)[0] if self._code else None
        self._ssl_context = ssl_context or ssl.create_default_context()
        self._api_token: str | None = None
        #: When (by ``time.monotonic``) to renew the API token; None for a token which does not expire.
        self._api_token_renew_at: float | None = None
        #: Held while tokens are renewed, so that no request uses an access token which is being replaced.
        self._token_lock = asyncio.Lock()

    async def run(self, stop: asyncio.Event | None = None) -> None:
        """Keep the link up until the stop event is set, or the task is cancelled.

        :param stop:         An event which ends the link, such as ``ConnectorDaemon.stop_async``.
        :raises LinkStopped: When someone has to act first: ``ConnectorRevoked``, ``PairingRequired`` or ``PairingRefused``.
        """
        if stop is None:
            await self._run()
            return
        running = asyncio.ensure_future(self._run())
        stopping = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({running, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            running.cancel()
            stopping.cancel()
            await asyncio.gather(running, stopping, return_exceptions=True)
        if not running.cancelled():
            running.result()

    async def _run(self) -> None:
        while True:
            opened_at = None
            problem: BaseException | str
            try:
                async with open_session(self._ssl_context) as session:
                    await self._ensure_paired(session)
                    details = await self._start_session(session)
                    async with session.ws_connect(
                        self._channel_url(details),
                        headers={
                            "Authorization": f"Bearer {token_from(details, 'connection_token')}"
                        },
                        heartbeat=HEARTBEAT,
                    ) as ws:
                        opened_at = time.monotonic()
                        await self._serve(ws)
                problem = f"closed ({self.close_reason or 'connection lost'})"
            except RETRYABLE as exc:
                problem = f"{type(exc).__name__}: {exc}"
            # Start over with short delays only after a channel which lasted,
            # so that a server which closes every channel right away is not called ever again without pause.
            if (
                opened_at is not None
                and time.monotonic() - opened_at >= self.backoff.cap
            ):
                self.backoff.reset()
            delay = self.backoff.next_delay()
            _LOGGER.warning(
                "Connector link to %s: %s; trying again in %.1f s.",
                self.origin,
                problem,
                delay,
            )
            await asyncio.sleep(delay)

    def _channel_url(self, details: dict) -> str:
        """The address of the channel, if it is at the server this link was given, as the connection token goes there."""
        url = details.get("channel_url")
        scheme, _, rest = str(url).partition("://")
        http_scheme = {"wss": "https", "ws": "http"}.get(scheme.lower())
        try:
            origin = origin_of(f"{http_scheme}://{rest}", allow_plain_http=True)
        except ValueError:
            origin = None
        if origin != self.origin:
            raise LinkUnavailable(
                f"FlexMeasures sent a channel address which is not at {self.origin}: {str(url)[:200]!r}"
            )
        return str(url)

    def _state(self) -> dict:
        """What the store holds for this server; tokens of another server are not to be sent to this one."""
        data = self.store.load()
        return data if data.get("origin") == self.origin else {}

    def _update(self, **changes: Any) -> None:
        """Change the stored state, where None removes an item."""
        data = {**self._state(), "origin": self.origin, **changes}
        self.store.save(
            {key: value for key, value in data.items() if value is not None}
        )

    def _has_unused_code(self, state: dict) -> bool:
        return (
            self._lookup is not None and state.get("used_installation") != self._lookup
        )

    async def _ensure_paired(self, session: aiohttp.ClientSession) -> None:
        state = self._state()
        unused_code = self._has_unused_code(state)
        if state.get("revoked"):
            if not unused_code:
                raise ConnectorRevoked(
                    f"FlexMeasures at {self.origin} revoked this connector. "
                    "Register it again there, and configure the new installation code."
                )
        elif state.get("access_token") or state.get("pending_token"):
            return
        if self._code is None:
            raise PairingRequired(
                f"This connector is not paired with FlexMeasures at {self.origin}, and no installation code is configured."
            )
        if not unused_code:
            raise PairingRequired(
                "The configured installation code was used before. Ask the FlexMeasures admin for a new one."
            )
        # Find out now if the store cannot be written, rather than after the one-time code is spent.
        self.store.save(self.store.load())
        token = await pair(session, self.origin, self._code, self.connector)
        self._update(
            access_token=token,
            pending_token=None,
            revoked=None,
            used_installation=self._lookup,
        )
        _LOGGER.info("Paired with FlexMeasures at %s.", self.origin)

    async def _start_session(self, session: aiohttp.ClientSession) -> dict:
        """Renew the access token, and return what FlexMeasures says on confirming it, such as the one-time connection token."""
        async with self._token_lock:
            state = self._state()
            pending = state.get("pending_token")
            errors = []
            if pending:
                # Left by an earlier session: not confirmed yet, or confirmed without the answer reaching us, in which case it is the access token by now.
                details, _ = await self._try_token(session, "/session/confirm", pending)
                if details is not None:
                    return self._confirmed(pending, details)
            for token in (pending, state.get("access_token")):
                if not token:
                    continue
                answer, error = await self._try_token(
                    session, "/session/initiate", token
                )
                if answer is None:
                    errors.append(error)
                    continue
                renewed = token_from(answer, "pending_token")
                # Store the renewed token before confirming it, so that it survives a crash right after FlexMeasures switched over.
                self._update(access_token=token, pending_token=renewed)
                details, error = await self._try_token(
                    session, "/session/confirm", renewed
                )
                if details is None:
                    raise LinkUnavailable("FlexMeasures did not confirm the new token.")
                return self._confirmed(renewed, details)
            # Revoked while we were away, paired anew elsewhere, or not used for too long.
            self._update(access_token=None, pending_token=None)
            self._api_token = None
            reason = next(
                text for error, text in TOKEN_REFUSALS.items() if error in errors
            )
            if self._has_unused_code(state):
                raise LinkUnavailable(f"{reason} Pairing again.")
            raise PairingRequired(
                f"{reason} Ask the FlexMeasures admin for a new installation code."
            )

    async def _try_token(
        self, session: aiohttp.ClientSession, path: str, token: str
    ) -> tuple[dict | None, str | None]:
        """Post with this token, and return the answer, or None and the error with which FlexMeasures refused the token.

        :raises LinkUnavailable: On any other failure, which leaves open whether the token works.
        """
        status, body = await post(session, self.origin, path, token=token)
        if status == 200:
            return body, None
        error = body.get("error")
        if status == 401 and error in TOKEN_REFUSALS:
            return None, error
        raise LinkUnavailable(f"{path} was answered with {describe(status, body)}")

    def _confirmed(self, token: str, details: dict) -> dict:
        self._update(access_token=token, pending_token=None)
        max_idle = details.get("access_token_max_idle")
        if isinstance(max_idle, (int, float)) and max_idle > 0:
            self._access_token_max_idle = max_idle
        if details.get("api_token"):
            self._keep_api_token(details)
        return details

    def _keep_api_token(self, body: dict) -> str:
        """Keep the API token FlexMeasures handed out, and when to renew it."""
        self._api_token = token_from(body, "api_token")
        max_age = body.get("api_token_max_age")
        self._api_token_renew_at = (
            time.monotonic() + max_age * API_TOKEN_RENEW_AFTER
            if isinstance(max_age, (int, float)) and max_age > 0
            else None
        )
        return self._api_token

    async def api_token(self, refresh: bool = False) -> str:
        """The token with which the connector calls the FlexMeasures API as its own user, renewed when it is about to expire.

        A paired connector gets one also while its channel is down.

        :param refresh:          Whether to ask for a fresh token anyway, such as after the API refused the last one.
        :returns:                The token.
        :raises LinkUnavailable: When the connector is not paired (yet), or FlexMeasures cannot be reached or hands out no token.
        """
        async with self._token_lock:
            fresh = (
                self._api_token_renew_at is None
                or time.monotonic() < self._api_token_renew_at
            )
            if self._api_token and fresh and not refresh:
                return self._api_token
            access_token = self._state().get("access_token")
            if not access_token:
                raise LinkUnavailable(
                    "The connector is not paired with FlexMeasures (yet), so there is no API token."
                )
            try:
                async with open_session(self._ssl_context) as session:
                    answer, _ = await self._try_token(
                        session, "/session/api-token", access_token
                    )
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                raise LinkUnavailable(
                    f"FlexMeasures at {self.origin} cannot be reached, so there is no new API token "
                    f"({type(exc).__name__}: {exc})."
                ) from exc
            if answer is None:
                raise LinkUnavailable(
                    "FlexMeasures does not accept the connector's token anymore, so there is no API token."
                )
            return self._keep_api_token(answer)

    async def _serve(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Answer requests until the channel closes.

        :raises ConnectorRevoked: When FlexMeasures closed the channel because it revoked the connector.
        """
        self.close_reason = None
        tasks: set[asyncio.Task] = set()

        def spawn(coroutine: Awaitable[None]) -> None:
            task = asyncio.ensure_future(coroutine)
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        _LOGGER.info("The connector link to %s is open.", self.origin)
        self.connected.set()
        spawn(self._push_status(ws))
        interval = self.keepalive_interval
        if interval is None:
            interval = self._access_token_max_idle * KEEPALIVE_SHARE
        if interval:
            spawn(self._keep_alive(interval))
        try:
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    frame = json.loads(message.data)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get("type") == "request":
                    spawn(self._answer(ws, frame))
                elif frame.get("type") == "close":
                    self.close_reason = str(frame.get("reason"))[:40]
                    break
        finally:
            self.connected.clear()
            unfinished = list(tasks)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
        if self.close_reason == "revoked":
            self._update(revoked=True, access_token=None, pending_token=None)
            self._api_token = None
            raise ConnectorRevoked(
                f"FlexMeasures at {self.origin} revoked this connector."
            )

    async def _send(self, ws: aiohttp.ClientWebSocketResponse, frame: str) -> None:
        try:
            await ws.send_str(frame)
        except (ConnectionError, aiohttp.ClientError):
            # The channel is closing, which the reading side notices too.
            _LOGGER.debug("A frame was not sent, as the channel is closing.")

    async def _answer(self, ws: aiohttp.ClientWebSocketResponse, frame: dict) -> None:
        method, path = str(frame.get("method", "GET")).upper(), str(frame.get("path"))
        answer = {"type": "response", "id": frame.get("id")}
        try:
            status, body = await self.dispatcher(method, path, frame.get("body"))
            text = _encode({**answer, "status": status, "body": body})
        except (
            Exception
        ) as exc:  # noqa: B902 - a handler's failure is a 500, not the channel's end.
            _LOGGER.exception("Admin request %s %r failed.", method, path)
            error = {"error": "internal_error", "detail": type(exc).__name__}
            text = json.dumps({**answer, "status": 500, "body": error})
        await self._send(ws, text)

    async def _push_status(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            try:
                status, body = await self.dispatcher("GET", "/health", None)
                if status != 200:
                    body = {
                        "status": "degraded",
                        "detail": f"health answered {status}",
                    }
                text = _encode({"type": "status", "body": body})
            except Exception:  # noqa: B902 - a status push is best effort.
                _LOGGER.exception("Finding out the health for a status push failed.")
            else:
                await self._send(ws, text)
            if not self.status_interval:
                return
            await asyncio.sleep(self.status_interval)

    async def _keep_alive(self, interval: float) -> None:
        """Use the access token now and then, as FlexMeasures expires one which lies unused, however long the channel is open."""
        while True:
            await asyncio.sleep(interval)
            try:
                await self.api_token(refresh=True)
            except RETRYABLE as exc:
                _LOGGER.warning("Keeping the access token alive failed: %s", exc)
