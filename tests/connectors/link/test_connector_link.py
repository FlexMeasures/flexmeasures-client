"""The connector link: pairing by installation code, token renewal per session, and admin requests by way of check-ins."""

from __future__ import annotations

import asyncio
import gc
import json
import os
import shutil
import ssl
import stat
import subprocess
import time

import pytest
import pytest_asyncio
from aiohttp import web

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
        return 200, "x" * 600 * 1024
    return 404, {"error": "not_found"}


@pytest_asyncio.fixture
async def fm():
    fake = await FakeFlexMeasures().start()
    yield fake
    await fake.stop()


@pytest.fixture(autouse=True)
def allow_quick_check_ins(monkeypatch):
    monkeypatch.setattr(connection, "MIN_CHECK_IN_INTERVAL", 0.01)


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
    """Have the connector pair and check in, and stop."""
    task = asyncio.create_task(make_link(fm, store).run())
    await fm.ask("GET", "/health")
    await cancel(task)
    fm.requests.clear()


async def assert_connects(link: ConnectorLink, fm: FakeFlexMeasures) -> None:
    task = asyncio.create_task(link.run())
    try:
        assert (await fm.ask("GET", "/health"))[0] == 200
        assert link.store.load()["access_token"] == fm.access
        assert "pending_token" not in link.store.load()
    finally:
        await cancel(task)


# --- Pairing ---


@pytest.mark.asyncio
async def test_pairs_checks_in_and_answers_admin_requests(fm, store):
    link = make_link(fm, store)
    task = asyncio.create_task(link.run())
    try:
        assert await fm.ask("GET", "/health") == (200, {"status": "ok"})
        assert await fm.ask("POST", "/echo", {"a": 1}) == (201, {"a": 1})
        assert await fm.ask("GET", "/nope") == (404, {"error": "not_found"})
        assert link.connected.is_set()
        assert fm.connector == {"kind": "test", "version": "0"}
        assert fm.reports[0] == {
            "/health": {"status": 200, "body": {"status": "ok"}},
            "/devices": {"status": 404, "body": {"error": "not_found"}},
        }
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
async def test_a_redirect_is_not_followed(fm, store, caplog):
    """Not for pairing, and not for a check-in either, where another server could then send admin requests."""
    other = await FakeFlexMeasures().start()
    try:
        for path in ("/pairing/request", "/check-in"):
            fm.redirect(path, other.origin + API + path)
            link = make_link(fm, store)
            task = asyncio.create_task(link.run())
            await eventually(lambda: fm.paths().count(path) >= 2)
            await cancel(task)
            assert "answered with a redirect" in caplog.text
            caplog.clear()
            fm.overrides.clear()
        assert other.requests == []
    finally:
        await other.stop()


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


def maintenance_page() -> web.Response:
    """What a proxy may answer while FlexMeasures is down, with a 200."""
    return web.Response(text="<h1>Back soon</h1>", content_type="text/html")


@pytest.mark.asyncio
async def test_a_maintenance_page_does_not_confirm_a_token(fm, store):
    """Else the connector drops the token which works, and somebody has to pair it again."""
    await run_one_session(fm, store)
    before = store.load()
    fm.overrides["/session/confirm"] = maintenance_page
    task = asyncio.create_task(make_link(fm, store).run())
    await eventually(lambda: fm.paths().count("/session/confirm") >= 2)
    await cancel(task)
    assert store.load()["access_token"] == before["access_token"]
    fm.overrides.clear()
    fm.pending = None  # as it expires within a minute
    await assert_connects(make_link(fm, store), fm)
    assert fm.pairings == 1


@pytest.mark.asyncio
async def test_a_maintenance_page_is_no_check_in(fm, store):
    link = make_link(fm, store)
    task = asyncio.create_task(link.run())
    try:
        await fm.ask("GET", "/health")
        fm.overrides["/check-in"] = maintenance_page
        await eventually(lambda: not link.connected.is_set())
        await link._answer({"id": "1", "path": "/health"})
        fm.requests.clear()
        await eventually(lambda: fm.paths().count("/check-in") >= 2)
        assert [answer["id"] for answer in link._answers] == ["1"]
    finally:
        await cancel(task)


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
    fm.revoke()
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


@pytest.mark.parametrize("api_token_hears_first", [False, True])
@pytest.mark.asyncio
async def test_a_connector_revoked_while_it_was_off_pairs_with_a_new_code(
    fm, store, api_token_hears_first
):
    """Without having to start it twice."""
    await run_one_session(fm, store)
    fm.revoke()
    fm.hand_out(OTHER_CODE)
    link = make_link(fm, store, installation_code=OTHER_CODE)
    asked = [link.api_token()] if api_token_hears_first else []
    asking = asyncio.gather(*asked, return_exceptions=True)
    await assert_connects(link, fm)
    await asking
    assert fm.pairings == 2


@pytest.mark.parametrize(
    "error, reason",
    [
        ("access_token_expired", "not used for too long"),
        ("user_inactive", "deactivated or deleted"),
        ("unauthorized", "paired again elsewhere"),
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
async def test_a_connector_revoked_while_it_was_offline_hears_so(fm, store):
    await run_one_session(fm, store)
    fm.revoke()
    with pytest.raises(ConnectorRevoked):
        await run_to_end(make_link(fm, store))


@pytest.mark.asyncio
async def test_tries_again_with_growing_delays_until_a_check_in_goes_well(fm, store):
    backoff = Backoff(base=0.01, cap=1000, jitter=0)
    link = make_link(fm, store, backoff=backoff)
    fm.refuse("/check-in", 503, "down")
    task = asyncio.create_task(link.run())
    try:
        await eventually(lambda: fm.paths().count("/check-in") >= 3)
        assert backoff.attempts >= 2
        assert not link.connected.is_set()
        fm.overrides.clear()
        await fm.ask("GET", "/health")
        assert backoff.attempts == 0
        assert link.connected.is_set()
        fm.refuse("/check-in", 503, "down")
        await eventually(lambda: not link.connected.is_set())
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_a_refused_check_in_has_the_connector_start_a_new_session(fm, store):
    """The token may be the renewed one of a session which was interrupted, so only starting a session tells whether it is of no use."""
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        await fm.ask("GET", "/health")
        fm.refuse("/check-in", 401, "unauthorized")
        await eventually(lambda: fm.paths().count("/session/confirm") >= 2)
        fm.overrides.clear()
        assert (await fm.ask("GET", "/health"))[0] == 200
        assert fm.pairings == 1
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


# --- Check-ins ---


@pytest.mark.asyncio
async def test_failing_handlers_do_not_end_the_link(fm, store):
    fm.reported_paths = ["/health", "/broken", "/large", 5]
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        for path, error in (
            ("/broken", "RuntimeError"),
            ("/not-json", "TypeError"),
            ("/large", "AnswerTooLarge"),
        ):
            status, body = await fm.ask("GET", path)
            assert (status, body["detail"]) == (500, error)
        reports = fm.reports[-1]
        assert list(reports) == ["/health", "/broken", "/large"]
        assert reports["/broken"]["body"]["detail"] == "RuntimeError"
        assert reports["/large"]["body"]["detail"] == "AnswerTooLarge"
    finally:
        await cancel(task)


@pytest.mark.parametrize("requests", [None, "x", [None, 5]])
@pytest.mark.asyncio
async def test_odd_requests_are_ignored(fm, store, requests):
    fm.overrides["/check-in"] = lambda: web.json_response(
        {"requests": requests, "next-check-in": 0.01}
    )
    problems = []
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, context: problems.append(context)
    )
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        await eventually(lambda: fm.paths().count("/check-in") >= 3)
        assert fm.paths().count("/session/confirm") == 1
        gc.collect()  # which has asyncio tell of tasks which failed unnoticed
        assert problems == []
    finally:
        await cancel(task)


@pytest.mark.parametrize(
    "asked, expected",
    [(7, 7), (0.1, 0.5), (1e9, 3600), (0, 10), (-1, 10), ("5", 10), (None, 10)]
    + [(float("nan"), 10), (True, 10)],
)
def test_the_server_says_when_to_check_in_again_within_bounds(
    monkeypatch, asked, expected
):
    monkeypatch.setattr(connection, "MIN_CHECK_IN_INTERVAL", 0.5)
    assert connection._interval(asked) == expected


@pytest.mark.asyncio
async def test_no_connection_stays_open_between_check_ins(fm, store):
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        await eventually(lambda: fm.paths().count("/check-in") >= 3)
        assert len(set(fm.client_ports)) == len(fm.client_ports)
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_an_answer_does_not_wait_for_the_next_check_in(fm, store):
    fm.next_check_in = 60
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        assert (await fm.ask("GET", "/health"))[0] == 200
        assert fm.paths().count("/check-in") == 2
        await asyncio.sleep(0.1)
        assert fm.paths().count("/check-in") == 2
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_a_slow_handler_does_not_hold_up_the_check_ins(fm, store):
    may_finish = asyncio.Event()

    async def slow(method, path, body):
        if path == "/slow":
            await may_finish.wait()
        return 200, path

    link = make_link(fm, store)
    link.dispatcher = slow
    task = asyncio.create_task(link.run())
    asked = asyncio.create_task(fm.ask("POST", "/slow"))
    try:
        await eventually(lambda: len(fm.reports) >= 4)
        assert await fm.ask("POST", "/quick") == (200, "/quick")
        assert not asked.done()
        may_finish.set()
        assert await asked == (200, "/slow")
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_stopping_the_link_stops_its_handlers(fm, store):
    stopped = asyncio.Event()

    async def endless(method, path, body):
        if path == "/endless":
            try:
                await asyncio.sleep(60)
            finally:
                stopped.set()
        return 200, path

    link = make_link(fm, store)
    link.dispatcher = endless
    task = asyncio.create_task(link.run())
    asked = asyncio.create_task(fm.ask("POST", "/endless"))
    await eventually(lambda: link._tasks)
    await cancel(task)
    assert stopped.is_set()
    await cancel(asked)


@pytest.mark.asyncio
async def test_a_report_which_takes_too_long_is_left_out(fm, store, monkeypatch):
    monkeypatch.setattr(connection, "REPORT_TIMEOUT", 0.02)

    async def hangs(method, path, body):
        if path == "/devices":
            await asyncio.sleep(60)
        return 200, path

    link = make_link(fm, store)
    link.dispatcher = hangs
    task = asyncio.create_task(link.run())
    try:
        await eventually(lambda: len(fm.reports) >= 1)
        assert fm.reports[0]["/devices"]["status"] == 500
        assert fm.reports[0]["/health"] == {"status": 200, "body": "/health"}
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_slow_reports_together_take_no_longer_than_one(fm, store, monkeypatch):
    """Otherwise, a few hanging handlers have FlexMeasures think that the connector is gone."""
    monkeypatch.setattr(connection, "REPORT_TIMEOUT", 0.3)

    async def hangs(method, path, body):
        await asyncio.sleep(60)

    link = make_link(fm, store)
    link.dispatcher = hangs
    link._reported_paths = [f"/{number}" for number in range(5)]
    start = time.monotonic()
    body, _ = await link._check_in_body()
    assert time.monotonic() - start < 0.9
    assert [report["status"] for report in body["reports"].values()] == [500] * 5


def test_reports_leave_time_for_an_answer_to_arrive():
    """FlexMeasures waits 10 seconds for an answer, which may have to wait for the reports of two check-ins."""
    assert 2 * connection.REPORT_TIMEOUT < 10


@pytest.mark.asyncio
async def test_answers_are_kept_until_the_server_got_them(fm, store):
    task = asyncio.create_task(make_link(fm, store).run())
    try:
        await fm.ask("GET", "/health")
        asked = asyncio.create_task(fm.ask("POST", "/echo", "kept"))
        await eventually(lambda: fm.waiting != [])
        await eventually(lambda: fm.waiting == [])
        # The connector has the request by now, and its answer meets an outage.
        fm.refuse("/check-in", 503, "down")
        failures = fm.paths().count("/check-in")
        await eventually(lambda: fm.paths().count("/check-in") >= failures + 2)
        fm.overrides.clear()
        assert await asked == (201, "kept")
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_many_large_answers_and_reports_are_spread_over_check_ins(fm, store):
    """The server refuses a check-in of more than 1 MiB, so together they should stay below that."""

    async def large(method, path, body):
        return 200, "x" * 400 * 1024

    fm.reported_paths = ["/a", "/b", "/c"]
    link = make_link(fm, store)
    link.dispatcher = large
    task = asyncio.create_task(link.run())
    try:
        answers = await asyncio.gather(*(fm.ask("POST", "/x") for _ in range(4)))
        assert all(status == 200 for status, _ in answers)
        statuses = [[r["status"] for r in reports.values()] for reports in fm.reports]
        assert statuses[0] == [200, 200, 500]
        assert fm.paths().count("/session/confirm") == 1
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_the_access_token_is_renewed_now_and_then(fm, store, monkeypatch):
    monkeypatch.setattr(connection, "SESSION_LIFETIME", 0.05)
    link = make_link(fm, store)
    task = asyncio.create_task(link.run())
    try:
        await fm.ask("GET", "/health")
        first = fm.access
        await eventually(lambda: fm.paths().count("/session/confirm") >= 3)
        assert fm.access != first
        assert link.backoff.attempts == 0
        assert (await fm.ask("GET", "/health"))[0] == 200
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
async def test_the_api_token_needs_pairing_and_no_check_in(fm, store):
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
async def test_a_revocation_which_api_token_hears_of_first_stops_the_link(fm, store):
    """A daemon which asks for an API token as it starts may hear of it just before the link does."""
    await run_one_session(fm, store)
    fm.revoke()
    link = make_link(fm, store)
    outcomes = await asyncio.wait_for(
        asyncio.gather(link.api_token(), link.run(), return_exceptions=True), 5
    )
    assert [type(outcome) for outcome in outcomes] == [ConnectorRevoked] * 2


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


@pytest.mark.asyncio
async def test_a_client_calls_the_api_as_the_connectors_user(fm, store):
    link = make_link(fm, store)
    client = link.flexmeasures_client(request_retry_interval=0.01)
    try:
        with pytest.raises(ConnectionError, match="not paired"):
            await client.get_asset_types()
        assert fm.api_calls == []

        await assert_connects(link, fm)
        await client.get_asset_types()
        await client.get_asset_types()
        assert fm.api_calls == [fm.api_tokens[0]] * 2

        # It is renewed before it expires.
        link._api_token_renew_at = time.monotonic() - 1
        await client.get_asset_types()
        assert len(fm.api_tokens) == 2
        assert fm.api_calls[-1] == fm.api_tokens[-1]

        # And once when the API refuses it, also when several calls hear so.
        fm.api_tokens.append("handed out elsewhere")
        await asyncio.gather(*(client.get_asset_types() for _ in range(3)))
        assert len(fm.api_tokens) == 4
        assert fm.api_calls[-3:] == [fm.api_tokens[-1]] * 3

        fm.revoke()
        fm.api_down = True
        with pytest.raises(ConnectionError, match="revoked this connector"):
            await client.get_asset_types()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_client_takes_the_links_address_and_certificates(store):
    context = ssl.create_default_context()
    link = ConnectorLink(
        "https://fm.example.com:8443", store, None, ssl_context=context
    )
    client = link.flexmeasures_client(request_timeout=3)
    try:
        assert str(client.build_url("assets")).startswith(
            "https://fm.example.com:8443/api/"
        )
        assert client.request_timeout == 3
        assert client.session.connector._ssl is context
    finally:
        await client.close()
