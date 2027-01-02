from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp.client import ClientSession
from aioresponses import CallbackResult, aioresponses

from flexmeasures_client import __version__
from flexmeasures_client.client import (
    EmailValidationError,
    EmptyPasswordError,
    FlexMeasuresClient,
    InsufficientServerVersionError,
    WrongAPIVersionError,
    WrongHostError,
    _parse_json_field,
    _parse_sensor_json_fields,
)
from flexmeasures_client.constants import CLIENT_VERSION_HEADER
from flexmeasures_client.response_handling import check_for_status, parse_retry_after


@pytest.mark.parametrize(
    "ssl, host, api_version, email, password, asserted_ssl, asserted_host, asserted_port, asserted_version, asserted_scheme",  # noqa: E501
    [
        (
            False,
            "localhost:5000",
            "v3_0",
            "test@test.test",
            "password",
            False,
            "localhost",
            5000,
            "v3_0",
            "http",
        ),
        (
            True,
            "test_host.test",
            "v3_0",
            "test@test.test",
            "password",
            True,
            "test_host.test",
            443,
            "v3_0",
            "https",
        ),
        (
            True,
            "localhost:5000",
            "v3_0",
            "test@test.test",
            "password",
            True,
            "localhost",
            5000,
            "v3_0",
            "https",
        ),
    ],
)
@pytest.mark.asyncio
async def test__init__(
    ssl,
    host,
    api_version,
    email,
    password,
    asserted_ssl,
    asserted_host,
    asserted_port,
    asserted_version,
    asserted_scheme,
):
    kwargs_dict = {"ssl": ssl, "host": host, "api_version": api_version}
    kwargs = {k: v for k, v in kwargs_dict.items() if v is not None}
    flexmeasures_client = FlexMeasuresClient("password", "test@test.test", **kwargs)

    assert_dict = {
        "password": password,
        "email": email,
        "access_token": None,
        "use_refresh_tokens": True,
        "refresh_token": None,
        "refresh_token_callback": None,
        "access_token_provider": None,
        "host": asserted_host,
        "port": asserted_port,
        "scheme": asserted_scheme,
        "ssl": asserted_ssl,
        "api_version": asserted_version,
        "path": "/api/v3_0/",
        "max_request_attempts": 10,
        "request_retry_timeout": 200.0,
        "server_version": None,
        "request_timeout": 40.0,
        "request_retry_interval": 10.0,
        "rate_limit_notifier": None,
        "job_status_notifier": None,
        "job_status_notification_interval": 60.0,
        "job_polling_interval": 2.0,
        "job_polling_max_interval": 30.0,
        "job_polling_timeout": 600.0,
        "ingestion_polling_interval": 0.1,
        "ingestion_polling_max_interval": 5.0,
        "ingestion_polling_timeout": 60.0,
    }
    init_dict = flexmeasures_client.__dict__
    init_dict.pop("session")
    init_dict.pop("logger")
    init_dict.pop("_sensor_asset_id_cache")
    init_dict.pop("_auth_lock")
    init_dict.pop("_trigger_times")
    assert init_dict == assert_dict


@pytest.mark.asyncio
async def test_notification_options_preserve_positional_polling_options() -> None:
    """New keyword-only options do not shift the released positional API."""
    logger = MagicMock()
    client = FlexMeasuresClient(
        "password",
        "test@test.test",
        "localhost:5000",
        None,
        False,
        "v3_0",
        "/api/v3_0/",
        None,
        10,
        200.0,
        40.0,
        10.0,
        None,
        None,
        logger,
        3.0,
        31.0,
        601.0,
    )

    assert client.logger is logger
    assert client.job_polling_interval == 3.0
    assert client.job_polling_max_interval == 31.0
    assert client.job_polling_timeout == 601.0
    assert client.rate_limit_notifier is None
    assert client.job_status_notifier is None
    assert client.job_status_notification_interval == 60.0
    await client.close()


@pytest.mark.parametrize(
    ("old_name", "new_name", "value"),
    (
        ("max_polling_steps", "max_request_attempts", 4),
        ("polling_timeout", "request_retry_timeout", 12.5),
        ("polling_interval", "request_retry_interval", 0.25),
    ),
)
@pytest.mark.asyncio
async def test_deprecated_request_retry_option_is_still_accepted(
    old_name: str,
    new_name: str,
    value: int | float,
) -> None:
    """Old constructor names configure their renamed request-loop options."""
    with pytest.warns(
        DeprecationWarning,
        match=f"use {new_name} instead",
    ):
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            **{old_name: value},
        )

    assert getattr(client, new_name) == value
    assert old_name not in client.__dict__
    await client.close()


@pytest.mark.parametrize(
    ("old_name", "new_name", "old_value", "new_value"),
    (
        ("max_polling_steps", "max_request_attempts", 4, 5),
        ("polling_timeout", "request_retry_timeout", 12.5, 15.0),
        ("polling_interval", "request_retry_interval", 0.25, 0.5),
    ),
)
@pytest.mark.asyncio
async def test_old_and_new_request_retry_names_are_rejected(
    old_name: str,
    new_name: str,
    old_value: int | float,
    new_value: int | float,
) -> None:
    """Ambiguous old and new retry configuration is rejected."""
    with pytest.raises(TypeError, match=f"Pass either {new_name}"):
        FlexMeasuresClient(
            email="test@test.test",
            password="test",
            **{new_name: new_value, old_name: old_value},
        )


@pytest.mark.parametrize(
    "kwargs, error_type, error_text",
    [
        (
            {"email": "no_at_in_address.at", "password": "test_password"},
            EmailValidationError,
            "not an email address format string",
        ),
        (
            {
                "host": "http://test",
                "email": "test@test.test",
                "password": "test_password",
            },
            WrongHostError,
            "http: // should not be included in http://test." " Instead use host=test",
        ),
        (
            {
                "host": "https://test",
                "email": "test@test.test",
                "password": "test_password",
            },
            WrongHostError,
            "https: // should not be included in https://test."
            "To use https: // set ssl=True and host=test",
        ),
        (
            {
                "api_version": "v123",
                "email": "test@test.test",
                "password": "test_password",
            },
            WrongAPIVersionError,
            "v123 is not supported by the FlexMeasures Client.",
        ),
        (
            {"password": "", "email": "test@test.test"},
            EmptyPasswordError,
            "password cannot be empty",
        ),
    ],
)
@pytest.mark.asyncio
async def test__post_init__(kwargs, error_type, error_text):
    with pytest.raises(error_type, match=error_text):
        FlexMeasuresClient(**kwargs)


@pytest.mark.asyncio
async def test_build_url():
    flexmeasures_client = FlexMeasuresClient("password", "test@test.test")
    url = flexmeasures_client.build_url(uri="endpoint", path="/path/")
    assert url.human_repr() == "http://localhost:5000/path/endpoint"


@pytest.mark.asyncio
async def test_get_access_token() -> None:
    with aioresponses() as m:
        m.post(
            "http://localhost:5000/api/requestAuthToken",
            status=200,
            payload={"auth_token": "test-token"},
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )

        await flexmeasures_client.get_access_token()
        assert flexmeasures_client.access_token == "test-token"
        m.assert_called_once_with(
            "http://localhost:5000/api/requestAuthToken",
            method="POST",
            json={
                "email": "test@test.test",
                "password": "test",
                "include-refresh-token": True,
            },
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
            },
            params=None,
            ssl=False,
            allow_redirects=False,
        )
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_reauth_with_access_token() -> None:
    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=401,
            payload={"status": "UNAUTHORIZED"},
        )
        m.post(
            "http://localhost:5000/api/requestAuthToken",
            status=200,
            payload={"auth_token": "test-token"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload=[],
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test", access_token="wrong-token"
        )

        await flexmeasures_client.get_sensors(parse_json_fields=False)
        m.assert_called_with(
            "http://localhost:5000/api/v3_0/sensors",
            method="GET",
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "test-token",
            },
            params=None,
            ssl=False,
            json=None,
            allow_redirects=False,
        )
        await flexmeasures_client.close()


@pytest.mark.parametrize(
    "email, password, payload, error",  # noqa: E501
    [
        (
            "test@test.test",
            "wrong_password",
            {"errors": ["User password does not match."], "status": 401},
            "User password does not match.",
        ),
        (
            "wrong_email@test.test",
            "password",
            {
                "errors": ["User with email 'wrong_email@test.test' does not exist"],
                "status": 404,
            },
            "User with email 'wrong_email@test.test' does not exist",
        ),
    ],
)
@pytest.mark.asyncio
async def test_reauth_wrong_cred(email, password, payload, error) -> None:
    with aioresponses() as m:
        m.post(
            "http://localhost:5000/api/requestAuthToken",
            status=401,
            payload=payload,
        )

        flexmeasures_client = FlexMeasuresClient(email=email, password=password)

        with pytest.raises(ValueError, match=error):
            await flexmeasures_client.get_sensors(parse_json_fields=False)
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_versions() -> None:
    url = "http://localhost:5000/api/"  # noqa 501
    with aioresponses() as m:
        m.get(
            url=url,
            status=200,
            payload={
                "flexmeasures_version": "0.25.0.dev0",
                "message": "For these API versions a public endpoint is available, listing its service. For example: /api/v3_0. An authentication token can be requested at: /api/requestAuthToken",
                "versions": ["v3_0"],
            },
            repeat=True,
        )
        m.post(
            url=f"{url}v3_0/assets/1/schedules/trigger",
            status=404,
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="skip-auth",
        )
        version_info = await flexmeasures_client.get_versions()
        assert version_info["server_version"] == "0.25.0.dev0"
        with pytest.raises(
            InsufficientServerVersionError,
            match="This functionality requires FlexMeasures server of v0.27.0 or above. Current server has version 0.25.0.dev0.",
        ):
            await flexmeasures_client.trigger_and_get_schedule(
                asset_id=1,
                start="2015-06-02T10:00:00+00:00",
                duration="PT45M",
                flex_context={},
                flex_model=[{}],
            )
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_schedule_timeout() -> None:
    async def callback(url, **kwargs):
        # Sleep longer than the request_retry_timeout
        await asyncio.sleep(3)
        return CallbackResult(status=200)

    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid",
            status=408,
            callback=callback,
            repeat=True,
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_retry_timeout=0.5,
            request_timeout=0.2,
            request_retry_interval=0.1,
        )

        with pytest.raises(ConnectionError):
            await flexmeasures_client.get_schedule(
                sensor_id=1, schedule_id="some-uuid", duration="PT45M"
            )
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_post_init_session_already_set():
    """Session already set skips creating a new one."""
    existing_session = ClientSession()
    client = FlexMeasuresClient(
        email="test@test.test",
        password="test",
        session=existing_session,
    )
    assert client.session is existing_session
    await client.close()


@pytest.mark.asyncio
async def test_ensure_minimum_server_version_already_satisfied():
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.server_version = "0.31.0"
    await client.ensure_minimum_server_version("0.31.0")
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("server_version", ["1.2.0rc1", "1.2.0.dev3", "1.2.0"])
async def test_ensure_minimum_server_version_counts_a_release_candidate(
    server_version,
):
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.server_version = server_version
    await client.ensure_minimum_server_version("1.2.0")
    await client.close()


@pytest.mark.asyncio
async def test_ensure_minimum_server_version_refuses_the_previous_generation():
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.server_version = "1.1.9"
    with pytest.raises(InsufficientServerVersionError, match="1.2.0 or above"):
        await client.ensure_minimum_server_version("1.2.0")
    await client.close()


@pytest.mark.asyncio
async def test_ensure_minimum_server_version_raises_with_message():
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.server_version = "0.30.0"
    expected_message = (
        "This functionality requires FlexMeasures server of 0.31.0 or above. "
        "Current server has version 0.30.0.\n"
        "The HEMS example requires a FlexMeasures server of v0.31.0 or above."
    )
    with pytest.raises(
        InsufficientServerVersionError,
        match=re.escape(expected_message),
    ):
        await client.ensure_minimum_server_version(
            "0.31.0",
            "The HEMS example requires a FlexMeasures server of v0.31.0 or above.",
        )
    await client.close()


@pytest.mark.asyncio
async def test_determine_port_conflict():
    """Port set in both host and port param raises WrongHostError."""
    with pytest.raises(WrongHostError, match="Cannot set port=5001"):
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            host="localhost:5000",
            port=5001,
        )
        await client.close()


@pytest.mark.asyncio
async def test_503_retry_after(mocker):
    """503 with Retry-After triggers retry."""
    sleep = mocker.patch(
        "flexmeasures_client.response_handling.asyncio.sleep",
        new_callable=AsyncMock,
    )
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_retry_interval=0.01,
            request_timeout=5,
        )
        flexmeasures_client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=503,
            payload={},
            headers={"Retry-After": "1"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload=[],
        )
        sensors = await flexmeasures_client.get_sensors(parse_json_fields=False)
        assert sensors == []
        sleep.assert_awaited_once_with(1.0)
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_429_retry_after_retries_request(mocker):
    """429 retries the same request after the server-requested delay."""
    sleep = mocker.patch(
        "flexmeasures_client.response_handling.asyncio.sleep",
        new_callable=AsyncMock,
    )
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
        )
        flexmeasures_client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/assets/1/schedules/trigger",
            status=429,
            payload={"status": "TOO_MANY_REQUESTS"},
            headers={"Retry-After": "300"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/1/schedules/trigger",
            status=202,
            payload={"job": "schedule-job-id"},
        )

        schedule_id = await flexmeasures_client.trigger_schedule(
            asset_id=1,
            start="2030-01-15T00:00:00+01:00",
            duration="PT24H",
            flex_model=[],
        )

        assert schedule_id == "schedule-job-id"
        sleep.assert_awaited_once_with(300.0)
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_429_notifier_is_sparse_and_reports_recovery(mocker):
    """The notifier emits once on entry and once after leaving a 429 wait."""
    mocker.patch(
        "flexmeasures_client.response_handling.asyncio.sleep",
        new_callable=AsyncMock,
    )
    notifier = MagicMock()
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            rate_limit_notifier=notifier,
        )
        flexmeasures_client.access_token = "test-token"
        trigger_url = "http://localhost:5000/api/v3_0/assets/1/schedules/trigger"
        m.post(
            trigger_url,
            status=429,
            payload={"status": "TOO_MANY_REQUESTS"},
            headers={"Retry-After": "30"},
        )
        m.post(
            trigger_url,
            status=429,
            payload={"status": "TOO_MANY_REQUESTS"},
            headers={"Retry-After": "10"},
        )
        m.post(
            trigger_url,
            status=202,
            payload={"job": "schedule-job-id"},
        )

        await flexmeasures_client.trigger_schedule(
            asset_id=1,
            start="2030-01-15T00:00:00+01:00",
            duration="PT24H",
            flex_model=[],
        )

        assert notifier.call_count == 2
        assert "Retrying in 30 seconds" in notifier.call_args_list[0].args[0]
        assert (
            "succeeded after 2 rate-limit retries" in notifier.call_args_list[1].args[0]
        )
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_429_recovery_notifier_does_not_call_passed_through_error_successful(
    mocker,
):
    """Recovery reports a passed-through error without calling it successful."""
    mocker.patch(
        "flexmeasures_client.response_handling.asyncio.sleep",
        new_callable=AsyncMock,
    )
    notifier = MagicMock()
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            rate_limit_notifier=notifier,
        )
        flexmeasures_client.access_token = "test-token"
        job_url = "http://localhost:5000/api/v3_0/jobs/job-id"
        m.get(
            job_url,
            status=429,
            payload={"status": "TOO_MANY_REQUESTS"},
            headers={"Retry-After": "0"},
        )
        m.get(
            job_url,
            status=422,
            payload={"status": "FAILED", "message": "Job failed."},
        )

        job = await flexmeasures_client.get_job_status("job-id")

        assert job["status"] == "FAILED"
        assert notifier.call_count == 2
        recovery_message = notifier.call_args_list[1].args[0]
        assert "received HTTP 422 after 1 rate-limit retry" in recovery_message
        assert "succeeded" not in recovery_message
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_429_retry_after_is_not_cut_short_by_attempt_timeout(mocker):
    """The network-attempt timeout does not interrupt Retry-After waits."""
    original_sleep = asyncio.sleep
    completed_delays = []

    async def record_completed_sleep(delay):
        await original_sleep(delay)
        completed_delays.append(delay)

    mocker.patch(
        "flexmeasures_client.response_handling.asyncio.sleep",
        new=record_completed_sleep,
    )
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=0.01,
            request_retry_timeout=1,
            request_retry_interval=0.001,
        )
        flexmeasures_client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=429,
            payload={"status": "TOO_MANY_REQUESTS"},
            headers={"Retry-After": "0.05"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload=[],
        )

        sensors = await flexmeasures_client.get_sensors(parse_json_fields=False)

        assert sensors == []
        assert completed_delays == [0.05]
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_429_without_valid_retry_after_uses_local_backoff(mocker):
    """A malformed or absent Retry-After header does not disable 429 retries."""
    sleep = mocker.patch(
        "flexmeasures_client.response_handling.asyncio.sleep",
        new_callable=AsyncMock,
    )
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_retry_interval=0.25,
        )
        flexmeasures_client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=429,
            payload={"status": "TOO_MANY_REQUESTS"},
            headers={"Retry-After": "later"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload=[],
        )

        sensors = await flexmeasures_client.get_sensors(parse_json_fields=False)

        assert sensors == []
        sleep.assert_awaited_once_with(0.25)
        await flexmeasures_client.close()


def test_parse_retry_after_http_date():
    """Retry-After also supports the standard HTTP-date representation."""
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)

    delay = parse_retry_after("Thu, 10 Sep 2026 12:05:00 GMT", now=now)

    assert delay == 300.0


@pytest.mark.asyncio
async def test_get_versions_wrong_api_version():
    """Server doesn't support client's api_version."""
    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/",
            status=200,
            payload={
                "flexmeasures_version": "0.31.0",
                "versions": ["v2_0"],
            },
        )
        client = FlexMeasuresClient(email="test@test.test", password="test")
        with pytest.raises(
            WrongAPIVersionError,
            match="v3_0 is not supported by the FlexMeasures Server",
        ):
            await client.get_versions()
        await client.close()


@pytest.mark.asyncio
async def test_server_version_updated_from_header():
    """server_version is updated from FlexMeasures-Version response header."""
    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload=[],
            headers={"FlexMeasures-Version": "0.32.0"},
        )
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="test-token",
        )
        assert client.server_version is None
        await client.get_sensors(parse_json_fields=False)
        assert client.server_version == "0.32.0"
        await client.close()


@pytest.mark.asyncio
async def test_server_version_change_logged(caplog):
    """A server version change is logged at INFO level."""
    import logging

    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload=[],
            headers={"FlexMeasures-Version": "0.33.0"},
        )
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="test-token",
        )
        client.server_version = "0.32.0"
        with caplog.at_level(logging.INFO, logger="flexmeasures_client.client"):
            await client.get_sensors(parse_json_fields=False)
        assert "0.32.0" in caplog.text
        assert "0.33.0" in caplog.text
        assert client.server_version == "0.33.0"
        await client.close()


@pytest.mark.asyncio
async def test_ensure_minimum_server_version_falls_back_to_get_versions():
    """Falls back to get_versions() when server_version is None (old server without header)."""
    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/",
            status=200,
            payload={
                "flexmeasures_version": "0.32.0",
                "versions": ["v3_0"],
            },
        )
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="test-token",
        )
        assert client.server_version is None
        await client.ensure_minimum_server_version("0.31.0")
        assert client.server_version == "0.32.0"
        await client.close()


def test_parse_json_field_invalid_json():
    """_parse_json_field with invalid JSON leaves field as-is."""
    data = {"attributes": "not-valid-json{"}
    _parse_json_field(data, "attributes")
    assert data["attributes"] == "not-valid-json{"


def test_parse_sensor_json_fields():
    """_parse_sensor_json_fields parses attributes."""
    sensor = {"attributes": '{"key": "value"}', "name": "test"}
    _parse_sensor_json_fields(sensor)
    assert isinstance(sensor["attributes"], dict)
    assert sensor["attributes"]["key"] == "value"


@pytest.mark.asyncio
async def test_an_answer_that_is_not_json_is_a_connection_error() -> None:
    """A proxy's HTML error page, as during a server restart, is reported like every other failure to reach the API.

    aiohttp's own json() refuses it inside the request loop, which is where this is handled.
    The separate content-type check that used to follow the loop is gone:
    it could only fire on the JSON variants aiohttp accepts, such as application/problem+json, and it should not have refused those.
    """
    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/",
            status=200,
            body="<html>502 Bad Gateway</html>",
            content_type="text/html",
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test", access_token="skip-auth"
        )
        with pytest.raises(ConnectionError, match="text/html"):
            await flexmeasures_client.get_versions()
        await flexmeasures_client.close()


def test_check_for_status_failure():
    """check_for_status raises ValueError on wrong status."""
    with pytest.raises(ValueError, match="Request failed with status code 400"):
        check_for_status(400, 200)


def test_check_for_status_exact_match(caplog):
    """check_for_status does not raise and does not log when status matches expected."""
    import logging

    with caplog.at_level(logging.INFO, logger="flexmeasures_client.response_handling"):
        check_for_status(200, 200)
    assert caplog.records == []


def test_check_for_status_different_2xx_logs_info(caplog):
    """check_for_status logs at INFO level when status is 2xx but differs from expected."""
    import logging

    with caplog.at_level(logging.INFO, logger="flexmeasures_client.response_handling"):
        check_for_status(202, 200)
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.INFO
    assert "202" in caplog.records[0].message
    assert "200" in caplog.records[0].message


@pytest.mark.parametrize("status", [200, 201, 202, 204, 299])
def test_check_for_status_various_2xx_pass(status):
    """check_for_status does not raise for any 2xx status code, even when it differs from expected."""
    check_for_status(status, 200)


@pytest.mark.parametrize("status", [199, 300, 400, 404, 500, 503])
def test_check_for_status_non_2xx_raises(status):
    """check_for_status raises ValueError for non-2xx status codes."""
    with pytest.raises(ValueError, match=f"Request failed with status code {status}"):
        check_for_status(status, 200)


@pytest.mark.asyncio
async def test_every_request_sends_the_client_version(tmp_path) -> None:
    """Send the client version on unauthenticated, authenticated and file-upload requests alike.

    The server can only adapt its responses to a client whose version it knows from the very first request.
    """
    csv_path = tmp_path / "data.csv"
    csv_path.write_text("datetime,value\n2023-01-01T00:00+00:00,1.0\n")
    with aioresponses() as m:
        m.post(
            "http://localhost:5000/api/requestAuthToken",
            status=200,
            payload={"auth_token": "test-token"},
        )
        m.get(
            "http://localhost:5000/api/",
            status=200,
            payload={"flexmeasures_version": "0.33.0", "versions": ["v3_0"]},
        )
        m.get("http://localhost:5000/api/v3_0/sensors", status=200, payload=[])
        m.post(
            "http://localhost:5000/api/v3_0/sensors/1/data/upload",
            status=200,
            payload={"message": "Upload successful"},
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )

        await flexmeasures_client.get_versions()
        await flexmeasures_client.get_sensors(parse_json_fields=False)
        await flexmeasures_client.post_sensor_data(sensor_id=1, file_path=str(csv_path))

        requests = [call for calls in m.requests.values() for call in calls]
        assert len(requests) == 4
        for request in requests:
            assert request.kwargs["headers"][CLIENT_VERSION_HEADER] == __version__
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_server_version_at_least_looks_the_version_up() -> None:
    """A caller that has not talked to the server yet still gets an answer.

    The version arrives on a response header, or, for a server too old to send one, from the API root,
    so a feature check before the first request would otherwise read None and answer no.
    """

    with aioresponses() as m:
        m.get(
            url="http://localhost:5000/api/",
            status=200,
            payload={
                "flexmeasures_version": "1.0.0.dev26",
                "versions": ["v3_0"],
            },
            repeat=True,
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="skip-auth",
        )

        # A development build of a release already exposes that release's API, so it counts as it.
        assert await flexmeasures_client.server_version_at_least("1.0.0") is True
        assert await flexmeasures_client.server_version_at_least("0.27.0") is True
        assert await flexmeasures_client.server_version_at_least("1.1.0") is False
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_an_auth_token_answer_that_is_not_an_object_is_refused() -> None:
    """A list where the token should be says what came back, instead of failing on the lookup."""
    with aioresponses() as m:
        m.post(
            "http://localhost:5000/api/requestAuthToken",
            status=200,
            payload=["auth_token"],
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        with pytest.raises(ValueError, match="requestAuthToken, but got a list"):
            await flexmeasures_client.get_access_token()
        assert flexmeasures_client.access_token is None
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_the_access_token_is_returned_as_well_as_stored() -> None:
    with aioresponses() as m:
        m.post(
            "http://localhost:5000/api/requestAuthToken",
            status=200,
            payload={"auth_token": "a-token"},
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        assert await flexmeasures_client.get_access_token() == "a-token"
        assert flexmeasures_client.access_token == "a-token"
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_a_version_answer_that_is_not_an_object_is_refused() -> None:
    with aioresponses() as m:
        m.get("http://localhost:5000/api/", status=200, payload=["v3_0"])
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test", access_token="skip-auth"
        )
        with pytest.raises(ValueError, match="API root, but got a list"):
            await flexmeasures_client.get_versions()
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_a_client_without_a_token_authorises_with_the_one_it_fetches() -> None:
    with aioresponses() as m:
        m.post(
            "http://localhost:5000/api/requestAuthToken",
            status=200,
            payload={"auth_token": "a-token"},
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        headers = await flexmeasures_client.get_headers(include_auth=True)
        assert headers["Authorization"] == "a-token"
        await flexmeasures_client.close()
