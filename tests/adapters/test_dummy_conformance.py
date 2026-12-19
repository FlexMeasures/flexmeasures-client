"""The dummy adapter passes the conformance tests, which is how an adapter package uses them."""

import pytest

from flexmeasures_client.testing import AdapterConformance, DummyAdapter


class TestDummyAdapterConformance(AdapterConformance):
    @pytest.fixture
    def make_adapter(self):
        return lambda: DummyAdapter(report_interval=0.02)

    async def held_limits(self, adapter, key):
        return adapter.held(key)
