"""Tests for keeping a client's attributes under a namespace, carrying the ETag of the caller's read to the write (If-Match)."""

from __future__ import annotations

import hashlib
import json

import pytest
from aioresponses import CallbackResult, aioresponses
from yarl import URL

from flexmeasures_client.client import (
    AttributeNamespace,
    ContentTypeError,
    FlexMeasuresClient,
)
from flexmeasures_client.exceptions import ConcurrentUpdateError, StaleETagError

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


def gets(m: aioresponses, url: str) -> list:
    """The GET requests sent to a URL, in order."""
    return m.requests.get(("GET", URL(url)), [])


def patched_attributes(call) -> dict:
    return json.loads(call.kwargs["json"]["attributes"])


# Servers older than FlexMeasures 1.3 serve the whole attributes, and send no ETag of their own.


@pytest.mark.asyncio
async def test_get_asset_attribute_namespace():
    with aioresponses() as m:
        client = make_client()
        m.get(
            ASSET_URL,
            status=200,
            payload=entity({"s2": {"resource-id": "abc"}, "other": 1}),
        )
        assert await client.get_asset_attribute_namespace(
            1, "s2"
        ) == AttributeNamespace({"resource-id": "abc"}, None)
        await client.close()


@pytest.mark.asyncio
async def test_get_attribute_namespace_absent_is_empty():
    with aioresponses() as m:
        client = make_client()
        m.get(SENSOR_URL, status=200, payload=entity({"other": 1}, 2))
        read = await client.get_sensor_attribute_namespace(2, "s2")
        assert read.values == {}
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
async def test_update_on_an_older_server_replaces_only_own_namespace_and_keeps_others_from_fresh_read():
    """The whole attributes are written, so they are read again first: another client's key, written after the caller last looked, survives."""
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
        updated = await client.update_asset_attribute_namespace(
            1, "s2", {"new": 1}, None
        )
        [call] = patches(m, ASSET_URL)
        assert patched_attributes(call) == {
            "s2": {"new": 1},
            "custom-scheduler": "x",
            "other-client": {"added": "meanwhile"},
        }
        assert "If-Match" not in call.kwargs["headers"]
        assert updated == AttributeNamespace({"new": 1}, None)
        await client.close()


@pytest.mark.asyncio
async def test_update_on_an_older_server_sends_the_callers_etag():
    """Where an older server does send an ETag, the one the caller read is sent back, not one read just before writing."""
    with aioresponses() as m:
        client = make_client()
        m.get(
            SENSOR_URL,
            status=200,
            payload=entity({"other": 1}, 2),
            headers={"ETag": '"fresh"'},
        )
        m.patch(SENSOR_URL, status=200, payload=entity({}, 2))
        await client.update_sensor_attribute_namespace(2, "s2", {"a": 1}, '"read"')
        [call] = patches(m, SENSOR_URL)
        assert call.kwargs["headers"]["If-Match"] == '"read"'
        assert patched_attributes(call) == {"other": 1, "s2": {"a": 1}}
        await client.close()


@pytest.mark.asyncio
async def test_update_on_an_older_server_raises_on_412_without_retrying():
    with aioresponses() as m:
        client = make_client()
        m.get(ASSET_URL, status=200, payload=entity({"x": 1}), repeat=True)
        m.patch(ASSET_URL, status=412, payload={"message": "Precondition Failed"})
        m.patch(ASSET_URL, status=200, payload=entity({}))
        with pytest.raises(StaleETagError, match="412"):
            await client.update_asset_attribute_namespace(1, "s2", {"a": 1}, '"v1"')
        assert len(patches(m, ASSET_URL)) == 1
        await client.close()


@pytest.mark.asyncio
async def test_update_sends_a_weak_etag_back_as_a_strong_one():
    """A proxy that compresses the response (nginx with gzip) marks the ETag weak; If-Match compares strongly, so the weak mark is dropped."""
    with aioresponses() as m:
        client = make_client()
        m.get(ASSET_URL, status=200, payload=entity({"other": 1}))
        m.patch(ASSET_URL, status=200, payload=entity({"other": 1, "s2": {"a": 1}}))
        await client.update_asset_attribute_namespace(1, "s2", {"a": 1}, 'W/"v1"')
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
            await client.update_asset_attribute_namespace(1, "s2", {"a": 1}, None)
        assert patches(m, ASSET_URL) == []
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace, values", [("", {}), ("s2", "not-a-dict")])
async def test_update_refuses_bad_arguments(namespace, values):
    client = make_client()
    with pytest.raises(ValueError):
        await client.update_asset_attribute_namespace(1, namespace, values, None)
    await client.close()


@pytest.mark.asyncio
async def test_modify_on_an_older_server_writes_without_if_match():
    """An older server sends no ETag, so the read-modify-write there is not protected, and is written once."""
    with aioresponses() as m:
        client = make_client()
        m.get(
            ASSET_URL, status=200, payload=entity({"s2": {"a": 1}, "x": 1}), repeat=True
        )
        m.patch(ASSET_URL, status=200, payload=entity({"s2": {"a": 2}, "x": 1}))
        modified = await client.modify_asset_attribute_namespace(
            1, "s2", lambda values: {**values, "a": values["a"] + 1}
        )
        [call] = patches(m, ASSET_URL)
        assert "If-Match" not in call.kwargs["headers"]
        assert patched_attributes(call) == {"s2": {"a": 2}, "x": 1}
        assert modified == AttributeNamespace({"a": 2}, None)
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


class NamespaceServer:
    """Stands in for FlexMeasures 1.3 on one asset's attributes: GET and PATCH with ?namespace=, refusing a stale If-Match with 412."""

    def __init__(self, attributes: dict):
        self.attributes = attributes

    def etag(self, namespace: str) -> str:
        content = json.dumps(self.attributes.get(namespace, {}), sort_keys=True)
        return f'"{hashlib.sha256(content.encode()).hexdigest()[:16]}"'

    def get(self, url, **kwargs) -> CallbackResult:
        namespace = url.query["namespace"]
        return CallbackResult(
            status=200,
            payload=self.attributes.get(namespace, {}),
            headers={"ETag": self.etag(namespace)},
        )

    def patch(self, url, **kwargs) -> CallbackResult:
        namespace = url.query["namespace"]
        if_match = kwargs["headers"].get("If-Match")
        if if_match is not None and if_match != self.etag(namespace):
            return CallbackResult(
                status=412, payload={"message": "Precondition Failed"}
            )
        self.attributes[namespace] = kwargs["json"]
        return CallbackResult(
            status=200,
            payload=self.attributes[namespace],
            headers={"ETag": self.etag(namespace)},
        )

    def serve(self, m: aioresponses, url: str):
        m.get(url, callback=self.get, repeat=True)
        m.patch(url, callback=self.patch, repeat=True)


@pytest.mark.asyncio
async def test_get_namespace_reads_only_the_namespace_with_its_etag():
    with aioresponses() as m:
        client = make_client("1.3.0")
        m.get(
            ASSET_S2_URL,
            status=200,
            payload={"resource-id": "abc"},
            headers={"ETag": '"n1"'},
        )
        assert await client.get_asset_attribute_namespace(
            1, "s2"
        ) == AttributeNamespace({"resource-id": "abc"}, '"n1"')
        assert ("GET", URL(ASSET_URL)) not in m.requests
        await client.close()


@pytest.mark.asyncio
async def test_update_namespace_sends_only_the_namespace_with_the_callers_etag():
    with aioresponses() as m:
        client = make_client("1.3.0")
        m.patch(SENSOR_S2_URL, status=200, payload={"a": 1}, headers={"ETag": '"n2"'})
        updated = await client.update_sensor_attribute_namespace(
            2, "s2", {"a": 1}, '"n1"'
        )
        assert updated == AttributeNamespace({"a": 1}, '"n2"')
        [call] = patches(m, SENSOR_S2_URL)
        assert call.kwargs["json"] == {"a": 1}
        assert call.kwargs["headers"]["If-Match"] == '"n1"'
        # Nothing is read before the write, and nothing but the namespace is written.
        assert m.requests.keys() == {("PATCH", URL(SENSOR_S2_URL))}
        await client.close()


@pytest.mark.asyncio
async def test_a_write_in_between_gets_412_and_overwrites_nothing():
    """Another client writes the namespace between the caller's read and write: the caller's write is refused, and the other change stays."""
    server = NamespaceServer({"s2": {"mode": "a"}})
    with aioresponses() as m:
        server.serve(m, ASSET_S2_URL)
        caller, other = make_client("1.3.0"), make_client("1.3.0")
        read = await caller.get_asset_attribute_namespace(1, "s2")
        others_read = await other.get_asset_attribute_namespace(1, "s2")
        await other.update_asset_attribute_namespace(
            1, "s2", {**others_read.values, "other": 1}, others_read.etag
        )
        with pytest.raises(StaleETagError):
            await caller.update_asset_attribute_namespace(
                1, "s2", {**read.values, "caller": 1}, read.etag
            )
        assert server.attributes["s2"] == {"mode": "a", "other": 1}
        await caller.close()
        await other.close()


@pytest.mark.asyncio
async def test_update_with_a_stale_etag_is_not_retried():
    """An update refused with 412 does not read a fresh ETag and write again: only the caller knows whether its change still holds."""
    server = NamespaceServer({"s2": {"mode": "a"}})
    with aioresponses() as m:
        server.serve(m, ASSET_S2_URL)
        client = make_client("1.3.0")
        read = await client.get_asset_attribute_namespace(1, "s2")
        server.attributes["s2"] = {"mode": "b"}  # another client's write
        with pytest.raises(StaleETagError, match="412"):
            await client.update_asset_attribute_namespace(
                1, "s2", {"mode": "c"}, read.etag
            )
        assert len(gets(m, ASSET_S2_URL)) == 1
        assert len(patches(m, ASSET_S2_URL)) == 1
        assert server.attributes["s2"] == {"mode": "b"}
        await client.close()


@pytest.mark.asyncio
async def test_modify_retries_after_a_write_in_between_and_keeps_both_changes():
    server = NamespaceServer({"s2": {"mode": "a"}})
    seen = []

    def add_caller_key(values: dict) -> dict:
        seen.append(dict(values))
        if len(seen) == 1:
            # Another client writes the namespace between this read and write.
            server.attributes["s2"] = {**server.attributes["s2"], "other": 1}
        return {**values, "caller": 1}

    with aioresponses() as m:
        server.serve(m, SENSOR_S2_URL)
        client = make_client("1.3.0")
        modified = await client.modify_sensor_attribute_namespace(
            2, "s2", add_caller_key
        )
        assert server.attributes["s2"] == {"mode": "a", "other": 1, "caller": 1}
        assert modified == AttributeNamespace(
            server.attributes["s2"], server.etag("s2")
        )
        # The change was applied again to what the namespace held after the other write.
        assert seen == [{"mode": "a"}, {"mode": "a", "other": 1}]
        assert len(patches(m, SENSOR_S2_URL)) == 2
        await client.close()


@pytest.mark.asyncio
async def test_modify_gives_up_after_max_tries():
    server = NamespaceServer({"s2": {"n": 0}})

    def bump_and_get_overtaken(values: dict) -> dict:
        # Another client writes the namespace between each read and write.
        server.attributes["s2"] = {"n": server.attributes["s2"]["n"] + 1}
        return {**values, "caller": 1}

    with aioresponses() as m:
        server.serve(m, ASSET_S2_URL)
        client = make_client("1.3.0")
        with pytest.raises(ConcurrentUpdateError, match="2 tries"):
            await client.modify_asset_attribute_namespace(
                1, "s2", bump_and_get_overtaken, max_tries=2
            )
        assert len(patches(m, ASSET_S2_URL)) == 2
        assert server.attributes["s2"] == {"n": 2}
        with pytest.raises(ValueError):
            await client.modify_asset_attribute_namespace(
                1, "s2", bump_and_get_overtaken, max_tries=0
            )
        await client.close()


@pytest.mark.asyncio
async def test_namespace_not_a_dict_from_a_namespace_read():
    with aioresponses() as m:
        client = make_client("1.3.0")
        m.get(ASSET_S2_URL, status=200, payload="oops", headers={"ETag": '"n1"'})
        with pytest.raises(ContentTypeError):
            await client.get_asset_attribute_namespace(1, "s2")
        await client.close()


# A server that reports 1.3 but ignores ?namespace= (one without FlexMeasures #3053) serves the whole asset, without an ETag.


def serve_ignoring_namespace(m: aioresponses, attributes: dict) -> None:
    whole = entity(attributes)
    m.get(ASSET_S2_URL, status=200, payload=whole, repeat=True)
    m.get(ASSET_URL, status=200, payload=whole, repeat=True)
    m.patch(ASSET_URL, status=200, payload=whole, repeat=True)


@pytest.mark.asyncio
async def test_a_server_that_ignores_the_namespace_parameter_is_read_and_written_as_a_whole():
    client = make_client("1.3.0")
    with aioresponses() as m:
        serve_ignoring_namespace(m, {"s2": {"node-id": "n0"}, "other": {"x": 1}})
        values, etag = await client.get_asset_attribute_namespace(1, "s2")
        assert (values, etag) == ({"node-id": "n0"}, None)
        await client.update_asset_attribute_namespace(
            1, "s2", {**values, "resource-id": "r1"}, etag
        )
        assert len(gets(m, ASSET_S2_URL)) == 1
        assert patches(m, ASSET_S2_URL) == []
        assert patched_attributes(patches(m, ASSET_URL)[0]) == {
            "s2": {"node-id": "n0", "resource-id": "r1"},
            "other": {"x": 1},
        }
    await client.close()


@pytest.mark.asyncio
async def test_an_update_without_a_read_first_checks_that_the_server_takes_the_namespace_parameter():
    client = make_client("1.3.0")
    with aioresponses() as m:
        serve_ignoring_namespace(m, {"s2": {"node-id": "n0"}, "other": {"x": 1}})
        await client.update_asset_attribute_namespace(1, "s2", {"name": "r1"}, None)
        assert patches(m, ASSET_S2_URL) == []
        assert patched_attributes(patches(m, ASSET_URL)[0]) == {
            "s2": {"name": "r1"},
            "other": {"x": 1},
        }
    await client.close()
