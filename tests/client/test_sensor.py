from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

import pandas as pd
import pytest
from aioresponses import aioresponses

from flexmeasures_client import __version__
from flexmeasures_client.client import ContentTypeError, FlexMeasuresClient
from flexmeasures_client.constants import CLIENT_VERSION_HEADER
from flexmeasures_client.exceptions import (
    InsufficientServerVersionError,
    JobFailedError,
    JobTimeoutError,
)


@pytest.mark.asyncio
async def test_get_sensors() -> None:
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        flexmeasures_client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload=[
                {
                    "entity_address": "ea1.1000-01.required-but-unused-field:fm1.2",
                    "event_resolution": 15,
                    "generic_asset_id": 3,
                    "name": "discharging",
                    "timezone": "Europe/Amsterdam",
                    "unit": "MW",
                }
            ],
        )

        sensors = await flexmeasures_client.get_sensors(parse_json_fields=False)
        assert len(sensors) == 1
        assert (
            sensors[0]["entity_address"]
            == "ea1.1000-01.required-but-unused-field:fm1.2"
        )
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_sensors2() -> None:
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        flexmeasures_client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=9999,
            payload={"error": "9999 error test"},
        )

        with pytest.raises(
            ConnectionError, match="Error occurred while communicating with the API."
        ):
            await flexmeasures_client.get_sensors(parse_json_fields=False)
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_sensors_with_asset_id():
    """asset_id added to URI."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors?asset_id=3",
            status=200,
            payload=[{"id": 1, "name": "sensor1"}],
        )
        sensors = await client.get_sensors(asset_id=3, parse_json_fields=False)
        assert len(sensors) == 1
        await client.close()


@pytest.mark.asyncio
async def test_get_sensors_content_type_error():
    """sensors response is a dict, not list."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload={"id": 1},
        )
        with pytest.raises(ContentTypeError):
            await client.get_sensors(parse_json_fields=False)
        await client.close()


@pytest.mark.asyncio
async def test_get_sensors_default_parse_json_fields_warning():
    """default parse_json_fields=None emits FutureWarning."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload=[{"id": 1, "name": "sensor1"}],
        )
        with pytest.warns(FutureWarning, match="get_sensors"):
            sensors = await client.get_sensors()
        assert len(sensors) == 1
        await client.close()


@pytest.mark.asyncio
async def test_get_sensors_parse_json_fields_true():
    """parse JSON fields in sensors."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors",
            status=200,
            payload=[
                {
                    "id": 1,
                    "name": "sensor1",
                    "attributes": '{"key": "value"}',
                }
            ],
        )
        sensors = await client.get_sensors(parse_json_fields=True)
        assert len(sensors) == 1
        assert isinstance(sensors[0]["attributes"], dict)
        assert sensors[0]["attributes"]["key"] == "value"
        await client.close()


@pytest.mark.asyncio
async def test_get_sensor_no_parse():
    """get_sensor with parse_json_fields=False."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={
                "id": 1,
                "name": "test-sensor",
                "attributes": '{"key": "val"}',
                "unit": "MW",
            },
        )
        sensor = await client.get_sensor(sensor_id=1, parse_json_fields=False)
        assert sensor["id"] == 1
        assert isinstance(sensor["attributes"], str)
        await client.close()


@pytest.mark.asyncio
async def test_get_sensor_parse_json_fields_true():
    """parse_json_fields=True parses attributes."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={
                "id": 1,
                "name": "test-sensor",
                "attributes": '{"key": "val"}',
                "unit": "MW",
            },
        )
        sensor = await client.get_sensor(sensor_id=1, parse_json_fields=True)
        assert sensor["id"] == 1
        assert isinstance(sensor["attributes"], dict)
        assert sensor["attributes"]["key"] == "val"
        await client.close()


@pytest.mark.asyncio
async def test_get_sensor_default_warning():
    """default parse_json_fields=None emits FutureWarning."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"id": 1, "name": "test-sensor"},
        )
        with pytest.warns(FutureWarning, match="get_sensor"):
            sensor = await client.get_sensor(sensor_id=1)
        assert sensor["id"] == 1
        await client.close()


@pytest.mark.asyncio
async def test_add_sensor():
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/sensors",
            status=201,
            payload={
                "id": 35,
                "name": "test-sensor",
                "unit": "MW",
                "event_resolution": "PT15M",
                "generic_asset_id": 1,
            },
        )
        sensor = await client.add_sensor(
            name="test-sensor",
            event_resolution="PT15M",
            unit="MW",
            generic_asset_id=1,
        )
        assert sensor["id"] == 35
        assert sensor["name"] == "test-sensor"
        await client.close()


@pytest.mark.asyncio
async def test_add_sensor_with_optional_params():
    """Optional timezone and attributes."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/sensors",
            status=201,
            payload={
                "id": 36,
                "name": "test-sensor2",
                "unit": "kW",
                "event_resolution": "PT30M",
                "generic_asset_id": 2,
                "timezone": "Europe/Amsterdam",
                "attributes": '{"key": "val"}',
            },
        )
        sensor = await client.add_sensor(
            name="test-sensor2",
            event_resolution="PT30M",
            unit="kW",
            generic_asset_id=2,
            timezone="Europe/Amsterdam",
            attributes={"key": "val"},
        )
        assert sensor["id"] == 36
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 201])
async def test_add_sensor_annotation(status: int) -> None:
    """New and already-existing annotations are both successful responses."""
    with aioresponses() as responses:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        url = "http://localhost:5000/api/v3_0/sensors/42/annotations"
        responses.post(url, status=status, payload={"id": 17})

        annotation = await client.add_sensor_annotation(
            sensor_id=42,
            content="Synthetic PV conditions: Clear sky",
            start=datetime.fromisoformat("2030-01-15T00:00:00+01:00"),
            end="2030-01-16T00:00:00+01:00",
            prior=datetime.fromisoformat("2029-12-31T00:00:00+01:00"),
        )

        assert annotation == {"id": 17}
        responses.assert_called_once_with(
            url,
            method="POST",
            json={
                "content": "Synthetic PV conditions: Clear sky",
                "start": "2030-01-15T00:00:00+01:00",
                "end": "2030-01-16T00:00:00+01:00",
                "type": "label",
                "prior": "2029-12-31T00:00:00+01:00",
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
        await client.close()


@pytest.mark.asyncio
async def test_update_sensor():
    with aioresponses() as m:
        m.patch(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload={"testpayload": "test_payload"},
        )
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test",
            password="test",
        )
        flexmeasures_client.access_token = "test-token"
        await flexmeasures_client.update_sensor(
            sensor_id=1, updates={"attributes": {"key": "value"}}
        )

        m.assert_called_once_with(
            "http://localhost:5000/api/v3_0/sensors/1",
            method="PATCH",
            json={"attributes": '{"key": "value"}'},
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
async def test_update_sensor_content_type_error():
    """sensor update response is a list, not dict."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.patch(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=200,
            payload=[{"id": 1}],
        )
        with pytest.raises(ContentTypeError):
            await client.update_sensor(sensor_id=1, updates={"name": "new-name"})
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("updates", "kwargs", "expected"),
    [
        (
            {"event_resolution": "PT15M", "generic_asset_id": 24},
            {},
            {"event_resolution": "PT15M", "generic_asset_id": 24},
        ),
        (
            None,
            {"event_resolution": "PT15M", "generic_asset_id": 24},
            {"event_resolution": "PT15M", "generic_asset_id": 24},
        ),
        (
            {"attributes": {"key": "value"}},
            {
                "event_resolution": "PT15M",
                "entity_address": "ea1.2023-09.localhost:fm1.35",
            },
            {
                "attributes": '{"key": "value"}',
                "event_resolution": "PT15M",
                "entity_address": "ea1.2023-09.localhost:fm1.35",
            },
        ),
    ],
)
async def test_update_sensor_updates_and_kwargs(updates, kwargs, expected):
    """Dict updates, keyword arguments, and their combination send the same PATCH body."""
    with aioresponses() as m:
        m.patch(
            "http://localhost:5000/api/v3_0/sensors/35",
            status=200,
            payload={"id": 35},
        )
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        if updates is None:
            result = await client.update_sensor(35, parse_json_fields=False, **kwargs)
        else:
            result = await client.update_sensor(
                35, updates, parse_json_fields=False, **kwargs
            )

        assert result == {"id": 35}
        m.assert_called_once_with(
            "http://localhost:5000/api/v3_0/sensors/35",
            method="PATCH",
            json=expected,
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "test-token",
            },
            params=None,
            ssl=False,
            allow_redirects=False,
        )
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("updates", "kwargs", "error"),
    [
        (None, {}, "No fields to update"),
        ({}, {}, "No fields to update"),
        ({"event_resolution": "PT5M"}, {"event_resolution": "PT15M"}, "given both"),
    ],
)
async def test_update_sensor_refuses_ambiguous_updates(updates, kwargs, error):
    """Raises ValueError before requesting when no fields are given or a field duplicates."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        with pytest.raises(ValueError, match=error):
            await client.update_sensor(35, updates, parse_json_fields=False, **kwargs)
        assert not m.requests
        await client.close()


@pytest.mark.asyncio
async def test_delete_sensor_no_confirm():
    """confirm_first=False skips prompt."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.delete(
            "http://localhost:5000/api/v3_0/sensors/1",
            status=204,
            payload={},
        )
        await client.delete_sensor(sensor_id=1, confirm_first=False)
        await client.close()


@pytest.mark.asyncio
async def test_delete_sensor_confirm_no():
    """confirm_first default (True), user says no."""
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.access_token = "test-token"
    with patch("builtins.input", return_value="n"):
        await client.delete_sensor(sensor_id=1)
    await client.close()


@pytest.mark.asyncio
async def test_delete_sensor_annotations_preserves_sensor():
    with aioresponses() as responses:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.server_version = "1.1.1"
        url = "http://localhost:5000/api/v3_0/sensors/7/annotations"
        # Repeating a deletion after all labels are gone must remain successful.
        responses.delete(url, status=200, payload={"deleted": 2})
        responses.delete(url, status=200, payload={"deleted": 0})

        await client.delete_sensor_annotations(7, confirm_first=False)
        await client.delete_sensor_annotations(7, confirm_first=False)

        assert len(responses.requests) == 1
        calls = next(iter(responses.requests.values()))
        assert len(calls) == 2
        assert all(c.kwargs["json"] == {} for c in calls)
        await client.close()


@pytest.mark.asyncio
async def test_delete_sensor_annotations_confirmation_declined():
    client = FlexMeasuresClient(email="test@test.test", password="test")
    with (
        patch("builtins.input", return_value="n") as prompt,
        patch.object(client, "request", new_callable=AsyncMock) as request,
    ):
        await client.delete_sensor_annotations(7)
    assert "all annotations from sensor 7" in prompt.call_args.args[0]
    request.assert_not_awaited()
    await client.close()


@pytest.mark.asyncio
async def test_delete_sensor_annotations_rejects_unsupported_server():
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.access_token = "test-token"
    client.server_version = "1.0.0"
    with aioresponses() as responses:
        responses.delete(
            "http://localhost:5000/api/v3_0/sensors/7/annotations", status=404
        )
        with pytest.raises(InsufficientServerVersionError):
            await client.delete_sensor_annotations(7, confirm_first=False)
    await client.close()


@pytest.mark.asyncio
async def test_delete_sensor_data_preserves_sensor():
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.server_version = "0.33.0"
        m.delete(
            "http://localhost:5000/api/v3_0/sensors/7/data",
            status=204,
            payload={},
        )

        await client.delete_sensor_data(sensor_id=7, confirm_first=False)

        m.assert_called_once_with(
            "http://localhost:5000/api/v3_0/sensors/7/data",
            method="DELETE",
            json={},
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "test-token",
            },
            params=None,
            ssl=False,
            allow_redirects=False,
        )
        await client.close()


@pytest.mark.asyncio
async def test_delete_sensor_data_confirmation_declined():
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.access_token = "test-token"
    with (
        patch("builtins.input", return_value="n") as prompt,
        patch.object(client, "request", new_callable=AsyncMock) as request,
    ):
        await client.delete_sensor_data(sensor_id=7)
    prompt.assert_called_once_with("Permanently delete all data from sensor 7? [y/N] ")
    request.assert_not_awaited()
    await client.close()


@pytest.mark.asyncio
async def test_delete_filtered_sensor_data_confirmation_is_scoped():
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.access_token = "test-token"
    with (
        patch("builtins.input", return_value="n") as prompt,
        patch.object(client, "request", new_callable=AsyncMock) as request,
    ):
        await client.delete_sensor_data(sensor_id=7, source=3)
    prompt.assert_called_once_with(
        "Permanently delete matching data from sensor 7? [y/N] "
    )
    request.assert_not_awaited()
    await client.close()


@pytest.mark.asyncio
async def test_delete_sensor_data_with_filters():
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.server_version = "0.33.0"
        m.delete(
            "http://localhost:5000/api/v3_0/sensors/7/data",
            status=204,
            payload={},
        )

        await client.delete_sensor_data(
            sensor_id=7,
            confirm_first=False,
            source=3,
            start="2030-01-01T00:00:00+00:00",
            until="2030-01-02T00:00:00+00:00",
        )

        m.assert_called_once_with(
            "http://localhost:5000/api/v3_0/sensors/7/data",
            method="DELETE",
            json={
                "source": 3,
                "start": "2030-01-01T00:00:00+00:00",
                "until": "2030-01-02T00:00:00+00:00",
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
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data() -> None:
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        flexmeasures_client.access_token = "test-token"

        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=200,
            payload={"test": "test"},
        )

        start = "2023-03-26T10:00+02:00"
        duration = "PT6H"
        values = "test"
        unit = "test"

        response, status = await flexmeasures_client.post_sensor_data(
            sensor_id=sensor_id,
            start=start,
            duration=duration,
            values=values,
            unit=unit,
        )
        assert response == {"test": "test"}
        assert status == 200
        m.assert_called_once_with(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            method="POST",
            headers={
                "Content-Type": "application/json",
                CLIENT_VERSION_HEADER: __version__,
                "Authorization": "test-token",
            },
            json={
                "start": "2023-03-26T10:00:00+02:00",
                "duration": "P0DT6H0M0S",
                "values": "test",
                "unit": "test",
            },
            params=None,
            ssl=False,
            allow_redirects=False,
        )
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_json_accepted_returns_ingestion_job() -> None:
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/sensors/5/data",
            status=202,
            payload={
                "job": "ingestion-job-id",
                "status": "ACCEPTED",
            },
        )
        # The post waits for the job it is told about, so that job has to answer.
        m.get(
            "http://localhost:5000/api/v3_0/jobs/ingestion-job-id",
            status=200,
            payload={"status": "FINISHED", "message": "ok", "result": None},
        )

        response, status = await client.post_sensor_data(
            sensor_id=5,
            start="2023-03-26T10:00+02:00",
            duration="PT1H",
            values=[1.0],
            unit="kW",
        )

        assert response["job"] == "ingestion-job-id"
        assert status == 202
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_no_params():
    """No json params and no file_path raises ValueError."""
    client = FlexMeasuresClient(email="test@test.test", password="test")
    with pytest.raises(
        ValueError,
        match="Either provide JSON data parameters \\(start, duration, values\\) or a file_path parameter, but not neither\\.",
    ):
        await client.post_sensor_data(sensor_id=1)
    await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_both_params():
    """Both json params AND file_path raises ValueError."""
    client = FlexMeasuresClient(email="test@test.test", password="test")
    with pytest.raises(
        ValueError,
        match="Either provide JSON data parameters \\(start, duration, values\\) or a file_path parameter, but not both\\.",
    ):
        await client.post_sensor_data(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            values=[1.0],
            unit="MW",
            file_path="/tmp/test.csv",
        )
    await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_partial_params():
    """has_json_params but some are None raises ValueError."""
    client = FlexMeasuresClient(email="test@test.test", password="test")
    with pytest.raises(ValueError, match="all parameters .* must be provided"):
        await client.post_sensor_data(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
        )
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"unit": "MW"},
        {"prior": "2023-01-01T00:00+00:00"},
        {"unit": "MW", "prior": "2023-01-01T00:00+00:00"},
    ],
)
async def test_post_sensor_data_only_unit_or_prior(kwargs):
    """A lone unit/prior points at the missing params, not at "you passed nothing".

    Neither counts towards has_json_params, but reporting that neither mode was
    chosen is misleading when the caller clearly attempted a JSON upload.
    """
    client = FlexMeasuresClient(email="test@test.test", password="test")
    with pytest.raises(ValueError, match="all parameters .* must be provided"):
        await client.post_sensor_data(sensor_id=1, **kwargs)
    await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_with_file():
    """file_path provided triggers file upload endpoint and accepts a unit."""
    csv_path = "/tmp/test_sensor_data.csv"
    with open(csv_path, "w") as f:
        f.write("datetime,value\n2023-01-01T00:00+00:00,1.0\n")

    try:
        with aioresponses() as m:
            client = FlexMeasuresClient(email="test@test.test", password="test")
            client.access_token = "test-token"
            client.server_version = "0.30.0"
            m.post(
                "http://localhost:5000/api/v3_0/sensors/1/data/upload",
                status=200,
                payload={"message": "Upload successful"},
            )
            response_data, status = await client.post_sensor_data(
                sensor_id=1,
                file_path=csv_path,
                unit="kW",
            )
            assert status == 200
            request = next(iter(m.requests.values()))[0]
            form_data = request.kwargs["data"]
            fields = {field[0]["name"]: field[2] for field in form_data._fields}
            assert fields["unit"] == "kW"
            await client.close()
    finally:
        os.unlink(csv_path)


@pytest.mark.asyncio
async def test_post_sensor_data_file_unit_requires_server_0_30():
    """Servers before v0.30.0 silently ignore the unit, so refuse to upload at all.

    Such a server would answer 200 while storing the values unconverted, as if they
    were already in the sensor's unit.
    """
    csv_path = "/tmp/test_sensor_data_old_server.csv"
    with open(csv_path, "w") as f:
        f.write("datetime,value\n2023-01-01T00:00+00:00,1.0\n")

    try:
        with aioresponses() as m:
            client = FlexMeasuresClient(email="test@test.test", password="test")
            client.access_token = "test-token"
            client.server_version = "0.29.0"
            with pytest.raises(
                InsufficientServerVersionError,
                match="requires a FlexMeasures server of 0.30.0 or above",
            ):
                await client.post_sensor_data(
                    sensor_id=1,
                    file_path=csv_path,
                    unit="kW",
                )
            # The upload must not have been attempted.
            assert m.requests == {}
            await client.close()
    finally:
        os.unlink(csv_path)


@pytest.mark.asyncio
async def test_post_sensor_data_file_without_unit_works_on_old_server():
    """The version guard only applies when a unit is passed."""
    csv_path = "/tmp/test_sensor_data_old_server_no_unit.csv"
    with open(csv_path, "w") as f:
        f.write("datetime,value\n2023-01-01T00:00+00:00,1.0\n")

    try:
        with aioresponses() as m:
            client = FlexMeasuresClient(email="test@test.test", password="test")
            client.access_token = "test-token"
            client.server_version = "0.28.0"
            m.post(
                "http://localhost:5000/api/v3_0/sensors/1/data/upload",
                status=200,
                payload={"message": "Upload successful"},
            )
            _response_data, status = await client.post_sensor_data(
                sensor_id=1,
                file_path=csv_path,
            )
            assert status == 200
            request = next(iter(m.requests.values()))[0]
            fields = {
                field[0]["name"]: field[2] for field in request.kwargs["data"]._fields
            }
            assert "unit" not in fields
            await client.close()
    finally:
        os.unlink(csv_path)


@pytest.mark.asyncio
async def test_post_sensor_data_file_unit_when_server_version_unknown():
    """A server that reports no version can't be shown to support the unit field.

    Refusing is the safe reading: a server that does not honour the unit records
    the file's values unconverted while still answering 200.
    """
    csv_path = "/tmp/test_sensor_data_unknown_version.csv"
    with open(csv_path, "w") as f:
        f.write("datetime,value\n2023-01-01T00:00+00:00,1.0\n")

    try:
        with aioresponses() as m:
            m.get(
                "http://localhost:5000/api/",
                status=200,
                payload={"versions": ["v3_0"]},  # no flexmeasures_version key
                repeat=True,
            )
            client = FlexMeasuresClient(
                email="test@test.test", password="test", access_token="skip-auth"
            )
            assert client.server_version is None
            with pytest.raises(
                InsufficientServerVersionError,
                match="requires a FlexMeasures server of 0.30.0 or above",
            ):
                await client.post_sensor_data(
                    sensor_id=1,
                    file_path=csv_path,
                    unit="kW",
                )
            assert [key for key in m.requests if key[0] == "POST"] == []
            await client.close()
    finally:
        os.unlink(csv_path)


@pytest.mark.asyncio
async def test_post_sensor_data_file_unit_allowed_on_dev_build():
    """A 0.30.0 pre-release already exposes the unit field, so don't reject it."""
    csv_path = "/tmp/test_sensor_data_dev_server.csv"
    with open(csv_path, "w") as f:
        f.write("datetime,value\n2023-01-01T00:00+00:00,1.0\n")

    try:
        with aioresponses() as m:
            client = FlexMeasuresClient(email="test@test.test", password="test")
            client.access_token = "test-token"
            client.server_version = "0.30.0.dev5"
            m.post(
                "http://localhost:5000/api/v3_0/sensors/1/data/upload",
                status=200,
                payload={"message": "Upload successful"},
            )
            _response_data, status = await client.post_sensor_data(
                sensor_id=1,
                file_path=csv_path,
                unit="kW",
            )
            assert status == 200
            await client.close()
    finally:
        os.unlink(csv_path)


@pytest.mark.asyncio
async def test_post_sensor_data_with_file_accepted():
    """202 Accepted (asynchronous processing) is treated as success, not an error."""
    csv_path = "/tmp/test_sensor_data_accepted.csv"
    with open(csv_path, "w") as f:
        f.write("datetime,value\n2023-01-01T00:00+00:00,1.0\n")

    try:
        with aioresponses() as m:
            client = FlexMeasuresClient(email="test@test.test", password="test")
            client.access_token = "test-token"
            m.post(
                "http://localhost:5000/api/v3_0/sensors/1/data/upload",
                status=202,
                payload={
                    "job_id": "test-job-id",
                    "message": "Sensor data has been accepted for processing.",
                    "status": "ACCEPTED",
                },
            )
            # This one answers with the older "job_id" spelling, which is read too.
            m.get(
                "http://localhost:5000/api/v3_0/jobs/test-job-id",
                status=200,
                payload={"status": "FINISHED", "message": "ok", "result": None},
            )
            response_data, status = await client.post_sensor_data(
                sensor_id=1,
                file_path=csv_path,
            )
            assert status == 202
            await client.close()
    finally:
        os.unlink(csv_path)


@pytest.mark.asyncio
async def test_post_sensor_data_json_with_prior():
    """prior parameter is included in payload."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/sensors/1/data",
            status=200,
            payload={"test": "ok"},
        )
        await client.post_sensor_data(
            sensor_id=1,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            values=[1.0, 2.0],
            unit="MW",
            prior="2023-01-01T00:00+00:00",
        )
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_file_not_found():
    """FileNotFoundError raised when file does not exist."""
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.access_token = "test-token"
    with pytest.raises(FileNotFoundError, match="File not found"):
        await client.post_sensor_data(
            sensor_id=1,
            file_path="/tmp/nonexistent_file_xyz123.csv",
        )
    await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_file_non_200():
    """File upload returns non-200 status raises ValueError."""
    csv_path = "/tmp/test_sensor_data_error.csv"
    with open(csv_path, "w") as f:
        f.write("datetime,value\n2023-01-01T00:00+00:00,1.0\n")

    try:
        with aioresponses() as m:
            client = FlexMeasuresClient(email="test@test.test", password="test")
            client.access_token = "test-token"
            m.post(
                "http://localhost:5000/api/v3_0/sensors/1/data/upload",
                status=400,
                payload={"error": "bad request"},
            )
            with pytest.raises(ValueError, match="Request failed with status code 400"):
                await client.post_sensor_data(
                    sensor_id=1,
                    file_path=csv_path,
                )
            await client.close()
    finally:
        os.unlink(csv_path)


@pytest.mark.asyncio
async def test_post_measurements_deprecated():
    """post_measurements emits DeprecationWarning."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/sensors/1/data",
            status=200,
            payload={"ok": True},
        )
        with pytest.warns(DeprecationWarning, match="post_measurements.*deprecated"):
            await client.post_measurements(
                sensor_id=1,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )
        await client.close()


@pytest.mark.asyncio
async def test_get_sensor_data() -> None:
    with aioresponses() as m:
        flexmeasures_client = FlexMeasuresClient(
            email="test@test.test", password="test"
        )
        flexmeasures_client.access_token = "test-token"

        sensor_id = 2
        m.get(
            re.compile(rf"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data\?.*"),
            status=200,
            payload={
                "duration": "PT45M",
                "message": "Request has been processed.",
                "resolution": "PT15M",
                "start": "2023-06-01T10:00:00+02:00",
                "status": "PROCESSED",
                "unit": "MW",
                "values": [8.5, 8.5, 8.5],
            },
        )

        start = "2023-06-01T10:00:00+02:00"
        duration = "PT45M"
        unit = "MW"
        resolution = "PT15M"

        sensor_data = await flexmeasures_client.get_sensor_data(
            sensor_id=sensor_id,
            start=start,
            duration=duration,
            unit=unit,
            resolution=resolution,
        )
        assert sensor_data["values"] == [8.5, 8.5, 8.5]

        # Check the requested query params. Durations are compared as
        # timedeltas, because pandas renders "PT45M" as "P0DT0H45M0S" on
        # some versions, and both are valid ISO 8601. The start param is
        # unquoted first, because yarl versions differ in requote behavior.
        ((request_key, _),) = m.requests.items()
        query = request_key[1].query
        assert pd.Timedelta(query["duration"]) == pd.Timedelta(duration)
        assert pd.Timedelta(query["resolution"]) == pd.Timedelta(resolution)
        assert unquote(query["start"]) == start
        assert query["unit"] == unit
        await flexmeasures_client.close()


@pytest.mark.asyncio
async def test_get_sensor_data_content_type_error():
    """sensor data response is a list, not dict."""
    import re as _re

    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.get(
            _re.compile(r".*sensors/1/data.*"),
            status=200,
            payload=[1, 2, 3],
        )
        with pytest.raises(ContentTypeError):
            await client.get_sensor_data(
                sensor_id=1,
                start="2023-01-01T00:00:00+00:00",
                duration="PT45M",
                unit="MW",
                resolution="PT15M",
            )
        await client.close()


# --- Waiting for asynchronous ingestion ---


@pytest.mark.asyncio
async def test_post_sensor_data_await_ingestion_finished():
    """A post accepted for a job that finishes returns normally, once that job has."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={
                "status": "ACCEPTED",
                "message": "Sensor data has been accepted for processing.",
                "job_monitor_url": "http://localhost:5000/api/v3_0/jobs/job-1",
                "job": "job-1",
            },
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-1",
            status=200,
            payload={
                "status": "FINISHED",
                "message": "Sensor data ingestion job has finished.",
                "result": None,
            },
        )

        response, status = await client.post_sensor_data(
            sensor_id=sensor_id,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            values=[1.0],
            unit="MW",
        )

        assert status == 202
        # The job really was polled, and not merely offered for polling.
        assert any(
            method == "GET" and url.path == "/api/v3_0/jobs/job-1"
            for method, url in m.requests
        )
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_await_ingestion_failed():
    """A post accepted for a job that fails raises, rather than reporting success."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={
                "status": "ACCEPTED",
                "message": "Sensor data has been accepted for processing.",
                "job_monitor_url": "http://localhost:5000/api/v3_0/jobs/job-2",
                "job": "job-2",
            },
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-2",
            status=200,
            payload={
                "status": "FAILED",
                "message": "Sensor data ingestion job failed with ValueError: boom",
                "result": None,
            },
        )

        with pytest.raises(JobFailedError, match="job-2"):
            await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_await_ingestion_timeout(caplog):
    """A job still pending when the timeout is reached is logged as an error, and the post returns."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        # Wait briefly, rather than out the default timeout.
        client.ingestion_polling_timeout = 0.05
        client.ingestion_polling_interval = 0.01
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={
                "status": "ACCEPTED",
                "message": "Sensor data has been accepted for processing.",
                "job_monitor_url": "http://localhost:5000/api/v3_0/jobs/job-3",
                "job": "job-3",
            },
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-3",
            status=200,
            payload={
                "status": "QUEUED",
                "message": "Sensor data ingestion job waiting to be processed.",
                "result": None,
            },
            repeat=True,
        )

        with caplog.at_level(logging.ERROR):
            response, status = await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )

        assert status == 202
        assert any("unconfirmed" in record.message for record in caplog.records)
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_confirm_ingestion_raises_on_timeout(caplog):
    """A caller that remembers having recorded the data is told it may not have been, instead of carrying on."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.ingestion_polling_timeout = 0.05
        client.ingestion_polling_interval = 0.01
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={"status": "ACCEPTED", "job": "job-4"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-4",
            status=200,
            payload={"status": "QUEUED", "message": "waiting", "result": None},
            repeat=True,
        )

        with pytest.raises(JobTimeoutError):
            await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
                confirm_ingestion=True,
            )
        assert any("unconfirmed" in record.message for record in caplog.records)
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_confirm_ingestion_raises_where_the_job_cannot_be_looked_up():
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.request_retry_interval = 0.01
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={"status": "ACCEPTED", "job": "job-5"},
        )
        m.get("http://localhost:5000/api/v3_0/jobs/job-5", status=404, repeat=True)

        with pytest.raises((ConnectionError, ValueError)):
            await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
                confirm_ingestion=True,
            )
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_synchronous_response_is_not_polled():
    """A synchronous 200 OK answer names no job, so nothing is polled."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=200,
            # Naming a job all the same, so that only the status keeps it from being polled.
            payload={"status": "PROCESSED", "message": "ok", "job": "job-9"},
        )

        response, status = await client.post_sensor_data(
            sensor_id=sensor_id,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            values=[1.0],
            unit="MW",
        )

        assert status == 200
        assert not any(method == "GET" for method, _ in m.requests), "nothing is polled"
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_await_ingestion_false_is_not_polled():
    """Opting out returns as soon as the data is accepted, without waiting for the job."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={
                "status": "ACCEPTED",
                "message": "Sensor data has been accepted for processing.",
                "job_monitor_url": "http://localhost:5000/api/v3_0/jobs/job-4",
                "job": "job-4",
            },
        )
        # An unregistered job endpoint would not fail the test by itself:
        # the poll's ConnectionError is swallowed by the ingestion wait, so the requests are checked instead.

        response, status = await client.post_sensor_data(
            sensor_id=sensor_id,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            values=[1.0],
            unit="MW",
            await_ingestion=False,
        )

        assert status == 202
        assert not any(method == "GET" for method, _ in m.requests), "nothing is polled"
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_await_ingestion_polls_on_the_ingestion_profile():
    """Ingestion is polled on the ingestion_polling_* settings, not on the slower job_polling_* ones."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.ingestion_polling_interval = 0.25
        client.ingestion_polling_max_interval = 1.5
        client.ingestion_polling_timeout = 30.0
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={"status": "ACCEPTED", "job": "job-5"},
        )

        with patch.object(
            client, "wait_for_job", AsyncMock(return_value={"status": "FINISHED"})
        ) as wait_for_job:
            await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )

        wait_for_job.assert_awaited_once_with(
            "job-5",
            timeout=30.0,
            polling_interval=0.25,
            max_polling_interval=1.5,
        )
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_await_ingestion_job_lookup_fails(caplog):
    """A job that cannot be looked up is logged as an error, and the post returns: the data was accepted."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={"status": "ACCEPTED", "job": "job-6"},
        )
        # The job record is gone, or something in front of the server answers for it.
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-6",
            status=404,
            payload={"message": "Job not found."},
            repeat=True,
        )

        with caplog.at_level(logging.ERROR):
            response, status = await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )

        assert status == 202
        assert any(
            "looking that job up failed" in record.message for record in caplog.records
        )
        await client.close()


@pytest.mark.asyncio
async def test_post_measurements_awaits_ingestion_and_can_opt_out():
    """The deprecated alias waits like post_sensor_data, and takes the same opt-out."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={"status": "ACCEPTED", "job": "job-7"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-7",
            status=200,
            payload={"status": "FINISHED", "message": "ok", "result": None},
        )

        with pytest.warns(DeprecationWarning):
            await client.post_measurements(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )

        assert any(
            method == "GET" and url.path == "/api/v3_0/jobs/job-7"
            for method, url in m.requests
        )

        # And opting out skips the poll: no job endpoint is registered for this one.
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={"status": "ACCEPTED", "job": "job-8"},
        )
        with pytest.warns(DeprecationWarning):
            await client.post_measurements(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
                await_ingestion=False,
            )
        assert not any(
            method == "GET" and url.path == "/api/v3_0/jobs/job-8"
            for method, url in m.requests
        ), "the opt-out is passed on"
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_awaits_a_job_named_the_way_0_33_named_it():
    """FlexMeasures 0.33.0 named the job ``job_id``, before 1.0.0 settled on ``job``."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        m.post(
            "http://localhost:5000/api/v3_0/sensors/5/data",
            status=202,
            payload={"status": "ACCEPTED", "job_id": "job-10"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-10",
            status=200,
            payload={"status": "FINISHED", "message": "ok", "result": None},
        )

        await client.post_sensor_data(
            sensor_id=5,
            start="2023-01-01T00:00+00:00",
            duration="PT1H",
            values=[1.0],
            unit="MW",
        )

        assert any(
            method == "GET" and url.path == "/api/v3_0/jobs/job-10"
            for method, url in m.requests
        )
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("await_ingestion", [True, False])
async def test_a_file_upload_awaits_its_ingestion_unless_told_not_to(
    await_ingestion, tmp_path
):
    csv_path = tmp_path / "data.csv"
    csv_path.write_text("datetime,value\n2023-01-01T00:00+00:00,1.0\n")
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        client.server_version = "1.1.0"
        m.post(
            "http://localhost:5000/api/v3_0/sensors/1/data/upload",
            status=202,
            payload={"status": "ACCEPTED", "job": "job-11"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-11",
            status=200,
            payload={"status": "FINISHED", "message": "ok", "result": None},
        )

        await client.post_sensor_data(
            sensor_id=1,
            file_path=str(csv_path),
            unit="kW",
            await_ingestion=await_ingestion,
        )

        polled = any(
            method == "GET" and url.path == "/api/v3_0/jobs/job-11"
            for method, url in m.requests
        )
        assert polled is await_ingestion
        await client.close()


def test_ingestion_polling_settings_are_keyword_only():
    """Adding them must not shift the positional order of the arguments after them."""
    import inspect

    parameters = inspect.signature(FlexMeasuresClient).parameters
    for name in (
        "ingestion_polling_interval",
        "ingestion_polling_max_interval",
        "ingestion_polling_timeout",
    ):
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY


@pytest.mark.asyncio
async def test_post_sensor_data_202_is_not_logged_as_unexpected(caplog):
    """202 is an ordinary answer to a sensor-data post, so it is not reported as a surprise."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={"status": "ACCEPTED", "job": "job-9"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-9",
            status=200,
            payload={"status": "FINISHED", "message": "ok", "result": None},
        )

        with caplog.at_level(logging.INFO):
            await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )

        assert not any(
            "instead of expected" in record.message for record in caplog.records
        )
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_log_says_accepted_not_sent_on_202(caplog):
    """A 202 means the data was accepted, not that it landed, and the log says so."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={"status": "ACCEPTED", "job": "job-10"},
        )
        m.get(
            "http://localhost:5000/api/v3_0/jobs/job-10",
            status=200,
            payload={"status": "FINISHED", "message": "ok", "result": None},
        )

        with caplog.at_level(logging.INFO):
            await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )

        messages = [record.message for record in caplog.records]
        assert any(
            "accepted via JSON for ingestion as job job-10" in m for m in messages
        )
        assert not any("sent successfully" in m for m in messages)
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_log_still_says_sent_on_200(caplog):
    """A synchronous 200 did land the data, so that log is unchanged."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=200,
            payload={"status": "PROCESSED", "message": "ok"},
        )

        with caplog.at_level(logging.INFO):
            await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )

        assert any("sent successfully" in r.message for r in caplog.records)
        await client.close()


@pytest.mark.asyncio
async def test_post_sensor_data_202_without_a_job_is_still_only_accepted(caplog):
    """A 202 that names no job means the data was accepted, so the log must not claim it landed."""
    with aioresponses() as m:
        client = FlexMeasuresClient(email="test@test.test", password="test")
        client.access_token = "test-token"
        sensor_id = 5
        m.post(
            f"http://localhost:5000/api/v3_0/sensors/{sensor_id}/data",
            status=202,
            payload={"status": "ACCEPTED", "message": "accepted, no job named"},
        )
        # No job endpoint is registered: there is no job to wait for, and a poll would raise here.

        with caplog.at_level(logging.INFO):
            response, status = await client.post_sensor_data(
                sensor_id=sensor_id,
                start="2023-01-01T00:00+00:00",
                duration="PT1H",
                values=[1.0],
                unit="MW",
            )

        assert status == 202
        messages = [record.message for record in caplog.records]
        assert any("accepted via JSON for ingestion" in m for m in messages)
        assert not any("sent successfully" in m for m in messages)
        await client.close()
