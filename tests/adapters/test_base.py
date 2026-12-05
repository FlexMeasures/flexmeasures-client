"""The adapter interface's value types, and finding adapters by entry point."""

from datetime import datetime, timedelta, timezone
from importlib.metadata import EntryPoint

import pytest

from flexmeasures_client.adapters import (
    ENTRY_POINT_GROUP,
    Adapter,
    AdapterNotFoundError,
    DeviceInfo,
    Limit,
    available,
    discovery,
    load,
)

T0 = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


def test_device_info_takes_quantities():
    info = DeviceInfo(
        key="ev-1",
        name="Charger",
        kind="ev-charger",
        capacity=["0 W", "11 kW"],
        attributes={"phases": 3},
    )
    assert info.capacity == ("0 W", "11 kW")
    assert info.capacity_in("kW") == (0.0, 11.0)
    with pytest.raises(TypeError):
        info.attributes["phases"] = 1  # type: ignore[index]


@pytest.mark.parametrize(
    "changes, error, match",
    [
        (dict(capacity=(0, 11000)), TypeError, "string with its unit"),
        (dict(capacity=("0 W",)), ValueError, "pair of powers"),
        (dict(capacity=("11 kW", "0 W")), ValueError, "from low to high"),
        (dict(capacity=("0 kWh", "1 kWh")), ValueError, "should be a power"),
        (dict(key=""), ValueError, "non-empty"),
        (dict(control="setpoint"), ValueError, "limits, profile"),
        (dict(safe_limit="1.4 kW"), TypeError, "pair of powers"),
        (dict(safe_limit=(0, 1400)), TypeError, "string with its unit"),
        (dict(safe_limit=("2 kW", "1 kW")), ValueError, "from lower to upper"),
    ],
)
def test_device_info_refuses(changes, error, match):
    fields = dict(
        key="ev-1", name="Charger", kind="ev-charger", capacity=("0 W", "11 kW")
    )
    fields.update(changes)
    with pytest.raises(error, match=match):
        DeviceInfo(**fields)


def test_limit_is_checked():
    limit = Limit(T0, T0 + timedelta(minutes=15), "0 W", "3.7 kW")
    assert limit.bounds("W") == (0.0, 3700.0)
    assert limit.reason == "plan"
    assert limit.same_as(Limit(T0, T0 + timedelta(minutes=15), "0 kW", "3700 W"))
    assert not limit.same_as(
        Limit(T0, T0 + timedelta(minutes=15), "0 W", "3.7 kW", reason="react")
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        Limit(T0.replace(tzinfo=None), T0 + timedelta(minutes=15), "0 W", "1 kW")
    with pytest.raises(ValueError, match="after"):
        Limit(T0, T0, "0 W", "1 kW")
    with pytest.raises(ValueError, match="exceed"):
        Limit(T0, T0 + timedelta(minutes=1), "2 kW", "1 kW")
    with pytest.raises(TypeError, match="string with its unit"):
        Limit(T0, T0 + timedelta(minutes=1), 0, "1 kW")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="reason"):
        Limit(T0, T0 + timedelta(minutes=1), "0 W", "1 kW", reason="whim")  # type: ignore[arg-type]


def test_adapter_protocol_is_structural():
    class Minimal:
        name = "minimal"
        safe_limit = ("0 W", "1 kW")

        async def start(self, host):
            pass

        async def apply(self, device, limits):
            pass

        async def stop(self):
            pass

    class Incomplete:
        name = "incomplete"

        async def start(self, host):
            pass

    assert isinstance(Minimal(), Adapter)
    assert not isinstance(Incomplete(), Adapter)


@pytest.fixture
def registered(monkeypatch):
    """Pretend installed packages register these entry points."""
    points = [
        EntryPoint(
            "mine",
            "flexmeasures_client.adapters.quantities:as_quantity",
            ENTRY_POINT_GROUP,
        ),
        EntryPoint("twice", "package_a:Adapter", ENTRY_POINT_GROUP),
        EntryPoint("twice", "package_b:Adapter", ENTRY_POINT_GROUP),
    ]

    def entry_points(group):
        assert group == ENTRY_POINT_GROUP
        return [point for point in points if point.group == group]

    monkeypatch.setattr(discovery, "entry_points", entry_points)


def test_available_lists_unambiguous_adapters(registered):
    assert list(available()) == ["mine"]


def test_load_imports_the_registered_object(registered):
    from flexmeasures_client.adapters.quantities import as_quantity

    assert load("mine") is as_quantity


def test_load_refuses_unknown_and_ambiguous_names(registered):
    with pytest.raises(AdapterNotFoundError, match="mine, twice"):
        load("unknown")
    with pytest.raises(
        AdapterNotFoundError, match="package_a:Adapter, package_b:Adapter"
    ):
        load("twice")
