"""The building blocks for a connector's long-lived daemon."""

import asyncio
import logging
import os
import signal
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

import pytest

from flexmeasures_client.connectors.daemon import (
    Backoff,
    ConnectorDaemon,
    HealthFile,
    ShutdownSignal,
    load_daemon_settings,
    redacted_settings,
    retry_with_backoff,
    retry_with_backoff_async,
    sleep_unless_stopped,
)

_current_app: ContextVar = ContextVar("current_app", default=None)


class FakeApp:
    """Stands in for a Flask app: a config, an instance path and an app context."""

    def __init__(self, instance_path, **config):
        self.config = config
        self.instance_path = str(instance_path)

    @contextmanager
    def app_context(self):
        token = _current_app.set(self)
        try:
            yield
        finally:
            _current_app.reset(token)


class ConfigOnly:
    """An app which is nothing but a config, as for a daemon without Flask."""

    def __init__(self, **config):
        self.config = config


@pytest.fixture
def app(tmp_path):
    return FakeApp(tmp_path / "instance")


def test_load_daemon_settings_precedence():
    """A given command line option wins over the config, which wins over the default."""
    config = {"OCPP_PORT": 9001, "OCPP_HOST": "10.0.0.1", "MQTT_PORT": 1883}
    defaults = {"port": 9000, "host": "0.0.0.0", "tls": False}
    settings = load_daemon_settings(
        config, "ocpp", defaults, overrides={"host": "127.0.0.1", "port": None}
    )
    assert settings == {"port": 9001, "host": "127.0.0.1", "tls": False}
    assert load_daemon_settings(config, "mqtt", defaults) == {
        "port": 1883,
        "host": "0.0.0.0",
        "tls": False,
    }


def test_backoff_grows_to_the_cap_and_resets():
    backoff = Backoff(base=0.5, cap=4, jitter=0)
    assert [backoff.next_delay() for _ in range(5)] == [0.5, 1, 2, 4, 4]
    backoff.reset()
    assert backoff.next_delay() == 0.5


def test_backoff_stays_at_the_cap_through_a_long_outage():
    """Doubling a float a thousand times or so overflows, which used to end the daemon after about 17 hours of trying."""
    backoff = Backoff(jitter=0)
    delays = [backoff.next_delay() for _ in range(3000)]
    assert set(delays[6:]) == {60}


def test_backoff_jitter_stays_within_bounds():
    backoff = Backoff(base=10, cap=10, jitter=0.2)
    delays = [backoff.next_delay() for _ in range(50)]
    assert all(8 <= delay <= 12 for delay in delays)
    assert len(set(delays)) > 1, "jitter should vary the delays"


def test_retry_with_backoff_retries_until_success(caplog):
    attempts = []

    def attempt():
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionRefusedError("not yet")
        return "connected"

    stop = ShutdownSignal()
    backoff = Backoff(base=0.001, jitter=0)
    with caplog.at_level(logging.WARNING):
        result = retry_with_backoff(attempt, stop, backoff=backoff, describe="link-up")
    assert result == "connected"
    assert len(attempts) == 3
    assert caplog.text.count("Link-up failed") == 2
    assert backoff.attempts == 0, "a success starts the delays over"


def test_retry_with_backoff_gives_up_when_stopped():
    """A stop set during the wait ends the retrying, and an unexpected exception is not retried."""
    stop = ShutdownSignal()
    attempts = []

    def attempt():
        attempts.append(1)
        stop.stop()
        raise OSError("down")

    assert retry_with_backoff(attempt, stop, backoff=Backoff(base=10, jitter=0)) is None
    assert len(attempts) == 1

    with pytest.raises(ValueError):
        retry_with_backoff(
            lambda: (_ for _ in ()).throw(ValueError()), ShutdownSignal()
        )


def test_retry_with_backoff_async_retries_until_success():
    attempts = []

    async def attempt():
        attempts.append(1)
        if len(attempts) < 2:
            raise ConnectionResetError("not yet")
        return "connected"

    async def scenario():
        stop = asyncio.Event()
        return await retry_with_backoff_async(
            attempt, stop, backoff=Backoff(base=0.001, jitter=0)
        )

    assert asyncio.run(scenario()) == "connected"
    assert len(attempts) == 2


def test_shutdown_signal_is_set_by_sigterm_and_restores_the_handler():
    previous = signal.getsignal(signal.SIGTERM)
    with ShutdownSignal() as stop:
        assert not stop.is_set()
        os.kill(os.getpid(), signal.SIGTERM)
        assert stop.wait(timeout=2)
        assert stop.received == signal.SIGTERM
        # A second signal while stopping interrupts whatever hangs.
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.1)
    assert signal.getsignal(signal.SIGTERM) is previous


def test_sleep_unless_stopped_returns_early():
    stop = ShutdownSignal()
    threading.Timer(0.05, stop.stop).start()
    started = time.monotonic()
    assert sleep_unless_stopped(stop, 5) is True
    assert time.monotonic() - started < 2
    assert sleep_unless_stopped(stop, 0) is True


def test_health_file_beats_and_reads(tmp_path):
    path = tmp_path / "health" / "ocpp.json"
    assert HealthFile.read(path) == {"healthy": False, "status": "missing"}
    health = HealthFile(path, "ocpp")
    health.beat(connected_devices=3)
    status = HealthFile.read(path, max_age=60)
    assert status["healthy"] is True
    assert status["name"] == "ocpp"
    assert status["pid"] == os.getpid()
    assert status["details"] == {"connected_devices": 3}
    assert 0 <= status["age"] < 60
    assert HealthFile.read(path, max_age=0)["healthy"] is False, "a beat ages"
    health.beat(status="failed", error="boom")
    assert HealthFile.read(path)["healthy"] is False
    health.remove()
    assert not path.exists()
    health.remove()  # removing twice is fine


class BlockingDaemon(ConnectorDaemon):
    name = "blocking"
    settings_defaults = {"port": 9000}
    heartbeat_interval = 0.01

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saw_app_context = False

    def serve(self):
        self.saw_app_context = _current_app.get() is self.app
        self.stop.wait(5)


class AsyncDaemon(ConnectorDaemon):
    name = "asynchronous"
    heartbeat_interval = 0.01

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saw_app_context = False

    async def serve_async(self):
        self.saw_app_context = _current_app.get() is self.app
        await asyncio.wait_for(self.stop_async.wait(), timeout=5)


def test_health_file_beats_from_several_threads_at_once(tmp_path):
    """A daemon may beat from its heartbeat thread while its own loop beats too: no beat may fail on the other's temporary file."""
    health = HealthFile(tmp_path / "health.json", name="busy")
    errors = []

    def beat_often():
        try:
            for _ in range(300):
                health.beat()
        except OSError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=beat_often) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert HealthFile.read(tmp_path / "health.json")["status"] == "ok"
    assert [path.name for path in tmp_path.iterdir()] == ["health.json"]


@pytest.mark.parametrize("daemon_class", [BlockingDaemon, AsyncDaemon])
def test_connector_daemon_runs_until_signalled(app, tmp_path, daemon_class):
    """A daemon runs its serve method in the app context, beats its health file, and stops cleanly on SIGTERM."""
    health_path = tmp_path / "health.json"
    daemon = daemon_class(app, overrides={"port": 9100}, health_file=health_path)
    assert daemon.settings == ({"port": 9100} if daemon_class is BlockingDaemon else {})

    def send_sigterm_once_healthy():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if HealthFile.read(health_path).get("status") == "ok":
                break
            time.sleep(0.01)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=send_sigterm_once_healthy).start()
    daemon.run()
    assert daemon.saw_app_context
    assert daemon.stop.received == signal.SIGTERM
    assert (
        not health_path.exists()
    ), "a daemon which stopped on purpose removes its health file"


def test_connector_daemon_failure_is_recorded_in_the_health_file(app, tmp_path):
    class FailingDaemon(ConnectorDaemon):
        name = "failing"

        def serve(self):
            raise RuntimeError("the broker went away")

    health_path = tmp_path / "health.json"
    with pytest.raises(RuntimeError):
        FailingDaemon(app, health_file=health_path).run()
    status = HealthFile.read(health_path)
    assert status["healthy"] is False
    assert status["status"] == "failed"
    assert status["details"]["error"] == "RuntimeError: the broker went away"


def test_connector_daemon_health_file_defaults_to_the_instance_path(app):
    daemon = BlockingDaemon(app)
    assert str(daemon.health.path).startswith(app.instance_path)
    assert daemon.health.path.name == "blocking-health.json"


def test_connector_daemon_runs_without_an_app_context(tmp_path, monkeypatch):
    """An app with only a config runs too, its health file in the working directory by default."""
    monkeypatch.chdir(tmp_path)

    class Quick(ConnectorDaemon):
        name = "quick"
        settings_defaults = {"port": 9000}

        def serve(self):
            self.served = True

    daemon = Quick(ConfigOnly(QUICK_PORT=9200))
    assert daemon.settings == {"port": 9200}
    assert daemon.health.path == tmp_path / "quick-health.json"
    daemon.run()
    assert daemon.served
    assert not daemon.health.path.exists()


def test_redacted_settings_hides_credentials_and_keeps_the_rest():
    settings = {
        "host": "0.0.0.0",
        "fm_user": "cem@example.org",
        "FM_PASSWORD": "s3cret",
        "admin_token": "t0ken",
        "api_key": "k3y",
        "client_secret": "sh",
        "installation_code": "FMC-K7M2QX-9TRB4-WZ8HN-3PJDK-V6FAC",
        "unset_token": None,
        "empty_password": "",
        "fm": {"user": "cem", "password": "nested"},
        "brokers": ["mqtt://cem:pw@broker:1883", "mqtt://broker:1883"],
        "port": 9000,
    }
    redacted = redacted_settings(settings)
    assert redacted == {
        "host": "0.0.0.0",
        "fm_user": "cem@example.org",
        "FM_PASSWORD": "***",
        "admin_token": "***",
        "api_key": "***",
        "client_secret": "***",
        "installation_code": "***",
        "unset_token": None,
        "empty_password": "",
        "fm": {"user": "cem", "password": "***"},
        "brokers": ["mqtt://cem:***@broker:1883", "mqtt://broker:1883"],
        "port": 9000,
    }
    assert settings["FM_PASSWORD"] == "s3cret", "the settings themselves are left alone"


class CredentialedDaemon(ConnectorDaemon):
    name = "credentialed"
    settings_defaults = {"host": "0.0.0.0", "password": None, "token": None}

    def serve(self):
        pass


def test_connector_daemon_run_logs_its_settings_without_credentials(
    app, tmp_path, caplog
):
    """Going through ``run`` matters: a connector which delegates to this base class logs what this logs."""
    daemon = CredentialedDaemon(
        app,
        overrides={"password": "s3cret-pw", "token": "s3cret-token"},
        health_file=tmp_path / "health.json",
    )
    with caplog.at_level(logging.INFO, logger="flexmeasures.credentialed"):
        daemon.run()
    starting = [
        r.getMessage()
        for r in caplog.records
        if "Starting credentialed daemon" in r.getMessage()
    ]
    assert len(starting) == 1
    assert "0.0.0.0" in starting[0]
    assert "s3cret" not in caplog.text
    assert (
        daemon.settings["password"] == "s3cret-pw"
    ), "the daemon still uses the real credential"


def test_redacted_settings_keeps_urls_as_written_and_redacts_query_credentials():
    settings = {
        "broker": "mqtt://cem:pw@[fd00::12]:1883",
        "Broker_Host": "mqtt://cem:pw@Broker.Local:1883",
        "webhook": "https://hooks.example.org/notify?token=t0ken&channel=ops",
        "plain": "https://hooks.example.org/notify?channel=ops",
        "mqtt_pwd": "s3cret",
    }
    assert redacted_settings(settings) == {
        "broker": "mqtt://cem:***@[fd00::12]:1883",
        "Broker_Host": "mqtt://cem:***@Broker.Local:1883",
        "webhook": "https://hooks.example.org/notify?token=***&channel=ops",
        "plain": "https://hooks.example.org/notify?channel=ops",
        "mqtt_pwd": "***",
    }


def test_redacted_settings_redacts_signature_query_parameters_but_not_signal_settings():
    """Signed URLs carry their credential as ``sig``, ``signature`` or ``X-Amz-Signature``; ``sig`` counts only as a whole parameter name."""
    settings = {
        "webhook": "https://hooks.example.org/notify?sig=a&signature=b&X-Amz-Signature=c&apikey=d&channel=ops",
        "upload": "https://bucket.example.org/f?SIG=e&signal=f",
        "signal_timeout": 5,
    }
    assert redacted_settings(settings) == {
        "webhook": "https://hooks.example.org/notify?sig=***&signature=***&X-Amz-Signature=***&apikey=***&channel=ops",
        "upload": "https://bucket.example.org/f?SIG=***&signal=f",
        "signal_timeout": 5,
    }


def test_stop_reaches_an_asyncio_daemon(app, tmp_path):
    """``stop`` sets the event as a signal would, so it ends ``serve_async`` too, from any thread."""

    class Waits(ConnectorDaemon):
        name = "waits"

        async def serve_async(self):
            await asyncio.wait_for(self.stop_async.wait(), timeout=5)

    daemon = Waits(app, health_file=tmp_path / "health.json")
    threading.Timer(0.1, daemon.stop.stop).start()
    started = time.monotonic()
    daemon.run()
    assert time.monotonic() - started < 2


def test_asyncio_daemon_runs_outside_the_main_thread(app, tmp_path):
    """As a blocking daemon does: there the loop can't handle signals, and ``stop`` still ends it."""

    class Waits(ConnectorDaemon):
        name = "waits"

        async def serve_async(self):
            await asyncio.wait_for(self.stop_async.wait(), timeout=5)

    daemon = Waits(app, health_file=tmp_path / "health.json")
    errors = []

    def target():
        try:
            daemon.run()
        except Exception as exc:  # pragma: no cover - the failure this test looks for
            errors.append(exc)

    thread = threading.Thread(target=target)
    thread.start()
    time.sleep(0.2)
    daemon.stop.stop()
    thread.join(5)
    assert not thread.is_alive()
    assert errors == []


def test_asyncio_daemon_health_goes_stale_while_its_loop_hangs(app, tmp_path):
    """An asyncio daemon beats from its event loop only, so a loop stuck in a blocking call shows in the health file."""
    health_path = tmp_path / "health.json"

    class Hangs(ConnectorDaemon):
        name = "hangs"
        heartbeat_interval = 0.05

        async def serve_async(self):
            await asyncio.sleep(0.3)
            time.sleep(1.0)  # the loop is stuck

    ages = []

    def sample():
        time.sleep(0.9)
        ages.append(HealthFile.read(health_path, max_age=0.5))

    sampler = threading.Thread(target=sample)
    sampler.start()
    Hangs(app, health_file=health_path).run()
    sampler.join()
    assert ages[0]["healthy"] is False
    assert ages[0]["age"] > 0.5


def test_failed_status_is_not_overwritten_by_the_heartbeat(app, tmp_path):
    class Fails(ConnectorDaemon):
        name = "fails"
        heartbeat_interval = 0.0002  # a beat due at about every moment

        def serve(self):
            time.sleep(0.002)
            raise RuntimeError("the broker went away")

    for i in range(50):
        health_path = tmp_path / f"health-{i}.json"
        with pytest.raises(RuntimeError):
            Fails(app, health_file=health_path).run()
        assert HealthFile.read(health_path)["status"] == "failed"


def test_interrupted_daemon_leaves_no_healthy_file(app, tmp_path):
    """A second signal raises KeyboardInterrupt out of ``serve``: the health file must not keep saying "ok"."""

    class Interrupted(ConnectorDaemon):
        name = "interrupted"
        heartbeat_interval = 0.01

        def serve(self):
            time.sleep(0.05)
            raise KeyboardInterrupt

    health_path = tmp_path / "health.json"
    with pytest.raises(KeyboardInterrupt):
        Interrupted(app, health_file=health_path).run()
    status = HealthFile.read(health_path)
    assert status["status"] == "interrupted"
    assert status["healthy"] is False
