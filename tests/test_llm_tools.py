"""The read-only AI lookup tools (llm_tools/) and the plan lookup they read (engine/planner/lookup.py).

Most tests run a real plan: the engine plans with fixed prices (the snapshot of test_departure_readiness), and the tools answer
from the lookup that plan published. The clock of the lookup is frozen, so the engine's plan time and the published
confirmation agree."""
from __future__ import annotations

import datetime
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import probatio
import pytest
from homeassistant.core import HomeAssistant, ServiceRegistry
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner import const, llm_tools
from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.coordinator import CJPCoordinator
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.control.readiness import REASON_CHOICE, REASON_HOURS, REASON_LIMIT, REASON_QUIET, TRIP, WORK
from custom_components.cable_juice_planner.engine.planner import lookup as lookup_module
from custom_components.cable_juice_planner.engine.planner.lookup import FAILED, _Prices

from .conftest import async_setup, make_entry
from .test_departure_readiness import _at, _workday
from .test_departure_readiness import _snap as _plan_snap
from .engine_helpers import OPTIONS, PLUGGED_IN, TEXTS

TZ = ZoneInfo("Europe/Copenhagen")
CONTEXT = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)
# the engine's plan time _at(3) (03:00 local, summer time) is 01:00 UTC: the lookup's clock is frozen there
PLAN_UTC = datetime.datetime(2026, 10, 22, 1, 0, tzinfo=datetime.UTC)
NOW = datetime.datetime(2026, 10, 22, 3, 0, tzinfo=TZ)  # the same moment, as the tools see it
COST_NOW = datetime.datetime(2026, 12, 29, 12, 0, tzinfo=TZ)


MIN = datetime.timedelta(minutes=1)


def _stamp_before(minutes: int, now: datetime.datetime = NOW) -> str:
    return (now - datetime.timedelta(minutes=minutes)).isoformat()


def _battery(measured: float | None = 40.0, plan: float | None = 40.0, source: str | None = "car", reason: str | None = None) -> dict:
    return {"measured_percent": measured, "plan_percent": plan, "plan_source": source, "reason": reason}


def _lookup(**overrides: Any) -> dict[str, Any]:
    """A lookup as lookup.py publishes it, confirmed a minute ago, with the cron of 5 minutes (stale after 15)."""
    lookup: dict[str, Any] = {
        "calculated_at": _stamp_before(20),
        "confirmed_at": _stamp_before(1),
        "stale_after_minutes": 15,
        "plan_disabled": False,
        "charging_method": "fremsynet",
        "guest_on_charger": False,
        "currency": "DKK",
        "battery": _battery(),
        "connected": True,
        "charger": {"measured_watts": None},
        "house_unknown": False,
        "departures": [],
        "periods": [],
        "periods_total": 0,
        "periods_truncated": False,
        "covered_until": None,
    }
    lookup.update(overrides)
    return lookup


def _car(lookup: dict | None = None, data: dict | None = None, attributes: dict | None = None, guest: bool = False,
         away: bool = False, name: str = "Kia") -> SimpleNamespace:
    """A stand-in for the car's coordinator: the published data and attributes, and the charger's two flags."""
    attrs = {key: dict(value) for key, value in (attributes or {}).items()}
    if lookup is not None:
        attrs.setdefault("current_charging_rule", {})["lookup"] = lookup
    return SimpleNamespace(title=name, car_name=name, data=dict(data or {}), attributes=attrs,
                           charger_guest=lambda: guest, charger_away=lambda: away)


def _publish(coordinator: Any, data: dict[str, Any] | None = None, attributes: dict[str, dict[str, Any]] | None = None,
             lookup: dict[str, Any] | None = None) -> None:
    """What the coordinator publishes after a job (the event loop side of the engine's results)."""
    coordinator.data = dict(data or {})
    attrs = {key: dict(value) for key, value in (attributes or {}).items()}
    if lookup is not None:
        attrs.setdefault("current_charging_rule", {})["lookup"] = lookup
    coordinator.attributes = attrs


async def _call(hass: HomeAssistant, tool: str, **args: Any) -> dict[str, Any]:
    """The tool of the real API (llm.async_get_api), called directly."""
    instance = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    chosen = next(item for item in instance.tools if item.name == tool)
    result = await chosen.async_call(hass, llm.ToolInput(tool_name=tool, tool_args=args), CONTEXT)
    return result.data


@pytest.fixture
def coordinator(loaded_entry):
    return loaded_entry.runtime_data


@pytest.fixture
async def time_zone(hass: HomeAssistant):
    """Copenhagen, so the autumn and spring changes of the clocks (25 October and 29 March) are inside the test data."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    return dt_util.get_default_time_zone()


@pytest.fixture
def frozen_lookup_clock(monkeypatch):
    monkeypatch.setattr(lookup_module, "_utcnow", lambda: PLAN_UTC)


# ---------------------------------------------------------------------------- #
# a real plan: the engine plans with fixed prices, the lookup it publishes is read by the tools
# ---------------------------------------------------------------------------- #


def _snap(now: datetime.datetime, *, unit: str | None = "kr/kWh", guest: bool = False, **kwargs: Any):
    """The plan's snapshot (test_departure_readiness), with the buy price's unit (the currency) and the guest flag."""
    snap = _plan_snap(now, **kwargs)
    if unit is not None:
        snap.price_data["attributes"]["sensor.price"]["unit_of_measurement"] = unit
    snap.charger_guest = guest
    return snap


class Plan:
    """An engine started at <now>; cron() runs the charge job like the coordinator's cron, and lookup() is what it published."""

    def __init__(self, now: datetime.datetime, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
        started = self.engine.run_job(_snap(now, **kwargs), self.engine.startup, {})
        assert started.error is None, started.error

    def job(self, now: datetime.datetime, func, *args: Any, **kwargs: Any):
        return self.engine.run_job(_snap(now, **{**self.kwargs, **kwargs}), func, *args)

    def cron(self, now: datetime.datetime, **kwargs: Any) -> None:
        result = self.job(now, self.engine.charge_trigger, **kwargs)
        assert result.error is None, result.error

    def lookup(self) -> dict[str, Any]:
        return self.engine.own_attr("current_charging_rule", "lookup")

    def car(self, guest: bool = False) -> SimpleNamespace:
        """The published state as a coordinator would give it to the tools (the engine's own attributes)."""
        attributes = {key: value for key, value in {
            "current_charging_rule": {"lookup": self.lookup()},
        }.items()}
        return _car(attributes=attributes, guest=guest, data={"charger_action": "charge"})


async def test_a_real_plan_publishes_periods_with_source_currency_and_battery_added(hass: HomeAssistant, time_zone, frozen_lookup_clock) -> None:
    plan = Plan(_at(3), settings=_workday(datetime.time(8, 0)), level=20, **PLUGGED_IN)
    plan.cron(_at(3))
    lookup = plan.lookup()
    # the types the job publishes
    assert lookup["confirmed_at"] == PLAN_UTC.isoformat()
    assert lookup["calculated_at"] == PLAN_UTC.isoformat()
    assert set(lookup["battery"]) == {"measured_percent", "plan_percent", "plan_source", "reason"}
    assert lookup["currency"] == "DKK"  # from the buy sensor's unit, kr/kWh
    # no attribute of its own any more: the lookup carries calculated_at
    assert plan.engine.own_attr("current_charging_rule", "calculated_at", error_state=None) is None
    # the answer the plan tool gives, from that lookup
    answer = llm_tools._plan(plan.car(), NOW)
    periods = answer["periods"]
    assert answer["currency"] == "DKK"
    assert answer["plan"]["stale"] is False
    assert len(periods) == 9 and answer["periods_total"] == 9 and answer["periods_truncated"] is False
    first = periods[0]
    # the plan's clock is 03:30 (_at's default minute): the hour that has begun starts now, as the planner's merged periods do
    assert first["start"] == "2026-10-22T03:30:00+02:00"
    assert first["end"] == "2026-10-22T04:00:00+02:00"
    assert first["kwh"] == 5.52
    assert first["battery_added_percent"] == 7.0  # the points this hour adds, not the level it reaches
    assert first["expected_battery_percent"] == 27.0  # the level the battery is expected to have at the end
    assert first["price_per_kwh"] == 1.03
    assert first["price_source"] == "published"
    # a period that is cut short is not stretched to the hour
    assert periods[4]["end"] == "2026-10-22T07:46:47.608696+02:00"


async def test_the_departure_statuses_follow_the_plans_own_shortfall(hass: HomeAssistant, time_zone, frozen_lookup_clock) -> None:
    short = Plan(_at(3), settings=_workday(datetime.time(5, 0)), level=20, **PLUGGED_IN)
    short.cron(_at(3))
    [departure] = llm_tools._plan(short.car(), NOW)["departures"][:1]
    assert departure["departure"] == "2026-10-22T05:00:00+02:00"
    assert departure["status"] == "not_expected_ready"
    assert departure["reason"] == "too_few_hours"
    assert departure["missing_percent"] >= 2.0

    enough = Plan(_at(3), settings=_workday(datetime.time(8, 0)), level=20, **PLUGGED_IN)
    enough.cron(_at(3))
    [departure] = llm_tools._plan(enough.car(), NOW)["departures"][:1]
    assert departure["status"] == "no_shortfall_found"  # an estimate, never a guarantee
    assert "missing_percent" not in departure


async def test_a_trip_and_a_work_day_on_one_day_tell_only_the_recorded_shortfall(hass: HomeAssistant, time_zone, frozen_lookup_clock) -> None:
    """The plan records one shortfall per day: the trip (600 km at 14:00) is short, and the plan records it for the work
    departure at 08:00 (the trip's need is charged to that day). The work departure is told; the trip is unknown."""
    trip = {"trip_date_time": _at(14, 0), "trip_homecoming_date_time": _at(20, 0), "trip_range_needed": 600.0}
    plan = Plan(_at(3), settings={**_workday(datetime.time(8, 0)), **trip}, level=20, **PLUGGED_IN)
    plan.cron(_at(3))
    departures: dict[str, dict] = {}
    for item in llm_tools._plan(plan.car(), NOW)["departures"]:
        departures.setdefault(item["kind"], item)  # the next one of each kind (the later work day comes after it)
    assert departures[TRIP]["departure"] == "2026-10-22T14:00:00+02:00"
    # the plan recorded its one shortfall for the work departure (the trip's need is charged to that day): the work departure
    # is told, the trip on the same day is not claimed either way
    assert departures[WORK]["status"] == "not_expected_ready", departures[WORK]
    assert departures[WORK]["reason"] == "charge_limit"
    assert departures[TRIP]["status"] == "unknown"
    assert departures[TRIP]["reason"] == "day_has_another_shortfall"


SUN, MON, TUE, FRI = datetime.date(2026, 10, 25), datetime.date(2026, 10, 26), datetime.date(2026, 10, 27), datetime.date(2026, 10, 30)


def _freeze_clock(monkeypatch, local: datetime.datetime) -> None:
    """The lookup's clock at a local wall time (the plan's own time), so the tools judge the plan as fresh."""
    monkeypatch.setattr(lookup_module, "_utcnow", lambda: local.replace(tzinfo=TZ).astimezone(datetime.UTC))


def _departure_of(departures: list[dict], kind: str) -> dict:
    """The next departure of one kind (the tools list the departures in order)."""
    return next(item for item in departures if item["kind"] == kind)


async def test_a_work_day_inside_a_trip_over_several_days_is_not_told_as_no_shortfall(hass: HomeAssistant, time_zone, monkeypatch) -> None:
    """Sunday: a trip Monday to Friday and work on Tuesday. The planner knows the car is away on Tuesday (work_on_trip)."""
    now = _at(18, 0, day=SUN)
    _freeze_clock(monkeypatch, now)
    settings = {
        "workplan_charging": True, "workday_tuesday": True, "workday_departure_tuesday": datetime.time(7),
        "workday_distance_needed_tuesday": 150.0, "trip_range_needed": 600.0,
        "trip_date_time": _at(7, 0, day=MON), "trip_homecoming_date_time": _at(18, 0, day=FRI),
    }
    plan = Plan(now, settings=settings, level=20, **PLUGGED_IN)
    plan.cron(now)
    assert plan.engine.charging_plan[2]["work_on_trip"] is True  # Tuesday
    answer = llm_tools._plan(plan.car(), now.replace(tzinfo=TZ))
    work = _departure_of(answer["departures"], WORK)
    assert work["departure"] == "2026-10-27T07:00:00+01:00"
    assert work["status"] == "unknown"
    assert work["reason"] == "work_day_on_a_trip"


async def test_a_trip_over_before_the_work_departure_does_not_make_the_work_day_unknown(hass: HomeAssistant, time_zone, monkeypatch) -> None:
    """Tuesday: a short trip from 05:00 to 06:00 and work at 08:00. The car is home again for the work departure."""
    now = _at(18, 0, day=SUN)
    _freeze_clock(monkeypatch, now)
    settings = {
        "workplan_charging": True, "workday_tuesday": True, "workday_departure_tuesday": datetime.time(8),
        "workday_distance_needed_tuesday": 150.0, "trip_range_needed": 10.0,
        "trip_date_time": _at(5, 0, day=TUE), "trip_homecoming_date_time": _at(6, 0, day=TUE),
    }
    plan = Plan(now, settings=settings, level=20, **PLUGGED_IN)
    plan.cron(now)
    assert plan.engine.charging_plan[2]["work_on_trip"] is False
    answer = llm_tools._plan(plan.car(), now.replace(tzinfo=TZ))
    work = _departure_of(answer["departures"], WORK)
    assert work.get("reason") != "work_day_on_a_trip"
    assert work["status"] == "no_shortfall_found"


async def test_a_work_and_a_trip_at_the_same_time_with_a_shortfall_are_told_by_kind(hass: HomeAssistant, time_zone, monkeypatch) -> None:
    """Tuesday: work and a 600 km trip both at 07:00. The planner records one shortfall for the day: it is told for its own kind,
    and the other kind is unknown. Neither is called a work day on a trip, and no shortfall is hidden."""
    now = _at(18, 0, day=SUN)
    _freeze_clock(monkeypatch, now)
    settings = {
        "workplan_charging": True, "workday_tuesday": True, "workday_departure_tuesday": datetime.time(7),
        "workday_distance_needed_tuesday": 150.0, "trip_range_needed": 600.0,
        "trip_date_time": _at(7, 0, day=TUE), "trip_homecoming_date_time": _at(18, 0, day=TUE),
    }
    plan = Plan(now, settings=settings, level=20, **PLUGGED_IN)
    plan.cron(now)
    assert plan.engine.charging_plan[2]["work_on_trip"] is False  # the trip starts at the work departure: not away at it
    answer = llm_tools._plan(plan.car(), now.replace(tzinfo=TZ))
    work, trip = _departure_of(answer["departures"], WORK), _departure_of(answer["departures"], TRIP)
    assert work["departure"] == trip["departure"] == "2026-10-27T07:00:00+01:00"
    statuses = {work["status"], trip["status"]}
    assert "not_expected_ready" in statuses  # the recorded shortfall is told
    assert "no_shortfall_found" not in statuses
    assert work["reason"] != "work_day_on_a_trip" and trip["reason"] != "work_day_on_a_trip"


async def test_a_failed_plan_after_a_good_one_publishes_the_failure(hass: HomeAssistant, time_zone, frozen_lookup_clock, monkeypatch) -> None:
    plan = Plan(_at(3), settings=_workday(datetime.time(8, 0)), level=20, **PLUGGED_IN)
    plan.cron(_at(3))
    assert plan.lookup()["periods"]

    def broken(*args, **kwargs):
        raise RuntimeError("internal detail of the planner")

    monkeypatch.setattr(plan.engine, "build_charging_plan", broken)
    result = plan.job(_at(3), plan.engine.cheap_grid_charge_hours, True)
    assert result.error is not None  # the error goes on unchanged
    assert plan.lookup() == {"error": FAILED}
    answer = llm_tools._plan(plan.car(), NOW)
    assert answer["periods"] == {"available": False, "reason": FAILED}
    assert answer["plan"]["stale"] is None
    assert "internal detail" not in str(answer)


async def test_no_plan_this_time_is_published_as_unavailable(hass: HomeAssistant, time_zone, frozen_lookup_clock, monkeypatch) -> None:
    plan = Plan(_at(3), settings=_workday(datetime.time(8, 0)), level=20, **PLUGGED_IN)
    plan.cron(_at(3))
    monkeypatch.setattr(plan.engine, "prepare_charging_plan", lambda: None)
    result = plan.job(_at(3), plan.engine.cheap_grid_charge_hours, True)
    assert result.error is None
    assert plan.lookup() == {"unavailable": "no_plan"}
    answer = llm_tools._plan(plan.car(), NOW)
    assert answer["battery"] == {"available": False, "reason": "no_plan"}
    assert answer["periods"] == {"available": False, "reason": "no_plan"}


async def test_a_guest_on_the_charger_is_a_reason_of_its_own_through_the_engine(hass: HomeAssistant, time_zone, frozen_lookup_clock) -> None:
    plan = Plan(_at(3), settings=_workday(datetime.time(8, 0)), level=20, **PLUGGED_IN)
    plan.cron(_at(3), guest=True)
    lookup = plan.lookup()
    assert lookup["guest_on_charger"] is True
    assert lookup["plan_disabled"] is True
    answer = llm_tools._plan(plan.car(guest=True), NOW)
    assert answer["departures"] == {"available": False, "reason": "guest_car_on_charger"}
    assert answer["periods"] == {"available": False, "reason": "charger_not_this_cars_now"}
    assert answer["charger"]["reason"] == "guest_car_on_charger"


async def test_planning_switched_off_says_so_and_names_the_method(hass: HomeAssistant, time_zone, frozen_lookup_clock) -> None:
    plan = Plan(_at(3), settings={"charging_method": const.CHARGING_METHOD_OFF}, level=20, **PLUGGED_IN)
    plan.cron(_at(3))
    answer = llm_tools._plan(plan.car(), NOW)
    assert answer["departures"] == {"available": False, "reason": "plan_disabled", "charging_method": const.CHARGING_METHOD_OFF}
    assert answer["periods"] == {"available": False, "reason": "plan_disabled", "charging_method": const.CHARGING_METHOD_OFF}


async def test_a_stale_plan_gives_the_battery_its_time_and_withholds_what_is_now(hass: HomeAssistant, time_zone, frozen_lookup_clock) -> None:
    plan = Plan(_at(3), settings=_workday(datetime.time(5, 0)), level=20, **PLUGGED_IN)
    plan.cron(_at(3))
    later = NOW + datetime.timedelta(hours=2)  # the cron has not confirmed the plan for two hours
    car = plan.car()
    car.data["charger_action"] = "charge"
    answer = llm_tools._status(car, later)
    assert answer["plan"]["stale"] is True
    assert answer["battery"]["as_of"] == PLAN_UTC.astimezone(TZ).isoformat()
    assert answer["action_now"]["available"] is False
    assert answer["action_now"]["reason"] == "plan_not_confirmed_recently"
    assert answer["action_now"]["last_known"] == "charge"
    assert answer["connected"] == {"available": False, "reason": "plan_not_confirmed_recently"}
    assert answer["charging_limit_percent"] == {"available": False, "reason": "plan_not_confirmed_recently"}
    assert answer["departures"] == {"available": False, "reason": "plan_not_confirmed_recently"}
    plan_answer = llm_tools._plan(car, later)
    assert plan_answer["periods"] == {"available": False, "reason": "plan_not_confirmed_recently"}


async def test_the_lookup_job_failure_is_contained_and_logged_once(monkeypatch, caplog) -> None:
    stored: dict[str, Any] = {}

    def broken(engine):
        raise RuntimeError("internal detail")

    engine = SimpleNamespace(set_attr=lambda key, attr, value: stored.__setitem__(attr, value), now=lambda: NOW.replace(tzinfo=None))
    monkeypatch.setattr(lookup_module, "_lookup", broken)
    caplog.set_level(logging.DEBUG)
    lookup_module.publish_lookup(engine, built=True)  # never raises
    assert stored["lookup"] == {"error": FAILED}
    lookup_module.publish_lookup(engine, built=False)
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING and "plan lookup" in record.getMessage()]
    assert len(warnings) == 1  # the first failure is a warning, a repeated one only a debug line
    assert "internal detail" not in str(stored)


async def test_publishing_never_raises_even_when_the_engine_cannot_store(monkeypatch) -> None:
    def refuse(key, attr, value):
        raise RuntimeError("cannot store")

    engine = SimpleNamespace(set_attr=refuse)
    lookup_module.publish_lookup_failed(engine)
    lookup_module.publish_lookup_unavailable(engine, "no_plan")


# ---------------------------------------------------------------------------- #
# registration: first in a car's setup, kept over unload, reload and a failed setup, removed with the last car
# ---------------------------------------------------------------------------- #


def _apis(hass: HomeAssistant) -> list:
    return [api for api in llm.async_get_apis(hass) if api.id == DOMAIN]


async def test_registered_once_with_the_name_of_the_product(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    apis = _apis(hass)
    assert len(apis) == 1
    assert apis[0].name == llm_tools.API_NAME


async def test_reload_keeps_the_api_and_the_tools_answer(hass: HomeAssistant, loaded_entry: MockConfigEntry, coordinator) -> None:
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert len(_apis(hass)) == 1


async def test_unload_keeps_the_api_and_the_tools_say_not_loaded(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    await hass.config_entries.async_unload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert len(_apis(hass)) == 1
    assert await _call(hass, "cable_juice_planner_plan") == {"available": False, "reason": "not_loaded"}


async def test_a_failed_setup_still_leaves_the_api_registered(hass: HomeAssistant, monkeypatch) -> None:
    async def broken(self, *args, **kwargs):
        raise RuntimeError("setup broke")

    monkeypatch.setattr(CJPCoordinator, "async_setup", broken)
    entry = make_entry("failing")
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(_apis(hass)) == 1
    assert await _call(hass, "cable_juice_planner_status") == {"available": False, "reason": "not_loaded"}


async def test_two_entries_the_api_goes_with_the_last_removed_car(hass: HomeAssistant, loaded_entry: MockConfigEntry, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)  # removing a car exports a backup: keep it out of the shared test config
    second = make_entry("guest_test")
    await async_setup(hass, second)
    assert len(_apis(hass)) == 1

    await hass.config_entries.async_remove(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert len(_apis(hass)) == 1  # the second car is still there

    await hass.config_entries.async_remove(second.entry_id)
    await hass.async_block_till_done()
    assert not _apis(hass)


async def test_registration_failure_is_logged_and_does_not_raise(hass: HomeAssistant, monkeypatch, caplog) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("no llm here")

    monkeypatch.setattr(llm, "async_register_api", broken)
    hass.data.pop(DOMAIN, None)
    llm_tools.async_register_llm_api(hass)  # never raises
    assert "Could not register the Cable Juice Planner AI tools" in caplog.text
    assert llm_tools._REGISTERED_KEY not in hass.data.get(DOMAIN, {})


async def test_tools_are_read_only_and_closed_world(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    instance = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    assert [tool.name for tool in instance.tools] == [
        "cable_juice_planner_status", "cable_juice_planner_plan", "cable_juice_planner_costs",
    ]
    for tool in instance.tools:
        assert tool.integration == DOMAIN
        if hasattr(llm, "ToolAnnotations"):
            assert tool.annotations.read_only is True
            assert tool.annotations.destructive is False
            assert tool.annotations.open_world is False


async def test_parameters_convert_to_an_openapi_schema(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    """The schema of the tools is converted the way the conversation integrations do (probatio.to_openapi). The changing tools' fields
    are exact: a name, the two times, a distance or a level (one of them), and the code; the two times are required."""
    instance = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    for tool in instance.tools:
        schema = probatio.to_openapi(tool.parameters, openapi_version="3.1.0")
        assert schema["type"] == "object"
    control = await llm.async_get_api(hass, f"{DOMAIN}_control", CONTEXT)
    by_name = {tool.name: probatio.to_openapi(tool.parameters, openapi_version="3.1.0") for tool in control.tools}
    assert set(by_name["cable_juice_planner_set_trip"]["properties"]) == {"name", "departure", "homecoming", "distance", "level", "confirmation"}
    assert set(by_name["cable_juice_planner_set_trip"].get("required", [])) == {"departure", "homecoming"}
    assert set(by_name["cable_juice_planner_clear_trip"]["properties"]) == {"name", "confirmation"}
    assert by_name["cable_juice_planner_clear_trip"].get("required", []) == []


async def test_async_call_tool_through_the_api(hass: HomeAssistant, coordinator, monkeypatch) -> None:
    """The path a conversation agent takes: async_call_tool. Its trace import (the conversation component, which needs hassil,
    not installed in the test environment) is stubbed for this test only; the tool lookup and the result are the real ones."""
    trace = types.ModuleType("homeassistant.components.conversation")

    class ConversationTraceEventType:
        TOOL_CALL = "tool_call"

    trace.ConversationTraceEventType = ConversationTraceEventType  # type: ignore[attr-defined]
    trace.async_conversation_trace_append = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "homeassistant.components.conversation", trace)
    # the tools read the real clock here (no frozen clock in this test): the confirmation is a minute before it
    real_now = dt_util.now()
    _publish(coordinator, data={"charger_action": "stop"},
             lookup=_lookup(confirmed_at=(real_now - MIN).isoformat(), calculated_at=(real_now - MIN).isoformat()))
    instance = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    result = await instance.async_call_tool(llm.ToolInput(tool_name="cable_juice_planner_status", tool_args={}))
    assert result.error is False
    assert result.data["cars"][0]["action_now"] == "stop"


async def test_no_service_is_called(hass: HomeAssistant, coordinator, monkeypatch) -> None:
    calls: list[tuple] = []
    original = ServiceRegistry.async_call

    async def spy(self, *args, **kwargs):
        calls.append(args)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ServiceRegistry, "async_call", spy)
    _publish(coordinator, data={"charger_action": "stop"}, lookup=_lookup())
    for tool in ("cable_juice_planner_status", "cable_juice_planner_plan", "cable_juice_planner_costs"):
        await _call(hass, tool)
    assert calls == []


async def test_a_failing_tool_is_contained(hass: HomeAssistant, coordinator, monkeypatch) -> None:
    def broken(coordinator, now):
        raise KeyError("internal detail")

    monkeypatch.setattr(llm_tools.tools, "_status", broken)
    instance = await llm.async_get_api(hass, DOMAIN, CONTEXT)
    chosen = next(item for item in instance.tools if item.name == "cable_juice_planner_status")
    result = await chosen.async_call(hass, llm.ToolInput(tool_name="cable_juice_planner_status", tool_args={}), CONTEXT)
    assert result.error is True
    assert result.data == {"available": False, "reason": "lookup_failed"}
    assert "internal detail" not in str(result.data)


async def test_bad_arguments_do_not_raise(hass: HomeAssistant, coordinator) -> None:
    answer = await _call(hass, "cable_juice_planner_plan", name=12)
    assert len(answer["cars"]) == 1


# ---------------------------------------------------------------------------- #
# the answers, from a published lookup (stand-in cars)
# ---------------------------------------------------------------------------- #


def test_status_answers_from_the_published_lookup() -> None:
    car = _car(_lookup(), data={"charger_action": "charge", "charging_watts": 7360.4, "charging_limit": 80,
                                "current_charging_rule": "🔋 Cheap **hours** before 07:00"},
               attributes={"charger_action": {"mode": "normal", "charger_enabled": True, "site_limited": False,
                                              "updated": _stamp_before(2)}})
    answer = llm_tools._status(car, NOW)
    assert answer["action_now"] == "charge"
    assert answer["battery"]["measured_percent"] == 40.0
    assert answer["battery"]["plan_percent"] == 40.0
    assert answer["connected"] is True
    assert answer["charging_limit_percent"] == 80.0
    assert answer["requested_watts"] == 7360
    assert answer["reason"] == "Cheap hours before 07:00"  # no emoji, no markup
    assert answer["currency"] == "DKK"
    assert answer["plan"]["stale"] is False
    assert "entity_id" not in str(answer)


def test_the_charger_mode_says_a_failed_charge_not_the_words_of_a_reason() -> None:
    failed = _car(_lookup(), data={"charger_action": "stop", "current_charging_rule": "Charging failed: no plan"},
                  attributes={"charger_action": {"mode": "error"}})
    failed_now = llm_tools._status(failed, NOW)["action_now"]
    # the known action stays, with the mode and the fallback's note (the charge control's own words)
    assert failed_now["action"] == "stop"
    assert failed_now["mode"] == "error"
    assert "maximum as a fallback" in failed_now["note"]
    assert "Charging failed" not in str(failed_now)
    # a failed plan the load balancing has no (or less) current for: the mode is normal, and the failure is told all the same
    for action, limited, words in (("stop", True, "stopped"), ("charge", True, "load balancing has"), ("charge", False, "maximum as a fallback")):
        car = _car(_lookup(), data={"charger_action": action}, attributes={"charger_action": {"mode": "normal", "plan_failed": True, "site_limited": limited}})
        status, plan = llm_tools._status(car, NOW), llm_tools._plan(car, NOW)
        assert status["action_now"]["action"] == action and status["plan_failed"] is True and plan["plan_failed"] is True
        assert words in status["action_now"]["note"] and words in plan["note"]
        assert status["mode"] == plan["mode"] == "normal"
    normal =_car(_lookup(), data={"charger_action": "stop", "current_charging_rule": "Charging failed: no plan"},
                  attributes={"charger_action": {"mode": "normal"}})
    assert llm_tools._status(normal, NOW)["reason"] == "Charging failed: no plan"  # a reason is text, not judged


def test_an_old_confirmation_is_stale_and_no_action_is_presented_as_now() -> None:
    car = _car(_lookup(confirmed_at=_stamp_before(90), calculated_at=_stamp_before(120)), data={"charger_action": "charge"})
    answer = llm_tools._status(car, NOW)
    assert answer["plan"]["stale"] is True
    assert answer["action_now"]["available"] is False
    assert answer["action_now"]["reason"] == "plan_not_confirmed_recently"
    assert answer["action_now"]["last_known"] == "charge"  # said as last known, not as now
    assert "reason" not in answer


def test_no_action_when_it_cannot_be_told_whether_the_plan_is_current() -> None:
    car = _car(_lookup(confirmed_at=None, stale_after_minutes=None), data={"charger_action": "stop"})
    answer = llm_tools._status(car, NOW)
    assert answer["plan"]["stale"] is None
    assert answer["action_now"] == {"available": False, "reason": "not_known_to_be_current", "last_known": "stop", "as_of": None}


def test_the_level_now_is_the_measured_one_and_none_is_never_zero() -> None:
    car = _car(_lookup(battery=_battery(measured=None, plan=45.0, source=None, reason="car_level_not_available_now"),
                       connected=None), data={"charger_action": "stop"})
    answer = llm_tools._status(car, NOW)
    assert answer["battery"]["measured_percent"] is None
    assert answer["battery"]["reason"] == "car_level_not_available_now"
    assert answer["connected"] is None


def test_a_calculation_that_failed_says_so() -> None:
    car = _car({"error": FAILED}, data={"charger_action": "charge"})
    status = llm_tools._status(car, NOW)
    plan = llm_tools._plan(car, NOW)
    assert status["battery"] == {"available": False, "reason": FAILED}
    assert plan["periods"] == {"available": False, "reason": FAILED}
    assert status["plan"]["stale"] is None


def test_an_unavailable_plan_gives_its_reason() -> None:
    plan = llm_tools._plan(_car({"unavailable": "no_plan"}), NOW)
    assert plan["periods"] == {"available": False, "reason": "no_plan"}
    assert plan["departures"] == {"available": False, "reason": "no_plan"}


def test_no_lookup_yet_says_not_calculated() -> None:
    car = _car(None)
    plan = llm_tools._plan(car, NOW)
    assert plan["plan"] == {"calculated_at": None, "confirmed_at": None, "stale": None}
    assert plan["periods"] == {"available": False, "reason": "not_calculated_yet"}
    assert plan["departures"] == {"available": False, "reason": "not_calculated_yet"}
    assert plan["battery"] == {"available": False, "reason": "not_calculated_yet"}


def test_the_charging_limit_is_the_one_the_car_has_now_not_the_one_of_the_last_plan() -> None:
    car = _car(_lookup(), data={"charger_action": "charge", "charging_limit": 90})
    assert llm_tools._status(car, NOW)["charging_limit_percent"] == 90.0


def test_the_plan_periods_are_those_still_ahead_and_say_the_car_is_assumed_connected() -> None:
    periods = [
        {"start": "2026-10-22T02:00:00+02:00", "end": "2026-10-22T02:30:00+02:00", "price_source": "published"},
        {"start": "2026-10-22T03:00:00+02:00", "end": "2026-10-22T04:00:00+02:00", "price_source": "forecast"},
    ]
    plan = llm_tools._plan(_car(_lookup(periods=periods, periods_total=2)), NOW)
    assert [period["price_source"] for period in plan["periods"]] == ["forecast"]
    assert plan["connected"] is True
    assert "assumes the car is connected" in plan["connected_note"]


def test_the_departures_that_have_passed_are_not_given() -> None:
    departures = [
        {"departure": "2026-10-22T02:00:00+02:00", "kind": WORK, "status": "no_shortfall_found"},
        {"departure": "2026-10-22T07:00:00+02:00", "kind": WORK, "status": "no_shortfall_found"},
    ]
    answer = llm_tools._plan(_car(_lookup(departures=departures)), NOW)
    assert [item["departure"] for item in answer["departures"]] == ["2026-10-22T07:00:00+02:00"]


def test_the_planner_reason_loses_its_emoji_and_markup_only() -> None:
    assert llm_tools._clean_reason("📟 **Smart** charging\n| 10 |") == "Smart charging 10"
    assert llm_tools._clean_reason("   ") is None
    assert llm_tools._clean_reason(None) is None


def test_another_car_on_the_shared_charger_is_not_reported_and_no_car_is_named() -> None:
    later = (NOW + datetime.timedelta(hours=5)).isoformat()
    lookup = _lookup(periods=[{"start": "x"}], departures=[{"departure": later, "kind": WORK, "status": "no_shortfall_found"}])
    car = _car(lookup, data={"charger_action": "charge", "charging_watts": 11000}, away=True)
    status = llm_tools._status(car, NOW)
    assert status["charger"]["reason"] == "this_car_not_on_charger"  # neutral: no other car is named or implied
    assert "action_now" not in status and "requested_watts" not in status
    plan = llm_tools._plan(car, NOW)
    # the car's own level and departures stay; no period is presented as something that can charge now
    assert plan["battery"]["measured_percent"] == 40.0
    assert plan["departures"][0]["status"] == "no_shortfall_found"
    assert plan["periods"] == {"available": False, "reason": "charger_not_this_cars_now"}


def test_a_guest_car_on_the_charger_is_not_reported() -> None:
    plan = llm_tools._plan(_car(_lookup(periods=[{"start": "x"}]), guest=True), NOW)
    assert plan["charger"]["reason"] == "guest_car_on_charger"
    assert plan["periods"] == {"available": False, "reason": "charger_not_this_cars_now"}


def test_requested_watts_are_what_cjp_asks_and_the_measured_ones_come_with_their_time() -> None:
    lookup = _lookup(charger={"measured_watts": 6900.0})
    status = llm_tools._status(_car(lookup, data={"charger_action": "charge", "charging_watts": 11040.0}), NOW)
    assert status["requested_watts"] == 11040
    assert status["charger_power"] == {"measured_watts": 6900.0, "as_of": status["plan"]["confirmed_at"]}


def test_an_unknown_name_lists_the_valid_names() -> None:
    cars = [_car(name="Kia"), _car(name="Zoe")]
    chosen, unknown = llm_tools._select(cars, "Nobody")
    assert chosen == []
    assert unknown == {"available": False, "reason": "unknown_name", "valid_names": ["Kia", "Zoe"]}


def test_two_cars_with_one_name_are_both_answered() -> None:
    cars = [_car(name="Kia"), _car(name="kia")]
    chosen, unknown = llm_tools._select(cars, " KIA ")
    assert unknown is None
    assert chosen == cars


# ---------------------------------------------------------------------------- #
# costs: the calendar months named, a month without charging not zero, the saving only when compared
# ---------------------------------------------------------------------------- #


def _month(month: str, kwh: float, cost: float | None, sessions: int, compared: float = 10.0, saving: float | None = 5.0,
           solar: float = 40.0) -> dict:
    return {"month": month, "kwh": kwh, "cost": cost, "grid": kwh - solar, "solar": solar, "unit_price": 1.5,
            "saving_daily": saving, "compared_kwh": compared, "charging_sessions": sessions}


def test_costs_name_the_calendar_months_and_mark_only_the_saving_as_estimate() -> None:
    months = [_month("2026-11", 100.0, 150.0, 4), _month("2026-12", 20.0, None, 1)]
    car = _car(attributes={"economy": {"months": months, "total": {"kwh": 120.0, "cost": None, "saving_daily": 5.0,
                                                                   "compared_kwh": 10.0}}})
    answer = llm_tools._costs(car, COST_NOW)
    assert answer["previous_month"]["month"] == "2026-11"
    assert answer["previous_month"]["period"] == "calendar month"
    assert answer["previous_month"]["solar_share_percent"] == 40.0
    assert answer["previous_month"]["saving_against_daily_charging"] == {"value": 5.0, "estimate": True}
    assert answer["latest_month"]["period"] == "calendar month, recorded so far"
    assert answer["latest_month"]["cost"] is None
    assert "usable price" in answer["latest_month"]["cost_null_reason"]
    assert answer["all_recorded_months"]["period"] == "the last 13 recorded months"
    assert answer["all_recorded_months"]["cost"] is None
    assert "13" in answer["history"]


def test_a_month_without_charging_or_not_recorded_is_unavailable_not_zero() -> None:
    months = [_month("2026-11", 100.0, 150.0, 4), _month("2026-12", 0.0, 0.0, 0, compared=0.0, saving=None, solar=0.0)]
    answer = llm_tools._costs(_car(attributes={"economy": {"months": months}}), COST_NOW)
    assert answer["latest_month"] == {"available": False, "reason": "no_charging_recorded", "month": "2026-12",
                                      "period": "calendar month, recorded so far"}
    only_old = llm_tools._costs(_car(attributes={"economy": {"months": [_month("2026-10", 5.0, 6.0, 1)]}}), COST_NOW)
    assert only_old["latest_month"]["available"] is False
    assert only_old["previous_month"]["reason"] == "no_charging_recorded"  # no November row: not zero


def test_the_saving_is_not_known_when_nothing_was_compared() -> None:
    months = [_month("2026-12", 20.0, 30.0, 2, compared=0.0, saving=0.0)]
    total = {"kwh": 20.0, "cost": 30.0, "saving_daily": 0.0, "compared_kwh": 0.0}
    answer = llm_tools._costs(_car(attributes={"economy": {"months": months, "total": total}}), COST_NOW)
    assert answer["latest_month"]["saving_against_daily_charging"] is None
    assert answer["all_recorded_months"]["saving_against_daily_charging"] is None


def test_costs_without_history_say_so() -> None:
    answer = llm_tools._costs(_car(attributes={"economy": {"months": []}}), COST_NOW)
    assert answer["months"] == {"available": False, "reason": "no_recorded_charging_yet"}


# ---------------------------------------------------------------------------- #
# the connection: the car's cable and port, and the charger's status when it is this car's charger
# ---------------------------------------------------------------------------- #


def _connection_engine(states: dict[str, Any], away: bool = False, home: bool = True, configured: bool = True,
                       guest: bool = False) -> SimpleNamespace:
    def get_state(entity_id, try_history=True, float_type=False, error_state="unknown"):
        return states.get(entity_id, error_state)

    config = {
        "ev_car": {"entity_ids": {"charge_cable_entity_id": "sensor.cable", "charge_port_door_entity_id": "sensor.port"}},
        "charger": {"entity_ids": {"status_entity_id": "sensor.status", "charger_power_entity_id": "sensor.power"}},
    }
    return SimpleNamespace(
        is_ev_configured=lambda: configured, is_entity_configured=lambda entity_id: True, get_state=get_state, config=config,
        is_ev_home=lambda: home,
        _snap=SimpleNamespace(charger_away=away, charger_guest=guest, states={}, units={}),
    )


@pytest.mark.parametrize(("states", "away", "expected"), [
    ({"sensor.cable": "on"}, False, True),
    ({"sensor.cable": "off", "sensor.port": "off", "sensor.status": "charging"}, False, True),
    ({"sensor.cable": "off", "sensor.port": "off", "sensor.status": "charging"}, True, False),
    ({"sensor.cable": "off", "sensor.port": "off", "sensor.status": "off"}, False, False),
    ({"sensor.cable": "unknown", "sensor.port": "unavailable", "sensor.status": "unknown"}, False, None),
])
def test_connected_is_false_only_for_a_known_unplugged_car(states: dict, away: bool, expected: bool | None) -> None:
    assert lookup_module._connected(_connection_engine(states, away)) is expected


@pytest.mark.parametrize(("status", "away", "guest", "expected"), [
    ("charging", False, False, True),  # a car without its integration: the charger's status is its connection
    ("ready", False, False, True),
    ("off", False, False, False),
    ("unknown", False, False, None),
    ("charging", True, False, None),  # the charger is another car's
    ("charging", False, True, None),  # a guest's car is on it
])
def test_a_car_without_its_integration_is_judged_by_its_charger(status: str, away: bool, guest: bool, expected: bool | None) -> None:
    engine = _connection_engine({"sensor.status": status}, away=away, configured=False, guest=guest)
    assert lookup_module._connected(engine) is expected


def test_a_configured_car_that_is_not_home_has_no_connection_and_no_charger_power() -> None:
    """A visitor on a non-shared charger, or a car plugged in at work: what is plugged in is not this car's here."""
    states = {"sensor.cable": "on", "sensor.status": "charging"}
    away_engine = _connection_engine(states, home=False)
    away_engine._snap.states["sensor.power"] = "6900.0"
    away_engine._snap.units["sensor.power"] = "W"
    assert lookup_module._measured_watts(away_engine) is None
    lookup = _lookup(connected=None, connected_reason="car_not_home", charger={"measured_watts": None})
    answer = llm_tools._status(_car(lookup, data={"charger_action": "stop"}), NOW)
    assert answer["connected"] == {"available": False, "reason": "car_not_home"}
    assert answer["charger_power"] == {"available": False, "reason": "car_not_home"}
    plan = llm_tools._plan(_car(lookup, data={"charger_action": "stop"}), NOW)
    assert plan["connected"] == {"available": False, "reason": "car_not_home"}


def test_a_configured_car_at_home_keeps_its_connection_and_power() -> None:
    engine = _connection_engine({"sensor.cable": "on"}, home=True)
    engine._snap.states["sensor.power"] = "6900.0"
    engine._snap.units["sensor.power"] = "W"
    assert lookup_module._connected(engine) is True
    assert lookup_module._measured_watts(engine) == 6900.0


# ---------------------------------------------------------------------------- #
# freshness on the second pass of the repeated autumn hour (the stamps are UTC)
# ---------------------------------------------------------------------------- #


def test_a_confirmation_in_the_second_autumn_pass_is_judged_in_real_time() -> None:
    # 25 October 2026: 02:30 happens twice in Copenhagen. The second pass (fold 1) is 01:30 UTC.
    second_pass = datetime.datetime(2026, 10, 25, 2, 30, fold=1, tzinfo=TZ)
    recent = llm_tools._freshness(_lookup(confirmed_at="2026-10-25T01:20:00+00:00"), second_pass)
    assert recent["stale"] is False  # ten minutes ago in real time, though the wall clock says the first pass
    old = llm_tools._freshness(_lookup(confirmed_at="2026-10-25T00:50:00+00:00"), second_pass)  # 02:50 first pass, 40 minutes ago
    assert old["stale"] is True


# ---------------------------------------------------------------------------- #
# the currency through each provider's own snapshot (create_price_provider(...).snapshot())
# ---------------------------------------------------------------------------- #


@pytest.mark.parametrize(("provider_name", "unit", "currency"), [
    ("stromligning", "kr/kWh", "DKK"),
    ("energidataservice", "kr/kWh", "DKK"),
    ("energypriceforecast", "EUR/kWh", "EUR"),
    ("spotforecast", "EUR/kWh", "EUR"),
    ("elprognos", "SEK/kWh", "SEK"),
    ("wattcast", "ct/kWh", "EUR"),  # the one subunit sensor accepted (the source's own unit)
    ("epexspot", "EUR/kWh", "EUR"),
    ("gespot", "EUR/kWh", "EUR"),
    ("octopus", "GBP/kWh", "GBP"),
    ("nordpool", "NOK/kWh", "NOK"),
])
def test_the_currency_of_every_provider_comes_from_its_own_snapshot(provider_name: str, unit: str, currency: str) -> None:
    from custom_components.cable_juice_planner.prices.currency import buy_price_currency
    from custom_components.cable_juice_planner.prices.factory import PROVIDER_CLASSES, create_price_provider

    buy_key = PROVIDER_CLASSES[provider_name].buy_key
    entity_id = f"sensor.buy_{provider_name}"
    provider = create_price_provider({"prices": {"entity_ids": {buy_key: entity_id}}, "solar": {"production_price": -1.0}})
    state = SimpleNamespace(state="1.5", attributes={"unit_of_measurement": unit})
    provider.set_snapshot(provider.snapshot(lambda requested: state if requested == entity_id else None))
    assert buy_price_currency(provider) == currency


# ---------------------------------------------------------------------------- #
# the plan tool names an error mode, as the status tool does
# ---------------------------------------------------------------------------- #


def test_the_plan_tool_says_the_charge_control_failed_with_the_fallback() -> None:
    car = _car(_lookup(), data={"charger_action": "charge"}, attributes={"charger_action": {"mode": "error"}})
    answer = llm_tools._plan(car, NOW)
    assert answer["mode"] == "error"
    assert "maximum as a fallback" in answer["note"]
    assert llm_tools._plan(_car(_lookup(), data={"charger_action": "charge"}), NOW).get("note") is None


def test_the_measured_watts_come_from_the_snapshot_and_only_for_this_car() -> None:
    engine = _connection_engine({})
    engine._snap.states["sensor.power"] = "6900.0"
    engine._snap.units["sensor.power"] = "W"
    assert lookup_module._measured_watts(engine) == 6900.0
    engine._snap.states["sensor.power"] = "unavailable"
    assert lookup_module._measured_watts(engine) is None
    engine._snap.states["sensor.power"] = "6900.0"
    engine._snap.charger_away = True
    assert lookup_module._measured_watts(engine) is None


# ---------------------------------------------------------------------------- #
# the battery: measured now, the planning level apart, no default
# ---------------------------------------------------------------------------- #


def _battery_engine(configured: bool, measured: float | None, plan: float | None, not_entered: bool = False) -> SimpleNamespace:
    def get_state(entity_id, try_history=True, float_type=False, error_state="unknown"):
        return measured if measured is not None else error_state

    def battery_level(real: bool = False, unknown: float | None = 0.0):
        return plan

    return SimpleNamespace(
        is_ev_configured=lambda: configured,
        config={"ev_car": {"entity_ids": {"usable_battery_level_entity_id": "sensor.car_battery"}}},
        get_state=get_state,
        battery_level=battery_level,
        _virtual_level_not_entered=lambda level: not_entered,
    )


def test_a_car_with_no_level_now_has_no_measured_level_and_no_default() -> None:
    result = lookup_module._battery(_battery_engine(True, measured=None, plan=45.0))
    assert result == {"measured_percent": None, "plan_percent": 45.0, "plan_source": None, "reason": "car_level_not_available_now"}


def test_a_simulated_planning_level_is_not_the_level_now() -> None:
    result = lookup_module._battery(_battery_engine(True, measured=40.0, plan=52.0))
    assert result["measured_percent"] == 40.0
    assert result["plan_percent"] == 52.0
    assert result["plan_source"] == "simulated"


def test_an_unknown_planning_level_stays_unknown() -> None:
    result = lookup_module._battery(_battery_engine(True, measured=None, plan=None))
    assert result["plan_percent"] is None
    assert result["reason"] == "battery_level_unknown"


def test_a_virtual_car_with_no_level_entered_is_unknown() -> None:
    result = lookup_module._battery(_battery_engine(False, measured=None, plan=0.0))
    assert result == {"measured_percent": None, "plan_percent": None, "plan_source": None, "reason": "battery_level_not_entered"}


def test_a_virtual_car_with_a_level_entered_or_counted_says_so() -> None:
    result = lookup_module._battery(_battery_engine(False, measured=None, plan=63.0))
    assert result["plan_percent"] == 63.0
    assert result["plan_source"] == "entered_or_counted"


# ---------------------------------------------------------------------------- #
# periods: the battery added, the expected level, the price sources, the merges, the repeated hour
# ---------------------------------------------------------------------------- #


def _periods_engine(rows: list[dict[str, Any]], prices: dict[datetime.datetime, float], sources: dict[datetime.datetime, str] | None = None,
                    forecast: list[dict] | None = None, guest: bool = False, disabled: bool = False) -> tuple[SimpleNamespace, _Prices]:
    def own_attr(key, attr):
        return {"charge_plan": rows, "battery_forecast": forecast}.get(attr)

    engine = SimpleNamespace(own_attr=own_attr, charger_guest=lambda: guest, plan_disabled=lambda: disabled,
                             charging_method=lambda: "off" if disabled else "fremsynet")
    stamps = dict(sources if sources is not None else {stamp: "energidataservice:real" for stamp in prices})
    grid = _Prices(grid=prices, sources=stamps, hours=frozenset(stamp.replace(minute=0) for stamp in prices))
    return engine, grid


def _quarter_rows(start: datetime.datetime, count: int, prices: list[float], added: float = 1.0) -> tuple[list[dict], dict]:
    rows, table = [], {}
    for index in range(count):
        stamp = start + datetime.timedelta(minutes=15 * index)
        table[stamp] = prices[index % len(prices)]
        rows.append({"time": stamp.isoformat(), "end": (stamp + datetime.timedelta(minutes=15)).isoformat(), "kwh": 0.5,
                     "battery_level": added, "price": table[stamp], "cost": 0.5 * table[stamp]})
    return rows, table


async def test_equal_quarters_merge_and_add_their_battery_and_a_quarter_stays_a_quarter(hass: HomeAssistant, time_zone) -> None:
    start = datetime.datetime(2026, 12, 29, 18, 0)
    rows, table = _quarter_rows(start, 4, [1.0], added=1.5)
    engine, prices = _periods_engine(rows, table)
    result = lookup_module._periods(engine, start, [], prices)
    assert result["periods_total"] == 1  # four equal quarters become one period
    only = result["periods"][0]
    assert only["kwh"] == 2.0
    assert only["battery_added_percent"] == 6.0  # the four quarters added together, not the last one's
    assert only["start"] == "2026-12-29T18:00:00+01:00"
    assert only["end"] == "2026-12-29T19:00:00+01:00"
    odd_rows, odd_table = _quarter_rows(start, 1, [1.0])
    engine, prices = _periods_engine(odd_rows, odd_table)
    single = lookup_module._periods(engine, start, [], prices)
    assert single["periods"][0]["end"] == "2026-12-29T18:15:00+01:00"  # not stretched to an hour


async def test_the_expected_level_is_taken_from_the_battery_forecast_only(hass: HomeAssistant, time_zone) -> None:
    start = datetime.datetime(2026, 12, 29, 10, 0)
    rows = [{"time": start.isoformat(), "end": (start + datetime.timedelta(hours=1)).isoformat(), "kwh": 3.0, "battery_level": 20.0,
             "price": 1.0, "cost": 3.0}]
    forecast = [{"time": start.isoformat(), "battery_level": 30.0}, {"time": "2026-12-29T11:00:00", "battery_level": 50.0}]
    engine, prices = _periods_engine(rows, {start: 1.0}, forecast=forecast)
    [period] = lookup_module._periods(engine, datetime.datetime(2026, 12, 29, 9, 0), [], prices)["periods"]
    assert period["battery_added_percent"] == 20.0
    assert period["expected_battery_percent"] == 50.0  # the forecast's point at the end (11:00), not start plus the added points
    no_forecast, prices = _periods_engine(rows, {start: 1.0}, forecast=None)
    [period] = lookup_module._periods(no_forecast, datetime.datetime(2026, 12, 29, 9, 0), [], prices)["periods"]
    assert period["expected_battery_percent"] is None


async def test_the_price_source_says_forecast_history_or_unknown(hass: HomeAssistant, time_zone) -> None:
    base = datetime.datetime(2026, 12, 29, 18, 0)
    rows, table = _quarter_rows(base, 3, [1.0, 1.1, 1.2])
    sources = {
        base: "energidataservice:real",
        base + datetime.timedelta(minutes=15): "energidataservice:forecast",
        base + datetime.timedelta(minutes=30): "database",
    }
    engine, prices = _periods_engine(rows, table, sources=sources)
    result = lookup_module._periods(engine, base, [], prices)
    assert [period["price_source"] for period in result["periods"]] == ["published", "forecast", "estimate"]
    unknown_engine, unknown_prices = _periods_engine(rows, table, sources={})
    unknown = lookup_module._periods(unknown_engine, base, [], unknown_prices)
    assert [period["price_source"] for period in unknown["periods"]] == [None, None, None]


async def test_a_limited_list_still_reaches_tomorrow_evening(hass: HomeAssistant, time_zone) -> None:
    start = datetime.datetime(2026, 12, 29, 18, 0)
    # alternating prices: no neighbours merge, so every quarter is a row of its own
    rows, table = _quarter_rows(start, 4 * 24 * 2, [1.0, 1.1])
    engine, prices = _periods_engine(rows, table)
    result = lookup_module._periods(engine, start, [], prices)
    assert result["periods_total"] == len(rows)
    assert len(result["periods"]) == lookup_module.LOOKUP_PERIODS_HARD
    assert result["periods_truncated"] is True
    assert result["covered_until"] == "2026-12-30T18:00:00+01:00"  # tomorrow evening, the list reaches it


async def test_the_repeated_autumn_hour_is_marked_and_kept_in_the_plan_order(hass: HomeAssistant, time_zone) -> None:
    # Copenhagen, 25 October 2026: the wall time 02:00-03:00 occurs twice. The plan lists it in its own order.
    start = datetime.datetime(2026, 10, 25, 1, 0)
    rows = [
        {"time": "2026-10-25T01:00:00", "end": "2026-10-25T02:00:00", "kwh": 1.0, "battery_level": 50, "price": 1.0, "cost": 1.0},
        {"time": "2026-10-25T02:00:00", "end": "2026-10-25T03:00:00", "kwh": 1.0, "battery_level": 51, "price": 2.0, "cost": 2.0},
    ]
    prices = {datetime.datetime(2026, 10, 25, 1, 0): 1.0, datetime.datetime(2026, 10, 25, 2, 0): 2.0}
    engine, grid = _periods_engine(rows, prices)
    result = lookup_module._periods(engine, start, [], grid)
    second = result["periods"][1]
    assert second["repeated_hour"] is True
    assert second["start"] == "2026-10-25T02:00:00"  # no offset: the wall time occurs twice
    assert result["periods"][0]["end"] == "2026-10-25T02:00:00"  # its end is the ambiguous wall time as well
    assert result["periods"][0]["repeated_hour"] is True


async def test_the_repeated_hour_is_recognised_only_in_the_repeated_hour(hass: HomeAssistant, time_zone) -> None:
    assert lookup_module._repeated(datetime.datetime(2026, 10, 25, 2, 30)) is True
    assert lookup_module._repeated(datetime.datetime(2026, 10, 25, 1, 30)) is False
    assert lookup_module._repeated(datetime.datetime(2026, 12, 29, 7, 0)) is False


async def test_a_guest_or_planning_off_gives_no_periods_but_the_reason(hass: HomeAssistant, time_zone) -> None:
    rows, table = _quarter_rows(datetime.datetime(2026, 12, 29, 18, 0), 2, [1.0])
    engine, prices = _periods_engine(rows, table, guest=True)
    assert lookup_module._periods(engine, datetime.datetime(2026, 12, 29, 17, 0), [], prices)["periods"] == {
        "available": False, "reason": "guest_car_on_charger"}
    engine, prices = _periods_engine(rows, table, disabled=True)
    assert lookup_module._periods(engine, datetime.datetime(2026, 12, 29, 17, 0), [], prices)["periods"] == {
        "available": False, "reason": "plan_disabled", "charging_method": "off"}


# ---------------------------------------------------------------------------- #
# the price check of a departure: the hours walked in real time, the spring and the autumn change
# ---------------------------------------------------------------------------- #


def _hours_of(*stamps: datetime.datetime) -> _Prices:
    return _Prices(grid={}, sources={}, hours=frozenset(stamps))


async def test_a_spring_change_has_no_missing_wall_time_2am(hass: HomeAssistant, time_zone) -> None:
    # Copenhagen, 29 March 2026: 02:00 does not exist. The hours that do exist are all priced: no departure is unknown.
    existing = [datetime.datetime(2026, 3, 28, 22, 0), datetime.datetime(2026, 3, 28, 23, 0)]
    existing += [datetime.datetime(2026, 3, 29, hour, 0) for hour in (0, 1, 3, 4, 5, 6)]
    now, departure = datetime.datetime(2026, 3, 28, 22, 30), datetime.datetime(2026, 3, 29, 7, 0)
    assert lookup_module._hours_without_price(now, departure, _hours_of(*existing)) is False
    missing_five = [stamp for stamp in existing if stamp.hour != 5 or stamp.day != 29]
    assert lookup_module._hours_without_price(now, departure, _hours_of(*missing_five)) is True


async def test_an_autumn_change_walks_the_repeated_hour_once_per_pass(hass: HomeAssistant, time_zone) -> None:
    existing = [datetime.datetime(2026, 10, 24, 22, 0), datetime.datetime(2026, 10, 24, 23, 0)]
    existing += [datetime.datetime(2026, 10, 25, hour, 0) for hour in range(0, 7)]
    now, departure = datetime.datetime(2026, 10, 24, 22, 30), datetime.datetime(2026, 10, 25, 7, 0)
    assert lookup_module._hours_without_price(now, departure, _hours_of(*existing)) is False
    no_04 = [stamp for stamp in existing if stamp != datetime.datetime(2026, 10, 25, 4, 0)]
    assert lookup_module._hours_without_price(now, departure, _hours_of(*no_04)) is True


# ---------------------------------------------------------------------------- #
# the departure statuses, from the plan's shortfall (readiness.py rules)
# ---------------------------------------------------------------------------- #


NOW_PLAN = datetime.datetime(2026, 10, 22, 3, 0)
DEPARTURE = datetime.datetime(2026, 10, 22, 8, 0)
GOOD_BATTERY = _battery()


def _departure_engine(away: bool = False) -> SimpleNamespace:
    return SimpleNamespace(_needed_level=lambda day, kind: 80.0, away_on_remembered_trip=lambda departure: away)


def _depart(day: dict, kind: str = WORK, battery: dict | None = None, house_unknown: bool = False, away: bool = False,
            departure: datetime.datetime = DEPARTURE, prices: _Prices | None = None) -> dict:
    hours = [NOW_PLAN.replace(minute=0) + datetime.timedelta(hours=index) for index in range(12)]
    return lookup_module._departure(_departure_engine(away), NOW_PLAN, day, kind, departure, battery or GOOD_BATTERY, house_unknown,
                                    prices or _hours_of(*hours))


async def test_a_recorded_shortfall_is_not_expected_ready(hass: HomeAssistant, time_zone) -> None:
    day = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 12.34, "reason": REASON_LIMIT, "limit": 80,
                                   "over": 20}}
    answer = _depart(day)
    assert answer["status"] == "not_expected_ready"
    assert answer["missing_percent"] == 12.3
    assert answer["reason"] == "charge_limit"
    assert answer["limit_percent"] == 80
    assert answer["over_percent"] == 20.0
    assert answer["needed_percent"] == 80.0


async def test_a_shortfall_below_the_margin_is_no_shortfall(hass: HomeAssistant, time_zone) -> None:
    day = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 1.5, "reason": REASON_HOURS, "limit": 80}}
    assert _depart(day)["status"] == "no_shortfall_found"


async def test_a_shortfall_for_hours_is_too_few_hours(hass: HomeAssistant, time_zone) -> None:
    day = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 5.0, "reason": REASON_HOURS, "limit": 80}}
    answer = _depart(day)
    assert answer["reason"] == "too_few_hours"
    assert answer["over_percent"] is None


@pytest.mark.parametrize(("reason", "told"), [(REASON_QUIET, "quiet_hours"), (REASON_CHOICE, "skipped_hours")])
async def test_a_shortfall_of_the_hours_the_user_keeps_free_gives_that_reason(hass: HomeAssistant, time_zone, reason: str, told: str) -> None:
    day = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 5.0, "reason": reason, "limit": 80, "over": 0}}
    answer = _depart(day)
    assert (answer["status"], answer["reason"], answer["over_percent"]) == ("not_expected_ready", told, None)


async def test_a_need_above_a_full_battery_is_told_as_such(hass: HomeAssistant, time_zone) -> None:
    day = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 0.0, "reason": REASON_LIMIT, "limit": 100,
                                   "over": 25, "beyond_full": True}}
    answer = _depart(day)
    assert answer["status"] == "not_expected_ready"
    assert answer["reason"] == "need_above_full_battery"
    assert answer["over_percent"] == 25.0


async def test_the_day_has_one_shortfall_so_its_other_departure_is_unknown(hass: HomeAssistant, time_zone) -> None:
    trip = {"departure_shortfall": {"set_departure": datetime.datetime(2026, 10, 22, 14, 0), "kind": TRIP, "missing": 40.0,
                                    "reason": REASON_LIMIT, "limit": 100, "over": 10}}
    answer = _depart(trip, kind=WORK)
    assert answer["status"] == "unknown"
    assert answer["reason"] == "day_has_another_shortfall"
    # the same time, the other kind: not the same departure
    same_time_other_kind = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": TRIP, "missing": 40.0,
                                                    "reason": REASON_LIMIT, "limit": 100, "over": 10}}
    assert _depart(same_time_other_kind, kind=WORK)["reason"] == "day_has_another_shortfall"


async def test_a_workday_during_a_trip_is_unknown_and_not_called_ready(hass: HomeAssistant, time_zone) -> None:
    # the planner's own answer for the work day (work_on_trip, scheduled_planner) is what the tools read
    during = {"work_on_trip": True, "departure_shortfall": None}
    assert _depart(during, kind=WORK)["reason"] == "work_day_on_a_trip"
    assert _depart({"work_on_trip": False, "departure_shortfall": None}, kind=WORK)["status"] == "no_shortfall_found"
    # no answer from the plan: unknown, never a favourable one
    assert _depart({"departure_shortfall": None}, kind=WORK)["reason"] == "work_day_on_a_trip_not_known"


async def test_the_planners_trip_answer_is_read_not_a_guess_from_the_trip_times(hass: HomeAssistant, time_zone) -> None:
    # a trip that is over before the work departure, and a trip at the same time: neither is told by the trip's times
    over = {"trip": True, "trip_goto": datetime.datetime(2026, 10, 22, 5, 0), "work_on_trip": False, "departure_shortfall": None}
    assert _depart(over, kind=WORK)["status"] == "no_shortfall_found"
    same_time = {"trip": True, "trip_goto": DEPARTURE, "work_on_trip": False, "departure_shortfall": None}
    assert _depart(same_time, kind=WORK)["status"] == "no_shortfall_found"


async def test_a_matching_shortfall_is_told_before_the_trip_answer(hass: HomeAssistant, time_zone) -> None:
    day = {"work_on_trip": True, "departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 9.0,
                                                          "reason": REASON_HOURS, "limit": 80}}
    assert _depart(day)["status"] == "not_expected_ready"


async def test_a_shortfall_under_the_margin_does_not_hide_the_other_departure(hass: HomeAssistant, time_zone) -> None:
    # the work departure's own shortfall is 1.5 %, below the margin: the plan tells nothing about the trip's need from it
    day = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 1.5, "reason": REASON_HOURS, "limit": 80}}
    trip_departure = datetime.datetime(2026, 10, 22, 14, 0)
    assert _depart(day, kind=TRIP, departure=trip_departure)["status"] == "no_shortfall_found"
    assert _depart(day, kind=WORK)["status"] == "no_shortfall_found"


async def test_a_need_above_a_full_battery_is_told_before_the_house_is_unknown(hass: HomeAssistant, time_zone) -> None:
    day = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 0.0, "reason": REASON_LIMIT, "limit": 100,
                                   "over": 25, "beyond_full": True, "house_unknown": True}}
    answer = _depart(day, house_unknown=True)
    assert answer["status"] == "not_expected_ready"
    assert answer["reason"] == "need_above_full_battery"
    # without a beyond-full shortfall the house data decides
    plain = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 9.0, "reason": REASON_HOURS, "limit": 80}}
    assert _depart(plain, house_unknown=True)["reason"] == "house_unknown"


async def test_a_house_unknown_shortfall_is_not_told(hass: HomeAssistant, time_zone) -> None:
    day = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 12.0, "reason": REASON_HOURS, "limit": 80,
                                   "house_unknown": True}}
    assert _depart(day)["reason"] == "house_unknown"


async def test_unknown_departures_say_why(hass: HomeAssistant, time_zone) -> None:
    day = {"departure_shortfall": {"set_departure": DEPARTURE, "kind": WORK, "missing": 12.0, "reason": REASON_LIMIT, "limit": 80}}
    assert _depart(day, battery=_battery(measured=None, plan=None, source=None, reason="battery_level_unknown"))["reason"] == "battery_level_unknown"
    assert _depart(day, battery=_battery(measured=None, plan=None, source=None, reason="battery_level_not_entered"))["reason"] == "battery_level_not_entered"
    assert _depart(day, house_unknown=True)["reason"] == "house_unknown"
    no_prices = _hours_of(*[NOW_PLAN.replace(minute=0) + datetime.timedelta(hours=index) for index in range(3)])
    assert _depart(day, prices=no_prices)["reason"] == "prices_missing"


async def test_a_trip_departure_is_named_as_a_trip(hass: HomeAssistant, time_zone) -> None:
    answer = _depart({"departure_shortfall": None}, kind=TRIP)
    assert answer["kind"] == TRIP
    assert answer["status"] == "no_shortfall_found"


def test_the_price_source_names() -> None:
    assert lookup_module._source("forecast") == "forecast"
    assert lookup_module._source("database") == "estimate"
    assert lookup_module._source("") == "published"
    assert lookup_module._source("unknown") is None


# ---------------------------------------------------------------------------- #
# the currency and the charger's unit, from the buy sensor's unit (prices/currency.py rules)
# ---------------------------------------------------------------------------- #


def test_the_currency_comes_from_the_buy_sensor_unit() -> None:
    from custom_components.cable_juice_planner.prices.currency import buy_price_currency

    class Provider:
        buy_key = "energidataservice_buy_entity_id"

        def __init__(self, entity_id, attributes):
            self._entity_id = entity_id
            self._attributes = attributes
            self.providers = None

        def get_buy_price_entity_id(self):
            return self._entity_id

        def _get_entity_attr(self, entity_id):
            return self._attributes if entity_id == self._entity_id else {}

    assert buy_price_currency(Provider("sensor.price", {"unit_of_measurement": "kr/kWh"})) == "DKK"
    assert buy_price_currency(Provider("sensor.price", {"unit_of_measurement": "EUR/kWh"})) == "EUR"
    assert buy_price_currency(Provider("sensor.price", {"unit_of_measurement": "ct/kWh"})) is None  # a subunit is refused
    assert buy_price_currency(Provider("sensor.price", {})) is None  # no unit: no currency named
    assert buy_price_currency(Provider("", {})) is None


# ---------------------------------------------------------------------------- #
# containment of the lookup, and the real types of the plan job
# ---------------------------------------------------------------------------- #


async def test_a_lookup_that_fails_in_a_real_job_does_not_fail_the_job(hass: HomeAssistant, time_zone, frozen_lookup_clock, monkeypatch) -> None:
    plan = Plan(_at(3), settings=_workday(datetime.time(8, 0)), level=20, **PLUGGED_IN)

    def broken(engine):
        raise RuntimeError("internal detail")

    monkeypatch.setattr(lookup_module, "_lookup", broken)
    result = plan.job(_at(3), plan.engine.charge_trigger)
    assert result.error is None  # the job went on
    assert plan.lookup() == {"error": FAILED}
    assert plan.engine.own_attr("current_charging_rule", "charge_plan")  # the plan itself is made


def test_a_car_without_a_location_entity_is_never_away(hass: HomeAssistant) -> None:
    """A configured car with no location entity is judged by the charger: it is not 'car_not_home' because it is not plugged in."""
    from custom_components.cable_juice_planner.engine.planner import lookup

    without = SimpleNamespace(is_ev_configured=lambda: True, is_entity_configured=lambda entity_id: False, is_ev_home=lambda: False,
                              config={"ev_car": {"entity_ids": {"location_entity_id": "sensor.location"}}})
    with_location = SimpleNamespace(is_ev_configured=lambda: True, is_entity_configured=lambda entity_id: True, is_ev_home=lambda: False,
                                    config={"ev_car": {"entity_ids": {"location_entity_id": "sensor.location"}}})
    assert lookup._car_away(without) is False
    assert lookup._car_away(with_location) is True


async def test_a_repeated_hour_is_told_apart_from_a_missing_one(hass: HomeAssistant) -> None:
    from custom_components.cable_juice_planner.engine.planner import lookup

    await hass.config.async_set_time_zone("Europe/Copenhagen")
    assert lookup._repeated(datetime.datetime(2026, 10, 25, 2, 30)) is True  # the clocks go back: 02:30 happens twice
    assert lookup._repeated(datetime.datetime(2027, 3, 28, 2, 30)) is False  # the clocks go forward: 02:30 does not happen
