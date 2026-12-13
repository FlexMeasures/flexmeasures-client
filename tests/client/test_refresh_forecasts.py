"""Tests for refreshing forecasts before a schedule is triggered."""

from __future__ import annotations

import time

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
        # A budget of 2 leaves one forecast, as one is kept for the schedule that follows.
        outcomes = await c.refresh_forecasts([586, 587], budget=2)
        assert outcomes == {586: "refreshed", 587: "skipped: budget"}
        # The budget counts across calls: within the period, the next refresh is skipped too.
        assert await c.refresh_forecasts([588], budget=2) == {588: "skipped: budget"}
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


@pytest.mark.asyncio
async def test_the_budget_counts_schedule_triggers_and_keeps_one_for_the_schedule():
    """A server counts schedule and forecast triggers in one bucket (FlexMeasures: 10 per 5 minutes)."""
    with aioresponses() as m:
        c = client()
        m.post(
            f"{BASE}/assets/1/schedules/trigger",
            status=202,
            payload={"schedule": "schedule-1"},
            headers={"FlexMeasures-Version": "0.33.0"},
            repeat=True,
        )
        for _ in range(3):  # three earlier rounds of a controller that retriggers
            await c.trigger_schedule(
                asset_id=1,
                start="2026-12-04T13:00+01:00",
                duration="PT12H",
                flex_model=[],
            )
        sensors = list(range(586, 596))
        for sensor_id in sensors:
            mock_trigger(m, sensor_id, f"job-{sensor_id}")
            m.get(
                f"{BASE}/jobs/job-{sensor_id}",
                status=200,
                payload={"status": "FINISHED"},
            )
        outcomes = await c.refresh_forecasts(sensors, budget=10)
        # 3 schedules + 6 forecasts = 9 triggers; the 10th is left for the schedule that follows
        assert [outcomes[s] for s in sensors] == ["refreshed"] * 6 + [
            "skipped: budget"
        ] * 4
        await c.close()


@pytest.mark.asyncio
async def test_a_forecast_the_server_refuses_for_its_limit_is_skipped_at_once():
    with aioresponses() as m:
        c = client()
        c.request_retry_timeout = 2.0  # without the pass-through, the client retries the 429 until this runs out
        mock_trigger(m, 586, "job-586")
        m.get(f"{BASE}/jobs/job-586", status=200, payload={"status": "FINISHED"})
        m.post(
            f"{BASE}/sensors/587/forecasts/trigger",
            status=429,
            payload={"message": "Rate limit exceeded: 10 per 5 minute"},
            headers={"Retry-After": "1"},
            repeat=True,
        )
        started = time.monotonic()
        outcomes = await c.refresh_forecasts([586, 587, 588])
        assert time.monotonic() - started < 1.0
        assert outcomes == {
            586: "refreshed",
            587: "skipped: server limit",
            588: "skipped: server limit",  # the bucket is full: no use asking again
        }
        await c.close()


@pytest.mark.asyncio
async def test_a_trigger_that_cannot_get_through_does_not_fail_the_refresh():
    with aioresponses() as m:
        c = client()
        c.request_retry_timeout = 0.5
        c.request_retry_interval = 0.1
        m.post(
            f"{BASE}/sensors/586/forecasts/trigger",
            status=503,
            headers={"Retry-After": "0.2"},
            repeat=True,
        )
        mock_trigger(m, 587, "job-587")
        m.get(f"{BASE}/jobs/job-587", status=200, payload={"status": "FINISHED"})
        outcomes = await c.refresh_forecasts([586, 587])
        assert outcomes[586].startswith("failed:")
        assert outcomes[587] == "refreshed"
        await c.close()
