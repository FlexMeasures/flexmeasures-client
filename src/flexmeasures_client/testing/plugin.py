"""The pytest plugin of the adapter test harness, registered under the ``pytest11`` entry point.

Its fixtures are named ``fm_*`` and are used only by tests that ask for them, so installing the client changes no one's test run:

- ``fm_fake``: a running :class:`FakeFlexMeasures`;
- ``fm_client``: a :class:`FlexMeasuresClient` logged in to it;
- ``fm_host``: an :class:`AdapterHost` on that client, creating device assets under a site asset;
- ``fm_site``: a :class:`SimulatedSite` without base load or PV.

The asynchronous fixtures need ``pytest-asyncio``; without it, asking for one fails with a message saying so.
Where plugins are not loaded automatically, add ``pytest_plugins = ["flexmeasures_client.testing.plugin"]`` to a ``conftest.py``.
"""

from __future__ import annotations

import pytest

try:
    import pytest_asyncio
except ImportError:  # pragma: no cover - depends on what is installed
    pytest_asyncio = None  # type: ignore[assignment]


@pytest.fixture
def fm_site():
    """A simulated site without base load or PV."""
    from flexmeasures_client.testing.site import SimulatedSite

    return SimulatedSite()


if pytest_asyncio is not None:

    @pytest_asyncio.fixture
    async def fm_fake():
        """A running fake FlexMeasures server."""
        from flexmeasures_client.testing.fake_server import FakeFlexMeasures

        async with FakeFlexMeasures() as fm:
            yield fm

    @pytest_asyncio.fixture
    async def fm_client(fm_fake):
        """A client logged in to the fake FlexMeasures server."""
        client = fm_fake.client()
        try:
            yield client
        finally:
            await client.close()

    @pytest_asyncio.fixture
    async def fm_host(fm_fake, fm_client):
        """An adapter host on the fake server, creating device assets under a site asset; it stops its adapter afterwards."""
        from flexmeasures_client.adapters.host import AdapterHost

        site = fm_fake.add_asset("Site", generic_asset_type_id=6)
        host = AdapterHost(fm_client, parent_asset_id=site["id"])
        try:
            yield host
        finally:
            await host.stop()

else:  # pragma: no cover - depends on what is installed

    def _needs_pytest_asyncio():
        pytest.fail(
            "The fm_* fixtures of flexmeasures-client need pytest-asyncio; install it."
        )

    @pytest.fixture
    def fm_fake():
        """Unavailable without pytest-asyncio."""
        _needs_pytest_asyncio()

    @pytest.fixture
    def fm_client():
        """Unavailable without pytest-asyncio."""
        _needs_pytest_asyncio()

    @pytest.fixture
    def fm_host():
        """Unavailable without pytest-asyncio."""
        _needs_pytest_asyncio()
