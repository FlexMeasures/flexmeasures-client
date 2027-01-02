"""Announcing devices over the connector link, and hearing what an admin decided."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest
import pytest_asyncio

from flexmeasures_client.connectors.link import AnnouncedDevice
from tests.connectors.link.test_connector_link import cancel, eventually, make_link

TEMPLATE = {
    "asset-type": "one-way_evse",
    "sensors": [{"name": "power", "unit": "kW", "event-resolution": "PT15M"}],
}
APPROVED = {"status": "approved", "asset-id": 7, "sensors": {"power": 70}}


def key(number: int) -> tuple[str, str]:
    return "ocpp", f"CP{number}"


@pytest_asyncio.fixture
async def running(fm, store):
    """A running link, and the decisions which it passed on."""
    heard: list[AnnouncedDevice] = []
    link = make_link(fm, store, on_device=heard.append)
    task = asyncio.create_task(link.run())
    await eventually(link.connected.is_set)
    yield link, heard
    await cancel(task)


@pytest.mark.asyncio
async def test_a_device_is_announced_at_once_and_its_approval_passed_on(fm, running):
    link, heard = running
    fm.next_check_in = 60
    await asyncio.sleep(0.1)
    link.announce(*key(1), TEMPLATE, details={"vendor": "ACME"})
    await eventually(lambda: key(1) in link.devices)
    assert fm.announcements == [
        [
            {
                "protocol": "ocpp",
                "identifier": "CP1",
                "details": {"vendor": "ACME"},
                "template": TEMPLATE,
            }
        ]
    ]
    assert not link.devices[key(1)].approved
    assert heard == []

    fm.next_check_in = 0.02
    fm.decide(*key(1), **APPROVED)
    link._answered.set()
    await eventually(lambda: heard)
    assert heard == [AnnouncedDevice("ocpp", "CP1", "approved", 7, {"power": 70})]
    assert link.devices[key(1)].approved
    # It asks for the devices once per decision, rather than at every check-in, and does not repeat what is known.
    asked = fm.paths().count("/devices")
    seen = len(fm.reports)
    await eventually(lambda: len(fm.reports) > seen + 3)
    assert fm.paths().count("/devices") == asked
    link.announce(*key(1), TEMPLATE)
    await eventually(lambda: len(fm.announcements) == 2)
    await asyncio.sleep(0.05)
    assert len(heard) == 1


@pytest.mark.asyncio
async def test_a_restarted_connector_hears_what_was_decided_before(fm, running, store):
    link, _ = running
    link.announce(*key(1), TEMPLATE)
    await eventually(lambda: key(1) in link.devices)
    fm.decide(*key(1), **APPROVED)
    await eventually(lambda: link.devices[key(1)].approved)
    heard: list[AnnouncedDevice] = []
    restarted = make_link(fm, store, on_device=heard.append)
    task = asyncio.create_task(restarted.run())
    try:
        await eventually(lambda: heard)
        assert heard[0].sensors == {"power": 70}
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_devices_wait_while_the_connector_is_not_connected(fm, store):
    """More of them than fit in one request."""
    link = make_link(fm, store)
    for number in range(150):
        link.announce(*key(number), TEMPLATE)
    fm.refuse("/devices", 503, "unavailable")
    task = asyncio.create_task(link.run())
    try:
        # The connector goes on checking in while FlexMeasures cannot take in its devices.
        await eventually(lambda: len(fm.reports) > 2)
        assert link.devices == {}
        assert link.connected.is_set()
        fm.overrides.clear()
        await eventually(lambda: len(link.devices) == 150)
        assert [len(batch) for batch in fm.announcements] == [100, 50]
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_a_refused_device_does_not_hold_up_the_others(fm, running, caplog):
    link, _ = running
    for number, template in ((1, TEMPLATE), (2, {}), (3, TEMPLATE)):
        link.announce(*key(number), template)
    await eventually(lambda: len(link.devices) == 2)
    await eventually(lambda: not link._announcements)
    assert set(link.devices) == {key(1), key(3)}
    assert "refused to take in ocpp device 'CP2'" in caplog.text
    assert "There is no such asset type." in caplog.text
    sent = len(fm.announcements)
    seen = len(fm.reports)
    await eventually(lambda: len(fm.reports) > seen + 2)
    assert len(fm.announcements) == sent


@pytest.mark.asyncio
async def test_a_refused_device_among_many_takes_few_requests(fm, running):
    link, _ = running
    for number in range(100):
        link.announce(*key(number), TEMPLATE if number != 40 else {})
    await eventually(lambda: not link._announcements)
    assert len(link.devices) == 99
    assert len(fm.announcements) < 20


@pytest.mark.asyncio
async def test_what_cannot_be_sent_is_refused_right_away(fm, running):
    """Rather than when the link sends it, which would end the link."""
    link, _ = running
    with pytest.raises(TypeError, match="datetime"):
        link.announce(*key(1), TEMPLATE, details={"last-boot": datetime(2026, 12, 27)})
    link.announce(*key(2), TEMPLATE)
    await eventually(lambda: key(2) in link.devices)


@pytest.mark.asyncio
async def test_an_admin_request_is_answered_when_announcing_fails(fm, running):
    """FlexMeasures hands out a request once, so it may not get lost with the connection."""
    link, _ = running
    fm.redirect("/devices", "https://elsewhere.example.com")
    link.announce(*key(1), TEMPLATE)
    assert await fm.ask("GET", "/health") == (200, {"status": "ok"})


@pytest.mark.asyncio
async def test_the_connector_checks_in_between_announcements(fm, store):
    link = make_link(fm, store)
    for number in range(250):
        link.announce(*key(number), TEMPLATE)
    task = asyncio.create_task(link.run())
    try:
        await eventually(lambda: len(link.devices) == 250)
        paths = [path for path in fm.paths() if path in ("/check-in", "/devices")]
        assert paths[:6] == ["/check-in", "/devices"] * 3
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_large_announcements_are_spread_over_requests(fm, running):
    link, _ = running
    for number in range(3):
        link.announce(*key(number), TEMPLATE, details={"manual": "x" * 400 * 1024})
    await eventually(lambda: len(link.devices) == 3)
    assert [len(batch) for batch in fm.announcements] == [2, 1]


@pytest.mark.asyncio
async def test_a_failing_handler_does_not_end_the_link(fm, store, caplog):
    async def on_device(device):
        raise RuntimeError("handler bug")

    link = make_link(fm, store, on_device=on_device)
    task = asyncio.create_task(link.run())
    try:
        link.announce(*key(1), TEMPLATE)
        await eventually(lambda: key(1) in link.devices)
        fm.decide(*key(1), status="rejected")
        await eventually(lambda: "Handling the decision" in caplog.text)
        assert await fm.ask("GET", "/health") == (200, {"status": "ok"})
    finally:
        await cancel(task)


@pytest.mark.asyncio
async def test_nonsense_about_devices_is_left_out(fm, running):
    link, heard = running
    link.announce(*key(1), TEMPLATE)
    await eventually(lambda: key(1) in link.devices)
    fm.devices["x", "y"] = {"protocol": 1}  # type: ignore[assignment]
    fm.decide(*key(1), **{**APPROVED, "sensors": None})
    await eventually(lambda: heard)
    assert set(link.devices) == {key(1)}
    assert heard[0].sensors == {}
