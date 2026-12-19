from __future__ import annotations

import asyncio
import logging
from unittest.mock import patch

import pytest
from aioresponses import aioresponses
from yarl import URL

from flexmeasures_client import __version__
from flexmeasures_client.client import ContentTypeError, FlexMeasuresClient
from flexmeasures_client.constants import CLIENT_VERSION_HEADER


@pytest.mark.asyncio
async def test_trigger_schedule() -> None:
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        flexmeasures_client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/3",
            status=200,
            payload={"id": 3, "generic_asset_id": 5, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/5/schedules/trigger",
            status=200,
            payload={"schedule": "test_schedule_id"},
        )
        flex_model = flexmeasures_client.create_storage_flex_model(
            soc_unit="kWh",
            soc_at_start=50,
            soc_max=400,
            soc_min=20,
            soc_targets=[
                {
                    "value": 100,
                    "datetime": "2023-03-03T11:00+02:00",
                }
            ],
        )

        flex_context = flexmeasures_client.create_storage_flex_context(
            consumption_price_sensor=3,
        )

        schedule_id = await flexmeasures_client.trigger_schedule(
            sensor_id=3,
            start="2023-03-26T10:00+02:00",
            duration="PT12H",
            flex_model=flex_model,
            flex_context=flex_context,
        )

        assert schedule_id == "test_schedule_id"

        m.assert_called_with(
            method="POST",
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "test-token",
            },
            json={
                "start": "2023-03-26T10:00:00+02:00",
                "duration": "P0DT12H0M0S",
                "flex-model": [
                    {
                        "sensor": 3,
                        "soc-unit": "kWh",
                        "soc-at-start": 50,
                        "soc-max": 400,
                        "soc-min": 20,
                        "soc-targets": [
                            {"value": 100, "datetime": "2023-03-03T11:00+02:00"}
                        ],
                    }
                ],
                "flex-context": {"consumption-price": {"sensor": 3}},
            },
            url="http://localhost:5000/api/v3_0/assets/5/schedules/trigger",
            params=None,
            ssl=False,
            allow_redirects=False,
        )
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_schedule_polling() -> None:
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid?duration=P0DT0H45M0S"  # noqa 501
    with aioresponses() as m:
        m.get(
            url=url,
            status=400,
            payload={"message": "Scheduling job waiting"},
            repeat=3,
        )
        m.get(
            url=url,
            status=200,
            payload={
                "values": [2.15, 3, 2],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=2,
            request_retry_interval=0.2,
            access_token="skip-auth",
        )

        schedule = await flexmeasures_client.get_schedule(
            sensor_id=1, schedule_id="some-uuid", duration="PT45M"
        )
    assert schedule["values"] == [2.15, 3, 2]
    await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_schedule_polling_accepted(caplog) -> None:
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid?duration=P0DT0H45M0S"  # noqa 501
    with aioresponses() as m:
        m.get(
            url=url,
            status=202,
            payload={"status": "QUEUED"},
        )
        m.get(
            url=url,
            status=202,
            payload={"status": "STARTED"},
        )
        m.get(
            url=url,
            status=200,
            payload={
                "values": [2.15, 3, 2],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=2,
            request_retry_interval=0.2,
            access_token="skip-auth",
        )

        with caplog.at_level(logging.DEBUG, logger="flexmeasures_client.client"):
            schedule = await flexmeasures_client.get_schedule(
                sensor_id=1, schedule_id="some-uuid", duration="PT45M"
            )
    assert schedule["values"] == [2.15, 3, 2]
    assert "result is not ready yet" in caplog.text
    assert "Job status: QUEUED" in caplog.text
    assert "Job status: STARTED" in caplog.text
    await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_schedule_polling_exponential_backoff() -> None:
    """Test that polling uses exponential backoff (doubling the sleep interval each retry)."""
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid?duration=P0DT0H45M0S"  # noqa: E501
    with aioresponses() as m:
        m.get(
            url=url,
            status=400,
            payload={"message": "Scheduling job waiting"},
            repeat=3,
        )
        m.get(
            url=url,
            status=200,
            payload={
                "values": [2.15, 3, 2],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=2,
            request_retry_interval=1.0,
            access_token="skip-auth",
        )

        sleep_calls = []
        original_sleep = asyncio.sleep

        async def mock_sleep(seconds):
            sleep_calls.append(seconds)
            await original_sleep(0)  # don't actually sleep in tests

        with patch("asyncio.sleep", side_effect=mock_sleep):
            schedule = await flexmeasures_client.get_schedule(
                sensor_id=1, schedule_id="some-uuid", duration="PT45M"
            )

    assert schedule["values"] == [2.15, 3, 2]
    # Verify exponential backoff: intervals should double each retry (1, 2, 4)
    assert sleep_calls == [1.0, 2.0, 4.0]
    await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_trigger_and_get_schedule() -> None:
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/schedule-uuid?duration=P0DT0H45M0S"  # noqa 501
    with aioresponses() as m:
        m.get(
            url=url, status=400, payload={"message": "Scheduling job waiting"}, repeat=3
        )
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "generic_asset_id": 10, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": "schedule-uuid"},
        )
        m.get(
            url=url,
            status=200,
            payload={
                "values": [2.15, 3, 2],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=2,
            request_retry_interval=0.2,
            access_token="skip-auth",
        )

        schedule = await flexmeasures_client.trigger_and_get_schedule(
            sensor_id=1,
            start="2015-06-02T10:00:00+00:00",
            duration="PT45M",
            flex_context={},
            flex_model={},
        )
    assert schedule["values"] == [2.15, 3, 2]
    await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_fallback_schedule():
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/schedule-uuid?duration=P0DT0H45M0S"  # noqa: E501
    redirect_url = "http://localhost:5000/api/v3_0/sensors/1/schedules/fallback-schedule?duration=P0DT0H45M0S"  # noqa: E501
    with aioresponses() as m:
        m.get(
            url=url,
            status=400,
            payload={"message": "Scheduling job waiting"},
            repeat=3,
        )
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "generic_asset_id": 10, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": "schedule-uuid"},
        )

        m.get(
            url=url,
            status=303,
            payload={"message": "Scheduling job waiting"},
            headers={
                "location": "http://localhost:5000/api/v3_0/sensors/1/schedules/fallback-schedule",  # noqa: E501
            },
        )
        m.get(
            url=redirect_url,
            status=400,
            payload={"message": "Scheduling job waiting"},
            repeat=3,
        )
        m.get(
            url=redirect_url,
            status=200,
            payload={
                "values": [2.15, 4, 1],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=2,
            request_retry_interval=0.2,
            access_token="skip-auth",
        )

        schedule = await flexmeasures_client.trigger_and_get_schedule(
            sensor_id=1,
            start="2015-06-02T10:00:00+00:00",
            duration="PT45M",
            flex_context={},
            flex_model={},
        )
        m.assert_called_with(
            "http://localhost:5000/api/v3_0/sensors/1/schedules/fallback-schedule",
            method="GET",
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "skip-auth",
            },
            params={"duration": "P0DT0H45M0S"},
            ssl=False,
            allow_redirects=False,
            json=None,
        )
    assert schedule["values"] == [2.15, 4, 1]
    await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_with_custom_scheduler() -> None:
    """trigger_schedule correctly patches the asset's custom-scheduler attribute."""
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        flexmeasures_client.access_token = "test-token"

        asset_id = 1
        scheduler_name = "my-custom-scheduler"

        # Mock get_asset call
        m.get(
            f"http://localhost:5000/api/v3_0/assets/{asset_id}",
            status=200,
            payload={
                "id": asset_id,
                "name": "test-asset",
                "attributes": {"existing-key": "existing-value"},
            },
        )

        # Mock update_asset call
        m.patch(
            f"http://localhost:5000/api/v3_0/assets/{asset_id}",
            status=200,
            payload={"message": "Asset updated"},
        )

        # Mock trigger_schedule call
        m.post(
            f"http://localhost:5000/api/v3_0/assets/{asset_id}/schedules/trigger",
            status=200,
            payload={"schedule": "test_schedule_id"},
        )

        flex_model = flexmeasures_client.create_storage_flex_model(
            soc_unit="kWh",
            soc_at_start=50,
            soc_max=400,
            soc_min=20,
        )

        flex_context = flexmeasures_client.create_storage_flex_context(
            consumption_price_sensor=3,
        )

        # Trigger schedule with custom scheduler
        schedule_id = await flexmeasures_client.trigger_schedule(
            asset_id=asset_id,
            start="2023-03-26T10:00+02:00",
            duration="PT12H",
            flex_model=flex_model,
            flex_context=flex_context,
            scheduler=scheduler_name,
        )

        assert schedule_id == "test_schedule_id"

        # Verify that update_asset was called with the correct custom-scheduler attribute
        patch_calls = [call for call in m.requests if call[0] == "PATCH"]
        assert (
            len(patch_calls) == 1
        ), f"Expected exactly 1 PATCH call, got {len(patch_calls)}"

        # Verify the PATCH request was made to the correct endpoint with correct data
        m.assert_any_call(
            f"http://localhost:5000/api/v3_0/assets/{asset_id}",
            method="PATCH",
            json={
                "attributes": '{"existing-key": "existing-value", "custom-scheduler": "my-custom-scheduler"}'
            },
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "test-token",
            },
            params=None,
            ssl=False,
            allow_redirects=False,
        )

        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_schedule_without_duration():
    """duration=None path omits params."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid",
            status=200,
            payload={
                "values": [1.0],
                "start": "2023-01-01T00:00:00+00:00",
                "duration": "PT1H",
                "unit": "MW",
            },
        )
        result = await client.get_schedule(
            sensor_id=1, schedule_id="some-uuid", duration=None
        )
        assert result["values"] == [1.0]
        await client.close()


@pytest.mark.asyncio
async def test_get_schedule_content_type_error():
    """schedule response is not a dict."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid",
            status=200,
            payload=[1, 2, 3],
        )
        with pytest.raises(ContentTypeError):
            await client.get_schedule(sensor_id=1, schedule_id="some-uuid")
        await client.close()


@pytest.mark.asyncio
async def test_trigger_and_get_schedule_asset_id_flex_model_list():
    """asset_id with flex_model as list triggers one schedule per sensor."""
    with aioresponses() as m:
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=2,
            request_retry_interval=0.1,
        )
        client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/assets/1/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/sensors/10/schedules/sched-uuid?duration=P0DT0H45M0S",
            status=200,
            payload={
                "values": [1.0, 2.0],
                "start": "2023-01-01T00:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        schedules = await client.trigger_and_get_schedule(
            asset_id=1,
            start="2023-01-01T00:00:00+00:00",
            duration="PT45M",
            flex_model=[{"sensor": 10, "soc-at-start": 50}],
            flex_context={},
        )
        assert isinstance(schedules, list)
        assert len(schedules) == 1
        assert schedules[0]["values"] == [1.0, 2.0]
        assert schedules[0]["sensor"] == 10
        await client.close()


@pytest.mark.asyncio
async def test_trigger_and_get_schedule_waits_once_via_jobs_api():
    """A modern multi-device schedule waits once, then fetches each result."""
    schedule_id = "sched-uuid"
    trigger_url = "http://localhost:5000/api/v3_0/assets/1/schedules/trigger"
    job_url = f"http://localhost:5000/api/v3_0/jobs/{schedule_id}"
    result_urls = [
        f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/schedules/"
        f"{schedule_id}?duration=P0DT0H45M0S"
        for sensor_id in (10, 11)
    ]

    with aioresponses() as m:
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="test-token",
        )
        m.post(
            trigger_url,
            status=202,
            payload={"job": schedule_id, "status": "ACCEPTED"},
            headers={"FlexMeasures-Version": "0.33.0"},
        )
        m.get(job_url, status=202, payload={"status": "STARTED"})
        m.get(job_url, status=200, payload={"status": "FINISHED"})
        for sensor_id, result_url in zip((10, 11), result_urls):
            m.get(
                result_url,
                status=200,
                payload={
                    "values": [float(sensor_id)],
                    "start": "2023-01-01T00:00:00+00:00",
                    "duration": "PT45M",
                    "unit": "MW",
                },
            )

        schedules = await client.trigger_and_get_schedule(
            asset_id=1,
            start="2023-01-01T00:00:00+00:00",
            duration="PT45M",
            flex_model=[{"sensor": 10}, {"sensor": 11}],
            polling_interval=0,
        )

        assert [schedule["sensor"] for schedule in schedules] == [10, 11]
        assert len(m.requests[("GET", URL(job_url))]) == 2
        for result_url in result_urls:
            assert len(m.requests[("GET", URL(result_url))]) == 1
        await client.close()


@pytest.mark.asyncio
async def test_trigger_and_get_schedule_asset_id_no_flex_model():
    """asset_id with flex_model=None returns []."""
    with aioresponses() as m:
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=2,
            request_retry_interval=0.1,
        )
        client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/assets/1/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        result = await client.trigger_and_get_schedule(
            asset_id=1,
            start="2023-01-01T00:00:00+00:00",
            duration="PT45M",
            flex_model=None,
            flex_context={},
        )
        assert result == []
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_neither_sensor_nor_asset():
    """Neither sensor_id nor asset_id raises ValueError."""
    client = FlexMeasuresClient(email="test@test.test", password="test")
    with pytest.raises(ValueError, match="Pass either a sensor_id or an asset_id"):
        await client.trigger_schedule(
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
        )
    await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_both_sensor_and_asset():
    """Both sensor_id and asset_id raises ValueError."""
    client = FlexMeasuresClient(email="test@test.test", password="test")
    with pytest.raises(ValueError, match="Pass either a sensor_id or an asset_id"):
        await client.trigger_schedule(
            sensor_id=1,
            asset_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
        )
    await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_with_prior():
    """prior parameter is included in the schedule trigger message."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "generic_asset_id": 10, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        schedule_id = await client.trigger_schedule(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            prior="2023-01-01T00:00+00:00",
        )
        assert schedule_id == "sched-uuid"
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_with_prior_on_dev_033_uses_asset_field_name():
    """0.33.0.dev servers already expose the 0.33 asset scheduling API shape."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.server_version = "0.33.0.dev26+gda5eae592"
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        schedule_id = await client.trigger_schedule(
            asset_id=10,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            prior="2023-01-01T00:00+00:00",
        )
        assert schedule_id == "sched-uuid"
        m.assert_called_with(
            method="POST",
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "test-token",
            },
            json={
                "start": "2023-01-01T00:00:00+00:00",
                "duration": "P0DT1H0M0S",
                "prior": "2023-01-01T00:00:00+00:00",
                "force-new-job-creation": True,
            },
            url="http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            params=None,
            ssl=False,
            allow_redirects=False,
        )
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_with_prior_on_old_server_uses_sensor_field_name():
    """Older servers use the sensor endpoint with the legacy force field name."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.server_version = "0.32.0"
        m.post(
            "http://localhost:5000/api/v3_0/sensors/1/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        schedule_id = await client.trigger_schedule(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            prior="2023-01-01T00:00+00:00",
        )
        assert schedule_id == "sched-uuid"
        m.assert_called_with(
            method="POST",
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "test-token",
            },
            json={
                "start": "2023-01-01T00:00:00+00:00",
                "duration": "P0DT1H0M0S",
                "prior": "2023-01-01T00:00:00+00:00",
                "force_new_job_creation": True,
            },
            url="http://localhost:5000/api/v3_0/sensors/1/schedules/trigger",
            params=None,
            ssl=False,
            allow_redirects=False,
        )
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_scheduler_with_sensor_id_error():
    """scheduler set with sensor_id on a server older than v0.27.0 raises ValueError."""
    client = FlexMeasuresClient(email="test@test.test", password="test")
    # Simulate a server older than v0.27.0 so the sensor endpoint is used and
    # asset_id cannot be resolved automatically.
    client.server_version = "0.26.0"
    with pytest.raises(
        ValueError,
        match="Pass an asset_id instead of a sensor_id if selecting a custom scheduler\\.",
    ):
        await client.trigger_schedule(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            scheduler="my-scheduler",
        )
    await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_scheduler_with_str_attributes():
    """asset attributes is an unparseable string - falls back to empty dict."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/assets/1",
            status=200,
            payload={
                "id": 1,
                "name": "test-asset",
                "attributes": "not-valid-json{",
            },
        )
        m.patch(
            "http://localhost:5000/api/v3_0/assets/1",
            status=200,
            payload={"id": 1},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/1/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        schedule_id = await client.trigger_schedule(
            asset_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            scheduler="my-scheduler",
        )
        assert schedule_id == "sched-uuid"
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_scheduler_retries_after_a_concurrent_change():
    """With an ETag, the custom-scheduler attribute is written with If-Match, and written again after a 412, keeping the other client's change."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        asset_url = "http://localhost:5000/api/v3_0/assets/1"
        m.get(
            asset_url,
            status=200,
            payload={"id": 1, "attributes": '{"a": 1}'},
            headers={"ETag": '"v1"'},
        )
        m.patch(asset_url, status=412, payload={"message": "Precondition Failed"})
        m.get(
            asset_url,
            status=200,
            payload={"id": 1, "attributes": '{"a": 1, "s2": {"b": 2}}'},
            headers={"ETag": '"v2"'},
        )
        m.patch(asset_url, status=200, payload={"id": 1})
        m.post(
            "http://localhost:5000/api/v3_0/assets/1/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        schedule_id = await client.trigger_schedule(
            asset_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            scheduler="my-scheduler",
        )
        assert schedule_id == "sched-uuid"
        first, second = m.requests[("PATCH", URL(asset_url))]
        assert first.kwargs["headers"]["If-Match"] == '"v1"'
        assert second.kwargs["headers"]["If-Match"] == '"v2"'
        assert second.kwargs["json"] == {
            "attributes": '{"a": 1, "s2": {"b": 2}, "custom-scheduler": "my-scheduler"}'
        }
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_sensor_id_uses_asset_endpoint():
    """sensor_id resolves the asset and uses the asset scheduling endpoint."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "generic_asset_id": 10, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        schedule_id = await client.trigger_schedule(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
        )
        assert schedule_id == "sched-uuid"
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_sensor_id_caches_asset_id():
    """asset_id for a sensor is only looked up once and then cached."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        # Only register one GET sensors/1 response - a second call would raise ConnectionError
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "generic_asset_id": 10, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid-1"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid-2"},
        )
        # First call: looks up sensor to get asset_id
        schedule_id_1 = await client.trigger_schedule(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
        )
        # Second call: uses cached asset_id (no additional GET sensors/1)
        schedule_id_2 = await client.trigger_schedule(
            sensor_id=1,
            start="2023-01-02T00:00+00:00",
            duration="PT1H",
        )
        assert schedule_id_1 == "sched-uuid-1"
        assert schedule_id_2 == "sched-uuid-2"
        assert client._sensor_asset_id_cache == {1: 10}
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_old_server_uses_sensor_endpoint():
    """For server versions below v0.27.0, the sensor scheduling endpoint is used."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.server_version = "0.26.0"
        m.post(
            "http://localhost:5000/api/v3_0/sensors/1/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        schedule_id = await client.trigger_schedule(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
        )
        assert schedule_id == "sched-uuid"
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_sensor_id_with_scheduler():
    """sensor_id + scheduler resolves the asset and patches the custom-scheduler attribute."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "generic_asset_id": 10, "name": "test-sensor"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/assets/10",
            status=200,
            payload={
                "id": 10,
                "name": "test-asset",
                "attributes": {"existing-key": "existing-value"},
            },
        )
        m.patch(
            "http://localhost:5000/api/v3_0/assets/10",
            status=200,
            payload={"message": "Asset updated"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": "sched-uuid"},
        )
        schedule_id = await client.trigger_schedule(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            scheduler="my-scheduler",
        )
        assert schedule_id == "sched-uuid"
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_response_not_dict():
    """trigger response is a list, not dict raises ContentTypeError."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "generic_asset_id": 10, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload=[{"schedule": "sched-uuid"}],
        )
        with pytest.raises(ContentTypeError):
            await client.trigger_schedule(
                sensor_id=1,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
            )
        await client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_response_no_schedule_string():
    """trigger response has schedule as non-string raises ContentTypeError."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "generic_asset_id": 10, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": 123},
        )
        with pytest.raises(ContentTypeError):
            await client.trigger_schedule(
                sensor_id=1,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
            )
        await client.close()


@pytest.mark.asyncio
async def test_get_schedule_unit_client_side_conversion():
    """When server version < 0.32.0, unit conversion is done client-side."""
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid?duration=P0DT0H45M0S"
    with aioresponses() as m:
        m.get(
            url=url,
            status=200,
            payload={
                "values": [2.0, 3.0, 1.0],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="skip-auth",
        )
        # Simulate an older server that doesn't support the unit query param
        client.server_version = "0.31.0"

        schedule = await client.get_schedule(
            sensor_id=1, schedule_id="some-uuid", duration="PT45M", unit="kW"
        )

    # MW -> kW: multiply by 1000
    assert schedule["values"] == [2000.0, 3000.0, 1000.0]
    assert schedule["unit"] == "kW"
    await client.close()


@pytest.mark.asyncio
async def test_get_schedule_unit_server_side():
    """When server version >= 0.32.0, unit is passed as query parameter."""
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid?duration=P0DT0H45M0S&unit=kW"
    with aioresponses() as m:
        m.get(
            url=url,
            status=200,
            payload={
                "values": [2000.0, 3000.0, 1000.0],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "kW",
            },
        )
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="skip-auth",
        )
        # Simulate a server that supports the unit query param
        client.server_version = "0.32.0"

        schedule = await client.get_schedule(
            sensor_id=1, schedule_id="some-uuid", duration="PT45M", unit="kW"
        )

    assert schedule["values"] == [2000.0, 3000.0, 1000.0]
    assert schedule["unit"] == "kW"
    await client.close()


@pytest.mark.asyncio
async def test_get_schedule_unit_no_conversion_same_unit():
    """When from_unit == to_unit, values are returned unchanged (client-side path)."""
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid?duration=P0DT0H45M0S"
    with aioresponses() as m:
        m.get(
            url=url,
            status=200,
            payload={
                "values": [2.0, 3.0],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="skip-auth",
        )
        client.server_version = "0.31.0"

        schedule = await client.get_schedule(
            sensor_id=1, schedule_id="some-uuid", duration="PT45M", unit="MW"
        )

    assert schedule["values"] == [2.0, 3.0]
    assert schedule["unit"] == "MW"
    await client.close()


@pytest.mark.asyncio
async def test_get_schedule_unit_unsupported_conversion():
    """Unsupported unit conversion raises NotImplementedError (client-side path)."""
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid?duration=P0DT0H45M0S"
    with aioresponses() as m:
        m.get(
            url=url,
            status=200,
            payload={
                "values": [2.0, 3.0],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="skip-auth",
        )
        client.server_version = "0.31.0"

        with pytest.raises(NotImplementedError, match="Power conversion from MW to °C"):
            await client.get_schedule(
                sensor_id=1,
                schedule_id="some-uuid",
                duration="PT45M",
                unit="°C",
            )
    await client.close()


@pytest.mark.asyncio
async def test_trigger_and_get_schedule_with_unit():
    """unit parameter is passed through trigger_and_get_schedule to get_schedule."""
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/schedule-uuid?duration=P0DT0H45M0S"
    with aioresponses() as m:
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "generic_asset_id": 10, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/10/schedules/trigger",
            status=200,
            payload={"schedule": "schedule-uuid"},
        )
        m.get(
            url=url,
            status=200,
            payload={
                "values": [2.15, 3.0, 2.0],
                "start": "2015-06-02T10:00:00+00:00",
                "duration": "PT45M",
                "unit": "MW",
            },
        )
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=2,
            request_retry_interval=0.2,
            access_token="skip-auth",
        )
        # Older server: client-side conversion
        client.server_version = "0.31.0"

        schedule = await client.trigger_and_get_schedule(
            sensor_id=1,
            start="2015-06-02T10:00:00+00:00",
            duration="PT45M",
            flex_context={},
            flex_model={},
            unit="kW",
        )

    assert schedule["values"] == [2150.0, 3000.0, 2000.0]
    assert schedule["unit"] == "kW"
    await client.close()


def test_convert_units_all_combinations():
    """Test all W/kW/MW conversion directions."""
    from flexmeasures_client.client import convert_units

    # MW -> W
    assert convert_units([1.0], "MW", "W") == [1_000_000.0]
    # MW -> kW
    assert convert_units([1.0], "MW", "kW") == [1_000.0]
    # kW -> W
    assert convert_units([1.0], "kW", "W") == [1_000.0]
    # same unit
    assert convert_units([1.0, 2.0], "MW", "MW") == [1.0, 2.0]
    assert convert_units([1.0], "kW", "kW") == [1.0]
    assert convert_units([1.0], "W", "W") == [1.0]
    # W -> kW
    assert convert_units([1000.0], "W", "kW") == [1.0]
    # kW -> MW
    assert convert_units([1000.0], "kW", "MW") == [1.0]
    # W -> MW
    assert convert_units([1_000_000.0], "W", "MW") == [1.0]


def test_convert_units_unsupported():
    """Unsupported conversion raises NotImplementedError."""
    from flexmeasures_client.client import convert_units

    with pytest.raises(NotImplementedError, match="Power conversion from MW to °C"):
        convert_units([1.0], "MW", "°C")


@pytest.mark.asyncio
async def test_trigger_schedule_accepts_202_accepted() -> None:
    """FlexMeasures API v3.0-32+ responds to trigger requests with
    202 (Accepted) and job info, instead of 200 (PROCESSED)."""
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        flexmeasures_client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/assets/5/schedules/trigger",
            status=202,
            payload={
                "schedule": "test_schedule_id",
                "job_id": "test_schedule_id",
                "job_monitor_url": "/api/v3_0/jobs/test_schedule_id",
                "status": "ACCEPTED",
                "message": "Request has been accepted for processing.",
            },
        )

        schedule_id = await flexmeasures_client.trigger_schedule(
            asset_id=5,
            start="2023-03-26T10:00+02:00",
            duration="PT12H",
            flex_model=[{"sensor": 3, "soc-at-start": "50 kWh"}],
        )

        assert schedule_id == "test_schedule_id"
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_schedule_failed_job_raises() -> None:
    """FlexMeasures API v3.0-32+ reports a failed scheduling job with
    422 and a failure message (previously 400 UNKNOWN_SCHEDULE), which
    should surface as an error rather than being polled forever."""
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid?duration=P0DT0H45M0S"  # noqa: E501
    with aioresponses() as m:
        m.get(
            url=url,
            status=422,
            payload={
                "status": "FAILED",
                "message": "Scheduling job failed with ValueError: prices unknown",
            },
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            request_timeout=2,
            request_retry_interval=0.2,
            access_token="skip-auth",
        )

        with pytest.raises(ValueError, match="prices unknown"):
            await flexmeasures_client.get_schedule(
                sensor_id=1, schedule_id="some-uuid", duration="PT45M"
            )
    await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_trigger_schedule_202_is_not_logged_as_unexpected(caplog) -> None:
    """202 is the standard answer to a trigger since FlexMeasures 1.0.0, so it is not reported as a surprise."""
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        flexmeasures_client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/3",
            status=200,
            payload={"id": 3, "generic_asset_id": 5, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/5/schedules/trigger",
            status=202,
            payload={"job": "some-schedule-job-id"},
        )

        with caplog.at_level(logging.INFO):
            schedule_id = await flexmeasures_client.trigger_schedule(
                sensor_id=3,
                start="2023-03-03T09:00+02:00",
                duration="PT24H",
                flex_model={"soc-at-start": 50},
            )

        assert schedule_id == "some-schedule-job-id"
        assert not any(
            "instead of expected" in record.message for record in caplog.records
        )
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_schedule_unit_client_side_conversion_moves_reaction_along():
    """Client-side unit conversion scales the reaction rules by the same factor as the values."""
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid"
    with aioresponses() as m:
        m.get(
            url=url,
            status=200,
            payload={
                "values": [0.002, -0.003],
                "start": "2026-11-30T00:00:00+01:00",
                "duration": "PT30M",
                "unit": "MW",
                "reaction": [
                    {"reference": 0.0004, "curve": [[-0.0054, 0.0074], [0.002, 0]]},
                    {"reference": -0.001, "curve": [[0, -0.003]]},
                ],
            },
        )
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="skip-auth",
        )
        client.server_version = "0.31.0"
        schedule = await client.get_schedule(
            sensor_id=1, schedule_id="some-uuid", unit="kW"
        )
    await client.close()

    assert schedule["unit"] == "kW"
    assert schedule["values"] == [2.0, -3.0]
    assert schedule["reaction"] == [
        {"reference": 0.4, "curve": [[-5.4, 7.4], [2.0, 0]]},
        {"reference": -1.0, "curve": [[0, -3.0]]},
    ]


@pytest.mark.asyncio
async def test_get_schedule_without_reaction_is_unchanged():
    """A schedule served without reaction rules gains no 'reaction' key, converted or not."""
    url = "http://localhost:5000/api/v3_0/sensors/1/schedules/some-uuid"
    served = {
        "values": [0.002, -0.003],
        "start": "2026-11-30T00:00:00+01:00",
        "duration": "PT30M",
        "unit": "MW",
    }
    with aioresponses() as m:
        m.get(url=url, status=200, payload=served)
        m.get(url=url, status=200, payload=served)
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="skip-auth",
        )
        client.server_version = "0.31.0"
        as_served = await client.get_schedule(sensor_id=1, schedule_id="some-uuid")
        converted = await client.get_schedule(
            sensor_id=1, schedule_id="some-uuid", unit="kW"
        )
    await client.close()

    assert as_served == served
    assert converted == {**served, "values": [2.0, -3.0], "unit": "kW"}


# Pass-through is generic: a field this client has never heard of is sent as given, too,
# in the flex-context as well as in a flex-model item.
REACTION_FLEX_CONTEXT = {
    "consumption-price": {"sensor": 7},
    "some-future-field": {"nested": [1, "two", None]},
}
REACTION_FLEX_MODEL = {
    "soc-unit": "kWh",
    "soc-at-start": 50,
    "power-capacity": "7.4 kW",
    "react": True,
    "some-future-device-field": ["anything", 42],
}


@pytest.mark.asyncio
async def test_trigger_schedule_passes_react_opt_in_through() -> None:
    """The react opt-in on the flex-model item is sent as given, like any field the client does not know."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/3",
            status=200,
            payload={"id": 3, "generic_asset_id": 5, "name": "test-sensor"},
        )
        m.post(
            "http://localhost:5000/api/v3_0/assets/5/schedules/trigger",
            status=202,
            payload={"schedule": "test_schedule_id"},
        )
        schedule_id = await client.trigger_schedule(
            sensor_id=3,
            start="2026-11-30T00:00+01:00",
            duration="P1D",
            flex_model=REACTION_FLEX_MODEL,
            flex_context=REACTION_FLEX_CONTEXT,
        )
        assert schedule_id == "test_schedule_id"
        m.assert_called_with(
            method="POST",
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "test-token",
            },
            json={
                "start": "2026-11-30T00:00:00+01:00",
                "duration": "P1DT0H0M0S",
                "flex-model": [{**REACTION_FLEX_MODEL, "sensor": 3}],
                "flex-context": REACTION_FLEX_CONTEXT,
            },
            url="http://localhost:5000/api/v3_0/assets/5/schedules/trigger",
            params=None,
            ssl=False,
            allow_redirects=False,
        )
    await client.close()


@pytest.mark.asyncio
async def test_trigger_and_get_schedule_passes_reaction_through() -> None:
    """The flex fields reach the server untouched, and the served 'reaction' reaches the caller untouched."""
    flex_model = [
        {"sensor": 3, **REACTION_FLEX_MODEL},
        {"sensor": 9, "react": True},
    ]
    served_reaction = [
        {"reference": 0.4, "react": 1, "band": [[1.4, 7.4]]},
        {"reference": 0.4, "react": 0, "band": [[-7.4, 7.4]]},
    ]
    with aioresponses() as m:
        client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
            access_token="test-token",
            request_timeout=2,
            request_retry_interval=0.2,
        )
        client.server_version = "1.1.0"
        m.post(
            "http://localhost:5000/api/v3_0/assets/5/schedules/trigger",
            status=202,
            payload={"schedule": "test_schedule_id"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/test_schedule_id",
            status=200,
            payload={"status": "FINISHED"},
        )
        for sensor_id in (3, 9):
            m.get(
                f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/schedules/test_schedule_id?duration=P1DT0H0M0S&unit=kW",
                status=200,
                payload={
                    "values": [4.4, 0.0],
                    "start": "2026-11-30T00:00:00+01:00",
                    "duration": "P1D",
                    "unit": "kW",
                    "reaction": served_reaction,
                },
            )
        schedules = await client.trigger_and_get_schedule(
            asset_id=5,
            start="2026-11-30T00:00+01:00",
            duration="P1D",
            flex_model=flex_model,
            flex_context=REACTION_FLEX_CONTEXT,
            unit="kW",
        )
        trigger_calls = m.requests[
            ("POST", URL("http://localhost:5000/api/v3_0/assets/5/schedules/trigger"))
        ]
        assert trigger_calls[0].kwargs["json"] == {
            "start": "2026-11-30T00:00:00+01:00",
            "duration": "P1DT0H0M0S",
            "flex-model": flex_model,
            "flex-context": REACTION_FLEX_CONTEXT,
        }
    await client.close()

    assert [schedule["sensor"] for schedule in schedules] == [3, 9]
    for schedule in schedules:
        assert schedule["reaction"] == served_reaction
