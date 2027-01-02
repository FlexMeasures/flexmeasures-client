"""``ConnectorLink``: keep a connector paired with FlexMeasures, and check in with it every few seconds, answering its admin requests.

At each check-in, the connector reports its state (such as its health) and its answers to earlier requests,
and FlexMeasures says what it wants from the connector, and when to check in again.
In between, no connection stays open.

The connector renews its access token at the start of every session, which is when it starts, once a day, and after a failure:
it asks for a pending token, stores it, and confirms it, and only that confirmation invalidates the old token.
A connector which dies at any point keeps a token which works, because it tries the stored pending token before the access token.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import ssl
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import TYPE_CHECKING, Any

import aiohttp
from yarl import URL

from flexmeasures_client.connectors.daemon import Backoff
from flexmeasures_client.connectors.link.devices import AnnouncedDevice, DeviceHandler
from flexmeasures_client.connectors.link.dispatch import Dispatcher
from flexmeasures_client.connectors.link.errors import (
    ConnectorRevoked,
    LinkUnavailable,
    PairingRequired,
)
from flexmeasures_client.connectors.link.pairing import pair, split_installation_code
from flexmeasures_client.connectors.link.store import TokenStore
from flexmeasures_client.connectors.link.transport import (
    call,
    describe,
    open_session,
    origin_of,
    token_from,
)

if TYPE_CHECKING:
    from flexmeasures_client.client import FlexMeasuresClient

_LOGGER = logging.getLogger(__name__)

#: Renew the API token once this share of its lifetime has passed.
API_TOKEN_RENEW_AFTER = 0.8
#: Seconds after which to renew the access token, by starting a new session.
SESSION_LIFETIME = 24 * 3600
#: Seconds until the next check-in, for a server which does not say so (or says something odd).
CHECK_IN_INTERVAL = 10.0
#: The shortest and longest time between check-ins which a server can ask for, in seconds.
MIN_CHECK_IN_INTERVAL, MAX_CHECK_IN_INTERVAL = 0.5, 3600.0
#: Seconds the handlers get to answer what is reported at every check-in, as the check-in waits for them.
#: This stays well below the 10 seconds which FlexMeasures gives an answer to arrive.
REPORT_TIMEOUT = 3.0

#: The errors with which FlexMeasures says that a token is of no use anymore.
#: Any other failure, such as a 503 or a proxy's own 401, says nothing about the token, so it is kept.
#: The first one with which FlexMeasures refuses any of the tokens is what the operator is told.
TOKEN_REFUSALS = {
    "access_token_expired": "The connector's token expired, as it was not used for too long.",
    "user_inactive": "The connector's user in FlexMeasures was deactivated or deleted.",
    "unauthorized": "FlexMeasures does not accept the connector's token anymore; it may have been paired again elsewhere.",
}

#: What FlexMeasures' answer to each request always holds. An answer without it is not from FlexMeasures,
#: but such as the maintenance page of a proxy, which may come with a 200 too.
ANSWER_KEYS = {
    "/session/initiate": "pending-token",
    "/session/confirm": "connector-id",
    "/session/api-token": "api-token",
    "/check-in": "requests",
    "/devices": "devices",
}

#: The most devices FlexMeasures takes in one announcement.
MAX_DEVICES_PER_REQUEST = 100

#: FlexMeasures refuses a check-in larger than this many bytes.
MAX_CHECK_IN_SIZE = 1024 * 1024

#: What may pass by itself, so that the link tries again.
RETRYABLE = (aiohttp.ClientError, OSError, asyncio.TimeoutError, LinkUnavailable)


class AnswerTooLarge(Exception):
    """What the connector's handler answered does not fit in a check-in."""


class UnexpectedAnswer(LinkUnavailable):
    """FlexMeasures answered with an error which says nothing about the token."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def _failure(exc: BaseException) -> dict:
    """What FlexMeasures gets to see of a handler's failure, whose details are in the connector's log."""
    return {
        "status": 500,
        "body": {"error": "internal_error", "detail": type(exc).__name__},
    }


def client_of(
    server_url: str, api_token: Callable[[bool], Awaitable[str]], **settings: Any
) -> FlexMeasuresClient:
    """A client of the server at this address, which asks ``api_token`` for its tokens."""
    # Imported here, as a connector which does not call the API can do without it.
    from flexmeasures_client.client import FlexMeasuresClient

    url = URL(server_url)
    return FlexMeasuresClient(
        host=str(url.host),
        port=url.port,
        ssl=url.scheme == "https",
        access_token_provider=api_token,
        **settings,
    )


class ConnectorLink:
    """Pair when needed, then check in with FlexMeasures as often as it asks, trying again with backoff, until stopped or revoked.

    :param server_url:         The address of the FlexMeasures server, as the admin gave it with the installation code.
    :param store:              Where the tokens live between restarts.
    :param dispatcher:         Answers the admin requests, see ``flexmeasures_client.connectors.link.dispatch``.
    :param installation_code:  Used to pair when the store holds no token which works; a code which worked once is not tried again.
    :param connector:          What the connector says about itself on pairing, such as ``{"kind": "ocpp", "version": "1.0.0"}``.
    :param ssl_context:        TLS settings, such as for a private certificate authority; by default, the system's authorities are trusted.
    :param allow_plain_http:   Whether to accept an ``http://`` address of another machine, which exposes the tokens to the network in between.
    :param backoff:            The delays between attempts; by default one second doubling up to a minute, with jitter.
    :param on_device:          Called with an ``AnnouncedDevice`` when FlexMeasures approved or rejected a device, see ``announce``.
    :raises ValueError:        When the address or the installation code cannot be used.
    """

    def __init__(
        self,
        server_url: str,
        store: TokenStore,
        dispatcher: Dispatcher,
        installation_code: str | None = None,
        connector: dict | None = None,
        ssl_context: ssl.SSLContext | None = None,
        allow_plain_http: bool = False,
        backoff: Backoff | None = None,
        on_device: DeviceHandler | None = None,
    ):
        #: The server's origin, which is the only one this link connects to.
        self.origin = origin_of(server_url, allow_plain_http)
        self.store = store
        self.dispatcher = dispatcher
        self.connector = connector or {}
        self.backoff = backoff or Backoff()
        #: Set while the last check-in went well.
        self.connected = asyncio.Event()
        #: What to report at every check-in: the dispatcher's answers to GET requests for these paths, which the server lists.
        self._reported_paths: list[str] = ["/health"]
        #: Answers which FlexMeasures did not get yet, and an event for when there are more.
        self._answers: list[dict] = []
        self._answered = asyncio.Event()
        #: What goes on next to the check-ins: the requests which the dispatcher is busy with, and the decisions being passed on.
        self._tasks: set[asyncio.Task] = set()
        self.on_device = on_device
        #: What FlexMeasures decided on each device which the connector announced, by protocol and identifier.
        self.devices: dict[tuple[str, str], AnnouncedDevice] = {}
        #: The devices to announce at the next check-in, by protocol and identifier.
        self._announcements: dict[tuple[str, str], dict] = {}
        #: How many of them to announce in one request, which is less while there is one among them which FlexMeasures refuses.
        self._announce_at_most = MAX_DEVICES_PER_REQUEST
        #: When FlexMeasures last decided on a device, as far as ``devices`` knows.
        self._devices_decided_at: Any = None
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
        try:
            while True:
                try:
                    async with open_session(self._ssl_context) as session:
                        await self._ensure_paired(session)
                        token = await self._start_session(session)
                        await self._keep_checking_in(session, token)
                    continue  # with a renewed access token
                except RETRYABLE as exc:
                    problem = f"{type(exc).__name__}: {exc}"
                self.connected.clear()
                delay = self.backoff.next_delay()
                _LOGGER.warning(
                    "Connector link to %s: %s; trying again in %.1f s.",
                    self.origin,
                    problem,
                    delay,
                )
                await asyncio.sleep(delay)
        finally:
            self.connected.clear()
            unfinished = list(self._tasks)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)

    async def _keep_checking_in(
        self, session: aiohttp.ClientSession, token: str
    ) -> None:
        """Check in as often as FlexMeasures asks, and at once when there is an answer to give, until it is time to renew the access token.

        :raises LinkUnavailable:  When a check-in fails.
        :raises ConnectorRevoked: When FlexMeasures revoked the connector.
        """
        renew_at = time.monotonic() + SESSION_LIFETIME
        while time.monotonic() < renew_at:
            self._answered.clear()
            body, answers = await self._check_in_body()
            instructions, error = await self._try_token(
                session, "/check-in", token, body
            )
            if instructions is None:
                raise LinkUnavailable(
                    f"{TOKEN_REFUSALS[str(error)]} Starting a new session."
                )
            del self._answers[:answers]
            if not self.connected.is_set():
                _LOGGER.info("The connector is connected to %s.", self.origin)
            self.connected.set()
            self.backoff.reset()
            # First, as FlexMeasures hands out each request only once, and gives it a few seconds.
            requests = instructions.get("requests")
            for request in requests if isinstance(requests, list) else []:
                if isinstance(request, dict):
                    self._in_background(self._answer(request))
            await self._update_devices(session, token, instructions)
            try:
                await asyncio.wait_for(
                    self._answered.wait(), _interval(instructions.get("next-check-in"))
                )
            except asyncio.TimeoutError:
                pass

    def announce(
        self,
        protocol: str,
        identifier: str,
        template: dict,
        details: dict | None = None,
    ) -> None:
        """Tell FlexMeasures of a device which showed up by itself, such as a charge point which connected, so that an admin can approve it.

        Do so each time the device shows up: FlexMeasures then shows when it was last seen, and ``on_device`` hears what was decided earlier, such as before a restart.
        This returns at once. The link tells FlexMeasures as soon as it can, also after an outage.

        :param protocol:   The protocol the device speaks, such as ``"ocpp"``.
        :param identifier: The device's identifier within that protocol, such as a charge point ID.
        :param template:   The asset to create for the device: its ``asset-type`` (by name), and optionally its ``name``, ``attributes``, ``flex-model`` and ``sensors``,
                           each of those with its ``name``, ``unit`` and ``event-resolution``, and optionally its ``timezone`` and ``attributes``.
        :param details:    What to show the admin of the device, such as its vendor and model.
        :raises TypeError: When the template or the details hold something which JSON has no place for, such as a ``datetime``.
        """
        announcement = {
            "protocol": protocol,
            "identifier": identifier,
            "details": details or {},
            "template": template,
        }
        # Find out now whether it can be sent, rather than when the link does so. The copy keeps it as it is now.
        self._announcements[protocol, identifier] = json.loads(json.dumps(announcement))
        self._answered.set()

    async def _update_devices(
        self, session: aiohttp.ClientSession, token: str, instructions: dict
    ) -> None:
        """Announce devices which wait for that, and ask what was decided if FlexMeasures says that something was.

        This takes one request for as many devices as fit, and leaves the others to the next check-in, which then follows at once.
        So FlexMeasures keeps hearing from the connector, and gets its answers, also when there are many devices.
        A failure here is logged, and tried again after the next check-in, unless it is about the connection or the token, which is for a new session to solve.
        """
        try:
            if self._announcements:
                await self._announce_some(session, token)
                if self._announcements:
                    self._answered.set()
            decided_at = instructions.get("devices-decided-at")
            if decided_at is not None and decided_at != self._devices_decided_at:
                self._keep_devices(await self._call_devices(session, token, "GET"))
                self._devices_decided_at = decided_at
        except UnexpectedAnswer as exc:
            _LOGGER.warning(
                "Could not update the connector's devices: %s; trying again after the next check-in.",
                exc,
            )

    async def _announce_some(self, session: aiohttp.ClientSession, token: str) -> None:
        """Announce as many of the waiting devices as go in one request.

        FlexMeasures refuses them all if there is something wrong with one of them.
        Then the next request takes half as many, until the one is found, which is left out. After that, they take twice as many again.
        """
        batch = self._next_announcements()
        try:
            states = await self._call_devices(
                session, token, "POST", {"devices": batch}
            )
        except UnexpectedAnswer as exc:
            if exc.status not in (413, 422):
                raise
            if len(batch) > 1:
                self._announce_at_most = len(batch) // 2
                return
            states = []
            _LOGGER.error(
                "FlexMeasures refused to take in %s device %r: %s",
                batch[0]["protocol"],
                batch[0]["identifier"],
                exc,
            )
        else:
            self._announce_at_most = min(
                2 * self._announce_at_most, MAX_DEVICES_PER_REQUEST
            )
        for device in batch:
            key = (device["protocol"], device["identifier"])
            # Unless the device was announced anew in the meantime.
            if self._announcements.get(key) is device:
                del self._announcements[key]
        self._keep_devices(states)

    def _next_announcements(self) -> list[dict]:
        """The devices to announce in one request: as many as fit, and at least one."""
        batch: list[dict] = []
        size = 0
        for device in list(self._announcements.values())[: self._announce_at_most]:
            size += _size(device) + 2
            if batch and size > MAX_CHECK_IN_SIZE - 1024:
                break
            batch.append(device)
        return batch

    async def _call_devices(
        self,
        session: aiohttp.ClientSession,
        token: str,
        method: str,
        json: dict | None = None,
    ) -> list:
        """The state of the devices which FlexMeasures answers with."""
        answer, error = await self._try_token(session, "/devices", token, json, method)
        if answer is None:
            raise LinkUnavailable(
                f"{TOKEN_REFUSALS[str(error)]} Starting a new session."
            )
        states = answer["devices"]
        return states if isinstance(states, list) else []

    def _keep_devices(self, states: list) -> None:
        """Keep what FlexMeasures decided on these devices, and pass on what changed."""
        for state in states:
            device = AnnouncedDevice.from_answer(state)
            if device is None:
                continue
            key = (device.protocol, device.identifier)
            known = self.devices.get(key)
            self.devices[key] = device
            if device == known or (known is None and device.status == "pending"):
                continue
            _LOGGER.info(
                "%s device %r is %s in FlexMeasures.",
                device.protocol,
                device.identifier,
                device.status,
            )
            if self.on_device is not None:
                self._in_background(self._pass_on(device))

    async def _pass_on(self, device: AnnouncedDevice) -> None:
        assert self.on_device is not None
        try:
            result = self.on_device(device)
            if inspect.isawaitable(result):
                await result
        except Exception:  # noqa: B902 - a failing handler must not end the link
            _LOGGER.exception(
                "Handling the decision on %s device %r failed.",
                device.protocol,
                device.identifier,
            )

    def _in_background(self, work: Coroutine) -> None:
        """Do this while the link goes on, until it ends."""
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _check_in_body(self) -> tuple[dict, int]:
        """What to send with a check-in, and how many of the waiting answers that includes: as many as fit, and at least one.

        The reports are made after the answers were, so they show the state after what was asked.
        """
        size = 0
        answers: list[dict] = []
        for answer in self._answers:
            size += _size(answer)
            if answers and size > MAX_CHECK_IN_SIZE // 2:
                break
            answers.append(answer)
        size = _size(answers)
        reports = {}
        # All at once, so that slow handlers together take no longer than one of them.
        made = await asyncio.gather(
            *(
                self._dispatch("GET", path, None, REPORT_TIMEOUT)
                for path in self._reported_paths
            )
        )
        for path, report in zip(self._reported_paths, made):
            if size + _size({path: report}) > MAX_CHECK_IN_SIZE - 1024:
                _LOGGER.error("What to report on %s does not fit in a check-in.", path)
                report = _failure(AnswerTooLarge())
            size += _size({path: report})
            reports[path] = report
        return {"reports": reports, "answers": answers}, len(answers)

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

    async def _start_session(self, session: aiohttp.ClientSession) -> str:
        """Renew the access token, and return it.

        :raises ConnectorRevoked: When FlexMeasures revoked the connector.
        """
        async with self._token_lock:
            state = self._state()
            if state.get("revoked"):
                # Which ``api_token`` heard while we waited for it, and then dropped the tokens.
                raise self._revoked()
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
                renewed = token_from(answer, "pending-token")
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
        self,
        session: aiohttp.ClientSession,
        path: str,
        token: str,
        json: dict | None = None,
        method: str = "POST",
    ) -> tuple[dict | None, str | None]:
        """Send a request with this token, and return the answer, or None and the error with which FlexMeasures refused the token.

        :raises ConnectorRevoked: When FlexMeasures revoked the connector, and no unused installation code is configured.
        :raises LinkUnavailable:  When there is one, so that the link pairs again, and on any other failure, which leaves open whether the token works.
        """
        status, body = await call(
            session, self.origin, path, json=json, token=token, method=method
        )
        if status == 200:
            if ANSWER_KEYS[path] not in body:
                raise UnexpectedAnswer(
                    f"{path} was answered with 200, but not by FlexMeasures (a proxy's maintenance page, perhaps)",
                    status,
                )
            return body, None
        error = body.get("error")
        if status == 401 and error == "revoked":
            self._update(revoked=True, access_token=None, pending_token=None)
            self._api_token = None
            raise self._revoked()
        if status == 401 and error in TOKEN_REFUSALS:
            return None, error
        raise UnexpectedAnswer(
            f"{path} was answered with {describe(status, body)}", status
        )

    def _revoked(self) -> ConnectorRevoked | LinkUnavailable:
        """What to raise on a revocation: the link goes on if it can pair again, as when the connector was off while it was revoked, and then got a new code."""
        message = f"FlexMeasures at {self.origin} revoked this connector."
        if self._has_unused_code(self._state()):
            return LinkUnavailable(f"{message} Pairing again.")
        return ConnectorRevoked(message)

    def _confirmed(self, token: str, details: dict) -> str:
        self._update(access_token=token, pending_token=None)
        paths = details.get("reported-paths")
        if isinstance(paths, list):
            self._reported_paths = [path for path in paths if isinstance(path, str)]
        if details.get("api-token"):
            self._keep_api_token(details)
        return token

    def _keep_api_token(self, body: dict) -> str:
        """Keep the API token FlexMeasures handed out, and when to renew it."""
        self._api_token = token_from(body, "api-token")
        max_age = body.get("api-token-max-age")
        self._api_token_renew_at = (
            time.monotonic() + max_age * API_TOKEN_RENEW_AFTER
            if isinstance(max_age, (int, float)) and max_age > 0
            else None
        )
        return self._api_token

    async def api_token(self, refresh: bool = False) -> str:
        """The token with which the connector calls the FlexMeasures API as its own user, renewed when it is about to expire.

        A paired connector gets one also while it does not check in.

        :param refresh:           Whether to ask for a fresh token anyway, such as after the API refused the last one.
        :returns:                 The token.
        :raises LinkUnavailable:  When the connector is not paired (yet), or FlexMeasures cannot be reached or hands out no token.
        :raises ConnectorRevoked: When FlexMeasures revoked the connector, which also ends the link.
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

    def flexmeasures_client(self, **settings: Any) -> FlexMeasuresClient:
        """A client which calls the FlexMeasures API as the connector's own user, so that the connector needs no email and password.

        It asks the link for a token before each request (see ``api_token``), and raises a ``ConnectionError`` while there is none,
        such as before the connector is paired, or once FlexMeasures revoked it.

        :param settings: Further settings of the client, such as ``request_timeout``.
        """
        if self._ssl_context is not None and settings.get("session") is None:
            settings["session"] = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=self._ssl_context)
            )
        return client_of(self.origin, self.api_token, **settings)

    async def _answer(self, request: dict) -> None:
        """Have the dispatcher answer one request, and keep the answer for the next check-in, which then follows at once."""
        method = str(request.get("method", "GET")).upper()
        answer = await self._dispatch(
            method, str(request.get("path")), request.get("body")
        )
        self._answers.append({"id": request.get("id"), **answer})
        self._answered.set()

    async def _dispatch(
        self, method: str, path: str, body: Any, timeout: float | None = None
    ) -> dict:
        """The dispatcher's answer, where a failure is a 500, and not the end of the link."""
        try:
            status, answer = await asyncio.wait_for(
                self.dispatcher(method, path, body), timeout
            )
            result = {"status": status, "body": answer}
            size = _size(result)
            if size > MAX_CHECK_IN_SIZE // 2:
                raise AnswerTooLarge(
                    f"{size} bytes, of at most {MAX_CHECK_IN_SIZE // 2}"
                )
            return result
        except Exception as exc:  # noqa: B902 - whatever goes wrong in a handler.
            _LOGGER.exception("Admin request %s %r failed.", method, path)
            return _failure(exc)


def _size(value: Any) -> int:
    """The number of bytes this takes as JSON, which is ASCII."""
    return len(json.dumps(value))


def _interval(seconds: Any) -> float:
    """The time until the next check-in which the server asks for, within bounds."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return CHECK_IN_INTERVAL
    if not seconds > 0:
        return CHECK_IN_INTERVAL
    return min(max(float(seconds), MIN_CHECK_IN_INTERVAL), MAX_CHECK_IN_INTERVAL)
