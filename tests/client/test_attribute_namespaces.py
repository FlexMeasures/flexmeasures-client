"""Tests for keeping a client's attributes under a namespace, with If-Match where the server sends an ETag."""

from __future__ import annotations

import json

import pytest
from aioresponses import aioresponses
from yarl import URL

from flexmeasures_client.client import ContentTypeError, FlexMeasuresClient
from flexmeasures_client.exceptions import ConcurrentUpdateError

ASSET_URL = "http://localhost:5000/api/v3_0/assets/1"
SENSOR_URL = "http://localhost:5000/api/v3_0/sensors/2"


def make_client(server_version: str = "1.2.0") -> FlexMeasuresClient:
    """A client of a server of this version: before 1.3.0, the helpers read and write the whole attributes."""
    client = FlexMeasuresClient(email="test@test.test", password="test")
    client.access_token = "test-token"
    client.server_version = server_version
    return client


def entity(attributes: dict, entity_id: int = 1) -> dict:
    """An asset or sensor as the server serves it, with its attributes as a JSON string."""
    return {"id": entity_id, "name": "test", "attributes": json.dumps(attributes)}


def patches(m: aioresponses, url: str) -> list:
    """The PATCH requests sent to a URL, in order."""
    return m.requests.get(("PATCH", URL(url)), [])


def patched_attributes(call) -> dict:
    return json.loads(call.kwargs["json"]["attributes"])


@pytest.mark.asyncio
async def test_get_asset_attribute_namespace():
    with aioresponses() as m:
        client = make_client()
        m.get(
            ASSET_URL,
            status=200,
            payload=entity({"s2": {"resource-id": "abc"}, "other": 1}),
        )
        assert await client.get_asset_attribute_namespace(1, "s2") == {
            "resource-id": "abc"
        }
        await client.close()


@pytest.mark.asyncio
async def test_get_attribute_namespace_absent_is_empty():
    with aioresponses() as m:
        client = make_client()
        m.get(SENSOR_URL, status=200, payload=entity({"other": 1}, 2))
        assert await client.get_sensor_attribute_namespace(2, "s2") == {}
        await client.close()


@pytest.mark.asyncio
async def test_get_attribute_namespace_not_a_dict():
    with aioresponses() as m:
        client = make_client()
        m.get(ASSET_URL, status=200, payload=entity({"s2": "oops"}))
        with pytest.raises(ContentTypeError):
            await client.get_asset_attribute_namespace(1, "s2")
        await client.close()


@pytest.mark.asyncio
async def test_update_replaces_only_own_namespace_and_keeps_others_from_fresh_read():
    """Another client's key, written after the caller last looked, survives the update."""
    with aioresponses() as m:
        client = make_client()
        m.get(
            ASSET_URL,
            status=200,
            payload=entity(
                {
                    "s2": {"old": True},
                    "custom-scheduler": "x",
                    "other-client": {"added": "meanwhile"},
                }
            ),
        )
        m.patch(ASSET_URL, status=200, payload=entity({"s2": {"new": 1}}))
        updated = await client.update_asset_attribute_namespace(1, "s2", {"new": 1})
        [call] = patches(m, ASSET_URL)
        assert patched_attributes(call) == {
            "s2": {"new": 1},
            "custom-scheduler": "x",
            "other-client": {"added": "meanwhile"},
        }
        assert updated == {"new": 1}
        await client.close()


@pytest.mark.asyncio
async def test_update_sends_if_match_with_the_etag():
    with aioresponses() as m:
        client = make_client()
        m.get(
            SENSOR_URL,
            status=200,
            payload=entity({"other": 1}, 2),
            headers={"ETag": '"3f2a"'},
        )
        m.patch(SENSOR_URL, status=200, payload=entity({}, 2))
        await client.update_sensor_attribute_namespace(2, "s2", {"a": 1})
        [call] = patches(m, SENSOR_URL)
        assert call.kwargs["headers"]["If-Match"] == '"3f2a"'
        assert patched_attributes(call) == {"other": 1, "s2": {"a": 1}}
        await client.close()


@pytest.mark.asyncio
async def test_update_without_etag_sends_no_if_match():
    """An older server sends no ETag, and gets a plain PATCH, as before."""
    with aioresponses() as m:
        client = make_client()
        m.get(ASSET_URL, status=200, payload=entity({}))
        m.patch(ASSET_URL, status=200, payload=entity({}))
        await client.update_asset_attribute_namespace(1, "s2", {"a": 1})
        [call] = patches(m, ASSET_URL)
        assert "If-Match" not in call.kwargs["headers"]
        await client.close()


@pytest.mark.asyncio
async def test_update_retries_after_412_with_a_fresh_read():
    with aioresponses() as m:
        client = make_client()
        m.get(ASSET_URL, status=200, payload=entity({"x": 1}), headers={"ETag": '"v1"'})
        m.patch(ASSET_URL, status=412, payload={"message": "Precondition Failed"})
        m.get(
            ASSET_URL,
            status=200,
            payload=entity({"x": 1, "y": 2}),
            headers={"ETag": '"v2"'},
        )
        m.patch(ASSET_URL, status=200, payload=entity({}))
        await client.update_asset_attribute_namespace(1, "s2", {"a": 1})
        first, second = patches(m, ASSET_URL)
        assert first.kwargs["headers"]["If-Match"] == '"v1"'
        assert second.kwargs["headers"]["If-Match"] == '"v2"'
        # The retry carries what the other client wrote in between.
        assert patched_attributes(second) == {"x": 1, "y": 2, "s2": {"a": 1}}
        await client.close()


@pytest.mark.asyncio
async def test_update_gives_up_after_max_attempts():
    with aioresponses() as m:
        client = make_client()
        for version in range(3):
            m.get(
                ASSET_URL,
                status=200,
                payload=entity({}),
                headers={"ETag": f'"v{version}"'},
            )
            m.patch(ASSET_URL, status=412, payload={"message": "Precondition Failed"})
        with pytest.raises(ConcurrentUpdateError, match="3 attempts"):
            await client.update_asset_attribute_namespace(1, "s2", {"a": 1})
        assert len(patches(m, ASSET_URL)) == 3
        await client.close()


@pytest.mark.asyncio
async def test_update_sends_a_weak_etag_back_as_a_strong_one():
    """A proxy that compresses the response (nginx with gzip) marks the ETag weak; If-Match compares strongly, so the weak mark is dropped."""
    with aioresponses() as m:
        client = make_client()
        m.get(
            ASSET_URL,
            status=200,
            payload=entity({"other": 1}),
            headers={"ETag": 'W/"v1"'},
        )
        m.patch(ASSET_URL, status=200, payload=entity({"other": 1, "s2": {"a": 1}}))
        await client.update_asset_attribute_namespace(1, "s2", {"a": 1})
        (call,) = patches(m, ASSET_URL)
        assert call.kwargs["headers"]["If-Match"] == '"v1"'
        await client.close()


@pytest.mark.asyncio
async def test_update_refuses_unreadable_attributes():
    """Attributes that are not valid JSON are not overwritten by the namespace alone."""
    with aioresponses() as m:
        client = make_client()
        m.get(
            ASSET_URL,
            status=200,
            payload={"id": 1, "attributes": "not-valid-json{"},
        )
        with pytest.raises(ContentTypeError):
            await client.update_asset_attribute_namespace(1, "s2", {"a": 1})
        assert patches(m, ASSET_URL) == []
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace, values", [("", {}), ("s2", "not-a-dict")])
async def test_update_refuses_bad_arguments(namespace, values):
    client = make_client()
    with pytest.raises(ValueError):
        await client.update_asset_attribute_namespace(1, namespace, values)
    await client.close()


@pytest.mark.asyncio
async def test_request_sends_extra_headers_and_request_with_headers_returns_them():
    with aioresponses() as m:
        client = make_client()
        m.get(ASSET_URL, status=200, payload={"id": 1}, headers={"ETag": '"e"'})
        m.get(ASSET_URL, status=200, payload={"id": 1})
        body, status, headers = await client.request_with_headers(
            "assets/1", method="GET", extra_headers={"X-Test": "1"}
        )
        assert (body, status, headers["etag"]) == ({"id": 1}, 200, '"e"')
        # request() keeps returning the body and status only.
        assert await client.request("assets/1", method="GET") == ({"id": 1}, 200)
        first, second = m.requests[("GET", URL(ASSET_URL))]
        assert first.kwargs["headers"]["X-Test"] == "1"
        assert first.kwargs["headers"]["Authorization"] == "test-token"
        assert "X-Test" not in second.kwargs["headers"]
        await client.close()


# From FlexMeasures 1.3 on, the helpers read and write one namespace with ?namespace=, with an ETag of that namespace alone.

ASSET_S2_URL = f"{ASSET_URL}?namespace=s2"
SENSOR_S2_URL = f"{SENSOR_URL}?namespace=s2"


@pytest.mark.asyncio
async def test_get_namespace_reads_only_the_namespace():
    with aioresponses() as m:
        client = make_client("1.3.0")
        m.get(ASSET_S2_URL, status=200, payload={"resource-id": "abc"})
        assert await client.get_asset_attribute_namespace(1, "s2") == {
            "resource-id": "abc"
        }
        assert ("GET", URL(ASSET_URL)) not in m.requests
        await client.close()


@pytest.mark.asyncio
async def test_update_namespace_sends_only_the_namespace_with_if_match():
    with aioresponses() as m:
        client = make_client("1.3.0")
        m.get(SENSOR_S2_URL, status=200, payload={"a": 0}, headers={"ETag": '"n1"'})
        m.patch(SENSOR_S2_URL, status=200, payload={"a": 1}, headers={"ETag": '"n2"'})
        updated = await client.update_sensor_attribute_namespace(2, "s2", {"a": 1})
        assert updated == {"a": 1}
        [call] = patches(m, SENSOR_S2_URL)
        assert call.kwargs["json"] == {"a": 1}
        assert call.kwargs["headers"]["If-Match"] == '"n1"'
        # Nothing but the namespace is read or written: the server keeps the other attributes.
        assert ("GET", URL(SENSOR_URL)) not in m.requests
        assert patches(m, SENSOR_URL) == []
        await client.close()


@pytest.mark.asyncio
async def test_update_namespace_retries_after_412_with_a_fresh_etag():
    with aioresponses() as m:
        client = make_client("1.3.0")
        m.get(ASSET_S2_URL, status=200, payload={}, headers={"ETag": '"n1"'})
        m.patch(ASSET_S2_URL, status=412, payload={"message": "Precondition Failed"})
        m.get(ASSET_S2_URL, status=200, payload={"b": 2}, headers={"ETag": 'W/"n2"'})
        m.patch(ASSET_S2_URL, status=200, payload={"a": 1})
        assert await client.update_asset_attribute_namespace(1, "s2", {"a": 1}) == {
            "a": 1
        }
        first, second = patches(m, ASSET_S2_URL)
        assert first.kwargs["headers"]["If-Match"] == '"n1"'
        assert second.kwargs["headers"]["If-Match"] == '"n2"'
        assert second.kwargs["json"] == {"a": 1}
        await client.close()


@pytest.mark.asyncio
async def test_update_namespace_gives_up_after_max_attempts():
    with aioresponses() as m:
        client = make_client("1.3.0")
        for version in range(2):
            m.get(
                ASSET_S2_URL,
                status=200,
                payload={},
                headers={"ETag": f'"n{version}"'},
            )
            m.patch(
                ASSET_S2_URL, status=412, payload={"message": "Precondition Failed"}
            )
        with pytest.raises(ConcurrentUpdateError, match="2 attempts"):
            await client.update_asset_attribute_namespace(
                1, "s2", {"a": 1}, max_attempts=2
            )
        assert len(patches(m, ASSET_S2_URL)) == 2
        await client.close()


@pytest.mark.asyncio
async def test_namespace_not_a_dict_from_a_namespace_read():
    with aioresponses() as m:
        client = make_client("1.3.0")
        m.get(ASSET_S2_URL, status=200, payload="oops")
        with pytest.raises(ContentTypeError):
            await client.get_asset_attribute_namespace(1, "s2")
        await client.close()
