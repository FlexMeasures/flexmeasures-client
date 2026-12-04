"""Tests for refreshing forecasts before a schedule is triggered."""

from __future__ import annotations

import pytest
from aioresponses import aioresponses

from flexmeasures_client.client import FlexMeasuresClient

BASE = "http://localhost:5000/api/v3_0"


def client() -> FlexMeasuresClient:
    c = FlexMeasuresClient(
        email="test@test.test", password="test", access_token="test-token"
    )
    c.job_polling_interval = 0
    c.job_polling_max_interval = 0.01
    return c


def mock_trigger(m, sensor_id: int, job_id: str) -> None:
    m.post(
        f"{BASE}/sensors/{sensor_id}/forecasts/trigger",
        status=202,
        payload={"job": job_id, "status": "ACCEPTED"},
        headers={"FlexMeasures-Version": "0.33.0"},
    )


@pytest.mark.asyncio
async def test_each_sensor_is_forecast_and_waited_for():
    with aioresponses() as m:
        c = client()
        for sensor_id in (586, 587):
            mock_trigger(m, sensor_id, f"job-{sensor_id}")
            m.get(
                f"{BASE}/jobs/job-{sensor_id}",
                status=202,
                payload={"status": "STARTED"},
            )
            m.get(
                f"{BASE}/jobs/job-{sensor_id}",
                status=200,
                payload={"status": "FINISHED"},
            )
        outcomes = await c.refresh_forecasts([586, 587], horizon="PT2H")
        assert outcomes == {586: "refreshed", 587: "refreshed"}
        await c.close()


@pytest.mark.asyncio
async def test_the_budget_skips_rather_than_waits():
    with aioresponses() as m:
        c = client()
        mock_trigger(m, 586, "job-586")
        m.get(f"{BASE}/jobs/job-586", status=200, payload={"status": "FINISHED"})
        outcomes = await c.refresh_forecasts([586, 587], budget=1)
        assert outcomes == {586: "refreshed", 587: "skipped: budget"}
        # The budget counts across calls: within the period, the next refresh is skipped too.
        assert await c.refresh_forecasts([588], budget=1) == {588: "skipped: budget"}
        await c.close()


@pytest.mark.asyncio
async def test_a_failed_forecast_is_reported_and_the_others_still_count():
    with aioresponses() as m:
        c = client()
        mock_trigger(m, 586, "job-586")
        m.get(
            f"{BASE}/jobs/job-586",
            status=422,
            payload={"status": "FAILED", "message": "Training data is incomplete."},
        )
        mock_trigger(m, 587, "job-587")
        m.get(f"{BASE}/jobs/job-587", status=200, payload={"status": "FINISHED"})
        outcomes = await c.refresh_forecasts([586, 587])
        assert (
            outcomes[586].startswith("failed:")
            and "Training data is incomplete" in outcomes[586]
        )
        assert outcomes[587] == "refreshed"
        await c.close()


@pytest.mark.asyncio
async def test_a_slow_forecast_times_out_without_holding_the_schedule_back():
    with aioresponses() as m:
        c = client()
        mock_trigger(m, 586, "job-586")
        m.get(
            f"{BASE}/jobs/job-586",
            status=202,
            payload={"status": "STARTED"},
            repeat=True,
        )
        outcomes = await c.refresh_forecasts([586], timeout=0.2)
        assert outcomes == {586: "timed out"}
        await c.close()


@pytest.mark.asyncio
async def test_on_an_older_server_the_overall_timeout_still_holds():
    with aioresponses() as m:
        c = client()
        # No version header: the client polls the forecast's result instead of the jobs endpoint.
        m.post(
            f"{BASE}/sensors/586/forecasts/trigger",
            status=200,
            payload={"forecast": "job-586"},
        )
        m.get(
            f"{BASE}/sensors/586/forecasts/job-586",
            status=202,
            payload={"status": "STARTED"},
            repeat=True,
        )
        outcomes = await c.refresh_forecasts([586], timeout=0.3)
        assert outcomes == {586: "timed out"}
        await c.close()
