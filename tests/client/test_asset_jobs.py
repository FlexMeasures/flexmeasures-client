from __future__ import annotations

import pytest
from aioresponses import aioresponses
from yarl import URL

from flexmeasures_client import __version__
from flexmeasures_client.client import FlexMeasuresClient
from flexmeasures_client.constants import CLIENT_VERSION_HEADER
from flexmeasures_client.exceptions import (
    ContentTypeError,
    InsufficientServerVersionError,
)

ASSET_ID = 3
API_URL = "http://localhost:5000/api/v3_0"
VERSIONS_URL = "http://localhost:5000/api/"
ASSET_JOBS_URL = f"{API_URL}/assets/{ASSET_ID}/jobs"
HEADERS = {
    "Content-Type": "application/json",
    CLIENT_VERSION_HEADER: __version__,
    "Authorization": "test-token",
}

SAMPLE_JOB = {
    "job_id": "364bfd06-c1fa-430b-8d25-8f5a547651fb",
    "queue": "scheduling",
    "asset_or_sensor_type": "asset",
    "asset_id": ASSET_ID,
    "asset_name": "Battery",
    "entity": f"asset: Battery (Id: {ASSET_ID})",
    "status": "finished",
    "err": None,
    "enqueued_at": "2026-11-06T09:00:00+00:00",
    "created_via": "API",
    "metadata_hash": "abc123",
}


def make_client(server_version: str | None = "1.1.0") -> FlexMeasuresClient:
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.access_token = "test-token"
    client.server_version = server_version
    return client


def assert_requested(m: aioresponses, url: str, method: str, **kwargs) -> None:
    """Check the one request sent, with the defaults every request of the client carries."""
    request = {"json": None, "params": None, **kwargs}
    m.assert_called_once_with(
        url,
        method=method,
        headers=HEADERS,
        ssl=False,
        allow_redirects=False,
        **request,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("server_version", [None, "0.26.0", "1.0.2", "1.1.0"])
async def test_get_asset_jobs_without_params(server_version: str | None) -> None:
    """Calling without optional query parameters sends no params and works on older servers."""
    with aioresponses() as m:
        client = make_client(server_version)
        m.get(
            ASSET_JOBS_URL,
            status=200,
            payload={"jobs": [SAMPLE_JOB], "redis-connection-err": None},
        )

        jobs = await client.get_asset_jobs(ASSET_ID)

        assert jobs == [SAMPLE_JOB]
        assert_requested(m, ASSET_JOBS_URL, "GET")
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "include_child_assets, expected", [(False, "false"), (True, "true")]
)
async def test_get_asset_jobs_with_include_child_assets(
    include_child_assets: bool, expected: str
) -> None:
    """Only the given include_child_assets flag is sent, serialized in lowercase."""
    with aioresponses() as m:
        client = make_client("1.1.0")
        m.get(
            f"{ASSET_JOBS_URL}?include-child-assets={expected}",
            status=200,
            payload={"jobs": [SAMPLE_JOB], "redis-connection-err": None},
        )

        jobs = await client.get_asset_jobs(
            ASSET_ID, include_child_assets=include_child_assets
        )

        assert jobs == [SAMPLE_JOB]
        assert_requested(
            m,
            ASSET_JOBS_URL,
            "GET",
            params={"include-child-assets": expected},
        )
        await client.close()


@pytest.mark.asyncio
async def test_get_asset_jobs_paginated_returns_full_response() -> None:
    """Passing page returns the whole response dictionary, including record counts."""
    paginated_payload = {
        "jobs": [SAMPLE_JOB],
        "redis-connection-err": None,
        "num-records": 25,
        "filtered-records": 12,
    }
    with aioresponses() as m:
        client = make_client("1.1.0")
        m.get(
            f"{ASSET_JOBS_URL}?include-child-assets=false&page=2&per-page=5&sort-by=queue&sort-dir=asc",
            status=200,
            payload=paginated_payload,
        )

        result = await client.get_asset_jobs(
            ASSET_ID,
            include_child_assets=False,
            page=2,
            per_page=5,
            sort_by="queue",
            sort_dir="asc",
        )

        assert result == paginated_payload
        assert_requested(
            m,
            ASSET_JOBS_URL,
            "GET",
            params={
                "include-child-assets": "false",
                "page": 2,
                "per-page": 5,
                "sort-by": "queue",
                "sort-dir": "asc",
            },
        )
        await client.close()


@pytest.mark.asyncio
async def test_get_asset_jobs_warns_on_redis_connection_error(caplog) -> None:
    """A redis-connection-err logs a warning and still returns the jobs list."""
    with aioresponses() as m:
        client = make_client("1.1.0")
        m.get(
            ASSET_JOBS_URL,
            status=200,
            payload={
                "jobs": [],
                "redis-connection-err": "Redis is unavailable.",
            },
        )

        assert await client.get_asset_jobs(ASSET_ID) == []
        assert any(
            "Redis is unavailable." in record.message
            for record in caplog.records
            if record.levelname == "WARNING"
        )
        await client.close()


@pytest.mark.asyncio
async def test_get_asset_jobs_paginated_warns_on_redis_connection_error(caplog) -> None:
    """A paginated response with redis-connection-err logs a warning and returns the response."""
    paginated_payload = {
        "jobs": [],
        "redis-connection-err": "Redis is unavailable.",
        "num-records": 0,
        "filtered-records": 0,
    }
    with aioresponses() as m:
        client = make_client("1.1.0")
        m.get(
            f"{ASSET_JOBS_URL}?page=1",
            status=200,
            payload=paginated_payload,
        )

        assert await client.get_asset_jobs(ASSET_ID, page=1) == paginated_payload
        assert any(
            "Redis is unavailable." in record.message
            for record in caplog.records
            if record.levelname == "WARNING"
        )
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"include_child_assets": False},
        {"include_child_assets": True},
        {"page": 1},
        {"per_page": 20},
        {"sort_by": "queue"},
        {"sort_dir": "asc"},
    ],
)
async def test_get_asset_jobs_rejects_query_params_on_older_server(
    kwargs: dict,
) -> None:
    """Query parameters raise InsufficientServerVersionError on servers older than v1.1.0."""
    with aioresponses() as m:
        client = make_client("1.0.2")

        with pytest.raises(InsufficientServerVersionError, match="1.1.0 or above"):
            await client.get_asset_jobs(ASSET_ID, **kwargs)

        assert ("GET", URL(ASSET_JOBS_URL)) not in m.requests
        await client.close()


@pytest.mark.asyncio
async def test_get_asset_jobs_resolves_unknown_server_version_before_sending_params() -> (
    None
):
    """When server_version is unknown, it is looked up before deciding whether params are supported."""
    with aioresponses() as m:
        client = make_client(None)
        m.get(
            VERSIONS_URL,
            status=200,
            payload={
                "flexmeasures_version": "1.0.2",
                "versions": ["v3_0"],
                "status": 200,
            },
        )

        with pytest.raises(InsufficientServerVersionError, match="1.1.0 or above"):
            await client.get_asset_jobs(ASSET_ID, page=1)

        assert ("GET", URL(ASSET_JOBS_URL)) not in m.requests
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("server_version", ["1.1.0rc2", "1.1.0.dev5"])
async def test_get_asset_jobs_accepts_prerelease_of_minimum_version(
    server_version: str,
) -> None:
    """Pre-releases of v1.1.0 satisfy the query-parameter version check."""
    with aioresponses() as m:
        client = make_client(server_version)
        m.get(
            f"{ASSET_JOBS_URL}?page=1",
            status=200,
            payload={
                "jobs": [SAMPLE_JOB],
                "redis-connection-err": None,
                "num-records": 1,
                "filtered-records": 1,
            },
        )

        result = await client.get_asset_jobs(ASSET_ID, page=1)
        assert result["jobs"] == [SAMPLE_JOB]
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", [[SAMPLE_JOB], {"unexpected": True}, {"jobs": "bad"}]
)
async def test_get_asset_jobs_malformed_response_raises_content_type_error(
    payload: object,
) -> None:
    """A response without a jobs list raises ContentTypeError."""
    with aioresponses() as m:
        client = make_client("1.1.0")
        m.get(ASSET_JOBS_URL, status=200, payload=payload)

        with pytest.raises(ContentTypeError):
            await client.get_asset_jobs(ASSET_ID)
        await client.close()


@pytest.mark.asyncio
async def test_get_asset_jobs_http_404_on_current_server_raises_connection_error() -> (
    None
):
    """A 404 from a server that supports the endpoint raises ConnectionError."""
    with aioresponses() as m:
        client = make_client("1.1.0")
        m.get(ASSET_JOBS_URL, status=404, payload={"message": "Asset not found."})

        with pytest.raises(ConnectionError, match="404"):
            await client.get_asset_jobs(ASSET_ID)
        await client.close()


@pytest.mark.asyncio
async def test_get_asset_jobs_http_404_on_pre_0_26_server_raises_version_error() -> (
    None
):
    """A 404 from a server older than v0.26.0 raises InsufficientServerVersionError."""
    with aioresponses() as m:
        client = make_client("0.25.0")
        m.get(ASSET_JOBS_URL, status=404, payload={"message": "Not Found"})

        with pytest.raises(InsufficientServerVersionError, match="0.26.0 or above"):
            await client.get_asset_jobs(ASSET_ID)
        await client.close()


@pytest.mark.asyncio
async def test_get_asset_jobs_http_422_raises_value_error() -> None:
    """A 422 validation error with a server message raises ValueError."""
    with aioresponses() as m:
        client = make_client("1.1.0")
        m.get(
            f"{ASSET_JOBS_URL}?sort-by=invalid",
            status=422,
            payload={"message": "Invalid sort-by value."},
        )

        with pytest.raises(ValueError, match="Invalid sort-by value"):
            await client.get_asset_jobs(ASSET_ID, sort_by="invalid")
        await client.close()
