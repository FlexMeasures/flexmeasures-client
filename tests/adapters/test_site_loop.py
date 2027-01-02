"""The site loop against the fake FlexMeasures server: the plan, the failsafe, and the requests for new schedules."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from flexmeasures_client.adapters import AdapterHost, DeviceInfo, Limit
from flexmeasures_client.adapters.control import FailsafeGate, SiteLoop
from flexmeasures_client.exceptions import JobFailedError, JobTimeoutError
from flexmeasures_client.testing import FakeFlexMeasures
from tests.reaction_curves import served_curve

T0 = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


SLOT = timedelta(minutes=15)


SLOTS = 32


PV = DeviceInfo(
    key="pv",
    name="Roof",
    kind="curtailable-pv",
    capacity=("-5 kW", "0 W"),
    safe_limit=("-1 kW", "0 W"),
)


EV = DeviceInfo(
    key="ev",
    name="Charger",
    kind="ev-charger",
    capacity=("0 W", "11 kW"),
    safe_limit=("0 W", "1.4 kW"),
)


class RecordingAdapter:
    name = "recording"
    safe_limit = ("0 W", "0 W")

    def __init__(self):
        self.applied: list[tuple[str, list[Limit]]] = []

    async def start(self, host):
        for info in (PV, EV):
            await host.register_device(info)

    async def apply(self, device, limits):
        self.applied.append((device, list(limits)))

    async def stop(self):
        pass

    def last(self, device: str) -> list[Limit]:
        return [limits for key, limits in self.applied if key == device][-1]

    def count(self, device: str) -> int:
        return sum(1 for key, _ in self.applied if key == device)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Site:
    """A fake FlexMeasures with a site, a host with a PV panel and a charger, and a loop on them, on a clock of its own."""

    def __init__(self, fm: FakeFlexMeasures, client):
        self.fm = fm
        self.clock = Clock(T0)
        self.site = fm.add_asset("Site", generic_asset_type_id=6)
        self.capacity = fm.add_sensor("site capacity", self.site["id"])
        self.host = AdapterHost(
            client,
            parent_asset_id=self.site["id"],
            site_capacity_sensor_id=self.capacity["id"],
            now=self.clock,
        )
        self.adapter = RecordingAdapter()

    async def start(self, seed=None, **loop_settings) -> SiteLoop:
        """Start the host and the loop, with the default plans, or with those ``seed`` seeds."""
        await self.host.start(self.adapter)
        self.seed("pv", [-2.0] * SLOTS, band=[[-2.0, 0.0]])
        self.seed("ev", [8.0] * SLOTS, band=[[0.0, 11.0]])
        if seed is not None:
            seed(self)
        if callable(loop_settings.get("flex_model")):
            # A flex-model that names the devices' sensors, which exist once the host started.
            loop_settings["flex_model"] = loop_settings["flex_model"](self)
        loop_settings.setdefault("failsafe", FailsafeGate(max_age=timedelta(hours=1)))
        loop_settings.setdefault("replan_every", timedelta(minutes=30))
        self.loop = SiteLoop(
            self.host,
            site_asset_id=self.site["id"],
            chain=loop_settings.pop("chain", ["pv", "ev"]),
            now=self.clock,
            **loop_settings,
        )
        assert await self.loop.start()
        return self.loop

    def sensor(self, key: str) -> int:
        return self.host.devices[key].sensors["power"]

    def seed(
        self,
        key,
        values,
        band=None,
        reference=4.0,
        react=1.0,
        rules=True,
        passes=None,
        response=None,
    ):
        """Seed a device's schedule, with a rule per slot unless ``rules`` is False.

        Each rule's curve is the ``response`` curve where given, else the one :func:`~tests.reaction_curves.served_curve` gives for the slot's plan and ``band``,
        flat at the plan for ``react`` 0, and flat between the deviations ``passes`` lets pass.
        """
        reaction = None
        if rules:
            reaction = [
                {
                    "reference": reference,
                    "curve": (
                        response
                        if response is not None
                        else served_curve(v, band, react, passes)
                    ),
                }
                for v in values
            ]
        self.fm.seed_schedule(self.sensor(key), T0, SLOT, values, reaction=reaction)

    async def tick(self, at: timedelta):
        self.clock.now = T0 + at
        await self.loop.tick(self.clock.now)
        await self.loop.wait_idle()


@pytest_asyncio.fixture
async def site():
    async with FakeFlexMeasures() as fm:
        client = fm.client()
        try:
            yield Site(fm, client)
        finally:
            await client.close()


def bounds(limits: list[Limit]) -> list[tuple[float, float]]:
    return [limit.bounds("kW") for limit in limits]


@pytest.mark.asyncio
async def test_the_plan_goes_out_per_slot_and_ends_in_the_safe_limit(site):
    loop = await site.start()
    ev = site.adapter.last("ev")
    assert ev[0].start == T0
    # One limit per slot until the rules go stale an hour after they were asked for, then the safe limit.
    assert bounds(ev[:-1]) == [(0, 8)] * 4
    assert ev[-1].reason == "failsafe"
    assert ev[-1].start == T0 + timedelta(hours=1)
    assert ev[-1].bounds("kW") == (0, 1.4)
    # The site imports as planned (4 kW of base load, -2 kW of PV and 8 kW of charging), so more sun is welcome: the PV may produce all it can.
    assert bounds(site.adapter.last("pv")[:-1]) == [(-5, 0)] * 4
    # The flex-model lists the devices in chain order.
    _, asset_id, payload = site.fm.triggers[0]
    assert asset_id == site.site["id"]
    assert [entry["sensor"] for entry in payload["flex-model"]] == [
        site.sensor("pv"),
        site.sensor("ev"),
    ]
    assert loop.requests == [(T0, "start")]


@pytest.mark.asyncio
async def test_a_plan_is_sent_once(site):
    await site.start()
    applied = len(site.adapter.applied)
    await site.tick(timedelta(minutes=5))
    await site.tick(timedelta(minutes=20))
    assert len(site.adapter.applied) == applied


@pytest.mark.asyncio
async def test_a_plan_without_rules_still_falls_back_on_the_safe_limit_once_stale(
    site,
):
    loop = await site.start()
    site.seed("ev", [8.0] * SLOTS, rules=False)
    await loop.replan(T0, "test")
    site.fm.offline = True
    await site.tick(timedelta(minutes=59))
    assert site.adapter.last("ev")[0].reason == "plan"
    await site.tick(timedelta(hours=1))
    assert [(lim.bounds("kW"), lim.reason) for lim in site.adapter.last("ev")] == [
        ((0, 1.4), "failsafe")
    ]


@pytest.mark.asyncio
async def test_the_failsafe_age_can_be_set_per_device(site):
    loop = await site.start(failsafes={"pv": FailsafeGate(max_age=timedelta(hours=3))})
    site.fm.offline = True
    await site.tick(timedelta(hours=1))
    assert site.adapter.last("ev")[0].reason == "failsafe"
    assert site.adapter.last("pv")[0].reason != "failsafe"
    # The PV's plan goes out until its own failsafe age.
    assert loop._devices["pv"].gate.max_age == timedelta(hours=3)


@pytest.mark.asyncio
async def test_stale_rules_fall_back_on_the_safe_limit_when_flexmeasures_goes_away(
    site,
):
    loop = await site.start()
    site.fm.offline = True
    applied = len(site.adapter.applied)
    await site.tick(timedelta(minutes=30))
    # The periodic request failed; the devices keep their plan.
    assert loop.failures == 1
    assert len(site.adapter.applied) == applied
    await site.tick(timedelta(minutes=59))
    assert len(site.adapter.applied) == applied
    # An hour after the rules were asked for, they are stale: every device gets its safe limit, never its last band.
    await site.tick(timedelta(hours=1))
    assert [(lim.bounds("kW"), lim.reason) for lim in site.adapter.last("ev")] == [
        ((0, 1.4), "failsafe")
    ]
    assert [(lim.bounds("kW"), lim.reason) for lim in site.adapter.last("pv")] == [
        ((-1, 0), "failsafe")
    ]
    # Once, not on every sample.
    applied = len(site.adapter.applied)
    await site.tick(timedelta(hours=1, seconds=10))
    assert len(site.adapter.applied) == applied
    # When FlexMeasures is back, the next retry brings the plan back.
    site.fm.offline = False
    await site.tick(timedelta(hours=1, minutes=10))
    assert site.adapter.last("ev")[0].reason == "plan"


@pytest.mark.asyncio
async def test_each_request_asks_for_a_fresh_schedule(site):
    loop = await site.start()
    # A second request in the same quarter hour, with the same flex-model and flex-context:
    # only the request time tells it apart, so that FlexMeasures computes it afresh instead of handing back the first job.
    site.clock.now = T0 + timedelta(minutes=2)
    assert await loop.replan(site.clock.now, "periodic")
    (_, _, first), (_, _, second) = site.fm.triggers
    assert {k: v for k, v in first.items() if k != "prior"} == {
        k: v for k, v in second.items() if k != "prior"
    }
    assert datetime.fromisoformat(first["prior"]) == T0
    assert datetime.fromisoformat(second["prior"]) == T0 + timedelta(minutes=2)
    assert first["force-new-job-creation"] is True


@pytest.mark.asyncio
async def test_the_schedule_is_renewed_before_the_rules_go_stale(site):
    loop = await site.start()
    await site.tick(timedelta(minutes=29))
    assert len(loop.requests) == 1
    await site.tick(timedelta(minutes=30))
    assert loop.requests[-1] == (T0 + timedelta(minutes=30), "periodic")
    # The renewed rules are fresh for another hour.
    assert site.adapter.last("ev")[-1].start == T0 + timedelta(minutes=90)


def test_the_loop_checks_its_settings():
    host = AdapterHost(client=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="chain"):
        SiteLoop(host, site_asset_id=1, chain=[])
    with pytest.raises(ValueError, match="twice"):
        SiteLoop(host, site_asset_id=1, chain=["ev", "ev"])
    with pytest.raises(ValueError, match="replan_every"):
        SiteLoop(
            host,
            site_asset_id=1,
            chain=["ev"],
            replan_every=timedelta(hours=3),
        )


@pytest.mark.asyncio
async def test_quick_requests_cost_one_trigger_and_later_ones_wait_for_the_budget(site):
    loop = await site.start()
    triggers = len(site.fm.triggers)
    site.clock.now = when = T0 + timedelta(minutes=2)
    # Two requests in quick succession, before the first goes out: one trigger serves both.
    loop.request("sun forecast")
    loop.request("operator")
    await loop.wait_idle()
    assert len(site.fm.triggers) == triggers + 1
    assert loop.requests[-1] == (when, "operator, sun forecast")
    # Another request within the budget's least interval waits for a sample or tick that the budget allows.
    site.clock.now = T0 + timedelta(minutes=2, seconds=30)
    loop.request("car")
    await loop.wait_idle()
    assert len(site.fm.triggers) == triggers + 1
    await site.tick(timedelta(minutes=2, seconds=50))
    assert len(site.fm.triggers) == triggers + 1
    await site.tick(timedelta(minutes=3))
    assert len(site.fm.triggers) == triggers + 2
    assert loop.requests[-1] == (T0 + timedelta(minutes=3), "car")
    # Nothing is left to ask for.
    await site.tick(timedelta(minutes=5))
    assert len(site.fm.triggers) == triggers + 2


@pytest.mark.asyncio
async def test_a_request_for_missing_rules_names_the_devices_that_lack_them(
    site, caplog
):
    caplog.set_level(logging.INFO)
    loop = await site.start()
    # The PV's rules never arrived, as for a device whose schedule came without them.
    loop._devices["pv"].fetched_at = None
    caplog.clear()
    await site.tick(timedelta(minutes=10))
    assert "these devices have no fresh rules: " in caplog.text
    assert "pv" in caplog.text.split("no fresh rules: ")[1].splitlines()[0]


@pytest.mark.asyncio
async def test_a_request_that_fails_is_made_again(site):
    loop = await site.start()
    site.fm.offline = True
    site.clock.now = T0 + timedelta(minutes=2)
    loop.request("operator")
    await loop.wait_idle()
    assert loop.failures == 1
    site.fm.offline = False
    # Within the budget's least interval, it waits.
    await site.tick(timedelta(minutes=2, seconds=30))
    assert len(loop.requests) == 2
    await site.tick(timedelta(minutes=3))
    assert loop.requests[2:] == [(T0 + timedelta(minutes=3), "operator")]
    assert loop.failures == 1
    # It succeeded, so it is not made again.
    await site.tick(timedelta(minutes=5))
    assert len(loop.requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [JobFailedError, JobTimeoutError])
async def test_the_loop_survives_a_scheduling_job_that_fails(site, monkeypatch, error):
    """A job that fails, such as for an infeasible problem, is a failed request like any other: it is counted, and asked again."""

    async def fail(job_id):
        raise error("The job did not finish.")

    loop = await site.start()
    with monkeypatch.context() as patch:
        patch.setattr(site.host.client, "wait_for_job", fail)
        site.clock.now = T0 + timedelta(minutes=2)
        loop.request("operator")
        await loop.wait_idle()
        assert loop.failures == 1
        # A loop that starts while jobs fail runs all the same, with its devices on their safe limits.
        fresh = SiteLoop(
            site.host, site_asset_id=site.site["id"], chain=["ev"], now=site.clock
        )
        assert not await fresh.start()
        assert site.adapter.last("ev")[0].reason == "failsafe"
    await site.tick(timedelta(minutes=3))
    assert loop.requests[-1] == (T0 + timedelta(minutes=3), "operator")
    assert site.adapter.last("ev")[0].reason == "plan"


@pytest.mark.asyncio
async def test_the_safe_limit_is_renewed_for_as_long_as_flexmeasures_is_away(site):
    await site.start()
    site.fm.offline = True
    for hours in range(1, 73):
        when = T0 + timedelta(hours=hours)
        await site.tick(timedelta(hours=hours))
        (limit,) = site.adapter.last("ev")
        assert limit.reason == "failsafe"
        assert limit.start <= when < limit.end
    # Twice a day or so, not on every tick.
    assert site.adapter.count("ev") < 10


@pytest.mark.asyncio
async def test_a_device_that_cannot_be_reached_does_not_keep_the_others_from_their_limits(
    site, monkeypatch
):
    loop = await site.start()
    apply = site.adapter.apply

    async def apply_but_to_the_pv(device, limits):
        if device == "pv":
            raise RuntimeError("The inverter does not answer.")
        await apply(device, limits)

    with monkeypatch.context() as patch:
        patch.setattr(site.adapter, "apply", apply_but_to_the_pv)
        # A new plan reaches the charger, which comes after the PV in the chain.
        site.seed("ev", [3.0] * SLOTS, band=[[0.0, 11.0]])
        await site.tick(timedelta(minutes=30))
        assert loop.failures == 0
        assert site.adapter.last("ev")[0].bounds("kW") == (0, 3)
        # So does its safe limit.
        site.fm.offline = True
        await site.tick(timedelta(minutes=90))
        assert site.adapter.last("ev")[0].reason == "failsafe"
        assert site.adapter.last("pv")[0].reason == "plan"
    # Once the inverter answers, the PV gets its safe limit too.
    await site.tick(timedelta(minutes=91))
    assert site.adapter.last("pv")[0].reason == "failsafe"


@pytest.mark.asyncio
async def test_a_device_that_is_unregistered_or_changes_its_capacity(site):
    await site.start()
    # The charger may take less from now on: what it holds is brought within that at the next tick.
    await site.host.register_device(replace(EV, capacity=("0 W", "6 kW")))
    await site.tick(timedelta(minutes=5))
    assert site.adapter.last("ev")[0].bounds("kW") == (0, 6)
    # Without the PV, the loop goes on for the charger.
    await site.host.unregister_device("pv")
    site.seed("ev", [3.0] * SLOTS, band=[[0.0, 11.0]])
    await site.tick(timedelta(minutes=30))
    assert site.adapter.last("ev")[0].bounds("kW") == (0, 3)


@pytest.mark.asyncio
async def test_a_request_made_during_a_slow_start_waits_for_it(site, monkeypatch):
    fetch, arrive = SiteLoop._fetch, asyncio.Event()

    async def slow_fetch(self, now):
        await arrive.wait()
        return await fetch(self, now)

    monkeypatch.setattr(SiteLoop, "_fetch", slow_fetch)
    start = asyncio.create_task(site.start())
    while not (hasattr(site, "loop") and site.loop.requests):
        await asyncio.sleep(0.01)
    site.clock.now = T0 + timedelta(minutes=2)
    site.loop.request("car")
    await asyncio.sleep(0.01)
    assert [reason for _, reason in site.loop.requests] == ["start"]
    arrive.set()
    await start
    await site.tick(timedelta(minutes=2, seconds=10))
    assert [reason for _, reason in site.loop.requests] == ["start", "car"]
