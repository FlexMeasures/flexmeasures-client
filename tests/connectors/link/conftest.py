from __future__ import annotations

import pytest
import pytest_asyncio

from flexmeasures_client.connectors.link import TokenStore, connection
from tests.connectors.link.fake_server import FakeFlexMeasures


@pytest_asyncio.fixture
async def fm():
    fake = await FakeFlexMeasures().start()
    yield fake
    await fake.stop()


@pytest.fixture(autouse=True)
def allow_quick_check_ins(monkeypatch):
    monkeypatch.setattr(connection, "MIN_CHECK_IN_INTERVAL", 0.01)


@pytest.fixture
def store(tmp_path) -> TokenStore:
    return TokenStore(tmp_path / "state" / "link.json")
