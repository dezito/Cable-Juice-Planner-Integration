"""The AI control tools (llm_control/): a trip is created or cleared in two calls, through the coordinator's own method.

The car is a real loaded entry (conftest loaded_entry); the APIs are the registered ones; the users are the harness's own (an
administrator with control, and a read-only user without it). Times are relative to the real clock, so they stay in the future."""
from __future__ import annotations

import asyncio
import datetime
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner import llm_control, llm_state, llm_tools
from custom_components.cable_juice_planner.engine.planner.lookup import FAILED
from custom_components.cable_juice_planner.llm_control import _entry_name
from custom_components.cable_juice_planner.const import CONF_CAR_NAME, DOMAIN
from custom_components.cable_juice_planner.coordinator.constants import TRIP_KEYS

TZ = ZoneInfo("Europe/Copenhagen")
CONTROL_API = f"{DOMAIN}_control"
READ_ONLY_API = DOMAIN


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    """Removing a car exports a backup into <config>/cable_juice_planner_backups: keep it out of the shared test config."""
    hass.config.config_dir = str(tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _no_trace(monkeypatch):
    """HA records a tool call in the conversation component, which imports hassil; the test venv has no hassil. The trace is not under
    test, so it is stubbed here (as in test_llm_tools.py)."""
    trace = types.ModuleType("homeassistant.components.conversation")

    class ConversationTraceEventType:
        TOOL_CALL = "tool_call"

    trace.ConversationTraceEventType = ConversationTraceEventType  # type: ignore[attr-defined]
    trace.async_conversation_trace_append = lambda *args, **kwargs: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "homeassistant.components.conversation", trace)


@pytest.fixture
async def time_zone(hass: HomeAssistant):
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    return dt_util.get_default_time_zone()


@pytest.fixture
def coordinator(loaded_entry):
    coordinator = loaded_entry.runtime_data
    coordinator.setting_limits.setdefault("trip_range_needed", {})["max"] = 500.0  # the plan publishes the car's range plus a margin
    return coordinator


def _context(agent: str | None = "conversation.test", user_id: str | None = None, platform: str = "test") -> SimpleNamespace:
    """An LLM context with the fields the control path reads (agent id and user are not in every Home Assistant version's dataclass)."""
    return SimpleNamespace(platform=platform, context=Context(user_id=user_id) if user_id else None, language="en",
                           assistant="conversation", device_id=None, agent_id=agent)


def _times(days_ahead: int = 2) -> dict[str, str]:
    """A departure at 07:00 local, the given number of days ahead, and a homecoming three days later at 18:00."""
    day = (dt_util.now() + datetime.timedelta(days=days_ahead)).date()
    departure = datetime.datetime.combine(day, datetime.time(7, 0))
    homecoming = departure + datetime.timedelta(days=3, hours=11)
    return {"departure": departure.isoformat(timespec="minutes"), "homecoming": homecoming.isoformat(timespec="minutes")}


async def _call(hass: HomeAssistant, tool: str, args: dict[str, Any], *, api: str = CONTROL_API, agent: str | None = "conversation.test",
                user_id: str | None = None,
                platform: str = "test") -> dict[str, Any]:
    """The tool of the registered API, called the way a conversation agent calls it (async_call_tool)."""
    context = _context(agent, user_id, platform)
    instance = await llm.async_get_api(hass, api, context)
    result = await instance.async_call_tool(llm.ToolInput(tool_name=tool, tool_args=args))
    return result if isinstance(result, dict) else result.data


def _trip(coordinator) -> dict[str, Any]:
    return {key: coordinator.settings.get(key) for key in ("trip_charge_procent", "trip_range_needed", "trip_date_time", "trip_homecoming_date_time")}


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


# ---------------------------------------------------------------------------- #
# registration: two APIs, each its own; the read-only one changes nothing
# ---------------------------------------------------------------------------- #


async def test_both_apis_are_registered_and_the_read_only_one_has_no_changing_tool(hass: HomeAssistant, loaded_entry) -> None:
    read_only = await llm.async_get_api(hass, READ_ONLY_API, _context())
    control = await llm.async_get_api(hass, CONTROL_API, _context())
    assert {tool.name for tool in read_only.tools} == {"cable_juice_planner_status", "cable_juice_planner_plan", "cable_juice_planner_costs"}
    for tool in read_only.tools:
        assert tool.annotations.read_only is True
    assert {tool.name for tool in control.tools} == {"cable_juice_planner_set_trip", "cable_juice_planner_clear_trip"}
    for tool in control.tools:
        assert tool.annotations.read_only is False
        assert tool.annotations.destructive is False


async def test_the_control_api_is_removed_on_its_own_and_the_read_only_one_stays(hass: HomeAssistant, loaded_entry) -> None:
    # the only car is the one being removed: the last car's removal takes the control API away, the read-only one stays
    llm_control.async_unregister_control_api_if_unused(hass, loaded_entry.entry_id)
    assert await llm.async_get_api(hass, READ_ONLY_API, _context()) is not None
    with pytest.raises(HomeAssistantError):
        await llm.async_get_api(hass, CONTROL_API, _context())
    llm_control.async_register_control_api(hass)  # once for Home Assistant, again
    llm_control.async_register_control_api(hass)  # and not twice
    assert await llm.async_get_api(hass, CONTROL_API, _context()) is not None


async def test_a_failing_registration_does_not_stop_the_read_only_one(hass: HomeAssistant, monkeypatch) -> None:
    real_register = llm.async_register_api

    def broken_for_control_only(hass_, api, *args, **kwargs):
        if api.id == CONTROL_API:
            raise RuntimeError("registration failed")
        return real_register(hass_, api, *args, **kwargs)

    monkeypatch.setattr(llm_control.api.llm, "async_register_api", broken_for_control_only)
    llm_control.async_register_control_api(hass)  # logged, never raised
    llm_tools.async_register_llm_api(hass)
    assert await llm.async_get_api(hass, READ_ONLY_API, _context()) is not None


# ---------------------------------------------------------------------------- #
# preview and apply
# ---------------------------------------------------------------------------- #


async def test_a_preview_changes_nothing_and_gives_a_code(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    before = _trip(coordinator)
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 400})
    assert preview["status"] == "preview"
    assert preview["changed"] is False
    assert _trip(coordinator) == before  # nothing stored
    assert preview["code"] and preview["code_valid_seconds"] == 300
    assert preview["becomes"]["distance"] == {"value": 400.0, "unit": coordinator.distance_unit}
    assert "level_percent" not in preview["becomes"]  # the other target is not set
    assert preview["other_target"] == "cleared (not used)"
    assert preview["departure_ready"] == "not known until the next plan is calculated"
    assert preview["cost"] == {"available": False, "reason": "not_calculated_before_the_plan"}
    assert "does not say the car will be ready" in preview["after_apply"]


async def test_a_preview_names_the_trip_it_replaces_and_the_undo(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    first = _times(2)
    await _call(hass, "cable_juice_planner_set_trip", {**first, "distance": 300, "confirmation": (await _call(hass, "cable_juice_planner_set_trip", {**first, "distance": 300}))["code"]})
    await _settle(hass)
    second = await _call(hass, "cable_juice_planner_set_trip", {**_times(5), "level": 80})
    assert second["replaces"]["distance"]["value"] == 300.0
    assert "set the replaced trip again with" in second["undo"]
    assert second["becomes"]["level_percent"] == 80.0
    assert "distance" not in second["becomes"]


async def test_a_level_above_the_max_recommended_is_named(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    coordinator.settings["max_recommended_charge_limit_battery_level"] = 80.0
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "level": 95})
    assert preview["above_max_recommended_level"] == {"level_percent": 95.0, "max_recommended_percent": 80.0}


async def test_apply_works_once_and_reads_back_what_is_set(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 450})
    applied = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 450, "confirmation": preview["code"]})
    await _settle(hass)
    assert applied["status"] == "applied"
    assert applied["changed"] is True
    assert applied["charger_response_confirmed"] is False
    assert applied["set"]["trip_range_needed"] == 450.0
    assert applied["set"]["trip_charge_procent"] == 0.0
    assert _trip(coordinator)["trip_range_needed"] == 450.0
    assert _trip(coordinator)["trip_date_time"] == datetime.datetime.fromisoformat(times["departure"])
    again = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 450, "confirmation": preview["code"]})
    assert again["status"] == "refused"
    assert again["reason"] == "code_unknown"  # single-use


async def test_an_expired_code_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator, monkeypatch) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 450})
    later = dt_util.utcnow() + datetime.timedelta(minutes=6)
    for module in (llm_control.preview, llm_control.apply):
        monkeypatch.setattr(module, "_utcnow", lambda: later)
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 450, "confirmation": preview["code"]})
    assert answer["reason"] == "code_expired"
    assert _trip(coordinator)["trip_range_needed"] == 0.0


async def test_altered_values_are_refused_and_the_code_is_used_up(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "level": 60})
    altered = await _call(hass, "cable_juice_planner_set_trip", {**times, "level": 70, "confirmation": preview["code"]})
    assert altered["reason"] == "code_values_differ"
    assert _trip(coordinator)["trip_charge_procent"] == 0.0
    retry = await _call(hass, "cable_juice_planner_set_trip", {**times, "level": 60, "confirmation": preview["code"]})
    assert retry["reason"] == "code_unknown"  # used up by the first attempt


async def test_a_code_for_another_agent_or_user_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200}, agent="conversation.one")
    other_agent = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200, "confirmation": preview["code"]}, agent="conversation.two")
    assert other_agent["reason"] == "code_for_another_target"
    assert _trip(coordinator)["trip_range_needed"] == 0.0


async def test_a_trip_that_changed_in_between_is_refused_with_a_new_preview_asked(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200})
    coordinator.settings["trip_range_needed"] = 999.0  # the user changed the trip on the dashboard meanwhile
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200, "confirmation": preview["code"]})
    assert answer["reason"] == "state_changed"
    assert _trip(coordinator)["trip_range_needed"] == 999.0  # not overwritten


async def test_a_car_unloaded_while_waiting_for_the_lock_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 290})
    entry_id = loaded_entry.entry_id
    lock = llm_state.get_state(hass).entry(entry_id).lock
    async with lock:
        task = asyncio.ensure_future(_call(hass, "cable_juice_planner_set_trip", {**times, "distance": 290, "confirmation": preview["code"]}))
        for _ in range(50):
            await asyncio.sleep(0)
        unload = asyncio.ensure_future(hass.config_entries.async_unload(entry_id))  # a real unload: it waits for the write's task
        for _ in range(50):
            await asyncio.sleep(0)
    answer = await task
    assert await unload is True
    assert answer["reason"] == "not_loaded"
    assert coordinator.settings["trip_range_needed"] == 0.0





async def test_the_change_log_is_in_the_status_tool_without_names_or_entity_ids(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 210})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 210, "confirmation": preview["code"]})
    await _settle(hass)
    status = llm_tools._status(coordinator, dt_util.now())
    [change] = status["recent_changes"]
    assert change["action"] == "set_trip"
    assert change["old"] == {"departure": None, "homecoming": None}  # nothing was set before
    assert change["new"]["distance"]["value"] == 210.0
    assert "sensor." not in str(status) and "number." not in str(status)


# ---------------------------------------------------------------------------- #
# the limits, refused before any write
# ---------------------------------------------------------------------------- #


@pytest.mark.parametrize(("args", "reason"), [
    ({"departure": "2020-01-01T07:00", "homecoming": "2020-01-04T07:00", "distance": 100}, "departure_in_past"),
    ({"departure": "{far}T07:00", "homecoming": "{far}T18:00", "distance": 100}, "departure_too_far"),
    ({"homecoming": "{near}T06:00", "departure": "{near}T07:00", "distance": 100}, "homecoming_before_departure"),
    ({"departure": "{near}T07:00", "homecoming": "{long}T07:00", "distance": 100}, "homecoming_too_far"),
    ({"departure": "{near}T07:00", "homecoming": "{near}T18:00", "distance": 1001}, "distance_out_of_range"),
    ({"departure": "{near}T07:00", "homecoming": "{near}T18:00", "distance": 0}, "distance_out_of_range"),
    ({"departure": "{near}T07:00", "homecoming": "{near}T18:00", "level": 0}, "level_out_of_range"),
    ({"departure": "{near}T07:00", "homecoming": "{near}T18:00", "level": 101}, "level_out_of_range"),
    ({"departure": "{near}T07:00", "homecoming": "{near}T18:00", "distance": 100, "level": 50}, "distance_or_level"),
    ({"departure": "{near}T07:00", "homecoming": "{near}T18:00"}, "distance_or_level"),
    ({"departure": "not a time", "homecoming": "{near}T18:00", "distance": 100}, "invalid_time"),
])
async def test_the_limits_refuse_before_anything_is_written(hass: HomeAssistant, time_zone, loaded_entry, coordinator, args, reason) -> None:
    near = (dt_util.now() + datetime.timedelta(days=2)).date().isoformat()
    far = (dt_util.now() + datetime.timedelta(days=15)).date().isoformat()
    long = (dt_util.now() + datetime.timedelta(days=40)).date().isoformat()
    filled = {key: value.format(near=near, far=far, long=long) if isinstance(value, str) else value for key, value in args.items()}
    answer = await _call(hass, "cable_juice_planner_set_trip", filled)
    assert answer["status"] == "refused"
    assert answer["reason"] == reason
    assert answer["changed"] is False
    assert _trip(coordinator)["trip_range_needed"] == 0.0


@pytest.mark.parametrize(("text", "reason"), [("2026-10-25T02:30", "repeated_hour"), ("2027-03-28T02:30", "missing_hour")])
def test_a_repeated_or_missing_hour_has_its_own_reason(time_zone, text, reason) -> None:
    """Copenhagen's clocks go back on 25 October 2026 (02:30 happens twice) and forward on 28 March 2027 (02:30 does not happen)."""
    assert llm_control._moment(text, "departure") == {"status": "refused", "changed": False, "reason": reason, "field": "departure"}


def test_a_plain_local_time_is_kept_as_a_naive_local_time(time_zone) -> None:
    assert llm_control._moment("2027-01-10T07:00", "departure") == datetime.datetime(2027, 1, 10, 7, 0)


# ---------------------------------------------------------------------------- #
# clearing
# ---------------------------------------------------------------------------- #


async def test_clearing_a_trip_names_what_is_cleared_and_the_undo(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 320})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 320, "confirmation": preview["code"]})
    await _settle(hass)
    clear_preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert clear_preview["status"] == "preview"
    assert clear_preview["clears"]["distance"]["value"] == 320.0
    assert "set the trip again" in clear_preview["undo"]
    cleared = await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": clear_preview["code"]})
    await _settle(hass)
    assert cleared["status"] == "applied" and cleared["changed"] is True
    assert _trip(coordinator)["trip_range_needed"] == 0.0
    assert _trip(coordinator)["trip_date_time"] is None
    assert cleared["previous"]["trip_range_needed"] == 320.0  # the undo names the old values


async def test_clearing_without_a_trip_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    answer = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert answer == {"status": "refused", "changed": False, "reason": "no_trip"}


# ---------------------------------------------------------------------------- #
# cars, users and entities
# ---------------------------------------------------------------------------- #


async def test_two_cars_with_one_name_are_refused_as_ambiguous(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    twin = MockConfigEntry(domain=DOMAIN, title="twin", data={CONF_CAR_NAME: _entry_name(loaded_entry)})
    twin.add_to_hass(hass)  # configured, not loaded: a configured car counts for the name
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 100, "name": _entry_name(loaded_entry)})
    assert answer["reason"] == "ambiguous_car"
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 100})
    assert answer["reason"] == "name_needed"


async def test_an_unknown_car_name_gives_the_valid_names(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 100, "name": "Nobody"})
    assert answer["reason"] == "unknown_car"
    assert answer["valid_names"] == [coordinator.car_name or coordinator.title]


async def test_a_user_without_control_is_refused_and_an_administrator_is_not(hass: HomeAssistant, time_zone, loaded_entry, coordinator,
                                                                               hass_read_only_user, hass_admin_user) -> None:
    times = _times()
    refused = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 100}, user_id=hass_read_only_user.id)
    assert refused["reason"] == "no_permission"
    allowed = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 100}, user_id=hass_admin_user.id)
    assert allowed["status"] == "preview"


async def test_an_unknown_user_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 100}, user_id="no-such-user")
    assert answer["reason"] == "user_unknown"


async def test_a_missing_entity_is_refused_and_nothing_is_written(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("number", DOMAIN, f"{loaded_entry.entry_id}_trip_range_needed")
    assert entity_id is not None
    registry.async_remove(entity_id)  # really gone from the registry
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 100})
    assert answer["reason"] == "entity_missing"
    assert answer["key"] == "trip_range_needed"
    assert _trip(coordinator)["trip_range_needed"] == 0.0


async def test_the_control_tools_refuse_when_the_car_is_not_loaded(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    await hass.config_entries.async_unload(loaded_entry.entry_id)  # configured, not loaded
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 100})
    assert answer["reason"] == "not_loaded"
    answer = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert answer["reason"] == "not_loaded"


# ---------------------------------------------------------------------------- #
# the rate limit, by real changes
# ---------------------------------------------------------------------------- #


async def test_the_eleventh_change_in_an_hour_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    for distance in range(100, 100 + 5 * llm_state.MAX_APPLIED_PER_HOUR, 5):
        preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": distance})
        answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": distance, "confirmation": preview["code"]})
        await _settle(hass)
        assert answer["status"] == "applied", answer
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 500})
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 500, "confirmation": preview["code"]})
    assert answer["reason"] == "rate_limited"
    assert answer["max_per_hour"] == llm_state.MAX_APPLIED_PER_HOUR
    assert _trip(coordinator)["trip_range_needed"] == 100 + 5 * (llm_state.MAX_APPLIED_PER_HOUR - 1)


# ---------------------------------------------------------------------------- #
# the round trip, through the registered API
# ---------------------------------------------------------------------------- #


async def test_a_real_round_trip_through_the_api_applies_exactly_the_preview(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "level": 85})
    assert preview["status"] == "preview"
    applied = await _call(hass, "cable_juice_planner_set_trip", {**times, "level": 85, "confirmation": preview["code"]})
    await _settle(hass)
    assert applied["changed"] is True
    assert applied["set"]["trip_charge_procent"] == 85.0
    assert applied["set"]["trip_homecoming_date_time"] == datetime.datetime.fromisoformat(times["homecoming"]).isoformat(timespec="minutes")


# ---------------------------------------------------------------------------- #
# round two: the code is bound to its tool, the checks run again after the wait, the answer is read back
# ---------------------------------------------------------------------------- #


async def test_a_code_of_one_tool_does_not_work_in_the_other(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 300})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 300, "confirmation": first["code"]})
    await _settle(hass)
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(5), "distance": 310})
    answer = await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]})
    assert answer["reason"] == "code_for_another_target"
    assert _trip(coordinator)["trip_range_needed"] == 300.0


async def test_a_code_that_expires_while_waiting_for_the_lock_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator,
                                                                         monkeypatch) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 260})
    lock = llm_state.get_state(hass).entry(coordinator.entry.entry_id).lock
    async with lock:
        task = asyncio.ensure_future(_call(hass, "cable_juice_planner_set_trip", {**times, "distance": 260, "confirmation": preview["code"]}))
        for _ in range(50):  # the apply is now waiting for the lock
            await asyncio.sleep(0)
        for module in (llm_control.preview, llm_control.apply):
            monkeypatch.setattr(module, "_utcnow", lambda: dt_util.utcnow() + datetime.timedelta(minutes=6))
    answer = await task
    assert answer["reason"] == "code_expired"
    assert _trip(coordinator)["trip_range_needed"] == 0.0


async def test_a_departure_that_passes_while_waiting_for_the_lock_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator,
                                                                             monkeypatch) -> None:
    times = _times()
    departure = datetime.datetime.fromisoformat(times["departure"])
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 270})
    lock = llm_state.get_state(hass).entry(coordinator.entry.entry_id).lock
    async with lock:
        task = asyncio.ensure_future(_call(hass, "cable_juice_planner_set_trip", {**times, "distance": 270, "confirmation": preview["code"]}))
        for _ in range(50):
            await asyncio.sleep(0)
        for module in (llm_control.preview, llm_control.apply):
            monkeypatch.setattr(module, "_local_now", lambda: departure + datetime.timedelta(minutes=1))
    answer = await task
    assert answer["reason"] == "departure_in_past"
    assert _trip(coordinator)["trip_range_needed"] == 0.0


async def test_the_way_back_says_so_when_the_previous_trip_has_started(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    now = dt_util.now().replace(tzinfo=None)
    coordinator.settings.update({"trip_date_time": now - datetime.timedelta(days=1), "trip_homecoming_date_time": now + datetime.timedelta(days=1),
                                 "trip_range_needed": 100.0, "trip_charge_procent": 0.0})
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(3), "distance": 150})
    assert "cannot set it again" in preview["undo"]
    assert "set the replaced trip again" not in preview["undo"]


@pytest.mark.parametrize("distance", ["30", "30.0", 30])
async def test_numbers_given_as_text_or_int_are_accepted(hass: HomeAssistant, time_zone, loaded_entry, coordinator, distance) -> None:
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": distance})
    assert preview["status"] == "preview"
    assert preview["becomes"]["distance"]["value"] == 30.0


@pytest.mark.parametrize("distance", ["nan", "inf", -5, "-5", float("nan")])
async def test_nan_infinite_and_negative_numbers_are_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator, distance) -> None:
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": distance})
    assert answer["reason"] == "distance_out_of_range"


async def test_a_day_that_does_not_exist_is_refused_normally(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    answer = await _call(hass, "cable_juice_planner_set_trip", {"departure": "2026-02-30T07:00", "homecoming": "2026-03-02T18:00", "distance": 100})
    assert answer == {"status": "refused", "changed": False, "reason": "invalid_time", "field": "departure"}


def test_an_answer_that_cannot_show_the_change_is_not_known_never_changed_false(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    before = llm_control._state(coordinator)
    now = dt_util.utcnow()
    fields = {key: before[key] for key in TRIP_KEYS} | {"trip_range_needed": 999.0, "trip_charge_procent": 0.0}
    change = {"action": "set_trip", "old": {}, "new": {}}
    answer = llm_control._written_answer(hass, coordinator, fields, before, change, False, now)  # the settings do not hold the fields
    assert answer["status"] == "not_known"
    assert answer["changed"] is None
    coordinator.settings.update(fields)
    answer = llm_control._written_answer(hass, coordinator, fields, before, change, False, now)
    assert answer["status"] == "applied" and answer["changed"] is True


def _current_trip(coordinator) -> dict[str, Any]:
    return {key: coordinator.settings.get(key) for key in ("trip_charge_procent", "trip_range_needed", "trip_date_time", "trip_homecoming_date_time")}


async def test_a_trip_changed_while_waiting_for_the_lock_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 280})
    lock = llm_state.get_state(hass).entry(coordinator.entry.entry_id).lock
    async with lock:
        task = asyncio.ensure_future(_call(hass, "cable_juice_planner_set_trip", {**times, "distance": 280, "confirmation": preview["code"]}))
        for _ in range(50):
            await asyncio.sleep(0)
        coordinator.settings["trip_range_needed"] = 999.0  # changed on the dashboard while the apply waits
    answer = await task
    assert answer["reason"] == "state_changed"
    assert _trip(coordinator)["trip_range_needed"] == 999.0





async def test_a_clear_code_does_not_work_in_the_set_tool(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 300})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 300, "confirmation": first["code"]})
    await _settle(hass)
    clear_preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 300, "confirmation": clear_preview["code"]})
    assert answer["reason"] == "code_for_another_target"
    assert _trip(coordinator)["trip_range_needed"] == 300.0


async def test_cancelling_the_conversation_while_the_write_waits_still_writes_once(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                   coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 265})
    lock = llm_state.get_state(hass).entry(coordinator.entry.entry_id).lock
    async with lock:
        task = asyncio.ensure_future(_call(hass, "cable_juice_planner_set_trip", {**times, "distance": 265, "confirmation": preview["code"]}))
        for _ in range(50):  # the write is queued behind the lock, in the entry's task
            await asyncio.sleep(0)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):  # the conversation sees its own cancel
        await task
    await _settle(hass)
    assert _trip(coordinator)["trip_range_needed"] == 265.0  # the entry's task still wrote it, once
    assert [change["action"] for change in llm_state.recent_changes(hass, coordinator.entry.entry_id)] == ["set_trip"]


async def test_the_plan_contains_the_trip_without_a_cron_and_a_clear_removes_it(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 450})
    applied = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 450, "confirmation": preview["code"]})
    await _settle(hass)
    assert applied["status"] == "applied"
    rule = coordinator.attributes["current_charging_rule"]
    assert rule["last_job"] == "recalculate"  # the plan was calculated again by the change itself, not by a cron
    trips = [item for item in rule["lookup"]["departures"] if item["kind"] == "trip"]
    assert trips and datetime.datetime.fromisoformat(trips[0]["departure"]).replace(tzinfo=None) == datetime.datetime.fromisoformat(times["departure"])
    clear_preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": clear_preview["code"]})
    await _settle(hass)
    rule = coordinator.attributes["current_charging_rule"]
    assert rule["last_job"] == "recalculate"
    assert not [item for item in rule["lookup"]["departures"] if item["kind"] == "trip"]


async def test_a_dashboard_value_set_while_the_set_job_waits_is_kept(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    async with coordinator._job_lock:  # the trip's job waits behind a running job
        task = asyncio.ensure_future(_call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]}))
        for _ in range(50):
            await asyncio.sleep(0)
        coordinator.settings["trip_range_needed"] = 333.0  # the user sets a new distance on the dashboard meanwhile
    answer = await task
    await _settle(hass)
    assert answer["status"] == "not_known" and answer["changed"] is None  # the read back shows the dashboard's value, not the preview's
    assert coordinator.settings["trip_range_needed"] == 333.0  # the job did not write the fields from its arguments


async def test_a_dashboard_value_set_while_the_clear_job_waits_is_kept(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 320})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 320, "confirmation": first["code"]})
    await _settle(hass)
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    async with coordinator._job_lock:
        task = asyncio.ensure_future(_call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]}))
        for _ in range(50):
            await asyncio.sleep(0)
        coordinator.settings["trip_range_needed"] = 333.0  # a new trip on the dashboard, before the clear's job runs
    await task
    await _settle(hass)
    assert coordinator.settings["trip_range_needed"] == 333.0  # the clear's job did not wipe it


async def test_a_clear_followed_by_a_reload_keeps_the_preheat_off_and_the_remembered_trip_ended(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                               coordinator) -> None:
    coordinator.settings["trip_preheat"] = True
    now = dt_util.now().replace(tzinfo=None)
    coordinator.engine.trip_away = {"departure": now - datetime.timedelta(hours=2), "homecoming": now + datetime.timedelta(days=1), "left": True}
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert preview["status"] == "preview"
    applied = await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]})
    assert applied["status"] == "applied" and applied["changed"] is True
    await _settle(hass)
    entry_id = loaded_entry.entry_id
    assert await hass.config_entries.async_reload(entry_id) is True
    await _settle(hass)
    reloaded = loaded_entry.runtime_data
    assert reloaded.settings["trip_preheat"] is False
    assert reloaded.engine.trip_away is None




async def test_a_preheat_on_is_named_in_both_previews(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    coordinator.settings["trip_preheat"] = True
    set_preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 200})
    assert set_preview["trip_preheat"].startswith("on: it stays on")
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200, "confirmation": first["code"]})
    await _settle(hass)
    clear_preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert "switched off by the clear, and not switched on again" in clear_preview["trip_preheat"]


async def test_a_remembered_trip_alone_can_be_cleared_and_is_named(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    now = dt_util.now().replace(tzinfo=None)
    coordinator.engine.trip_away = {"departure": now - datetime.timedelta(hours=2), "homecoming": now + datetime.timedelta(days=1), "left": False}
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert preview["status"] == "preview"
    assert preview["remembered_trip"] is not None and preview["clears"] is None
    applied = await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]})
    await _settle(hass)
    assert applied["status"] == "applied" and coordinator.engine.trip_away is None


async def test_a_new_departure_inside_the_remembered_trip_is_named_in_the_preview(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    now = dt_util.now().replace(tzinfo=None)
    coordinator.engine.trip_away = {"departure": now - datetime.timedelta(hours=2), "homecoming": now + datetime.timedelta(days=3), "left": True}
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(1), "distance": 200})
    assert preview["ends_remembered_trip"] is True
    assert preview["remembered_trip"] is not None
    assert "does not restore it" in preview["undo"]


async def test_the_planning_notes_name_a_charging_method_that_books_no_hours(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    coordinator.settings["charging_method"] = "always"
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 200})
    assert any("books no hours" in note for note in preview["notes"])


async def test_the_distance_limit_is_the_cars_own_and_unknown_until_the_plan(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    coordinator.setting_limits["trip_range_needed"] = {"max": 500.0}
    refused = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 501})
    assert refused["reason"] == "distance_out_of_range" and refused["max"] == 500.0
    assert (await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 500}))["status"] == "preview"
    coordinator.setting_limits.clear()
    unknown = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 100})
    assert unknown["reason"] == "not_calculated_yet"


async def test_the_same_trip_again_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 260})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 260, "confirmation": first["code"]})
    await _settle(hass)
    again = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 260})
    assert again == {"status": "refused", "changed": False, "reason": "same_trip", "note": "the trip is already this one: nothing to change"}


async def test_a_failure_while_writing_claims_no_unchanged_state(hass: HomeAssistant, time_zone, loaded_entry, coordinator, monkeypatch) -> None:
    def broken(fields, *, reset=False):
        raise RuntimeError("the write failed")

    monkeypatch.setattr(coordinator, "async_store_trip_fields", broken)
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 210})
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 210, "confirmation": preview["code"]})
    assert answer["status"] == "failed"
    assert answer["changed"] is None


async def test_a_nan_level_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "level": float("nan")})
    assert answer["reason"] == "level_out_of_range"


async def test_the_code_is_bound_to_the_platform_and_to_the_user(hass: HomeAssistant, time_zone, loaded_entry, coordinator, hass_admin_user) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 230}, user_id=hass_admin_user.id)
    other_user = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 230, "confirmation": preview["code"]}, user_id=None)
    assert other_user["reason"] == "code_for_another_target"  # the code was given to the admin: applied with no user it is refused
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 230}, platform="other")
    other_platform = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 230, "confirmation": preview["code"]},
                                 platform="test")
    assert other_platform["reason"] == "code_for_another_target"
    assert _trip(coordinator)["trip_range_needed"] == 0.0


def test_codes_of_the_past_are_purged_and_a_removed_car_takes_its_codes(time_zone) -> None:
    state = llm_state.ControlState()
    now = dt_util.utcnow()
    old = state.issue({"kind": "set_trip", "binding": {"entry_id": "a"}}, now - datetime.timedelta(minutes=10))
    new = state.issue({"kind": "set_trip", "binding": {"entry_id": "a"}}, now)
    assert old not in state.codes and new in state.codes
    state.note_applied("a", now, {"action": "set_trip", "changed": True})
    state.forget_entry("a")
    assert new not in state.codes
    assert state.recent_changes("a") == []


async def test_the_recent_changes_are_in_local_time(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 240})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 240, "confirmation": preview["code"]})
    await _settle(hass)
    [change] = llm_state.recent_changes(hass, coordinator.entry.entry_id)
    assert datetime.datetime.fromisoformat(change["time"]).utcoffset() == dt_util.now().utcoffset()


def _entity_for(hass: HomeAssistant, entry_id: str, key: str) -> str:
    registry = er.async_get(hass)
    [entity_id] = [entry.entity_id for entry in er.async_entries_for_config_entry(registry, entry_id) if entry.unique_id == f"{entry_id}_{key}"]
    return entity_id


async def test_the_entities_show_the_stored_trip(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 410})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 410, "confirmation": preview["code"]})
    await _settle(hass)
    assert float(hass.states.get(_entity_for(hass, loaded_entry.entry_id, "trip_range_needed")).state) == 410.0


async def test_clearing_a_started_trip_keeps_its_trip_days(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    now = dt_util.now().replace(tzinfo=None)
    yesterday = (now - datetime.timedelta(days=1)).date()
    coordinator.settings.update({
        "trip_date_time": datetime.datetime.combine(yesterday, datetime.time(7, 0)),
        "trip_homecoming_date_time": datetime.datetime.combine(yesterday, datetime.time(18, 0)),
        "trip_range_needed": 200.0, "trip_charge_procent": 0.0,
    })
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    applied = await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]})
    await _settle(hass)
    assert applied["status"] == "applied"
    assert yesterday.isoformat() in coordinator.engine.trip_days


async def test_clearing_needs_the_permission_too(hass: HomeAssistant, time_zone, loaded_entry, coordinator, hass_read_only_user) -> None:
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 300})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 300, "confirmation": first["code"]})
    await _settle(hass)
    refused = await _call(hass, "cable_juice_planner_clear_trip", {}, user_id=hass_read_only_user.id)
    assert refused["reason"] == "no_permission"
    assert _trip(coordinator)["trip_range_needed"] == 300.0


async def test_a_clear_code_that_expired_or_a_trip_that_changed_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator,
                                                                           monkeypatch) -> None:
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 300})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 300, "confirmation": first["code"]})
    await _settle(hass)
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    real_utcnow = llm_control.preview._utcnow
    for module in (llm_control.preview, llm_control.apply):
        monkeypatch.setattr(module, "_utcnow", lambda: dt_util.utcnow() + datetime.timedelta(minutes=6))
    assert (await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]}))["reason"] == "code_expired"
    llm_control.preview._utcnow = llm_control.apply._utcnow = real_utcnow
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    coordinator.settings["trip_range_needed"] = 310.0  # changed on the dashboard after the preview
    answer = await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]})
    assert answer["reason"] == "state_changed"
    assert _trip(coordinator)["trip_range_needed"] == 310.0


async def test_the_coordinator_refuses_a_store_that_is_not_complete_or_not_running(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    with pytest.raises(ValueError):
        coordinator.async_store_trip_fields({"trip_range_needed": 1.0}, reset=False)  # all four fields, or none
    coordinator._unloaded = True
    try:
        with pytest.raises(RuntimeError):
            coordinator.async_store_trip_fields(dict.fromkeys(TRIP_KEYS, None), reset=False)
    finally:
        coordinator._unloaded = False
    assert _trip(coordinator)["trip_range_needed"] == 0.0


async def test_the_way_back_of_a_set_without_an_earlier_trip_is_a_clear(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    assert "clear the trip" in preview["undo"] and "set the replaced trip" not in preview["undo"]
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]})
    await _settle(hass)
    assert answer["status"] == "applied"
    assert "clear the trip" in answer["undo"] and "cannot" not in answer["undo"]


async def test_the_way_back_of_a_set_that_replaces_a_trip_sets_that_trip_again(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 320})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 320, "confirmation": first["code"]})
    await _settle(hass)
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 330})
    assert "set the replaced trip again with" in preview["undo"]
    assert "cannot" not in preview["undo"] and "clear the trip" not in preview["undo"]


async def test_the_way_back_of_a_set_over_a_started_trip_says_it_cannot_be_set_again(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                    coordinator) -> None:
    now = dt_util.now().replace(tzinfo=None)
    coordinator.settings.update({"trip_range_needed": 320.0, "trip_date_time": now - datetime.timedelta(hours=2),
                                 "trip_homecoming_date_time": now + datetime.timedelta(days=1)})
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 330})
    assert "cannot set it again" in preview["undo"] and "set the replaced trip again" not in preview["undo"]
    assert "replaced trip has started" in preview["undo"]


async def test_the_way_back_names_the_preheat_that_a_clear_switches_off(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    coordinator.settings["trip_preheat"] = True
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": first["code"]})
    await _settle(hass)
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 320})
    assert "switches the trip's preheat off" in preview["undo"]
    assert "while_under_way" not in preview  # the trip is not under way: the plan does not count the car as home yet
    clear = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert "while_under_way" not in clear


@pytest.mark.parametrize(("says_away", "ends"), [(True, False), (False, True)])
async def test_a_new_departure_in_the_remembered_trip_ends_it_only_when_the_location_does_not_say_away(
        hass: HomeAssistant, time_zone, loaded_entry, coordinator, monkeypatch, says_away: bool, ends: bool) -> None:
    now = dt_util.now().replace(tzinfo=None)
    coordinator.engine.trip_away = {"departure": now - datetime.timedelta(hours=2), "homecoming": now + datetime.timedelta(days=5), "left": True}
    monkeypatch.setattr(coordinator.engine, "_location_says_away", lambda: says_away)
    monkeypatch.setattr(coordinator.engine, "car_seen_home", lambda: not says_away)  # the plan ends a trip whose car is seen home
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    assert preview["ends_remembered_trip"] is ends
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]})
    await _settle(hass)
    assert answer["status"] == "applied"
    assert (coordinator.engine.trip_away is None) is ends


async def test_a_trip_changed_while_the_entry_waits_for_its_state_lock_gets_a_new_preview(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                         coordinator) -> None:
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    lock = llm_state.get_state(hass).entry(coordinator.entry.entry_id).lock
    async with lock:
        task = asyncio.ensure_future(_call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]}))
        for _ in range(50):
            await asyncio.sleep(0)
        coordinator.settings["trip_range_needed"] = 333.0  # the user changes the trip on the dashboard while the change waits
    answer = await task
    await _settle(hass)
    assert answer["status"] == "refused" and answer["reason"] == "state_changed"
    assert answer["new_preview"]["status"] == "preview" and answer["new_preview"]["code"]
    assert coordinator.settings["trip_range_needed"] == 333.0


async def test_a_plan_that_waits_past_the_limit_answers_saved_and_still_being_calculated(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                        coordinator, monkeypatch) -> None:
    monkeypatch.setattr(llm_control.apply, "PLAN_WAIT_SECONDS", 0.05)
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    async with coordinator._job_lock:  # the plan cannot run while the lock is held
        answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]})
        assert answer["status"] == "applied" and answer["changed"] is True
        assert "still being calculated" in answer["plan"]
        assert _trip(coordinator)["trip_range_needed"] == 310.0  # saved before the wait
    await _settle(hass)


async def test_a_plan_that_failed_is_said_so_and_the_trip_stays_saved(hass: HomeAssistant, time_zone, loaded_entry, coordinator,
                                                                      monkeypatch) -> None:
    async def failed(reset, before) -> bool:
        return False

    monkeypatch.setattr(coordinator, "async_trip_flow", failed)
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]})
    await _settle(hass)
    assert answer["status"] == "applied" and "could not be calculated" in answer["plan"]
    assert _trip(coordinator)["trip_range_needed"] == 310.0


async def test_an_infinite_level_is_refused(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "level": float("inf")})
    assert answer["status"] == "refused" and answer["changed"] is False


async def test_a_reload_while_the_plan_is_calculated_answers_reloaded_and_the_trip_stays_saved(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                               coordinator, monkeypatch) -> None:
    real = llm_control.apply._still_this_car
    reloads = {"during_plan": False}

    def still_this_car(hass_: HomeAssistant, coordinator_: Any) -> bool:
        return real(hass_, coordinator_) and not reloads["during_plan"]  # the entry is reloaded while the plan is calculated

    async def reloaded(reset: bool, before: dict[str, Any]) -> bool:
        reloads["during_plan"] = True
        raise RuntimeError("Cable Juice Planner is not running")

    monkeypatch.setattr(llm_control.apply, "_still_this_car", still_this_car)
    monkeypatch.setattr(coordinator, "async_trip_flow", reloaded)
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]})
    assert answer["status"] == "reloaded" and answer["changed"] is None
    assert _trip(coordinator)["trip_range_needed"] == 310.0


# ---------------------------------------------------------------------------- #
# a guest on the charger, removal of one of two cars, the clear's hourly limit,
# plain numbers, and the plan's state when the job worked
# ---------------------------------------------------------------------------- #


async def test_a_guest_on_the_charger_is_named_and_the_trip_is_still_stored_as_given(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                     coordinator, monkeypatch) -> None:
    monkeypatch.setattr(coordinator, "charger_guest", lambda: True)
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200})
    assert preview["status"] == "preview"
    assert any("guest's car is on this charger" in note for note in preview["notes"])
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200, "confirmation": preview["code"]})
    await _settle(hass)
    assert answer["status"] == "applied" and answer["changed"] is True
    assert _trip(coordinator)["trip_range_needed"] == 200.0  # nothing wrong stored: the trip is the one given
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert preview["status"] == "preview"
    answer = await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]})
    await _settle(hass)
    assert answer["status"] == "applied"
    assert _trip(coordinator)["trip_range_needed"] == 0.0


async def test_removing_one_of_two_cars_keeps_both_apis_and_takes_only_its_codes(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                  coordinator) -> None:
    second = MockConfigEntry(domain=DOMAIN, title="Second car", data={**loaded_entry.data, CONF_CAR_NAME: "Second car"})
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    await _settle(hass)
    state = llm_state.get_state(hass)
    removed_code = state.issue({"kind": "clear_trip", "fields": None, "before": {}, "binding": {"entry_id": loaded_entry.entry_id}},
                               llm_control.preview._utcnow())
    kept_code = state.issue({"kind": "clear_trip", "fields": None, "before": {}, "binding": {"entry_id": second.entry_id}},
                            llm_control.preview._utcnow())
    assert await hass.config_entries.async_remove(loaded_entry.entry_id)
    await _settle(hass)
    assert await llm.async_get_api(hass, CONTROL_API, _context()) is not None  # a car is left: the API stays
    assert await llm.async_get_api(hass, READ_ONLY_API, _context()) is not None
    assert removed_code not in state.codes  # the removed car's codes are gone
    assert kept_code in state.codes
    assert await hass.config_entries.async_unload(second.entry_id)
    await _settle(hass)


async def test_the_hourly_limit_refuses_a_clear_too(hass: HomeAssistant, time_zone, loaded_entry, coordinator) -> None:
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 200, "confirmation": first["code"]})
    await _settle(hass)
    now = llm_control.preview._utcnow()
    state = llm_state.get_state(hass)
    for _ in range(llm_state.MAX_APPLIED_PER_HOUR - 1):  # the set above is the tenth change of the hour
        state.note_applied(loaded_entry.entry_id, now, {"action": "set_trip", "changed": True})
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert preview["status"] == "preview"
    answer = await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]})
    assert answer["status"] == "refused" and answer["changed"] is False
    assert answer["reason"] == "rate_limited" and answer["max_per_hour"] == llm_state.MAX_APPLIED_PER_HOUR
    assert _trip(coordinator)["trip_range_needed"] == 200.0  # not cleared


@pytest.mark.parametrize(("field", "value"), [
    ("distance", True), ("distance", False), ("distance", "abc"), ("distance", float("nan")), ("distance", float("inf")),
    ("level", True), ("level", "abc"), ("level", float("nan")), ("level", float("inf")), ("level", float("-inf")),
])
async def test_distance_and_level_must_be_plain_finite_numbers(hass: HomeAssistant, time_zone, loaded_entry, coordinator, field, value) -> None:
    answer = await _call(hass, "cable_juice_planner_set_trip", {**_times(), field: value})
    assert answer["status"] == "refused" and answer["changed"] is False


@pytest.mark.parametrize(("lookup", "plan"), [
    ({"error": FAILED}, "failed"),
    (None, "failed"),
    ({"unavailable": "no_plan"}, "failed"),
    ({"departures": []}, "calculated"),
])
def test_the_plan_is_failed_when_the_job_worked_but_the_lookup_shows_an_error_or_is_missing(monkeypatch, lookup, plan) -> None:
    now = dt_util.utcnow()
    monkeypatch.setattr(llm_control.apply, "_lookup_of", lambda coordinator: lookup)
    built = SimpleNamespace(engine=SimpleNamespace(plan_built_at=now + datetime.timedelta(seconds=1)))
    assert llm_control._plan_state(built, True, now) == plan
    assert llm_control._plan_state(built, False, now) == "failed"  # a failed job is failed whatever the lookup says


# ---------------------------------------------------------------------------- #
# the wording of the trip under way, the remembered trip, the plan's state
# ---------------------------------------------------------------------------- #


async def test_the_plan_counts_the_car_as_home_only_when_the_change_ends_a_trip_under_way(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                            coordinator) -> None:
    now = dt_util.now().replace(tzinfo=None)
    coordinator.settings.update({"trip_range_needed": 320.0, "trip_date_time": now - datetime.timedelta(hours=2),
                                 "trip_homecoming_date_time": now + datetime.timedelta(days=1)})
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 330})
    assert preview["while_under_way"] == llm_control.UNDER_WAY_TEXT
    clear = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert clear["while_under_way"] == llm_control.UNDER_WAY_TEXT


async def test_a_remembered_trip_alone_is_under_way_for_the_set_that_ends_it_and_the_clear(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                          coordinator, monkeypatch) -> None:
    now = dt_util.now().replace(tzinfo=None)
    coordinator.engine.trip_away = {"departure": now - datetime.timedelta(hours=2), "homecoming": now + datetime.timedelta(days=5), "left": True}
    monkeypatch.setattr(coordinator.engine, "_location_says_away", lambda: False)  # the new departure ends the remembered trip
    monkeypatch.setattr(coordinator.engine, "car_seen_home", lambda: True)
    ends = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 310})
    assert ends["ends_remembered_trip"] is True and ends["while_under_way"] == llm_control.UNDER_WAY_TEXT
    clear = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert clear["while_under_way"] == llm_control.UNDER_WAY_TEXT


async def test_a_set_that_keeps_the_remembered_trip_says_a_clear_ends_it(hass: HomeAssistant, time_zone, loaded_entry, coordinator,
                                                                         monkeypatch) -> None:
    now = dt_util.now().replace(tzinfo=None)
    coordinator.engine.trip_away = {"departure": now - datetime.timedelta(hours=2), "homecoming": now + datetime.timedelta(days=5), "left": True}
    monkeypatch.setattr(coordinator.engine, "_location_says_away", lambda: True)  # the location says away: the trip is kept
    preview = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 310})
    assert preview["ends_remembered_trip"] is False
    assert "keeps the trip the plan remembers" in preview["undo"] and "a clear ends it" in preview["undo"]
    assert "cannot be restored here" in preview["undo"]
    # a second leg that has started is replaced: the remembered trip is kept, so the plan still counts the car as away
    coordinator.settings.update({"trip_range_needed": 320.0, "trip_date_time": now - datetime.timedelta(hours=1),
                                 "trip_homecoming_date_time": now + datetime.timedelta(days=1)})
    second_leg = await _call(hass, "cable_juice_planner_set_trip", {**_times(), "distance": 310})
    assert second_leg["replaced_trip_has_started"] is True and second_leg["ends_remembered_trip"] is False
    assert "while_under_way" not in second_leg


async def test_a_clear_with_a_remembered_trip_says_it_ends_it_and_that_it_cannot_be_restored_here(hass: HomeAssistant, time_zone,
                                                                                                  loaded_entry, coordinator) -> None:
    now = dt_util.now().replace(tzinfo=None)
    coordinator.engine.trip_away = {"departure": now - datetime.timedelta(hours=2), "homecoming": now + datetime.timedelta(days=5), "left": True}
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    assert preview["status"] == "preview"
    assert "The clear ends the trip the plan remembers" in preview["undo"] and "cannot be restored here" in preview["undo"]


async def test_a_held_charger_test_says_the_change_is_saved_but_not_planned_yet(hass: HomeAssistant, time_zone, loaded_entry, coordinator,
                                                                                monkeypatch) -> None:
    monkeypatch.setattr(coordinator.engine, "charger_hold_active", lambda: True)  # the charger test holds the plan: nothing is built
    monkeypatch.setattr(coordinator.engine, "_charger_test_publish", lambda: None)  # the hold returns before the plan is built
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]})
    await _settle(hass)
    assert answer["status"] == "applied" and answer["changed"] is True
    assert "has not been calculated again yet" in answer["plan"]
    assert "calculated again just now" not in answer["plan"]


async def test_a_plan_that_failed_quietly_is_not_planned_and_the_older_lookup_is_not_called_calculated(hass: HomeAssistant, time_zone,
                                                                                                      loaded_entry, coordinator,
                                                                                                      monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise RuntimeError("the plan went wrong quietly")

    monkeypatch.setattr(coordinator.engine, "cheap_grid_charge_hours", broken)  # the charge check swallows it: the old lookup stays
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]})
    await _settle(hass)
    assert answer["status"] == "applied"
    assert "has not been calculated again yet" in answer["plan"]


@pytest.mark.parametrize(("built_offset", "plan"), [(-60, "not_planned"), (60, "calculated"), (0, "calculated")])
def test_the_plan_is_calculated_only_when_its_build_is_at_or_after_the_write(monkeypatch, built_offset: int, plan: str) -> None:
    written = dt_util.utcnow()
    monkeypatch.setattr(llm_control.apply, "_lookup_of", lambda coordinator: {"departures": []})
    engine = SimpleNamespace(plan_built_at=written + datetime.timedelta(seconds=built_offset))
    assert llm_control._plan_state(SimpleNamespace(engine=engine), True, written) == plan


async def test_a_queued_change_answers_not_known_with_the_recheck_note(hass: HomeAssistant, time_zone, loaded_entry, coordinator,
                                                                      monkeypatch) -> None:
    monkeypatch.setattr(llm_control.apply, "PLAN_WAIT_SECONDS", 0.05)
    times = _times()
    preview = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    async with llm_state.get_state(hass).entry(coordinator.entry.entry_id).lock:  # the entry is busy: the change waits for it
        answer = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": preview["code"]})
    assert answer["status"] == "not_known" and answer["changed"] is None
    assert "may still be written shortly" in answer["note"]
    await _settle(hass)


async def test_a_clear_still_ending_the_remembered_trip_is_saved_with_a_neutral_plan_text(hass: HomeAssistant, time_zone, loaded_entry,
                                                                                        coordinator, monkeypatch) -> None:
    monkeypatch.setattr(llm_control.apply, "PLAN_WAIT_SECONDS", 0.05)
    times = _times()
    first = await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310})
    await _call(hass, "cable_juice_planner_set_trip", {**times, "distance": 310, "confirmation": first["code"]})
    await _settle(hass)
    now = dt_util.now().replace(tzinfo=None)
    coordinator.engine.trip_away = {"departure": now - datetime.timedelta(hours=2), "homecoming": now + datetime.timedelta(days=5), "left": True}
    preview = await _call(hass, "cable_juice_planner_clear_trip", {})
    async with coordinator._job_lock:  # the clear's job waits: the remembered trip is still there when the answer comes
        answer = await _call(hass, "cable_juice_planner_clear_trip", {"confirmation": preview["code"]})
    assert answer["status"] == "applied" and answer["changed"] is True
    assert "still being calculated" in answer["plan"] and "trip is saved" not in answer["plan"]
    assert "still being ended" in answer["note"]
    await _settle(hass)
