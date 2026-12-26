import asyncio
import logging

import pytest
from aioresponses import aioresponses

from flexmeasures_client import FlexMeasuresClient
from flexmeasures_client.exceptions import RefreshTokenCallbackError

BASE = "http://localhost:5000/api/"


@pytest.mark.asyncio
async def test_login_and_refresh_rotate_and_notify(caplog):
    saved = []
    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            payload={"auth_token": "access1", "refresh-token": "refresh1"},
        )
        mock.get(BASE + "v3_0/sensors", status=401, payload={})
        mock.post(
            BASE + "refreshAuthToken",
            payload={"auth_token": "access2", "refresh-token": "refresh2"},
        )
        mock.get(BASE + "v3_0/sensors", payload=[])
        client = FlexMeasuresClient(
            "secret-password",
            "test@test.test",
            use_refresh_tokens=True,
            refresh_token_callback=saved.append,
        )
        with caplog.at_level(logging.DEBUG):
            await client.get_sensors(parse_json_fields=False)
        assert saved == ["refresh1", "refresh2"]
        assert client.access_token == "access2"
        assert client.refresh_token == "refresh2"
        assert mock.requests[
            ("POST", client.build_url("refreshAuthToken", path="/api/"))
        ][0].kwargs["json"] == {"refresh-token": "refresh1"}
        assert all(
            secret not in caplog.text
            for secret in [
                "secret-password",
                "access1",
                "access2",
                "refresh1",
                "refresh2",
            ]
        )
        assert "secret-password" not in repr(client) and "refresh2" not in repr(client)
        await client.close()


@pytest.mark.asyncio
async def test_old_server_unknown_field_falls_back():
    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            status=422,
            payload={
                "message": {"json": {"include-refresh-token": ["Unknown field."]}}
            },
        )
        mock.post(BASE + "requestAuthToken", payload={"auth_token": "legacy"})
        client = FlexMeasuresClient(
            "password", "test@test.test", use_refresh_tokens=True
        )
        assert await client.get_access_token() == "legacy"
        assert client.refresh_token is None
        calls = mock.requests[
            ("POST", client.build_url("requestAuthToken", path="/api/"))
        ]
        assert calls[0].kwargs["json"] == {
            "email": client.email,
            "password": client.password,
            "include-refresh-token": True,
        }
        assert calls[1].kwargs["json"] == {
            "email": client.email,
            "password": client.password,
        }
        await client.close()


@pytest.mark.asyncio
async def test_rejected_refresh_logs_in_again():
    with aioresponses() as mock:
        mock.post(BASE + "refreshAuthToken", status=401, payload={})
        mock.post(
            BASE + "requestAuthToken",
            payload={"auth_token": "new", "refresh-token": "new-refresh"},
        )
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            use_refresh_tokens=True,
            refresh_token="expired",
        )
        assert (await client.get_headers(True))["Authorization"] == "new"
        assert client.refresh_token == "new-refresh"
        await client.close()


@pytest.mark.asyncio
async def test_concurrent_reauthentication_rotates_only_once():
    with aioresponses() as mock:
        mock.post(
            BASE + "refreshAuthToken",
            payload={"auth_token": "new", "refresh-token": "rotated"},
        )
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            use_refresh_tokens=True,
            access_token="old",
            refresh_token="original",
        )
        assert await asyncio.gather(
            client._authenticate("old"), client._authenticate("old")
        ) == ["new", "new"]
        assert client.refresh_token == "rotated"
        mock.assert_called_once()
        await client.close()


@pytest.mark.asyncio
async def test_refresh_503_does_not_retry_or_send_password():
    with aioresponses() as mock:
        mock.post(BASE + "refreshAuthToken", status=503, payload={})
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            use_refresh_tokens=True,
            refresh_token="original",
        )
        with pytest.raises(ConnectionError, match="503; its outcome may be unknown"):
            await client.get_headers(True)
        mock.assert_called_once()
        await client.close()


def refresh_requests(mock, client) -> list[dict]:
    """Return the payloads of the refresh requests sent."""
    return [
        call.kwargs["json"]
        for call in mock.requests.get(
            ("POST", client.build_url("refreshAuthToken", path="/api/")), []
        )
    ]


@pytest.mark.asyncio
async def test_refresh_503_with_retry_after_waits_and_retries():
    with aioresponses() as mock:
        mock.post(
            BASE + "refreshAuthToken",
            status=503,
            payload={},
            headers={"Retry-After": "0"},
        )
        mock.post(
            BASE + "refreshAuthToken",
            payload={"auth_token": "new", "refresh-token": "rotated"},
        )
        client = FlexMeasuresClient(
            "password", "test@test.test", refresh_token="original"
        )
        assert (await client.get_headers(True))["Authorization"] == "new"
        assert client.refresh_token == "rotated"
        assert refresh_requests(mock, client) == [{"refresh-token": "original"}] * 2
        await client.close()


@pytest.mark.asyncio
async def test_refresh_timeout_retries_once_then_raises():
    with aioresponses() as mock:
        mock.post(BASE + "refreshAuthToken", exception=asyncio.TimeoutError())
        mock.post(BASE + "refreshAuthToken", exception=asyncio.TimeoutError())
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            use_refresh_tokens=True,
            refresh_token="original",
            request_retry_interval=0,
        )
        with pytest.raises(ConnectionError, match="outcome is unknown"):
            await client.get_headers(True)
        assert refresh_requests(mock, client) == [{"refresh-token": "original"}] * 2
        # No login with the password either.
        assert (
            "POST",
            client.build_url("requestAuthToken", path="/api/"),
        ) not in mock.requests
        await client.close()


@pytest.mark.asyncio
async def test_refresh_timeout_is_retried_with_the_same_token():
    with aioresponses() as mock:
        mock.post(BASE + "refreshAuthToken", exception=asyncio.TimeoutError())
        mock.post(
            BASE + "refreshAuthToken",
            payload={"auth_token": "new", "refresh-token": "rotated"},
        )
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            refresh_token="original",
            request_retry_interval=0,
        )
        assert (await client.get_headers(True))["Authorization"] == "new"
        assert client.refresh_token == "rotated"
        assert refresh_requests(mock, client) == [{"refresh-token": "original"}] * 2
        await client.close()


@pytest.mark.asyncio
async def test_refresh_timeout_then_rejected_reuse_logs_in():
    with aioresponses() as mock:
        mock.post(BASE + "refreshAuthToken", exception=asyncio.TimeoutError())
        # The server had rotated the token, so it rejects its reuse.
        mock.post(BASE + "refreshAuthToken", status=401, payload={})
        mock.post(
            BASE + "requestAuthToken",
            payload={"auth_token": "new", "refresh-token": "new-family"},
        )
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            refresh_token="original",
            request_retry_interval=0,
        )
        assert (await client.get_headers(True))["Authorization"] == "new"
        assert client.refresh_token == "new-family"
        assert refresh_requests(mock, client) == [{"refresh-token": "original"}] * 2
        await client.close()


@pytest.mark.asyncio
async def test_unrelated_login_validation_error_does_not_fall_back():
    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            status=422,
            payload={"message": {"email": ["Invalid email"]}},
        )
        client = FlexMeasuresClient(
            "password", "test@test.test", use_refresh_tokens=True
        )
        with pytest.raises(ValueError, match="Invalid email"):
            await client.get_access_token()
        mock.assert_called_once()
        await client.close()


@pytest.mark.asyncio
async def test_get_access_token_refreshes_without_sending_password():
    with aioresponses() as mock:
        mock.post(
            BASE + "refreshAuthToken",
            payload={"auth_token": "new", "refresh-token": "rotated"},
        )
        client = FlexMeasuresClient(
            "password", "test@test.test", refresh_token="original"
        )
        assert await client.get_access_token() == "new"
        assert client.refresh_token == "rotated"
        mock.assert_called_once()
        await client.close()


@pytest.mark.asyncio
async def test_refresh_tokens_can_be_disabled():
    with aioresponses() as mock:
        mock.post(BASE + "requestAuthToken", payload={"auth_token": "new"})
        client = FlexMeasuresClient(
            "password", "test@test.test", use_refresh_tokens=False
        )
        assert await client.get_access_token() == "new"
        calls = mock.requests[
            ("POST", client.build_url("requestAuthToken", path="/api/"))
        ]
        assert calls[0].kwargs["json"] == {
            "email": client.email,
            "password": client.password,
        }
        await client.close()


@pytest.mark.asyncio
async def test_token_only_authentication():
    with aioresponses() as mock:
        mock.post(
            BASE + "refreshAuthToken",
            payload={"auth_token": "new", "refresh-token": "rotated"},
        )
        client = FlexMeasuresClient(refresh_token="original")
        assert await client.get_access_token() == "new"
        mock.assert_called_once()
        await client.close()


@pytest.mark.asyncio
async def test_interactive_login_and_rejected_token(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "user@example.com")
    monkeypatch.setattr("getpass.getpass", lambda prompt: "secret")
    with aioresponses() as mock:
        mock.post(BASE + "refreshAuthToken", status=401, payload={})
        mock.post(
            BASE + "requestAuthToken",
            payload={"auth_token": "new", "refresh-token": "rotated"},
        )
        client = FlexMeasuresClient(refresh_token="expired")
        assert await client.get_access_token() == "new"
        calls = mock.requests[
            ("POST", client.build_url("requestAuthToken", path="/api/"))
        ]
        assert calls[0].kwargs["json"] == {
            "email": "user@example.com",
            "password": "secret",
            "include-refresh-token": True,
        }
        await client.close()


@pytest.mark.asyncio
async def test_noninteractive_login_requires_credentials(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    client = FlexMeasuresClient()
    with pytest.raises(RuntimeError, match="no interactive terminal"):
        await client.get_access_token()
    await client.close()


@pytest.mark.asyncio
async def test_interactive_prompts_only_for_missing_password(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail("Unexpected email prompt")
    )
    monkeypatch.setattr("getpass.getpass", lambda prompt: "secret")
    with aioresponses() as mock:
        mock.post(BASE + "requestAuthToken", payload={"auth_token": "new"})
        client = FlexMeasuresClient(email="user@example.com")
        assert await client.get_access_token() == "new"
        await client.close()


@pytest.mark.asyncio
async def test_family_limit_logs_in_without_refresh_token(caplog):
    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            status=409,
            payload={
                "error": "refresh_token_family_limit",
                "errors": ["Refresh-token family limit reached."],
            },
        )
        mock.post(
            BASE + "requestAuthToken", payload={"auth_token": "new", "user_id": 1}
        )
        client = FlexMeasuresClient(
            "password", "test@test.test", use_refresh_tokens=True
        )
        with caplog.at_level(logging.WARNING):
            assert await client.get_access_token() == "new"
        assert client.refresh_token is None
        assert "limit of refresh-token families" in caplog.text
        calls = mock.requests[
            ("POST", client.build_url("requestAuthToken", path="/api/"))
        ]
        assert calls[0].kwargs["json"] == {
            "email": client.email,
            "password": client.password,
            "include-refresh-token": True,
        }
        assert calls[1].kwargs["json"] == {
            "email": client.email,
            "password": client.password,
        }
        await client.close()


@pytest.mark.asyncio
async def test_other_login_conflict_does_not_fall_back():
    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            status=409,
            payload={"error": "something_else", "errors": ["Some other conflict."]},
        )
        client = FlexMeasuresClient(
            "password", "test@test.test", use_refresh_tokens=True
        )
        with pytest.raises(ValueError, match="Some other conflict"):
            await client.get_access_token()
        mock.assert_called_once()
        await client.close()


@pytest.fixture
def clock(monkeypatch):
    """Replace the clock that access-token expiry is measured on by one that tests set."""
    now = [0.0]
    # raising=False, so that these tests fail on their assertions, not on the patch, against a client without the clock.
    monkeypatch.setattr(
        "flexmeasures_client.client._monotonic", lambda: now[0], raising=False
    )
    return now


def sensor_request_tokens(mock, client) -> list[str]:
    """Return the access tokens that the GET requests for sensors were sent with."""
    return [
        call.kwargs["headers"]["Authorization"]
        for call in mock.requests[("GET", client.build_url("sensors"))]
    ]


@pytest.mark.asyncio
async def test_access_token_is_refreshed_ahead_of_expiry(clock):
    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            payload={
                "auth_token": "access1",
                "refresh-token": "refresh1",
                "expires-in": 1000,
            },
        )
        mock.post(
            BASE + "refreshAuthToken",
            payload={
                "auth_token": "access2",
                "refresh-token": "refresh2",
                "expires-in": 1000,
            },
        )
        mock.get(BASE + "v3_0/sensors", payload=[], repeat=True)
        client = FlexMeasuresClient("password", "test@test.test")
        await client.get_sensors(parse_json_fields=False)
        # 10% of the lifetime is more than 60 seconds, so 150 seconds before the expiry, the token is still used.
        clock[0] = 850.0
        await client.get_sensors(parse_json_fields=False)
        # Less than 10% of the lifetime is left.
        clock[0] = 950.0
        await client.get_sensors(parse_json_fields=False)
        assert sensor_request_tokens(mock, client) == ["access1", "access1", "access2"]
        refreshes = mock.requests[
            ("POST", client.build_url("refreshAuthToken", path="/api/"))
        ]
        assert [call.kwargs["json"] for call in refreshes] == [
            {"refresh-token": "refresh1"}
        ]
        await client.close()


@pytest.mark.asyncio
async def test_short_lived_access_token_is_refreshed_halfway(clock):
    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            payload={
                "auth_token": "access1",
                "refresh-token": "refresh1",
                "expires-in": 30,
            },
        )
        mock.post(
            BASE + "refreshAuthToken",
            payload={
                "auth_token": "access2",
                "refresh-token": "refresh2",
                "expires-in": 30,
            },
        )
        mock.get(BASE + "v3_0/sensors", payload=[], repeat=True)
        client = FlexMeasuresClient("password", "test@test.test")
        await client.get_sensors(parse_json_fields=False)
        clock[0] = 14.0
        await client.get_sensors(parse_json_fields=False)
        clock[0] = 16.0
        await client.get_sensors(parse_json_fields=False)
        assert sensor_request_tokens(mock, client) == ["access1", "access1", "access2"]
        await client.close()


@pytest.mark.parametrize("token_response", [{"expires-in": 0}, {}])
@pytest.mark.asyncio
async def test_access_token_without_known_expiry_is_not_refreshed_ahead(
    clock, token_response
):
    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            payload={"auth_token": "access1", "refresh-token": "refresh1"}
            | token_response,
        )
        mock.get(BASE + "v3_0/sensors", payload=[], repeat=True)
        client = FlexMeasuresClient("password", "test@test.test")
        await client.get_sensors(parse_json_fields=False)
        clock[0] = 10**9
        await client.get_sensors(parse_json_fields=False)
        assert sensor_request_tokens(mock, client) == ["access1", "access1"]
        await client.close()


@pytest.mark.asyncio
async def test_concurrent_requests_refresh_ahead_of_expiry_only_once(clock):
    with aioresponses() as mock:
        mock.post(
            BASE + "refreshAuthToken",
            payload={
                "auth_token": "access2",
                "refresh-token": "refresh2",
                "expires-in": 1000,
            },
        )
        mock.get(BASE + "v3_0/sensors", payload=[], repeat=True)
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            access_token="access1",
            refresh_token="refresh1",
        )
        client._access_token_expiry = ("access1", 30.0, 1000.0)
        await asyncio.gather(
            client.get_sensors(parse_json_fields=False),
            client.get_sensors(parse_json_fields=False),
        )
        assert sensor_request_tokens(mock, client) == ["access2", "access2"]
        assert client.refresh_token == "refresh2"
        assert (
            len(
                mock.requests[
                    ("POST", client.build_url("refreshAuthToken", path="/api/"))
                ]
            )
            == 1
        )
        await client.close()


@pytest.mark.asyncio
async def test_failed_refresh_ahead_of_expiry_keeps_using_the_valid_token(
    clock, caplog
):
    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            payload={
                "auth_token": "access1",
                "refresh-token": "refresh1",
                "expires-in": 1000,
            },
        )
        mock.post(BASE + "refreshAuthToken", status=503, payload={})
        mock.get(BASE + "v3_0/sensors", payload=[], repeat=True)
        client = FlexMeasuresClient("password", "test@test.test")
        await client.get_sensors(parse_json_fields=False)
        clock[0] = 950.0
        with caplog.at_level(logging.WARNING):
            await client.get_sensors(parse_json_fields=False)
        assert sensor_request_tokens(mock, client) == ["access1", "access1"]
        assert "Could not renew the access token ahead of its expiry" in caplog.text
        await client.close()


# A TimeoutError from the callback used to pass for a timed-out request, which the client retried, losing the new refresh token without a word.
@pytest.mark.parametrize("error", [OSError, TimeoutError])
@pytest.mark.asyncio
async def test_failing_callback_after_rotation_raises_and_keeps_new_tokens(
    caplog, error
):
    def store_nowhere(token: str) -> None:
        raise error(f"Keyring is locked; could not store {token}.")

    with aioresponses() as mock:
        mock.get(BASE + "v3_0/sensors", status=401, payload={})
        mock.post(
            BASE + "refreshAuthToken",
            payload={"auth_token": "access2", "refresh-token": "refresh2"},
        )
        mock.get(BASE + "v3_0/sensors", payload=[])
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            access_token="access1",
            refresh_token="refresh1",
            refresh_token_callback=store_nowhere,
            request_retry_interval=0,
        )
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(RefreshTokenCallbackError) as raised:
                await client.get_sensors(parse_json_fields=False)
        assert isinstance(raised.value.__cause__, error)
        assert "refresh2" not in str(raised.value)
        errors = [record for record in caplog.records if record.levelname == "ERROR"]
        assert len(errors) == 1 and "refresh_token_callback" in errors[0].getMessage()
        assert all(
            secret not in caplog.text
            for secret in ["access1", "access2", "refresh1", "refresh2"]
        )
        # The process goes on with the new tokens.
        assert client.access_token == "access2"
        assert client.refresh_token == "refresh2"
        assert await client.get_sensors(parse_json_fields=False) == []
        assert sensor_request_tokens(mock, client) == ["access1", "access2"]
        await client.close()


@pytest.mark.asyncio
async def test_failing_callback_at_login_raises_and_keeps_new_tokens():
    def store_nowhere(token: str) -> None:
        raise OSError("Keyring is locked.")

    with aioresponses() as mock:
        mock.post(
            BASE + "requestAuthToken",
            payload={"auth_token": "access1", "refresh-token": "refresh1"},
        )
        client = FlexMeasuresClient(
            "password", "test@test.test", refresh_token_callback=store_nowhere
        )
        with pytest.raises(RefreshTokenCallbackError, match="refresh_token_callback"):
            await client.get_access_token()
        assert client.access_token == "access1"
        assert client.refresh_token == "refresh1"
        await client.close()


@pytest.mark.asyncio
async def test_rejected_request_logs_no_headers_or_payload(caplog):
    with aioresponses() as mock:
        mock.get(
            BASE + "v3_0/sensors",
            status=401,
            payload={"hint": "payload-secret"},
            headers={"Set-Cookie": "session=header-secret"},
        )
        mock.get(BASE + "v3_0/sensors", payload=[])
        client = FlexMeasuresClient(
            "password", "test@test.test", access_token="old", refresh_token="r1"
        )
        mock.post(
            BASE + "refreshAuthToken",
            payload={"auth_token": "new", "refresh-token": "r2"},
        )
        with caplog.at_level(logging.DEBUG):
            await client.get_sensors(parse_json_fields=False)
        assert "Authentication failed with status 401" in caplog.text
        assert "payload-secret" not in caplog.text
        assert "header-secret" not in caplog.text
        assert 'with"' not in caplog.text
        await client.close()


@pytest.mark.asyncio
async def test_failed_request_logs_no_headers_or_payload(caplog):
    with aioresponses() as mock:
        mock.get(
            BASE + "v3_0/sensors",
            status=500,
            payload={"detail": "payload-secret"},
            headers={"Set-Cookie": "session=header-secret"},
        )
        client = FlexMeasuresClient("password", "test@test.test", access_token="a")
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(ConnectionError):
                await client.get_sensors(parse_json_fields=False)
        errors = [record for record in caplog.records if record.levelname == "ERROR"]
        assert [record.getMessage() for record in errors] == [
            "Request failed with status 500 for GET /api/v3_0/sensors."
        ]
        assert "payload-secret" not in caplog.text
        assert "header-secret" not in caplog.text
        await client.close()


@pytest.mark.asyncio
async def test_rejected_refresh_token_is_forgotten_by_the_callback():
    saved = []
    with aioresponses() as mock:
        mock.post(BASE + "refreshAuthToken", status=401, payload={})
        mock.post(
            BASE + "requestAuthToken",
            payload={"auth_token": "new", "refresh-token": "new-family"},
        )
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            refresh_token="revoked",
            refresh_token_callback=saved.append,
        )
        assert await client.get_access_token() == "new"
        assert saved == [None, "new-family"]
        await client.close()


@pytest.mark.asyncio
async def test_rejected_refresh_token_is_forgotten_even_if_login_fails(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    saved = []
    with aioresponses() as mock:
        mock.post(BASE + "refreshAuthToken", status=401, payload={})
        client = FlexMeasuresClient(
            refresh_token="revoked", refresh_token_callback=saved.append
        )
        with pytest.raises(RuntimeError, match="no interactive terminal"):
            await client.get_access_token()
        assert saved == [None]
        await client.close()


@pytest.mark.asyncio
async def test_callback_failing_to_forget_a_rejected_token_does_not_stop_login(
    caplog,
):
    saved = []

    def store(token: str | None) -> None:
        if token is None:
            raise OSError("Keyring is locked.")
        saved.append(token)

    with aioresponses() as mock:
        mock.post(BASE + "refreshAuthToken", status=401, payload={})
        mock.post(
            BASE + "requestAuthToken",
            payload={"auth_token": "new", "refresh-token": "new-family"},
        )
        client = FlexMeasuresClient(
            "password",
            "test@test.test",
            refresh_token="revoked",
            refresh_token_callback=store,
        )
        with caplog.at_level(logging.ERROR):
            assert await client.get_access_token() == "new"
        assert "rejected refresh token may still be stored" in caplog.text
        assert saved == ["new-family"]
        await client.close()


@pytest.mark.parametrize(
    "login",
    [
        {"email": "test@test.test"},
        {"password": "password"},
        {"access_token": "token"},
        {"refresh_token": "family"},
    ],
)
@pytest.mark.asyncio
async def test_an_access_token_provider_replaces_logging_in(login):
    async def provide(refresh: bool) -> str:
        return "provided"

    with pytest.raises(ValueError, match="either an access_token_provider"):
        FlexMeasuresClient(access_token_provider=provide, **login)
