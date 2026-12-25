"""The connector link: pairing by installation code, token renewal per session, and admin requests over the channel."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import ssl
import stat
import subprocess
import time

import pytest
import pytest_asyncio

from flexmeasures_client.connectors.daemon import Backoff
from flexmeasures_client.connectors.link import (
    ConnectorLink,
    ConnectorRevoked,
    LinkUnavailable,
    PairingRefused,
    PairingRequired,
    TokenStore,
    asgi_dispatcher,
    connection,
)
from flexmeasures_client.connectors.link.pairing import split_installation_code
from flexmeasures_client.connectors.link.transport import API, open_session, origin_of
from tests.connectors.link.fake_server import CODE, OTHER_CODE, FakeFlexMeasures


async def dispatcher(method, path, body):
    if path == "/health":
        return 200, {"status": "ok"}
    if (method, path) == ("POST", "/echo"):
        return 201, body
    if path == "/broken":
        raise RuntimeError("handler bug")
    if path == "/not-json":
        return 200, object()
    if path == "/large":
        return 200, "x" * 1024 * 1024
    return 404, {"error": "not_found"}


@pytest_asyncio.fixture
async def fm():
    fake = await FakeFlexMeasures().start()
    yield fake
    await fake.stop()


@pytest.fixture
def store(tmp_path) -> TokenStore:
    return TokenStore(tmp_path / "state" / "link.json")


def make_link(fm: FakeFlexMeasures, store: TokenStore, **kwargs) -> ConnectorLink:
    settings = {
        "installation_code": CODE,
        "connector": {"kind": "test", "version": "0"},
        "backoff": Backoff(base=0.02, cap=0.1, jitter=0),
        **kwargs,
    }
    return ConnectorLink(fm.origin, store, dispatcher, **settings)


async def eventually(condition, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "This did not happen in time."
        await asyncio.sleep(0.01)


async def run_to_end(link: ConnectorLink, stop: asyncio.Event | None = None) -> None:
    """Run a link which is to stop by itself."""
    await asyncio.wait_for(link.run(stop), 5)


async def cancel(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def run_one_session(fm: FakeFlexMeasures, store: TokenStore) -> None:
    """Have the connector pair and open its channel, and stop."""
    task = asyncio.create_task(make_link(fm, store).run())
    await fm.ask("GET", "/health")
    await cancel(task)
    await eventually(lambda: not fm.channel_open.is_set())
    fm.requests.clear()


async def assert_connects(link: ConnectorLink, fm: FakeFlexMeasures) -> None:
    task = asyncio.create_task(link.run())
    try:
        assert (await fm.ask("GET", "/health"))[0] == 200
        assert link.store.load()["access_token"] == fm.access
        assert "pending_token" not in link.store.load()
    finally:
        await cancel(task)
    # Else a next link's requests may go to this channel, while the server has not noticed yet that it closed.
    await eventually(lambda: not fm.channel_open.is_set())


# --- Pairing ---


@pytest.mark.asyncio
async def test_pairs_dials_in_and_answers_admin_requests(fm, store):
    link = make_link(fm, store)
    task = asyncio.create_task(link.run())
    try:
        assert await fm.ask("GET", "/health") == (200, {"status": "ok"})
        assert await fm.ask("POST", "/echo", {"a": 1}) == (201, {"a": 1})
        assert await fm.ask("GET", "/nope") == (404, {"error": "not_found"})
        assert link.connected.is_set()
        assert fm.connector == {"kind": "test", "version": "0"}
        assert fm.statuses[0] == {"status": "ok"}
    finally:
        await cancel(task)
    assert not link.connected.is_set()


@pytest.mark.asyncio
async def test_neither_code_nor_tokens_are_logged_and_the_secret_is_never_sent(
    fm, store, caplog
):
    caplog.set_level("DEBUG")
    await assert_connects(make_link(fm, store), fm)
    _, secret = split_installation_code(CODE)
    sent = "".join(body for _, body, _ in fm.requests)
    assert split_installation_code(CODE)[0] in sent
    logged = caplog.text.replace("-", "")
    assert "aired with FlexMeasures" in caplog.text
    for group in (secret, *CODE.split("-")[2:]):
        assert group not in sent
        assert group not in logged
    tokens = [token for _, _, token in fm.requests if token] + fm.api_tokens
    assert tokens
    assert not any(token in caplog.text for token in tokens)


@pytest.mark.asyncio
async def test_a_relay_at_another_origin_gets_no_answer(store):
    """A relay passes on the proof of the real server, which is for the real server's origin, not for the address dialled."""
    relay = await FakeFlexMeasures(proof_origin="https://fm.example.com").start()
    try:
        with pytest.raises(PairingRefused, match="is at 'https://fm.example.com'"):
            await run_to_end(make_link(relay, store))
        assert relay.paths() == ["/pairing/request"]
        assert "access_token" not in store.load()
    finally:
        await relay.stop()


@pytest.mark.asyncio
async def test_a_server_which_does_not_know_the_code_gets_no_answer(store):
    lookup = CODE.split("-")[1]
    impostor = await FakeFlexMeasures(
        code=OTHER_CODE.replace(OTHER_CODE.split("-")[1], lookup)
    ).start()
    try:
        with pytest.raises(PairingRefused, match="could not prove"):
            await run_to_end(make_link(impostor, store))
        assert impostor.paths() == ["/pairing/request"]
    finally:
        await impostor.stop()


@pytest.mark.asyncio
async def test_a_refused_code_stops_the_link(fm, store):
    with pytest.raises(PairingRefused, match="ask the FlexMeasures admin"):
        await run_to_end(make_link(fm, store, installation_code=OTHER_CODE))
    assert fm.paths() == ["/pairing/request"]


@pytest.mark.asyncio
async def test_pairing_is_tried_again_while_the_server_is_unavailable(fm, store):
    fm.refuse("/pairing/request", 503, "not_configured")
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        await eventually(lambda: len(fm.requests) >= 2)
        fm.overrides.clear()
        assert (await fm.ask("GET", "/health"))[0] == 200
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_a_full_plan_is_told_and_the_same_code_works_once_there_is_room(
    fm, store, caplog
):
    fm.refuse(
        "/pairing/finalize", 403, "plan_quota_exceeded", "This plan allows 5 users."
    )
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        await eventually(lambda: fm.paths().count("/pairing/finalize") >= 2)
        assert "This plan allows 5 users." in caplog.text
        fm.overrides.clear()
        assert (await fm.ask("GET", "/health"))[0] == 200
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_the_code_is_not_spent_when_the_token_cannot_be_stored(
    fm, store, monkeypatch, caplog
):
    def read_only(data):
        raise OSError("Read-only file system")

    monkeypatch.setattr(store, "save", read_only)
    task = asyncio.create_task(make_link(fm, store).run())
    await eventually(lambda: "Read-only file system" in caplog.text)
    await cancel(task)
    assert fm.requests == []


@pytest.mark.asyncio
async def test_a_used_code_is_not_tried_again_and_a_new_one_is(fm, store):
    await run_one_session(fm, store)
    fm.access = None  # FlexMeasures forgot the token.
    with pytest.raises(PairingRequired, match="new installation code"):
        await run_to_end(make_link(fm, store))
    with pytest.raises(PairingRequired, match="used before"):
        await run_to_end(make_link(fm, store))
    assert "/pairing/request" not in fm.paths()
    fm.hand_out(OTHER_CODE)
    await assert_connects(make_link(fm, store, installation_code=OTHER_CODE), fm)


@pytest.mark.asyncio
async def test_no_code_and_no_token_stops_the_link(fm, store):
    with pytest.raises(PairingRequired, match="no installation code"):
        await run_to_end(make_link(fm, store, installation_code=""))
    assert fm.requests == []


def test_a_malformed_code_is_refused_at_once_without_repeating_it(store):
    with pytest.raises(ValueError) as exc_info:
        ConnectorLink(
            "https://fm.example.com", store, dispatcher, installation_code=CODE[:-1]
        )
    assert CODE.split("-")[2] not in str(exc_info.value)


# --- Transport ---


@pytest.mark.parametrize(
    "url, origin",
    [
        ("https://FM.Example.com:443/some/page?x=1", "https://fm.example.com"),
        ("https://fm.example.com:8443", "https://fm.example.com:8443"),
        ("https://münchen.example", "https://xn--mnchen-3ya.example"),
        ("http://localhost:5000/", "http://localhost:5000"),
        ("http://127.0.0.1:80", "http://127.0.0.1"),
        ("http://[::1]:5000", "http://[::1]:5000"),
    ],
)
def test_origin_is_written_in_one_way(url, origin):
    assert origin_of(url) == origin


@pytest.mark.parametrize(
    "url",
    [
        "http://fm.example.com",
        "http://192.168.1.10:5000",
        "http://localhost.example.com",
        "http://127.0.0.1.example.com",
        "ftp://fm.example.com",
        "fm.example.com",
        "https://",
        "https://fm.example.com:99999",
        "https://user:s3cret@fm.example.com",
        None,
    ],
)
def test_unsafe_and_malformed_addresses_are_refused(url, store):
    with pytest.raises(ValueError) as exc_info:
        ConnectorLink(url, store, dispatcher)
    assert "s3cret" not in str(exc_info.value)


def test_plain_http_is_accepted_when_explicitly_allowed(store):
    link = ConnectorLink(
        "http://192.168.1.10:5000", store, dispatcher, allow_plain_http=True
    )
    assert link.origin == "http://192.168.1.10:5000"


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed(fm, store):
    """Not for a request, and not for the channel either, where another server could then send admin requests."""
    other = await FakeFlexMeasures().start()
    try:
        for path in ("/pairing/request", "/channel"):
            fm.redirect(path, other.origin + API + path)
            link = make_link(fm, store)
            task = asyncio.create_task(link.run())
            await eventually(lambda: fm.paths().count(path) >= 2)
            await cancel(task)
            fm.overrides.clear()
        assert other.requests == []
    finally:
        await other.stop()


@pytest.mark.parametrize(
    "channel_url",
    ["wss://evil.example/channel", "http://127.0.0.1/channel", "nonsense", 3],
)
@pytest.mark.asyncio
async def test_a_channel_elsewhere_is_not_dialled(fm, store, channel_url, caplog):
    fm.channel_url = channel_url
    task = asyncio.create_task(make_link(fm, store).run())
    await eventually(lambda: fm.paths().count("/session/confirm") >= 2)
    await cancel(task)
    assert "channel address which is not at" in caplog.text
    assert "/channel" not in fm.paths()


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    """A self-signed certificate for 127.0.0.1."""
    if shutil.which("openssl") is None:
        pytest.skip("Making a certificate takes openssl.")
    directory = tmp_path_factory.mktemp("tls")
    config = directory / "openssl.cnf"
    config.write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
        "[dn]\nCN=127.0.0.1\n"
        "[ext]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,digitalSignature,keyCertSign\nsubjectKeyIdentifier=hash\n"
    )
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
        + ["-config", config, "-keyout", key, "-out", cert],
        check=True,
        capture_output=True,
    )
    return cert, key


@pytest.mark.asyncio
async def test_certificates_are_verified(certificate, store, caplog):
    cert, key = certificate
    server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_context.load_cert_chain(cert, key)
    fm = await FakeFlexMeasures(ssl_context=server_context).start()
    try:
        task = asyncio.create_task(make_link(fm, store).run())
        await eventually(lambda: "trying again" in caplog.text)
        await cancel(task)
        assert "CERTIFICATE_VERIFY_FAILED" in caplog.text
        assert fm.requests == []
        trusting = ssl.create_default_context(cafile=str(cert))
        await assert_connects(make_link(fm, store, ssl_context=trusting), fm)
    finally:
        await fm.stop()


# --- The store ---


def test_the_token_file_is_for_its_owner_only_whatever_was_there(store):
    store.path.parent.mkdir(parents=True)
    store.path.write_text("{}")
    store.path.chmod(0o666)
    old_umask = os.umask(0)
    try:
        store.save({"access_token": "a"})
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert store.load() == {"access_token": "a"}


def test_a_failed_save_keeps_the_old_state_and_leaves_nothing_behind(
    store, monkeypatch
):
    store.save({"access_token": "a"})

    def full_disk(fd):
        raise OSError("No space left on device")

    monkeypatch.setattr(os, "fsync", full_disk)
    with pytest.raises(OSError):
        store.save({"access_token": "b"})
    assert store.load() == {"access_token": "a"}
    assert os.listdir(store.path.parent) == [store.path.name]


def test_a_damaged_token_file_is_reported_without_its_contents(store, caplog):
    store.save({})
    store.path.write_text('{"access_token": "s3cret')
    assert store.load() == {}
    assert "paired again" in caplog.text and "s3cret" not in caplog.text


# --- Token renewal ---


@pytest.mark.asyncio
async def test_a_restart_uses_the_stored_token_and_renews_it(fm, store):
    await run_one_session(fm, store)
    token_before = fm.access
    await assert_connects(make_link(fm, store), fm)
    assert fm.pairings == 1
    assert fm.access != token_before


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.asyncio
async def test_a_crash_around_confirming_keeps_a_working_token(fm, store, confirmed):
    """The renewed token was stored, and the connector died before noting whether FlexMeasures had confirmed it."""
    await run_one_session(fm, store)
    store.save({**store.load(), "pending_token": "renewed"})
    if confirmed:
        fm.access = "renewed"
    # Otherwise the renewed token never became valid, or it expired.
    await assert_connects(make_link(fm, store), fm)
    assert fm.pairings == 1


@pytest.mark.asyncio
async def test_the_renewed_token_is_stored_before_it_is_confirmed(fm, store):
    await run_one_session(fm, store)
    old = fm.access
    fm.refuse("/session/confirm", 503, "down")
    task = asyncio.create_task(make_link(fm, store).run())
    await eventually(lambda: "/session/confirm" in fm.paths())
    await cancel(task)
    data = store.load()
    assert data["access_token"] == old
    assert data["pending_token"] == fm.pending


@pytest.mark.parametrize(
    "answer",
    [
        (503, "unavailable"),
        (429, "too_many_requests"),
        (401, "proxy_login_required"),
        (404, "not_found"),
    ],
)
@pytest.mark.asyncio
async def test_a_failure_which_is_not_about_the_token_keeps_it(fm, store, answer):
    """The pending token may be the only one which works, so an outage right after a crash must not cost it."""
    await run_one_session(fm, store)
    fm.access = "renewed"
    store.save({**store.load(), "pending_token": "renewed"})
    before = store.load()
    fm.refuse("/session/confirm", *answer)
    fm.refuse("/session/initiate", *answer)
    task = asyncio.create_task(make_link(fm, store).run())
    await eventually(lambda: len(fm.requests) >= 3)
    await cancel(task)
    assert store.load() == before
    fm.overrides.clear()
    fm.requests.clear()
    await assert_connects(make_link(fm, store), fm)


@pytest.mark.asyncio
async def test_tokens_are_not_sent_to_another_server(fm, store):
    await run_one_session(fm, store)
    before = store.load()
    other = await FakeFlexMeasures(code=OTHER_CODE).start()
    try:
        with pytest.raises(PairingRequired):
            await run_to_end(make_link(other, store, installation_code=None))
        # A code which the other server refuses costs the first server's tokens nothing.
        with pytest.raises(PairingRefused):
            await run_to_end(make_link(other, store))
        assert store.load() == before
        assert all(token == "" for _, _, token in other.requests)
    finally:
        await other.stop()


# --- Reconnecting and stopping ---


@pytest.mark.asyncio
async def test_revoked_stops_the_link_for_good_until_registered_again(fm, store):
    link = make_link(fm, store)
    task = asyncio.create_task(link.run())
    await fm.ask("GET", "/health")
    await fm.revoke()
    with pytest.raises(ConnectorRevoked):
        await asyncio.wait_for(task, 5)
    assert "access_token" not in store.load()
    with pytest.raises(LinkUnavailable):
        await link.api_token()

    fm.requests.clear()
    with pytest.raises(ConnectorRevoked):
        await run_to_end(make_link(fm, store))
    assert fm.requests == []

    fm.hand_out(OTHER_CODE)
    await assert_connects(make_link(fm, store, installation_code=OTHER_CODE), fm)
    await assert_connects(make_link(fm, store, installation_code=OTHER_CODE), fm)


@pytest.mark.parametrize(
    "error, reason",
    [
        ("access_token_expired", "not used for too long"),
        ("user_inactive", "deactivated or deleted"),
        ("unauthorized", "may have been revoked"),
    ],
)
@pytest.mark.asyncio
async def test_a_refused_token_stops_the_link_and_says_why(fm, store, error, reason):
    await run_one_session(fm, store)
    fm.refusal = error
    with pytest.raises(PairingRequired, match=f"{reason}.* new installation code"):
        await run_to_end(make_link(fm, store))
    assert "access_token" not in store.load()


@pytest.mark.asyncio
async def test_an_expired_token_is_replaced_with_an_unused_code(fm, store):
    await run_one_session(fm, store)
    fm.refusal = "access_token_expired"
    fm.hand_out(OTHER_CODE)
    await assert_connects(make_link(fm, store, installation_code=OTHER_CODE), fm)


@pytest.mark.asyncio
async def test_reconnects_with_growing_delays_when_channels_do_not_last(fm, store):
    backoff = Backoff(base=0.01, cap=1000, jitter=0)
    link = make_link(fm, store, backoff=backoff)
    task = asyncio.create_task(link.run())
    try:
        for _ in range(3):
            await fm.ask("GET", "/health")
            await fm.close_channel("replaced")
        await fm.ask("GET", "/health")
        assert backoff.attempts == 3
        # After a channel which lasted, the delays start over.
        backoff.cap = 0.01
        await asyncio.sleep(0.02)
        await fm.close_channel("replaced")
        await fm.ask("GET", "/health")
        assert backoff.attempts == 1
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_a_stop_event_ends_the_link(fm, store):
    stop = asyncio.Event()
    link = make_link(fm, store)
    task = asyncio.create_task(link.run(stop))
    await fm.ask("GET", "/health")
    stop.set()
    await asyncio.wait_for(task, 5)
    assert not link.connected.is_set()


@pytest.mark.asyncio
async def test_a_link_with_a_stop_event_still_raises(fm, store):
    with pytest.raises(PairingRequired):
        await run_to_end(make_link(fm, store, installation_code=None), asyncio.Event())


# --- The channel ---


@pytest.mark.asyncio
async def test_the_channel_survives_failing_handlers_and_odd_frames(fm, store):
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        for path, error in (
            ("/broken", "RuntimeError"),
            ("/not-json", "TypeError"),
            ("/large", "FrameTooLarge"),
        ):
            status, body = await fm.ask("GET", path)
            assert (status, body["detail"]) == (500, error)
        await fm.ws.send_str("not JSON")
        await fm.send([1])
        await fm.send({"type": "from-a-newer-server"})
        assert (await fm.ask("GET", "/health"))[0] == 200
        assert fm.paths().count("/channel") == 1
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_the_channel_outlasts_the_request_timeout(fm, store, monkeypatch):
    monkeypatch.setattr(
        "flexmeasures_client.connectors.link.transport.REQUEST_TIMEOUT", 0.3
    )
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        await fm.ask("GET", "/health")
        await asyncio.sleep(0.6)
        assert (await fm.ask("GET", "/health"))[0] == 200
        assert fm.paths().count("/channel") == 1
    finally:
        await cancel(task)


# --- The API token ---


@pytest.mark.asyncio
async def test_the_api_token_is_kept_and_renewed_before_it_expires(fm, store):
    link = make_link(fm, store)
    task = asyncio.create_task(link.run())
    try:
        await fm.ask("GET", "/health")
        first = await link.api_token()
        assert fm.api_tokens == [first]
        due_in = link._api_token_renew_at - time.monotonic()
        assert 0.75 * 21600 < due_in <= 0.8 * 21600
        access = fm.access
        link._api_token_renew_at = time.monotonic() - 1
        renewed = await link.api_token()
        assert fm.api_tokens == [first, renewed]
        assert await link.api_token(refresh=True) == fm.api_tokens[2]
        assert fm.access == access
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_the_api_token_needs_pairing_and_not_the_channel(fm, store):
    with pytest.raises(LinkUnavailable, match="not paired"):
        await make_link(fm, store).api_token()
    await run_one_session(fm, store)
    assert await make_link(fm, store).api_token() == fm.api_tokens[-1]
    fm.access = None
    with pytest.raises(LinkUnavailable, match="not accept"):
        await make_link(fm, store).api_token()


@pytest.mark.asyncio
async def test_no_api_token_while_the_server_is_out_of_reach(fm, store):
    """A daemon which catches the link's own errors should not end on an outage."""
    await run_one_session(fm, store)
    await fm.stop()
    with pytest.raises(LinkUnavailable, match="cannot be reached"):
        await make_link(fm, store).api_token()


@pytest.mark.asyncio
async def test_renewing_the_api_token_waits_for_the_access_token_to_be_renewed(
    fm, store
):
    """Else it would use the old access token just after FlexMeasures replaced it."""
    await run_one_session(fm, store)
    link = make_link(fm, store)
    async with open_session(ssl.create_default_context()) as session:
        _, token = await asyncio.gather(link._start_session(session), link.api_token())
    assert token == fm.api_tokens[-1]
    assert fm.paths() == ["/session/initiate", "/session/confirm"]


@pytest.mark.asyncio
async def test_an_open_channel_keeps_the_access_token_alive(fm, store):
    link = make_link(fm, store, keepalive_interval=0.03)
    task = asyncio.create_task(link.run())
    try:
        await fm.ask("GET", "/health")
        fm.refuse("/session/api-token", 503, "down")
        await eventually(lambda: fm.paths().count("/session/api-token") >= 2)
        fm.overrides.clear()
        before = len(fm.api_tokens)
        await eventually(lambda: len(fm.api_tokens) >= before + 2)
        assert fm.paths().count("/channel") == 1
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_the_server_says_how_soon_to_use_the_access_token(fm, store):
    """A host may let unused tokens expire much sooner than the default 7 days."""
    fm.access_token_max_idle = 0.12
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        await eventually(lambda: fm.paths().count("/session/api-token") >= 2)
        assert fm.paths().count("/channel") == 1
    finally:
        await cancel(task)


@pytest.mark.asyncio
@pytest.mark.parametrize("max_idle", [None, 0, "soon"])
async def test_a_server_which_does_not_say_so_gets_the_default(fm, store, max_idle):
    fm.access_token_max_idle = max_idle
    link = make_link(fm, store)
    task = asyncio.create_task(link.run())
    try:
        await fm.ask("GET", "/health")
        assert link._access_token_max_idle == connection.ACCESS_TOKEN_MAX_IDLE
        assert "/session/api-token" not in fm.paths()
    finally:
        await cancel(task)


# --- Dispatching onto an ASGI app ---


async def asgi_app(scope, receive, send):
    """Answers with what it was asked, in two parts, as a streaming app does, stopping when it hears of a disconnect."""
    message = await receive()
    headers = {name.decode(): value.decode() for name, value in scope["headers"]}
    answer = {
        "method": scope["method"],
        "path": scope["path"],
        "query": scope["query_string"].decode(),
        "client": scope["client"][0],
        "authorization": headers.get("authorization"),
        "body": json.loads(message["body"] or b"null"),
    }
    await send({"type": "http.response.start", "status": 201, "headers": []})
    disconnect = asyncio.ensure_future(receive())
    text = json.dumps(answer).encode()
    await send({"type": "http.response.body", "body": text[:9], "more_body": True})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    if not disconnect.done():
        await send({"type": "http.response.body", "body": text[9:]})
    assert (await disconnect)["type"] == "http.disconnect"


@pytest.mark.asyncio
async def test_asgi_dispatcher_calls_the_admin_routes():
    dispatch = asgi_dispatcher(asgi_app, token="t0ken")
    assert await dispatch("POST", "/pairing-code?ttl=5", {"a": 1}) == (
        201,
        {
            "method": "POST",
            "path": "/admin/pairing-code",
            "query": "ttl=5",
            "client": "127.0.0.1",
            "authorization": "Bearer t0ken",
            "body": {"a": 1},
        },
    )


@pytest.mark.parametrize(
    "path", ["/../secret", "/a/%2e%2e/%2E./secret", "/a%2f..%2f..%2fsecret", "secret"]
)
@pytest.mark.asyncio
async def test_asgi_dispatcher_does_not_leave_the_admin_routes(path):
    assert (await asgi_dispatcher(asgi_app)("GET", path, None))[0] == 400
