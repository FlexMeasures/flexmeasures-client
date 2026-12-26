"""Building blocks for a connector's long-lived daemon, such as ``flexmeasures-matter serve``.

A connector daemon holds connections to devices or to a broker for as long as it runs,
and talks to FlexMeasures over its API only (with :class:`flexmeasures_client.FlexMeasuresClient`),
so it runs as its own process or container, on a box which needs no FlexMeasures server installed.
What every such daemon needs, whatever the protocol, is here:

- its settings, read from a config mapping under a prefix, with command line options taking precedence (:func:`load_daemon_settings`),
  and logged at start-up with their credentials redacted (:func:`redacted_settings`);
- a stop event set by SIGTERM and SIGINT, so that it can shut down cleanly (:class:`ShutdownSignal`);
- a retry policy with exponential backoff and jitter, for reconnecting (:class:`Backoff`, :func:`retry_with_backoff` and :func:`retry_with_backoff_async`);
- a health file which the daemon beats and which a health check reads, such as a Docker ``HEALTHCHECK`` or a ``status`` command (:class:`HealthFile`);
- a base class which ties these together (:class:`ConnectorDaemon`).

A daemon whose main loop blocks subclasses :class:`ConnectorDaemon` and implements ``serve``;
one built on asyncio implements ``serve_async`` instead, and the base class runs it in an event loop which the same signals stop.
Nothing here needs more than the standard library:
the ``app`` a daemon is given may be a Flask app, as for a FlexMeasures plugin's CLI command, or any object with a ``config`` mapping.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import signal
import tempfile
import threading
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ContextManager, Protocol, TypeVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

T = TypeVar("T")


class DaemonApp(Protocol):
    """What a daemon needs of its app: a ``config`` mapping.

    A Flask app qualifies, and so does any object with a ``config`` attribute.
    An ``instance_path`` attribute, when present, is where the health file goes by default (else the working directory),
    and an ``app_context`` method, when present, is entered while the daemon runs.
    """

    config: Mapping[str, Any]


def load_daemon_settings(
    config: Mapping[str, Any],
    prefix: str,
    defaults: Mapping[str, Any],
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect a daemon's settings from the app config, with command line options taking precedence.

    Each setting is looked up in the config as ``<PREFIX>_<SETTING>`` in upper case,
    so that a plugin named ``ocpp`` reads ``OCPP_PORT`` for its ``port`` setting.
    A command line option which was given (so is not None) wins over the config, which wins over the default.

    :param config:    The app config, such as ``app.config``.
    :param prefix:    The plugin's prefix for its config settings, such as ``"OCPP"``.
    :param defaults:  Every setting the daemon takes, with its default value.
    :param overrides: Values from the command line, by setting name; a None value means the option was not given.
    :returns:         The settings, by name.

    Example::

        >>> load_daemon_settings({"OCPP_PORT": 9001}, "ocpp", {"port": 9000, "host": "0.0.0.0"}, {"host": "127.0.0.1", "port": None})
        {'port': 9001, 'host': '127.0.0.1'}
    """
    overrides = overrides or {}
    settings = {}
    for name, default in defaults.items():
        value = overrides.get(name)
        if value is None:
            value = config.get(f"{prefix.upper()}_{name.upper()}", default)
        settings[name] = value
    return settings


#: A setting whose key contains one of these words (in any case) holds a credential, so its value is never logged.
SECRET_KEY_PARTS = (
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "token",
    "secret",
    "key",
    "credential",
    "cookie",
    "signature",
    # An installation or pairing code lets whoever holds it pair.
    "code",
)

#: A URL query parameter with one of these whole names (in any case) also holds a credential, as in a signed URL's ``?sig=...``;
#: not a substring of a key, which would also hide settings such as ``signal_timeout``.
SECRET_QUERY_NAMES = ("sig",)

#: What a redacted value is logged as.
REDACTED = "***"


def _is_secret_key(key: Any) -> bool:
    return isinstance(key, str) and any(
        part in key.lower() for part in SECRET_KEY_PARTS
    )


def _is_secret_query_name(name: str) -> bool:
    return _is_secret_key(name) or name.lower() in SECRET_QUERY_NAMES


def _redact_url(value: str) -> str:
    """Redact the credentials in a URL, and leave any other string as it is.

    That is the password in ``mqtt://user:pw@broker:1883`` and a query parameter whose name holds a credential,
    as in ``https://hooks.example.org/notify?token=abc``; the rest of the URL is kept as it was written.
    """
    if "://" not in value:
        return value
    try:
        parts = urlsplit(value)
        password = parts.password
    except ValueError:
        return value
    netloc = parts.netloc
    if password is not None:
        # Keep the host as written: ``parts.hostname`` lowercases it and drops the brackets of an IPv6 address.
        userinfo, _, host = netloc.rpartition("@")
        netloc = f"{userinfo.split(':', 1)[0]}:{REDACTED}@{host}"
    query = parts.query
    pairs = parse_qsl(query, keep_blank_values=True)
    if any(_is_secret_query_name(name) and secret for name, secret in pairs):
        query = urlencode(
            [
                (
                    name,
                    REDACTED if _is_secret_query_name(name) and secret else secret,
                )
                for name, secret in pairs
            ],
            safe="*",
        )
    if (netloc, query) == (parts.netloc, parts.query):
        return value
    return urlunsplit(parts._replace(netloc=netloc, query=query))


def _redact(key: Any, value: Any) -> Any:
    if _is_secret_key(key) and value not in (None, ""):
        return REDACTED
    if isinstance(value, Mapping):
        return {k: _redact(k, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_redact(None, v) for v in value)
    if isinstance(value, str):
        return _redact_url(value)
    return value


def redacted_settings(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The settings with every credential replaced by ``"***"``, for logging.

    A setting counts as a credential when its key contains one of :data:`SECRET_KEY_PARTS`, such as ``password``, ``token``, ``api_key`` or ``installation_code``;
    nested mappings and lists are redacted the same way, and so are a password inside a URL and a URL's query parameters which hold a credential.
    Unset values (None or empty) are kept, so that an operator can still see that a credential is missing.

    :param settings: The daemon's settings, by name.
    :returns:        A copy which is safe to log.

    Example::

        >>> redacted_settings({"user": "cem@example.org", "password": "s3cret", "api_token": None, "broker": "mqtt://cem:pw@[fd00::12]:1883"})
        {'user': 'cem@example.org', 'password': '***', 'api_token': None, 'broker': 'mqtt://cem:***@[fd00::12]:1883'}
        >>> redacted_settings({"webhook": "https://hooks.example.org/notify?token=s3cret&channel=ops"})
        {'webhook': 'https://hooks.example.org/notify?token=***&channel=ops'}
    """
    return {key: _redact(key, value) for key, value in settings.items()}


class ShutdownSignal:
    """A stop event which SIGTERM and SIGINT set, so that a daemon's loop can end cleanly.

    Use it as a context manager in the main thread: it installs the handlers on entry and restores the previous ones on exit.
    Signal handlers can only be installed in the main thread; elsewhere, only :meth:`stop` sets the event.
    :meth:`stop` sets the asyncio events from :meth:`install_async` too, from any thread, so it stops a daemon built on asyncio as a signal would.
    A second signal while stopping raises ``KeyboardInterrupt``, so that a daemon which hangs on shutdown can still be interrupted.
    """

    def __init__(
        self,
        logger: logging.Logger | None = None,
        signals: Iterable[int] = (signal.SIGTERM, signal.SIGINT),
    ):
        self.event = threading.Event()
        self.logger = logger or logging.getLogger(__name__)
        self.signals = tuple(signals)
        self.received: int | None = None
        self._previous_handlers: dict[int, Any] = {}
        self._async_events: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    def _handle(self, signum: int, frame: Any) -> None:
        if self.event.is_set():
            raise KeyboardInterrupt
        self.received = signum
        self.logger.info("Received %s, shutting down ...", signal.Signals(signum).name)
        self.stop()

    def __enter__(self) -> "ShutdownSignal":
        if threading.current_thread() is threading.main_thread():
            for signum in self.signals:
                self._previous_handlers[signum] = signal.signal(signum, self._handle)
        return self

    def __exit__(self, *exc_info: Any) -> None:
        for signum, handler in self._previous_handlers.items():
            signal.signal(signum, handler)
        self._previous_handlers.clear()

    def stop(self) -> None:
        """Set the event, as a signal would: also the asyncio events from :meth:`install_async`, from any thread."""
        self.event.set()
        for loop, async_event in self._async_events:
            try:
                loop.call_soon_threadsafe(async_event.set)
            except RuntimeError:  # that loop is closed already
                pass

    def is_set(self) -> bool:
        return self.event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        """Wait until the event is set or the timeout passes, and say whether it was set."""
        return self.event.wait(timeout)

    def install_async(self, loop: asyncio.AbstractEventLoop) -> asyncio.Event:
        """Return an asyncio event which the same signals set, for a daemon built on asyncio.

        The handlers are installed on the loop rather than with ``signal.signal``, as asyncio requires,
        and the threading event is set too, so :meth:`is_set` keeps answering.
        Where the loop can't handle signals (outside the main thread, or on Windows), :meth:`stop`
        and any handlers installed by entering this context still set the event.
        """
        async_event = asyncio.Event()
        self._async_events.append((loop, async_event))
        if self.event.is_set():
            async_event.set()
        for signum in self.signals:
            try:
                loop.add_signal_handler(signum, self._handle, signum, None)
            except (NotImplementedError, RuntimeError):
                break
        return async_event


class Backoff:
    """Delays which grow exponentially up to a cap, with jitter, and start over after a success.

    Example::

        >>> backoff = Backoff(base=1, cap=8, jitter=0)
        >>> [backoff.next_delay() for _ in range(5)]
        [1.0, 2.0, 4.0, 8.0, 8.0]
        >>> backoff.reset()
        >>> backoff.next_delay()
        1.0
    """

    def __init__(
        self,
        base: float = 1.0,
        cap: float = 60.0,
        factor: float = 2.0,
        jitter: float = 0.2,
    ):
        self.base = base
        self.cap = cap
        self.factor = factor
        self.jitter = jitter
        self.attempts = 0

    def next_delay(self) -> float:
        """Return the delay before the next attempt, and count the attempt."""
        try:
            delay = float(min(self.cap, self.base * self.factor**self.attempts))
        except OverflowError:
            # After a thousand attempts or so, which a long outage takes.
            delay = float(self.cap)
        self.attempts += 1
        if self.jitter:
            delay = delay * (1 + random.uniform(-self.jitter, self.jitter))
        return delay

    def reset(self) -> None:
        self.attempts = 0

    def delays(self) -> Iterator[float]:
        """Yield delays for as long as attempts keep failing."""
        while True:
            yield self.next_delay()


def retry_with_backoff(
    attempt: Callable[[], T],
    stop: ShutdownSignal,
    backoff: Backoff | None = None,
    exceptions: tuple[type[BaseException], ...] = (OSError,),
    logger: logging.Logger | None = None,
    describe: str = "connection attempt",
) -> T | None:
    """Call ``attempt`` until it succeeds or the daemon is told to stop, waiting longer after each failure.

    :param attempt:    A callable which raises one of ``exceptions`` when it fails.
    :param stop:       The daemon's stop event; waiting for the next attempt ends as soon as it is set.
    :param backoff:    The delays to wait between attempts; by default one second doubling up to a minute.
    :param exceptions: The exceptions which count as a failed attempt; any other exception propagates.
    :param logger:     Where the failures are logged, at warning level.
    :param describe:   What the attempt is, for the log.
    :returns:          What ``attempt`` returned, or None when the daemon was stopped before an attempt succeeded.
    """
    backoff = backoff or Backoff()
    logger = logger or logging.getLogger(__name__)
    while not stop.is_set():
        try:
            result = attempt()
        except exceptions as exc:
            delay = backoff.next_delay()
            logger.warning(
                "%s failed (%s: %s); retrying in %.1f s.",
                describe.capitalize(),
                type(exc).__name__,
                exc,
                delay,
            )
            stop.wait(delay)
            continue
        backoff.reset()
        return result
    return None


async def retry_with_backoff_async(
    attempt: Callable[[], Awaitable[T]],
    stop: asyncio.Event,
    backoff: Backoff | None = None,
    exceptions: tuple[type[BaseException], ...] = (OSError,),
    logger: logging.Logger | None = None,
    describe: str = "connection attempt",
) -> T | None:
    """The asyncio counterpart of :func:`retry_with_backoff`, awaiting ``attempt`` and the delays between attempts.

    :param stop: An asyncio event, such as the one :meth:`ShutdownSignal.install_async` returns.
    """
    backoff = backoff or Backoff()
    logger = logger or logging.getLogger(__name__)
    while not stop.is_set():
        try:
            result = await attempt()
        except exceptions as exc:
            delay = backoff.next_delay()
            logger.warning(
                "%s failed (%s: %s); retrying in %.1f s.",
                describe.capitalize(),
                type(exc).__name__,
                exc,
                delay,
            )
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            continue
        backoff.reset()
        return result
    return None


class HealthFile:
    """A small JSON file which a daemon beats, so that a health check can tell a live daemon from a hung one.

    The file holds the daemon's name, pid, start time, the time of the last beat, a status and any details the daemon adds.
    It is written atomically, so a reader never sees half a file.
    A check reads it with :meth:`read` and judges it stale when the last beat is older than it allows.
    """

    def __init__(self, path: str | os.PathLike, name: str):
        self.path = Path(path)
        self.name = name
        self.started_at = _now()

    def beat(self, status: str = "ok", **details: Any) -> None:
        """Write the file, with the current time as the time of the last beat."""
        payload = {
            "name": self.name,
            "pid": os.getpid(),
            "started_at": self.started_at.isoformat(),
            "updated_at": _now().isoformat(),
            "status": status,
            "details": details,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A temporary file of its own for each beat, as two threads of one daemon may beat at once, and each renames its file into place.
        fd, tmp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as tmp_file:
                tmp_file.write(json.dumps(payload))
            os.replace(tmp_name, self.path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def remove(self) -> None:
        """Remove the file, which says the daemon stopped on purpose."""
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    @classmethod
    def read(
        cls, path: str | os.PathLike, max_age: float | None = None
    ) -> dict[str, Any]:
        """Read a health file and say whether it is fresh.

        :param path:    The health file.
        :param max_age: Seconds since the last beat after which the daemon counts as stale.
        :returns:       The file's contents, with ``"age"`` in seconds and ``"healthy"`` added,
                        or ``{"healthy": False, "status": "missing"}`` when there is no file.
        """
        try:
            payload = json.loads(Path(path).read_text())
        except FileNotFoundError:
            return {"healthy": False, "status": "missing"}
        age = (_now() - datetime.fromisoformat(payload["updated_at"])).total_seconds()
        payload["age"] = age
        payload["healthy"] = payload.get("status") == "ok" and (
            max_age is None or age <= max_age
        )
        return payload


class ConnectorDaemon:
    """Base class for a plugin's long-lived connector process.

    A subclass implements :meth:`serve` (blocking until ``self.stop`` is set) or :meth:`serve_async` (an asyncio coroutine),
    and :meth:`run` does the rest: it enters the app context (if the app has one), installs the signal handlers, beats the health file,
    logs the start and the end, and removes the health file when the daemon stopped on purpose.
    A ``serve`` which raises leaves the health file behind with status ``"failed"`` (``"interrupted"`` after a second signal),
    so a health check sees what happened.

    A daemon built on asyncio beats from its event loop, so its health file goes stale when the loop hangs.
    A blocking ``serve`` gets a heartbeat thread, which shows only that the process lives;
    to have a hang in its own loop show too, it calls :meth:`beat` from that loop and sets ``heartbeat_interval`` to None.

    Example::

        class OcppDaemon(ConnectorDaemon):
            name = "ocpp"
            settings_defaults = {"host": "0.0.0.0", "port": 9000}

            async def serve_async(self):
                server = await websockets.serve(self.on_connect, self.settings["host"], self.settings["port"])
                await self.stop_async.wait()
                server.close()

        @bp.cli.command("serve")
        @click.option("--port", type=int, default=None)
        @with_appcontext
        def serve(port):
            OcppDaemon(current_app._get_current_object(), overrides={"port": port}).run()
    """

    name: str = "connector"
    settings_defaults: Mapping[str, Any] = {}
    heartbeat_interval: float | None = 30.0

    def __init__(
        self,
        app: DaemonApp,
        overrides: Mapping[str, Any] | None = None,
        health_file: str | os.PathLike | None = None,
        logger: logging.Logger | None = None,
    ):
        self.app = app
        self.logger = logger or logging.getLogger(f"flexmeasures.{self.name}")
        self.settings = load_daemon_settings(
            app.config, self.name, self.settings_defaults, overrides
        )
        if health_file is None:
            health_file = app.config.get(
                f"{self.name.upper()}_HEALTH_FILE",
                os.path.join(
                    getattr(app, "instance_path", os.getcwd()),
                    f"{self.name}-health.json",
                ),
            )
        self.health = HealthFile(health_file, self.name)
        self.stop = ShutdownSignal(self.logger)
        self.stop_async: asyncio.Event | None = None

    def serve(self) -> None:
        """Run the daemon until ``self.stop`` is set; a blocking daemon overrides this."""
        asyncio.run(self._serve_in_loop())

    async def serve_async(self) -> None:
        """Run the daemon until ``self.stop_async`` is set; a daemon built on asyncio overrides this."""
        raise NotImplementedError("Implement serve or serve_async.")

    async def _serve_in_loop(self) -> None:
        self.stop_async = self.stop.install_async(asyncio.get_running_loop())
        heartbeat = asyncio.ensure_future(self._heartbeat_async())
        try:
            await self.serve_async()
        finally:
            heartbeat.cancel()

    async def _heartbeat_async(self) -> None:
        if self.heartbeat_interval is None:
            return
        while True:
            await asyncio.sleep(self.heartbeat_interval)
            self.beat()

    def _heartbeat(self) -> None:
        while not self.stop.wait(self.heartbeat_interval):
            self.beat()

    def _uses_asyncio(self) -> bool:
        """Whether this daemon runs ``serve_async``, which beats from its event loop, rather than a ``serve`` of its own."""
        return type(self).serve is ConnectorDaemon.serve

    def _stop_heartbeat(self, heartbeat: threading.Thread | None) -> None:
        self.stop.stop()
        if heartbeat is not None:
            heartbeat.join(timeout=1)

    def beat(self, status: str = "ok", **details: Any) -> None:
        """Write the health file; a subclass may add details, such as how many devices are connected."""
        self.health.beat(status, **details)

    def _app_context(self) -> ContextManager[Any]:
        app_context = getattr(self.app, "app_context", None)
        return app_context() if callable(app_context) else nullcontext()

    def run(self) -> None:
        """Run the daemon in the app context (if any), with signal handling and the health file taken care of."""
        self.logger.info(
            "Starting %s daemon with settings %s.",
            self.name,
            redacted_settings(self.settings),
        )
        with self._app_context(), self.stop:
            self.beat(status="starting")
            heartbeat = None
            if not self._uses_asyncio() and self.heartbeat_interval is not None:
                heartbeat = threading.Thread(target=self._heartbeat, daemon=True)
                heartbeat.start()
            try:
                self.serve()
            except BaseException as exc:
                # Stop the heartbeat first, so that it can't write "ok" over what happened.
                self._stop_heartbeat(heartbeat)
                if isinstance(exc, Exception):
                    self.beat(status="failed", error=f"{type(exc).__name__}: {exc}")
                    self.logger.exception("%s daemon failed.", self.name.capitalize())
                else:
                    self.beat(status="interrupted", error=type(exc).__name__)
                raise
            finally:
                self._stop_heartbeat(heartbeat)
        self.health.remove()
        self.logger.info("%s daemon stopped.", self.name.capitalize())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def sleep_unless_stopped(stop: ShutdownSignal, seconds: float) -> bool:
    """Sleep for the given seconds, unless the daemon is told to stop first, and say whether it was.

    This is what a polling daemon puts between two polls, so that a stop takes effect right away.
    """
    return stop.wait(seconds) if seconds > 0 else stop.is_set()
