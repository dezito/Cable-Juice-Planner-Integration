"""Setup, entities, triggers, services and unload of a Cable Juice Planner entry."""
from __future__ import annotations

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import mock_restore_cache

from custom_components.cable_juice_planner import _async_run_after_home_assistant_started
from custom_components.cable_juice_planner.coordinator import CJPCoordinator
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard
from custom_components.cable_juice_planner.prices import create_price_provider
from custom_components.cable_juice_planner.coordinator import lifecycle
from custom_components.cable_juice_planner.const import (
    BUTTON_KEYS,
    DOMAIN,
    NUMBER_SETTINGS,
    SELECT_SETTINGS,
    SITE_DEFAULTS,
    SWITCH_SETTINGS,
    TIME_SETTINGS,
)

from . import conftest
from .conftest import (
    CHARGER_KWH,
    CHARGER_POWER,
    EV_LEVEL as EV_LEVEL_ID,
    CHARGER_STATUS,
    CONSUMPTION,
    EV_PORT,
    MOCK_OPTIONS,
    MOCK_OPTIONS_NO_EV,
    OBJECT_PREFIX,
    async_advance,
    async_setup,
    async_unload_and_join,
    make_entry,
    make_site_entry,
    set_source_states,
)


def _state(hass: HomeAssistant, platform: str, key: str) -> str:
    return hass.states.get(f"{platform}.{OBJECT_PREFIX}_{key}").state


def _expected_settings(requires_ok) -> list[str]:
    return [
        *(f"switch.{OBJECT_PREFIX}_{key}" for key, info in SWITCH_SETTINGS.items() if requires_ok(info.get("requires"))),
        *(f"number.{OBJECT_PREFIX}_{key}" for key, info in NUMBER_SETTINGS.items() if requires_ok(info.get("requires"))),
        *(f"select.{OBJECT_PREFIX}_{key}" for key in SELECT_SETTINGS),
        *(f"time.{OBJECT_PREFIX}_{key}" for key in TIME_SETTINGS),
        *(f"button.{OBJECT_PREFIX}_{key}" for key in BUTTON_KEYS),
    ]


async def test_post_setup_work_waits_until_home_assistant_started(hass: HomeAssistant, mock_entry) -> None:
    """Every car dashboard and the site must wait, not only the first entry."""
    action = AsyncMock()
    second_action = AsyncMock()
    second_entry = make_entry("second")
    hass.set_state(CoreState.starting)

    await _async_run_after_home_assistant_started(hass, mock_entry, action, "cjp_test_startup")
    await _async_run_after_home_assistant_started(hass, second_entry, second_action, "cjp_second_test_startup")
    action.assert_not_awaited()
    second_action.assert_not_awaited()

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    action.assert_awaited_once_with()
    second_action.assert_awaited_once_with()

    action.reset_mock()
    await _async_run_after_home_assistant_started(hass, mock_entry, action, "cjp_test_reload")
    action.assert_awaited_once_with()


async def test_unload_removes_the_startup_listener_only_once(hass: HomeAssistant, mock_entry, caplog) -> None:
    """A reload after startup must not remove the fired one-time listener again (HA logs an error)."""
    action = AsyncMock()
    hass.set_state(CoreState.starting)
    with patch.object(mock_entry, "async_on_unload") as on_unload:
        await _async_run_after_home_assistant_started(hass, mock_entry, action, "cjp_test_startup")
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    action.assert_awaited_once_with()

    on_unload.call_args.args[0]()
    assert "Unable to remove unknown job listener" not in caplog.text


async def test_unload_before_startup_cancels_the_work(hass: HomeAssistant, mock_entry) -> None:
    action = AsyncMock()
    hass.set_state(CoreState.starting)
    with patch.object(mock_entry, "async_on_unload") as on_unload:
        await _async_run_after_home_assistant_started(hass, mock_entry, action, "cjp_test_startup")
    on_unload.call_args.args[0]()

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    action.assert_not_awaited()


@pytest.mark.parametrize(
    ("held", "unload_step"),
    [
        ("_async_validate_entities", "async_close_history"),  # before the history listener
        ("_async_odometer_history", "async_close_history"),  # before the startup job
        ("async_run_job", "async_close_history"),  # before the triggers
        ("async_run_job", "_async_save_unsaved"),  # the worker is closing: the startup job is refused
    ],
)
async def test_an_unload_during_the_startup_leaves_nothing_running(
    hass: HomeAssistant, mock_entry, monkeypatch: pytest.MonkeyPatch, held: str, unload_step: str
) -> None:
    """Home Assistant cancels the startup only after async_unload, which waits for what is being saved: a startup that goes on
    meanwhile must not start the timers and listeners the unload has just stopped, nor report a failed start."""
    reached, go_on, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_held, real_step, real_startup = (getattr(CJPCoordinator, name) for name in (held, unload_step, "_async_startup"))
    real_job, jobs = CJPEngine.startup, []

    def startup_job(self, *args, **kwargs):
        jobs.append("startup")
        return real_job(self, *args, **kwargs)

    async def hold(self, *args, **kwargs):
        reached.set()
        await go_on.wait()
        return await real_held(self, *args, **kwargs)

    async def startup(self) -> None:
        try:
            await real_startup(self)
        finally:
            ended.set()

    async def step(self) -> None:
        go_on.set()
        await ended.wait()  # the startup runs to its end in the middle of the unload
        await real_step(self)

    monkeypatch.setattr(CJPEngine, "startup", startup_job)
    monkeypatch.setattr(CJPCoordinator, held, hold)
    monkeypatch.setattr(CJPCoordinator, "_async_startup", startup)
    monkeypatch.setattr(CJPCoordinator, unload_step, step)
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    async with asyncio.timeout(20):
        await reached.wait()
        coordinator = mock_entry.runtime_data
        with patch.object(lifecycle.persistent_notification, "async_create") as notified:
            await async_unload_and_join(hass, mock_entry)

    left = list(coordinator._unsubs)
    for unsub in left:
        unsub()
    assert left == [] and not coordinator.started
    notified.assert_not_called()
    # only a job that was already asked for still runs
    assert jobs == (["startup"] if (held, unload_step) == ("async_run_job", "async_close_history") else [])


async def test_a_charging_loss_job_that_ends_during_the_unload_starts_no_timer(
    hass: HomeAssistant, loaded_entry, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = loaded_entry.runtime_data
    with monkeypatch.context() as patched:
        patched.setattr(coordinator, "async_run_job", AsyncMock(return_value=SimpleNamespace(value="wait_for_meter")))
        await coordinator._async_charging_loss("status")
        assert coordinator._charging_loss_timeout is not None
        coordinator._cancel_charging_loss_timeout()
        patched.setattr(coordinator, "_unloaded", True)
        await coordinator._async_charging_loss("status")
    assert coordinator._charging_loss_timeout is None


async def test_setup_creates_entities(hass: HomeAssistant, loaded_entry) -> None:
    assert loaded_entry.state is ConfigEntryState.LOADED
    coordinator = loaded_entry.runtime_data
    assert coordinator.started
    assert coordinator.last_job["error"] is None

    ent_reg = er.async_get(hass)
    expected = [
        *_expected_settings(lambda requires: requires in (None, "ev", "public_charging")),
        f"sensor.{OBJECT_PREFIX}_current_charging_rule",
        f"sensor.{OBJECT_PREFIX}_charger_action",
        f"event.{OBJECT_PREFIX}_ev_request",
        f"binary_sensor.{OBJECT_PREFIX}_public_charging_session_done",
    ]
    missing = [entity_id for entity_id in expected if ent_reg.async_get(entity_id) is None or hass.states.get(entity_id) is None]
    assert not missing
    # charger only entities are not created with a car integration
    assert hass.states.get(f"number.{OBJECT_PREFIX}_battery_level") is None
    # solar entities need a production entity
    assert hass.states.get(f"switch.{OBJECT_PREFIX}_solar_charging") is None


async def test_a_number_that_is_nan_is_refused(hass: HomeAssistant, loaded_entry) -> None:
    """number.set_value lets nan through (it is neither below the minimum nor above the maximum): the entity must refuse it."""
    entity_id = f"number.{OBJECT_PREFIX}_typical_daily_distance"
    before = _state(hass, "number", "typical_daily_distance")
    with pytest.raises(ServiceValidationError) as raised:
        await hass.services.async_call("number", "set_value", {"entity_id": entity_id, "value": float("nan")}, blocking=True)
    assert raised.value.translation_key == "number_not_finite"
    assert _state(hass, "number", "typical_daily_distance") == before


async def test_a_restored_number_that_is_not_finite_is_not_used(hass: HomeAssistant, loaded_entry) -> None:
    """A nan or inf kept in an older state must not come back as the value of the entity."""
    from custom_components.cable_juice_planner.number import CJPNumber

    number = CJPNumber(loaded_entry.runtime_data, "typical_daily_distance", NUMBER_SETTINGS["typical_daily_distance"])
    for value in (float("nan"), float("inf"), float("-inf"), "nan", "inf", None, "unknown"):
        assert number._valid(value) is None, value
    assert number._valid(50) == 50


async def test_no_charging_mode_does_not_charge(hass: HomeAssistant, loaded_entry) -> None:
    """With every charging rule off, and no typical daily distance (Foresighted AI charging charges for it), nothing is charged
    (⛔ no charging rules active)."""
    await hass.services.async_call("number", "set_value", {"entity_id": f"number.{OBJECT_PREFIX}_typical_daily_distance", "value": 0}, blocking=True)
    await async_advance(hass, 6)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, "sensor", "charger_action") == "stop"
    assert _state(hass, "sensor", "current_charging_rule").startswith("⛔")
    assert _state(hass, "sensor", "charger_phase_1_amps") == "0"


def _recorded_jobs(coordinator) -> list[str]:
    """The names of the jobs run from here on. Not coordinator.last_job: a cron or an hourly job whose time falls within the
    seconds a test advances runs too, and is then the last one."""
    jobs: list[str] = []
    original = coordinator.async_run_job

    async def _record(job_name, *args, **kwargs):
        jobs.append(job_name)
        return await original(job_name, *args, **kwargs)

    coordinator.async_run_job = _record
    return jobs


async def test_weekly_charging_stops_charging_when_unplugged(hass: HomeAssistant, loaded_entry) -> None:
    jobs = _recorded_jobs(loaded_entry.runtime_data)
    await hass.services.async_call("select", "select_option", {"entity_id": f"select.{OBJECT_PREFIX}_charging_method", "option": "weekly"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    # the new plan follows after the 5 s settings debounce
    await async_advance(hass, 6)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "recalculate" in jobs, jobs
    assert _state(hass, "sensor", "charger_action") == "stop"
    assert _state(hass, "sensor", "charger_phase_1_amps") == "0"


async def test_every_charging_method_can_be_used_with_the_work_plan(hass: HomeAssistant, loaded_entry) -> None:
    """No method excludes the work plan (weekly charging did): neither is turned off, and nothing is notified about a conflict."""
    await hass.services.async_call("switch", "turn_on", {"entity_id": f"switch.{OBJECT_PREFIX}_workplan_charging"}, blocking=True)
    for method in ("weekly", "smart", "fremsynet", "weekly"):
        await hass.services.async_call("select", "select_option", {"entity_id": f"select.{OBJECT_PREFIX}_charging_method", "option": method}, blocking=True)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _state(hass, "select", "charging_method") == method
        assert _state(hass, "switch", "workplan_charging") == "on"
    await hass.services.async_call("switch", "turn_on", {"entity_id": f"switch.{OBJECT_PREFIX}_workplan_charging"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, "select", "charging_method") == "weekly" and _state(hass, "switch", "workplan_charging") == "on"
    assert hass.states.get(f"switch.{OBJECT_PREFIX}_fill_up") is None, "the fill_up switch is gone"


async def test_number_setting_debounces_recalculation(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    await hass.services.async_call(
        "number", "set_value", {"entity_id": f"number.{OBJECT_PREFIX}_min_daily_battery_level", "value": 45}, blocking=True
    )
    assert coordinator.settings["min_daily_battery_level"] == 45
    assert coordinator._settings_debounce is not None
    jobs = _recorded_jobs(coordinator)
    await async_advance(hass, 6)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "recalculate" in jobs, jobs
    assert coordinator.last_job["error"] is None


async def test_plugging_in_runs_the_charger_jobs(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    jobs: list[str] = []
    original = coordinator.async_run_job

    async def _record(job_name, *args, **kwargs):
        jobs.append(job_name)
        return await original(job_name, *args, **kwargs)

    with patch.object(coordinator, "async_run_job", _record):
        hass.states.async_set(EV_PORT, "on")
        hass.states.async_set(CHARGER_STATUS, "awaiting_start")
        await hass.async_block_till_done(wait_background_tasks=True)
    assert "ev_port_changed" in jobs
    assert jobs.index("charger_status_changed") < jobs.index("charger_connected")
    assert coordinator.last_job["error"] is None


async def test_kwh_meter_change_is_ignored_without_charging_loss(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    coordinator.last_job.clear()
    hass.states.async_set(CHARGER_KWH, "1.5", {"unit_of_measurement": "kWh", "device_class": "energy"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.last_job == {}


async def test_enforce_planning_and_debug_info(hass: HomeAssistant, loaded_entry) -> None:
    await hass.services.async_call(DOMAIN, "enforce_planning", {}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert loaded_entry.runtime_data.last_job["job"] == "charge_trigger"
    response = await hass.services.async_call(DOMAIN, "debug_info", {"config_entry_id": loaded_entry.entry_id}, blocking=True, return_response=True)
    assert response["debug_info"][OBJECT_PREFIX]


async def test_enforce_planning_button(hass: HomeAssistant, loaded_entry) -> None:
    await hass.services.async_call("button", "press", {"entity_id": f"button.{OBJECT_PREFIX}_enforce_planning"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert loaded_entry.runtime_data.last_job["job"] == "charge_trigger"


async def test_manual_public_charging_session(hass: HomeAssistant, loaded_entry) -> None:
    start = dt_util.now().replace(microsecond=0) - dt_util.dt.timedelta(days=1)
    response = await hass.services.async_call(
        DOMAIN,
        "manual_add_public_charging_session",
        {"charging_session_start": start.isoformat(), "battery_level_begin": 20, "battery_level_end": 60, "total_charging_cost": 150},
        blocking=True,
        return_response=True,
    )
    assert response["status"] == "success", response
    assert response["data"]["Added Percentage"] == 40.0
    assert response["data"]["Total Charging Cost"] == 150.0
    # 40 % of 75 kWh, charging loss included
    assert response["data"]["Added kWh"] == pytest.approx(30 / 0.95, rel=0.02)


@pytest.mark.parametrize(
    "bad",
    [
        {"total_charging_cost": float("nan")},
        {"total_charging_cost": float("inf")},
        {"total_charging_cost": -5},
        {"total_charging_cost": 1_000_000_001},
        {"battery_level_begin": float("nan"), "battery_level_end": 60},
        {"battery_level_begin": 20, "battery_level_end": float("inf")},
        {"battery_level_begin": 20, "battery_level_end": 101},
        {"battery_level_begin": -1, "battery_level_end": 60},
        {"battery_level_added": float("nan"), "battery_level_begin": None, "battery_level_end": None},
        {"battery_kwh_added": float("nan"), "battery_level_begin": None, "battery_level_end": None},
        {"battery_kwh_added": float("inf"), "battery_level_begin": None, "battery_level_end": None},
        {"battery_kwh_added": 1001, "battery_level_begin": None, "battery_level_end": None},
    ],
    ids=lambda bad: "-".join(f"{key}={value}" for key, value in bad.items()),
)
async def test_manual_public_charging_session_refuses_numbers_that_are_not_real_amounts(hass: HomeAssistant, loaded_entry, bad: dict) -> None:
    """nan and inf pass a plain `<= 0` check, so the schema (and the engine) must refuse them before a session is booked."""
    start = dt_util.now().replace(microsecond=0) - dt_util.dt.timedelta(days=1)
    data = {"charging_session_start": start.isoformat(), "battery_level_begin": 20, "battery_level_end": 60, "total_charging_cost": 150, "add_to_history": True}
    data.update(bad)
    data = {key: value for key, value in data.items() if value is not None}
    history_before = dict(loaded_entry.runtime_data.engine.charging_history_db)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "manual_add_public_charging_session", data, blocking=True, return_response=True)
    assert dict(loaded_entry.runtime_data.engine.charging_history_db) == history_before


@pytest.mark.parametrize("cost", [3_500_000, 250_000.5, 999_999_999])
async def test_manual_public_charging_session_accepts_the_amounts_of_currencies_worth_less_than_a_krone(hass: HomeAssistant, loaded_entry, cost: float) -> None:
    """A session in JPY, KRW, HUF, IDR or VND easily costs hundreds of thousands: the amount is the user's own and is not scaled."""
    start = dt_util.now().replace(microsecond=0) - dt_util.dt.timedelta(days=1)
    response = await hass.services.async_call(
        DOMAIN,
        "manual_add_public_charging_session",
        {"charging_session_start": start.isoformat(), "battery_level_begin": 20, "battery_level_end": 60, "total_charging_cost": cost},
        blocking=True,
        return_response=True,
    )
    assert response["status"] == "success", response
    assert response["data"]["Total Charging Cost"] == pytest.approx(cost)


async def test_settings_and_databases_survive_reload(hass: HomeAssistant, loaded_entry, hass_storage) -> None:
    entry_id = loaded_entry.entry_id
    await hass.services.async_call("switch", "turn_on", {"entity_id": f"switch.{OBJECT_PREFIX}_workplan_charging"}, blocking=True)
    await hass.services.async_call("time", "set_value", {"entity_id": f"time.{OBJECT_PREFIX}_workday_departure_monday", "time": "06:15:00"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    for name in ("charging_history", "power_values", "kwh_avg_prices", "drive_efficiency", "runtime"):
        assert f"{DOMAIN}.{entry_id}.{name}" in hass_storage, name

    old_coordinator = loaded_entry.runtime_data
    assert await hass.config_entries.async_reload(entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)

    assert loaded_entry.runtime_data is not old_coordinator
    assert _state(hass, "switch", "workplan_charging") == "on"
    assert _state(hass, "time", "workday_departure_monday") == "06:15:00"


async def test_entity_names_follow_the_language_of_the_entry(hass: HomeAssistant, loaded_entry) -> None:
    """HA names translation_key entities in its UI language (en), CJP in the entry's (da, then en)."""
    assert hass.config.language == "en"
    entity_id = f"number.{OBJECT_PREFIX}_trip_range_needed"
    # {distance} is filled in like HA does for its own translations
    assert er.async_get(hass).async_get(entity_id).original_name == "Tur km forbrug"

    old_coordinator = loaded_entry.runtime_data
    hass.config_entries.async_update_entry(loaded_entry, options={**loaded_entry.options, "language": "en"})
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)

    assert loaded_entry.runtime_data is not old_coordinator
    assert er.async_get(hass).async_get(entity_id).original_name == "Trip km needed"
    assert hass.states.get(entity_id).attributes["friendly_name"].endswith("Trip km needed")


async def test_simulated_battery_level_entity(hass: HomeAssistant) -> None:
    """With a car integration and the simulation, number.cjp_<prefix>_battery_level is the simulated level."""
    set_source_states(hass, charger_status="charging", ev_level=40)
    entry = make_entry(options={**MOCK_OPTIONS, "simulate_battery_level_while_charging": True})
    await async_setup(hass, entry)
    entity_id = f"number.{OBJECT_PREFIX}_battery_level"
    state = hass.states.get(entity_id)
    assert float(state.state) == 40
    assert state.attributes["real_battery_level"] == 40
    assert er.async_get(hass).async_get(entity_id).original_name == "Simuleret batteriniveau"
    assert state.attributes["help"].startswith("Simuleret batteriniveau (")

    # the car's level is behind: the entered level is used after the settings debounce
    await hass.services.async_call("number", "set_value", {"entity_id": entity_id, "value": 35}, blocking=True)
    await async_advance(hass, 6)
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get(entity_id)
    assert float(state.state) == 35
    assert state.attributes["entered"] is True
    assert entry.runtime_data.last_job["error"] is None

    # switched off: no unavailable battery level is left behind
    old_coordinator = entry.runtime_data
    hass.config_entries.async_update_entry(entry, options={**entry.options, "simulate_battery_level_while_charging": False})
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)
    assert er.async_get(hass).async_get(entity_id) is None
    await async_unload_and_join(hass, entry)


async def test_a_retired_number_and_button_leave_the_registry(hass: HomeAssistant) -> None:
    """The What-if target number (the maximum recommended level is the target) and the stop button are gone: old registry entries are removed."""
    entry = make_entry()
    ent_reg = er.async_get(hass)
    old = [
        ent_reg.async_get_or_create(platform, DOMAIN, f"{entry.entry_id}_{key}", suggested_object_id=f"{OBJECT_PREFIX}_{key}").entity_id
        for platform, key in (("number", "what_if_target_battery_level"), ("button", "stop_what_if"))
    ]
    set_source_states(hass)
    await async_setup(hass, entry)
    assert all(ent_reg.async_get(entity_id) is None and hass.states.get(entity_id) is None for entity_id in old)
    assert hass.states.get(f"number.{OBJECT_PREFIX}_what_if_max_recommended_battery_level") is not None  # the target now
    await async_unload_and_join(hass, entry)


async def test_no_public_charging_entities_without_a_location(hass: HomeAssistant) -> None:
    """Without the car's location no public charge is detected: its entities are not created, old ones leave the registry."""
    entry = make_entry(options={**MOCK_OPTIONS, "location_entity_id": ""})
    ent_reg = er.async_get(hass)
    old = [
        ent_reg.async_get_or_create(platform, DOMAIN, f"{entry.entry_id}_{key}", suggested_object_id=f"{OBJECT_PREFIX}_{key}").entity_id
        for platform, key in (("binary_sensor", "public_charging_session_done"), ("number", "public_charging_session_cost"))
    ]
    set_source_states(hass)
    await async_setup(hass, entry)
    coordinator = entry.runtime_data
    assert coordinator.last_job["error"] is None
    assert all(ent_reg.async_get(entity_id) is None and hass.states.get(entity_id) is None for entity_id in old)
    # the other car entities are still there
    assert hass.states.get(f"event.{OBJECT_PREFIX}_ev_request") is not None
    # plugging in and out away from home starts no session
    hass.states.async_set(EV_PORT, "on")
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set(EV_PORT, "off")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.engine.public_charging_sessions == []
    assert not coordinator.engine.get_public_charging_session_done()
    await async_unload_and_join(hass, entry)


async def test_charger_only_instance_without_total_range(hass: HomeAssistant, caplog) -> None:
    """number.cjp_<prefix>_estimated_total_range is 0 until entered: 3 km per % is used, not a division by zero."""
    set_source_states(hass, ev=False)
    entry = make_entry(options=MOCK_OPTIONS_NO_EV)
    await async_setup(hass, entry)
    coordinator = entry.runtime_data
    assert float(_state(hass, "number", "estimated_total_range")) == 0.0
    assert coordinator.engine.charger_mode != "error"
    assert "division by zero" not in caplog.text
    assert "Error running charge_if_needed" not in caplog.text
    await async_unload_and_join(hass, entry)


async def test_charger_only_instance(hass: HomeAssistant) -> None:
    """Without a car integration CJP waits (max 30 min) for the battery level entered in number.cjp_<prefix>_battery_level."""
    set_source_states(hass, ev=False)
    entry = make_entry(options=MOCK_OPTIONS_NO_EV)
    await async_setup(hass, entry)
    coordinator = entry.runtime_data
    assert coordinator.started
    assert coordinator.last_job["error"] is None
    assert hass.states.get(f"number.{OBJECT_PREFIX}_battery_level") is not None
    assert hass.states.get(f"event.{OBJECT_PREFIX}_ev_request") is None

    jobs: list[str] = []
    original = coordinator.async_run_job

    # the clock is real: advancing it can pass a cron time (every 5 minutes, hour end, ...),
    # only the jobs of plugging in count here
    timed = {"cron", "hour_end", "price_update", "append_prices", "preheat_cron", "charging_loss_update", "economy_update", "analysis_update"}

    async def _record(job_name, *args, **kwargs):
        if job_name not in timed:
            jobs.append(job_name)
        return await original(job_name, *args, **kwargs)

    async def _tick(times: int) -> None:
        for _ in range(times):
            await async_advance(hass, 5)

    with patch.object(coordinator, "async_run_job", _record):
        hass.states.async_set(CHARGER_STATUS, "awaiting_start")
        await _tick(3)  # charger_status_changed, then the wait loop polls every 5 s
        assert jobs == ["charger_status_changed"]

        await hass.services.async_call("number", "set_value", {"entity_id": f"number.{OBJECT_PREFIX}_battery_level", "value": 35}, blocking=True)
        await _tick(3)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert "charger_connected" in jobs
    assert coordinator.settings["battery_level"] == 35
    assert coordinator.last_job["error"] is None
    await async_unload_and_join(hass, entry)


async def test_missing_entity_waits_and_notifies(hass: HomeAssistant, mock_entry, monkeypatch) -> None:
    assert conftest.MISSING_ENTITY_RETRY_SECONDS == 120
    monkeypatch.setattr(lifecycle, "MISSING_ENTITY_RETRY_SECONDS", conftest.MISSING_ENTITY_RETRY_SECONDS)
    set_source_states(hass)
    hass.states.async_remove(CONSUMPTION)
    mock_entry.add_to_hass(hass)
    with patch.object(persistent_notification, "async_create", wraps=persistent_notification.async_create) as create:
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        assert not mock_entry.runtime_data.started
        await async_advance(hass, 121)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.runtime_data.started
    calls = {call.kwargs.get("notification_id"): call for call in create.call_args_list}
    assert CONSUMPTION in calls[f"{mock_entry.data['entity_prefix']}_validation_procedure_missing_entity_ids"].args[1]
    await async_unload_and_join(hass, mock_entry)


def _startup_notification(hass: HomeAssistant, coordinator):
    return hass.data["persistent_notification"].get(f"{coordinator.prefix}_startup_notification")


async def test_successful_startup_leaves_no_notification(hass: HomeAssistant, mock_entry) -> None:
    """The start only goes to the log, and a notice of an earlier failed start is dismissed."""
    set_source_states(hass)
    persistent_notification.async_create(hass, "old error", title="old", notification_id=f"{mock_entry.data['entity_prefix']}_startup_notification")
    await async_setup(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    assert coordinator.started
    assert _startup_notification(hass, coordinator) is None
    await async_unload_and_join(hass, mock_entry)


async def test_failed_startup_keeps_a_notification(hass: HomeAssistant, mock_entry) -> None:
    set_source_states(hass)
    with patch.object(CJPCoordinator, "_async_setup_buffers", side_effect=RuntimeError("boom")):
        await async_setup(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    assert not coordinator.started
    notification = _startup_notification(hass, coordinator)
    assert notification is not None
    assert "boom" in notification["message"]
    assert notification["title"].startswith("⛔")
    await async_unload_and_join(hass, mock_entry)


async def test_engine_error_in_the_startup_job_keeps_a_notification(hass: HomeAssistant, mock_entry) -> None:
    """run_job catches an exception of the startup job: that is not a successful start."""
    set_source_states(hass)
    persistent_notification.async_create(hass, "old", title="old", notification_id=f"{mock_entry.data['entity_prefix']}_startup_notification")
    with patch.object(CJPEngine, "startup", side_effect=RuntimeError("engine boom")):
        await async_setup(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    notification = _startup_notification(hass, coordinator)
    assert notification is not None
    assert "engine boom" in notification["message"]
    assert notification["title"].startswith("⛔")
    await async_unload_and_join(hass, mock_entry)


async def test_solar_help_has_no_stray_placeholder_after_a_failed_startup(hass: HomeAssistant) -> None:
    """Before the startup job has published the steps table (or when it never does) the help ends without a "?"."""
    set_source_states(hass)
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar"})
    with patch.object(CJPCoordinator, "_async_setup_buffers", side_effect=RuntimeError("boom")):
        await async_setup(hass, entry)
    help_text = hass.states.get(f"switch.{OBJECT_PREFIX}_solar_charging").attributes["help"]
    assert "{charging_amps_table}" not in help_text
    assert not help_text.rstrip().endswith("?")
    await async_unload_and_join(hass, entry)


HOME_BATTERY_ENTITIES = (
    ("number", "ev_charge_after_powerwall_battery_level"),
    ("switch", "powerwall_discharge_above_needed"),
)


async def test_no_home_battery_entities_without_a_home_battery(hass: HomeAssistant) -> None:
    """Without a configured home battery its two settings are neither created nor left behind unavailable."""
    set_source_states(hass)
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    ent_reg = er.async_get(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar"})
    entry.add_to_hass(hass)
    # entities of an earlier configuration with a home battery
    for platform, key in HOME_BATTERY_ENTITIES:
        ent_reg.async_get_or_create(platform, DOMAIN, f"{entry.entry_id}_{key}", config_entry=entry, suggested_object_id=f"{OBJECT_PREFIX}_{key}")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(f"switch.{OBJECT_PREFIX}_solar_charging") is not None
    for platform, key in HOME_BATTERY_ENTITIES:
        assert ent_reg.async_get(f"{platform}.{OBJECT_PREFIX}_{key}") is None
        assert hass.states.get(f"{platform}.{OBJECT_PREFIX}_{key}") is None
    await async_unload_and_join(hass, entry)


async def test_home_battery_entities_with_a_home_battery(hass: HomeAssistant) -> None:
    set_source_states(hass)
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set("sensor.powerwall_battery", "50", {"unit_of_measurement": "%", "device_class": "battery"})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar", "powerwall_battery_level_entity_id": "sensor.powerwall_battery"})
    await async_setup(hass, entry)
    for platform, key in HOME_BATTERY_ENTITIES:
        assert hass.states.get(f"{platform}.{OBJECT_PREFIX}_{key}") is not None
    await async_unload_and_join(hass, entry)


SOLAR_SWITCHES = ("solar_charging", "solar_phase_damping", "solar_start_stop_damping")
REMOVED_SOLAR_ENTITIES = (
    *(("switch", key) for key in SOLAR_SWITCHES),
    ("sensor", "solar_over_production_current_hour"),
    ("sensor", "solar_charged_percentage"),
)


async def test_removing_solar_removes_the_solar_switches_and_sensors(hass: HomeAssistant) -> None:
    """Without solar panels the solar switches and sensors are not left behind as unavailable entities. The counter of
    the kWh charged by solar stays: removing it could lose what it has counted (user decision)."""
    set_source_states(hass)
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    ent_reg = er.async_get(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar"})
    await async_setup(hass, entry)
    for platform, key in (*REMOVED_SOLAR_ENTITIES, ("sensor", "kwh_charged_by_solar")):
        assert hass.states.get(f"{platform}.{OBJECT_PREFIX}_{key}") is not None, key

    hass.config_entries.async_update_entry(entry, options={**entry.options, "production_entity_id": ""})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    for platform, key in REMOVED_SOLAR_ENTITIES:
        assert ent_reg.async_get(f"{platform}.{OBJECT_PREFIX}_{key}") is None, key
        assert hass.states.get(f"{platform}.{OBJECT_PREFIX}_{key}") is None, key
    assert ent_reg.async_get(f"sensor.{OBJECT_PREFIX}_kwh_charged_by_solar") is not None
    # the other switches stay
    assert hass.states.get(f"switch.{OBJECT_PREFIX}_workplan_charging") is not None
    # the generated dashboard, built from what exists, shows nothing of what was removed
    existing = set(hass.states.async_entity_ids())
    existing.update(entity.entity_id for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id))
    config = entry.runtime_data.config
    rendered = await hass.async_add_executor_job(render_dashboard, config, "test", entry.entry_id, existing)
    for platform, key in REMOVED_SOLAR_ENTITIES:
        assert f"{platform}.{OBJECT_PREFIX}_{key}" not in rendered, key
    await async_unload_and_join(hass, entry)


async def test_solar_added_again_brings_the_solar_switches_back_as_they_were(hass: HomeAssistant) -> None:
    """Removed and added again in the same run of Home Assistant: what the switches were set to is restored."""
    set_source_states(hass)
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar"})
    await async_setup(hass, entry)
    for key, service in (("solar_charging", "turn_off"), ("solar_phase_damping", "turn_off")):
        await hass.services.async_call("switch", service, {"entity_id": f"switch.{OBJECT_PREFIX}_{key}"}, blocking=True)

    for production in ("", "sensor.solar"):
        hass.config_entries.async_update_entry(entry, options={**entry.options, "production_entity_id": production})
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    # both are on by default: "off" after the reload can only be what the user set, restored
    assert hass.states.get(f"switch.{OBJECT_PREFIX}_solar_charging").state == "off"
    assert hass.states.get(f"switch.{OBJECT_PREFIX}_solar_phase_damping").state == "off"
    await async_unload_and_join(hass, entry)


async def test_a_reload_with_solar_keeps_the_solar_switches_and_what_they_are_set_to(hass: HomeAssistant) -> None:
    """Only a setup without solar panels removes them: not a reload, and not a solar sensor that is unavailable."""
    set_source_states(hass)
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    ent_reg = er.async_get(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar"})
    await async_setup(hass, entry)
    await hass.services.async_call("switch", "turn_off", {"entity_id": f"switch.{OBJECT_PREFIX}_solar_phase_damping"}, blocking=True)
    before = {key: ent_reg.async_get(f"{platform}.{OBJECT_PREFIX}_{key}").id for platform, key in REMOVED_SOLAR_ENTITIES}

    hass.states.async_set("sensor.solar", "unavailable")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert {key: ent_reg.async_get(f"{platform}.{OBJECT_PREFIX}_{key}").id for platform, key in REMOVED_SOLAR_ENTITIES} == before
    assert hass.states.get(f"switch.{OBJECT_PREFIX}_solar_phase_damping").state == "off"
    await async_unload_and_join(hass, entry)


async def test_solar_help_text_shows_the_charging_steps(hass: HomeAssistant) -> None:
    """The steps table that used to be in the startup notification is in the help of the solar switch (dashboard)."""
    set_source_states(hass)
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar"})
    await async_setup(hass, entry)
    help_text = hass.states.get(f"switch.{OBJECT_PREFIX}_solar_charging").attributes["help"]
    assert "{charging_amps_table}" not in help_text
    assert "| Overskud fra | Strøm | Faser | Ladeeffekt |" in help_text
    assert "| 1455 W | 6 A | 1 | 1380 W |" in help_text
    assert _startup_notification(hass, entry.runtime_data) is None
    await async_unload_and_join(hass, entry)


async def test_the_phase_damping_switch_is_on_and_warns_about_switching_phases(hass: HomeAssistant) -> None:
    set_source_states(hass)
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar"})
    await async_setup(hass, entry)
    state = hass.states.get(f"switch.{OBJECT_PREFIX}_solar_phase_damping")
    assert state.state == "on"
    assert "belaste bilen og laderen" in state.attributes["description"]
    # the "Read more" under Solar on the dashboard is the help of the solar charging switch
    help_text = hass.states.get(f"switch.{OBJECT_PREFIX}_solar_charging").attributes["help"]
    assert "Begræns skift mellem 1 og 3 faser" in help_text
    assert "belaste bilen og laderen" in help_text
    await async_unload_and_join(hass, entry)


async def test_the_start_stop_damping_switch_is_on_and_says_that_it_can_buy_grid_power(hass: HomeAssistant) -> None:
    set_source_states(hass)
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar"})
    await async_setup(hass, entry)
    state = hass.states.get(f"switch.{OBJECT_PREFIX}_solar_start_stop_damping")
    assert state.state == "on"
    assert "belaste bilen og laderen" in state.attributes["description"] and "netstrøm" in state.attributes["description"]
    help_text = hass.states.get(f"switch.{OBJECT_PREFIX}_solar_charging").attributes["help"]
    assert "Begræns start og stop på sol" in help_text
    assert "fra nettet eller husbatteriet" in help_text
    assert "stoppes der først, når overskuddet har været under det første trin i 10 minutter" in help_text
    await async_unload_and_join(hass, entry)


async def test_unload(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    await async_unload_and_join(hass, loaded_entry)
    assert loaded_entry.state is ConfigEntryState.NOT_LOADED
    assert not coordinator._unsubs
    assert _state(hass, "sensor", "charger_action") == "unavailable"


async def test_migration_moves_solar_sell_price_to_options(hass: HomeAssistant, mock_entry) -> None:
    """2.1 -> 2.2: the number value becomes an option, the removed entities leave the registry."""
    ent_reg = er.async_get(hass)
    mock_entry.add_to_hass(hass)
    removed = {}
    for platform, key in (("number", "solar_sell_fixed_price"), ("switch", "deactivate_script"), ("button", "restart_script")):
        removed[key] = ent_reg.async_get_or_create(platform, DOMAIN, f"{mock_entry.entry_id}_{key}", suggested_object_id=f"{OBJECT_PREFIX}_{key}").entity_id
    mock_restore_cache(hass, [State(removed["solar_sell_fixed_price"], "0.85")])
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9  # and on through the later migrations
    assert mock_entry.options["solar_sell_fixed_price"] == 0.85
    assert mock_entry.runtime_data.config["solar"]["production_price"] == 0.85
    assert all(ent_reg.async_get(entity_id) is None for entity_id in removed.values())
    await async_unload_and_join(hass, mock_entry)


async def test_migration_moves_last_full_charge_to_the_sensor(hass: HomeAssistant, mock_entry) -> None:
    """2.2 -> 2.3: the datetime entity becomes a sensor the user cannot change, its value is kept."""
    ent_reg = er.async_get(hass)
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, minor_version=2)
    old = ent_reg.async_get_or_create("datetime", DOMAIN, f"{mock_entry.entry_id}_last_full_charge", suggested_object_id=f"{OBJECT_PREFIX}_last_full_charge").entity_id
    mock_restore_cache(hass, [State(old, "2026-10-14T08:00:00+00:00")])
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert ent_reg.async_get(old) is None
    sensor = hass.states.get(f"sensor.{OBJECT_PREFIX}_last_full_charge")
    assert sensor is not None and dt_util.parse_datetime(sensor.state) == dt_util.parse_datetime("2026-10-14T08:00:00+00:00")
    await async_unload_and_join(hass, mock_entry)


async def test_migration_drops_the_removed_testing_mode(hass: HomeAssistant, mock_entry) -> None:
    """2.3 -> 2.4: a stored testing_mode is removed from the options, the other options stay."""
    mock_entry.add_to_hass(hass)
    options = {**mock_entry.options, "testing_mode": True}
    hass.config_entries.async_update_entry(mock_entry, options=options, minor_version=3)
    assert mock_entry.options["testing_mode"] is True
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert "testing_mode" not in mock_entry.options
    assert mock_entry.options["battery_size"] == options["battery_size"]
    await async_unload_and_join(hass, mock_entry)


def _migration_backups(config_dir) -> list:
    folder = config_dir / "cable_juice_planner_backups"
    return sorted(folder.glob("*_before_migration.json")) if folder.is_dir() else []


async def test_a_car_is_backed_up_before_it_is_migrated(hass: HomeAssistant, mock_entry, real_migration_backup) -> None:
    """The backup holds the options as they were before the migration (also what the migration removes)."""
    import json

    mock_entry.add_to_hass(hass)
    options = {**mock_entry.options, "testing_mode": True}
    hass.config_entries.async_update_entry(mock_entry, options=options, minor_version=3)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9 and "testing_mode" not in mock_entry.options
    [path] = _migration_backups(real_migration_backup)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["reason"] == "before_migration" and saved["integration"] == DOMAIN
    assert saved["options"]["testing_mode"] is True and saved["options"]["battery_size"] == options["battery_size"]
    await async_unload_and_join(hass, mock_entry)


async def test_no_backup_is_made_when_nothing_is_migrated(hass: HomeAssistant, mock_entry, real_migration_backup) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, minor_version=9)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _migration_backups(real_migration_backup) == []
    await async_unload_and_join(hass, mock_entry)


async def test_the_grid_connection_is_not_backed_up_before_its_migration(hass: HomeAssistant, real_migration_backup) -> None:
    set_source_states(hass)
    site = make_site_entry(testing_mode=True)
    site.add_to_hass(hass)
    hass.config_entries.async_update_entry(site, minor_version=3)
    assert await hass.config_entries.async_setup(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert site.minor_version == 9 and _migration_backups(real_migration_backup) == []
    await hass.config_entries.async_unload(site.entry_id)


async def test_a_failing_backup_does_not_stop_the_migration(hass: HomeAssistant, mock_entry, real_migration_backup, caplog) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, minor_version=3)
    set_source_states(hass)
    with patch("custom_components.cable_juice_planner.async_export", AsyncMock(side_effect=OSError("disk full"))):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.state is ConfigEntryState.LOADED and mock_entry.minor_version == 9
    assert "Could not back up" in caplog.text
    await async_unload_and_join(hass, mock_entry)


def _upgrade_notice(hass: HomeAssistant):
    """The repair that says what the upgrade did: it is persistent (it stays over a restart until it is ignored)."""
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "cjp_upgrade_charger_units")
    if issue is not None:
        assert issue.is_persistent and not issue.is_fixable and issue.translation_key == "charger_upgrade"
        assert issue.translation_placeholders["ai_upgrade_url"].endswith("/docs/ai-upgrade.md")
    return issue


async def test_an_upgraded_car_gets_a_notice_with_its_backup_and_its_charger(hass: HomeAssistant, mock_entry, real_migration_backup, real_upgrade_notice) -> None:
    from custom_components.cable_juice_planner.charger_unit import charger_entries

    hass.config.language = "en"
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "language": "en"})
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    notice = _upgrade_notice(hass)
    [path] = _migration_backups(real_migration_backup)
    [charger] = charger_entries(hass)
    assert notice is not None
    cars = notice.translation_placeholders["cars"]
    assert path.name in cars and charger.title in cars
    # the same said in the notifications (the bell), with the cars and a pointer to the repair
    from homeassistant.components.persistent_notification import _async_get_or_create_notifications  # noqa: PLC0415

    notification = _async_get_or_create_notifications(hass)["cjp_upgrade_charger_units"]
    assert notification["title"] == "Cable Juice Planner: your setup was converted to charger entries"
    assert path.name in notification["message"] and charger.title in notification["message"] and "Repairs" in notification["message"]
    await async_unload_and_join(hass, mock_entry)


@pytest.mark.parametrize("minor", [2, 7, 8], ids=["from_2.2", "from_2.7", "from_2.8_the_released_1x"])
async def test_a_car_of_every_released_minor_version_ends_on_2_9_with_backup_notice_and_charger(
    hass: HomeAssistant, mock_entry, real_migration_backup, real_upgrade_notice, minor
) -> None:
    """2.8 is what version 1.3.2 stores (the history migration is released): it only runs the charger step. Older entries run both."""
    import json  # noqa: PLC0415

    from custom_components.cable_juice_planner.charger_unit import charger_entries  # noqa: PLC0415
    from custom_components.cable_juice_planner.const import CONF_NEEDS_CHARGER  # noqa: PLC0415

    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "power_values_db_data_to_save": 15}, minor_version=minor)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    # the history is 56 days only for an entry that had not been through that step (2.8 keeps the user's 15)
    assert mock_entry.options["power_values_db_data_to_save"] == (15 if minor == 8 else 56)
    assert CONF_NEEDS_CHARGER not in mock_entry.data  # the mark is removed when the car has its charger
    [charger] = charger_entries(hass)
    [path] = _migration_backups(real_migration_backup)
    backup = json.loads(path.read_text(encoding="utf-8"))
    assert backup["options_version"] == 8  # a backup is never older than the history step
    assert backup["options"]["power_values_db_data_to_save"] == (15 if minor == 8 else 56)
    notice = _upgrade_notice(hass)
    assert notice is not None and path.name in notice.translation_placeholders["cars"] and charger.title in notice.translation_placeholders["cars"]
    await async_unload_and_join(hass, mock_entry)


async def test_the_upgrade_notice_is_in_the_language_of_the_car(hass: HomeAssistant, mock_entry, real_upgrade_notice) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "language": "da"})
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    notice = _upgrade_notice(hass)
    assert notice is not None
    assert "ingen (den kunne ikke laves" in notice.translation_placeholders["cars"]  # the backup is mocked away here: none was made
    await async_unload_and_join(hass, mock_entry)


async def test_a_new_car_gets_no_upgrade_notice(hass: HomeAssistant, mock_entry, real_upgrade_notice) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, minor_version=9)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _upgrade_notice(hass) is None
    await async_unload_and_join(hass, mock_entry)


async def test_the_grid_connection_gets_no_upgrade_notice(hass: HomeAssistant, real_upgrade_notice) -> None:
    set_source_states(hass)
    site = make_site_entry()
    site.add_to_hass(hass)
    hass.config_entries.async_update_entry(site, minor_version=3)
    assert await hass.config_entries.async_setup(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _upgrade_notice(hass) is None
    await hass.config_entries.async_unload(site.entry_id)


async def test_two_upgraded_cars_share_one_notice(hass: HomeAssistant, real_upgrade_notice) -> None:
    from custom_components.cable_juice_planner.upgrade_notice import async_note_linked_car, async_note_upgraded_car

    await async_note_upgraded_car(hass, "one", "Car one", "en", "one_backup.json")
    await async_note_upgraded_car(hass, "two", "Car two", "en", None)
    await async_note_linked_car(hass, "one", "Charger 1")
    await async_note_linked_car(hass, "unknown", "Charger 9")  # a car that was not upgraded changes nothing
    message = _upgrade_notice(hass).translation_placeholders["cars"]
    assert "**Car one** – charger: Charger 1; backup: `one_backup.json`" in message
    assert "**Car two** – charger: not linked yet" in message and "backup: none" in message
    assert "Charger 9" not in message


async def test_migration_renames_the_charger_power_option(hass: HomeAssistant, mock_entry) -> None:
    """2.4 -> 2.5: power_consumtion_entity_id (the charger's power sensor) is stored as charger_power_entity_id."""
    mock_entry.add_to_hass(hass)
    options = {key: value for key, value in mock_entry.options.items() if key != "charger_power_entity_id"}
    options["power_consumtion_entity_id"] = "sensor.charger_power"
    hass.config_entries.async_update_entry(mock_entry, options=options, minor_version=4)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert "power_consumtion_entity_id" not in mock_entry.options
    assert mock_entry.options["charger_power_entity_id"] == "sensor.charger_power"
    assert mock_entry.options["power_consumption_entity_id"] == options["power_consumption_entity_id"]  # the house sensor stays
    assert mock_entry.runtime_data.config["charger"]["entity_ids"]["charger_power_entity_id"] == "sensor.charger_power"
    await async_unload_and_join(hass, mock_entry)


async def test_migration_removes_the_co2_option_and_the_co2_sensor(hass: HomeAssistant, mock_entry) -> None:
    """2.5 -> 2.6: CO2 is gone from Cable Juice Planner: the option co2_entity_id and the sensor co2_emitted are removed."""
    ent_reg = er.async_get(hass)
    mock_entry.add_to_hass(hass)
    options = {**mock_entry.options, "co2_entity_id": "sensor.energi_data_service_co2"}
    hass.config_entries.async_update_entry(mock_entry, options=options, minor_version=5)
    old = ent_reg.async_get_or_create("sensor", DOMAIN, f"{mock_entry.entry_id}_co2_emitted", suggested_object_id=f"{OBJECT_PREFIX}_co2_emitted").entity_id
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert "co2_entity_id" not in mock_entry.options and mock_entry.options["battery_size"] == options["battery_size"]
    assert ent_reg.async_get(old) is None and hass.states.get(old) is None
    assert hass.states.get(f"sensor.{OBJECT_PREFIX}_co2_emitted") is None
    await async_unload_and_join(hass, mock_entry)


@pytest.mark.parametrize(("stored", "expected"), [(15, 56), (15.0, 56), (20, 20), (56, 56)])
async def test_migration_gives_the_old_default_consumption_history_8_weeks(hass: HomeAssistant, mock_entry, stored, expected) -> None:
    """2.7 -> 2.8: the old default of 15 days becomes 56 (the forecast reads the same weekday), another length stays."""
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "power_values_db_data_to_save": stored}, minor_version=7)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert mock_entry.options["power_values_db_data_to_save"] == expected
    assert mock_entry.runtime_data.config["database"]["power_values_db_data_to_save"] == expected
    await async_unload_and_join(hass, mock_entry)


async def test_a_consumption_history_of_15_days_set_after_the_upgrade_is_kept(hass: HomeAssistant, mock_entry) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "power_values_db_data_to_save": 15}, minor_version=8)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.options["power_values_db_data_to_save"] == 15
    await async_unload_and_join(hass, mock_entry)


def test_upgrade_history_days_only_changes_the_old_default_before_the_version() -> None:
    from custom_components.cable_juice_planner.const import HISTORY_DAYS_VERSION, upgrade_history_days

    assert upgrade_history_days({"power_values_db_data_to_save": 15}, HISTORY_DAYS_VERSION - 1) == {"power_values_db_data_to_save": 56}
    assert upgrade_history_days({"power_values_db_data_to_save": 15}, HISTORY_DAYS_VERSION) == {"power_values_db_data_to_save": 15}
    assert upgrade_history_days({"battery_size": 60}, 0) == {"battery_size": 60}


def test_a_backup_with_the_co2_option_is_restored_without_it() -> None:
    from custom_components.cable_juice_planner.const import upgrade_options

    assert upgrade_options({"co2_entity_id": "sensor.x", "battery_size": 60}) == {"battery_size": 60}


async def test_migration_keeps_the_new_charger_power_option_when_both_are_stored(hass: HomeAssistant, mock_entry) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_entry, options={**mock_entry.options, "charger_power_entity_id": "sensor.charger_power", "power_consumtion_entity_id": "sensor.stale"}, minor_version=4
    )
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "power_consumtion_entity_id" not in mock_entry.options
    assert mock_entry.options["charger_power_entity_id"] == "sensor.charger_power"
    await async_unload_and_join(hass, mock_entry)


async def test_migration_of_the_site_entry_drops_the_removed_testing_mode(hass: HomeAssistant) -> None:
    """The shared grid connection entry (no car) goes through the same 2.3 -> 2.4 step safely."""
    set_source_states(hass)
    site = make_site_entry(testing_mode=True)
    site.add_to_hass(hass)
    hass.config_entries.async_update_entry(site, minor_version=3)
    assert await hass.config_entries.async_setup(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert site.minor_version == 9
    assert "testing_mode" not in site.options
    assert site.options["fuse_l1"] == SITE_DEFAULTS["fuse_l1"]
    await hass.config_entries.async_unload(site.entry_id)


async def test_charging_loss_reads_the_recorder(hass: HomeAssistant, loaded_entry) -> None:
    """The first time: raw history and statistics, a kW power sensor (its statistics come in W) and a Wh meter converted,
    the sensor published."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .test_charging_loss_model import _session  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    start = dt_util.utcnow().timestamp() - 2 * 86400
    sessions = [_session(start, 11.04, 3, 3), _session(start + 43200, 4.14, 3, 4)]

    def state(entity_id, ts, value):
        moment = dt_util.utc_from_timestamp(ts)
        return State(entity_id, str(value), last_changed=moment, last_updated=moment)

    states = {
        EV_LEVEL_ID: [state(EV_LEVEL_ID, ts, v) for soc, _, _ in sessions for ts, v in soc],
        CHARGER_KWH: [state(CHARGER_KWH, ts, v * 1000) for _, meter, _ in sessions for ts, v in meter],  # in Wh
    }
    # a power sensor recorded in kW: asked for with STATISTICS_POWER_UNITS, Home Assistant gives its statistics in W
    power = {CHARGER_POWER: [{"start": ts, "mean": m, "min": lo, "max": hi} for _, _, rows in sessions for ts, m, lo, hi in rows]}
    metadata = {CHARGER_POWER: (1, {"unit_of_measurement": "kW"}), CHARGER_KWH: (2, {"unit_of_measurement": "Wh"})}
    # the raw meter states are in the unit the meter has now
    meter_now = hass.states.get(CHARGER_KWH)
    hass.states.async_set(CHARGER_KWH, meter_now.state if meter_now else "0", {"unit_of_measurement": "Wh"})

    def statistics(_hass, _start, _end, _ids, period, *_args):
        return power if period == "5minute" else {}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value=states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value=metadata),
    ):
        await coordinator._async_charging_loss_refresh(backfill=True)
        await hass.async_block_till_done()
    sensor = hass.states.get(f"sensor.{OBJECT_PREFIX}_charging_loss_model")
    assert sensor.attributes["status"] == "model"
    assert sensor.attributes["backfilled"] is True
    assert {s["phases"] for s in sensor.attributes["segments"]} == {3}
    assert 0.15 <= sensor.attributes["fixed_kw"] <= 0.25
    assert coordinator.engine.charging_loss_backfilled()



async def test_charging_loss_statistics_only_as_far_back_as_needed(hass: HomeAssistant, loaded_entry) -> None:
    """30 days at a time: it stops when every group is full or the statistics end."""
    from types import SimpleNamespace  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    calls: list[str] = []

    def statistics(_hass, start, _end, _ids, period, *_args):
        if period == "5minute":
            return {}
        calls.append(start.date().isoformat())
        # the statistics of the power sensor began 3 chunks back
        return {CHARGER_POWER: [{"start": start.timestamp(), "mean": 0.0, "min": 0.0, "max": 0.0}]} if len(calls) <= 3 else {}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value={}),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value={CHARGER_POWER: (1, {"unit_of_measurement": "W"})}),
    ):
        await coordinator.async_recalculate_charging_loss()
        await hass.async_block_till_done()
    assert len(calls) == 4  # three chunks with data, the fourth is empty
    assert coordinator.engine.charging_loss_backfilled()
    assert hass.states.get(f"button.{OBJECT_PREFIX}_recalculate_charging_loss") is not None


@pytest.mark.usefixtures("charges_at_max")
async def test_economy_reads_the_recorder(hass: HomeAssistant, loaded_entry) -> None:
    """Hourly prices, the odometer per month and (the first time) the connection windows."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    # a charge now (charges_at_max, plugged in): the month of the charging history is in the economy
    hass.states.async_set(CHARGER_STATUS, "awaiting_start")
    await hass.async_block_till_done(wait_background_tasks=True)
    await coordinator.async_run_job("recalculate", include_forecast=True)
    now = dt_util.utcnow()
    plugged, unplugged = now - datetime.timedelta(hours=30), now - datetime.timedelta(hours=10)
    states = {CHARGER_STATUS: [
        State(CHARGER_STATUS, "disconnected", last_changed=plugged - datetime.timedelta(hours=1)),
        State(CHARGER_STATUS, "awaiting_start", last_changed=plugged),
        State(CHARGER_STATUS, "disconnected", last_changed=unplugged),
    ]}
    hour = now.replace(minute=0, second=0, microsecond=0)

    price_starts: list = []

    def statistics(_hass, start, _end, ids, period, *_args):
        if period == "hour":
            price_starts.append((start, set(ids)))
            return {next(iter(ids)): [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 1.0 + h / 100} for h in range(48)]}
        return {next(iter(ids)): [{"start": hour.replace(day=1).timestamp(), "change": 812.0}]}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value=states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
    ):
        await coordinator._async_economy_refresh()
        await hass.async_block_till_done()
    windows = coordinator.engine.economy_db["windows"]
    assert (windows[0]["start"], windows[0]["end"]) == (plugged.timestamp(), unplugged.timestamp())
    assert coordinator.engine.economy_db["backfilled"]
    # the price statistics are read as far back as the prices are kept, not only as far as the raw history (keep_days 30)
    price_ids = set(coordinator.price_provider.buy_price_entity_ids())
    assert price_ids and any(ids == price_ids and now - start >= datetime.timedelta(days=399) for start, ids in price_starts)
    months = hass.states.get(f"sensor.{OBJECT_PREFIX}_economy").attributes["months"]
    assert months and 812.0 in coordinator.engine.economy_db["odometer_months"].values()


async def test_analysis_reads_the_recorder(hass: HomeAssistant, loaded_entry) -> None:
    """The first time the drives of the raw history, every time the hourly outdoor temperature."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .conftest import EV_ODOMETER  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    coordinator.config["forecast"]["entity_ids"]["outdoor_temp_entity_id"] = "sensor.outdoor"
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    away, home = hour - datetime.timedelta(hours=10), hour - datetime.timedelta(hours=2)

    def state(entity_id, moment, value):
        return State(entity_id, str(value), last_changed=moment, last_updated=moment)

    states = {
        CHARGER_STATUS: [state(CHARGER_STATUS, away - datetime.timedelta(hours=8), "completed"), state(CHARGER_STATUS, away, "disconnected"), state(CHARGER_STATUS, home, "awaiting_start")],
        EV_ODOMETER: [state(EV_ODOMETER, away - datetime.timedelta(hours=9), 20000), state(EV_ODOMETER, home - datetime.timedelta(minutes=5), 20090)],
        EV_LEVEL_ID: [state(EV_LEVEL_ID, away - datetime.timedelta(hours=9), 80), state(EV_LEVEL_ID, home - datetime.timedelta(minutes=5), 62)],
    }

    def statistics(_hass, _start, _end, ids, *_args):
        return {next(iter(ids)): [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": -2.0} for h in range(30)]}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value=states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
    ):
        await coordinator._async_analysis_refresh()
        await hass.async_block_till_done()
    drives = hass.states.get(f"sensor.{OBJECT_PREFIX}_analysis").attributes["drives"]
    assert len(drives) == 1 and drives[0]["km"] == 90.0 and drives[0]["temp"] == -2.0
    assert coordinator.engine.analysis_backfilled()


async def test_learned_distance_reads_the_daily_statistics(hass: HomeAssistant, loaded_entry) -> None:
    """Evenings without an own odometer reading come from the daily long-term statistics, in the odometer's unit."""
    from types import SimpleNamespace  # noqa: PLC0415

    from .conftest import EV_ODOMETER  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    coordinator.engine.daily_odometer = {}
    today = dt_util.start_of_local_day()
    queried = []

    def statistics(_hass, _start, end, ids, period, units, types):
        if EV_ODOMETER not in ids:
            return {}
        queried.append((end, set(ids), period, units, types))
        return {EV_ODOMETER: [
            {"start": dt_util.start_of_local_day(today.date() - datetime.timedelta(days=days)).timestamp(), "state": 20000.0 + (20 - days) * 30}
            for days in range(20, 0, -1)
        ]}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=10)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value={}) as raw,
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
    ):
        await coordinator._async_distance_refresh()
        await hass.async_block_till_done()
    assert queried == [(today, {EV_ODOMETER}, "day", {"distance": "km"}, {"state", "max"})]
    raw.assert_not_called()
    assert len(coordinator.engine.daily_odometer) == 20
    assert coordinator.engine.daily_odometer[(today.date() - datetime.timedelta(days=1)).isoformat()] == 20570.0
    attributes = hass.states.get(f"number.{OBJECT_PREFIX}_typical_daily_distance").attributes
    assert attributes["learned_days"] == 19 and attributes["learned_distance"] == 30


async def test_learned_distance_uses_the_raw_history_without_statistics(hass: HomeAssistant, loaded_entry) -> None:
    """An odometer without state_class has no statistics: the last state of each day in the raw
    history, also on a day without driving; a day ending unavailable gets no reading."""
    from types import SimpleNamespace  # noqa: PLC0415

    from .conftest import EV_ODOMETER  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    coordinator.engine.daily_odometer = {}
    today = dt_util.start_of_local_day().date()

    def at(days: int, hour: int) -> datetime.datetime:
        return dt_util.start_of_local_day(today - datetime.timedelta(days=days)) + datetime.timedelta(hours=hour)

    def state(moment, value):
        return State(EV_ODOMETER, value, last_changed=moment, last_updated=moment)

    states = {EV_ODOMETER: [
        state(dt_util.utcnow() - datetime.timedelta(days=5), "20000"),  # the state at the start
        state(at(3, 10), "20040"),
        state(at(1, 8), "unavailable"),
    ]}
    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=4)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value=states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", return_value={}),
    ):
        await coordinator._async_distance_refresh()
        await hass.async_block_till_done()
    assert coordinator.engine.daily_odometer == {
        (today - datetime.timedelta(days=4)).isoformat(): 20000.0,
        (today - datetime.timedelta(days=3)).isoformat(): 20040.0,
        (today - datetime.timedelta(days=2)).isoformat(): 20040.0,  # parked all day
    }


async def test_economy_uses_the_raw_price_history_without_statistics(hass: HomeAssistant, loaded_entry) -> None:
    """A price sensor without state_class has no statistics: its raw history gives the hourly prices."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .conftest import PRICE  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    raw = {PRICE: [State(PRICE, str(1.0 + h / 10), last_changed=hour - datetime.timedelta(hours=h), last_updated=hour - datetime.timedelta(hours=h)) for h in range(5, 0, -1)]}
    calls = []

    def history_states(_hass, _start, _end, ids, *_args, **_kwargs):
        calls.append(list(ids))
        return raw if PRICE in ids else {}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    captured = {}
    original = coordinator.async_run_job

    async def run_job(name, *args, **kwargs):
        if name == "economy_update":
            captured.update(args[0])
        return await original(name, *args, **kwargs)

    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", side_effect=history_states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", return_value={}),
        patch.object(coordinator, "async_run_job", side_effect=run_job),
    ):
        await coordinator._async_economy_refresh()
    assert [PRICE] in calls
    prices = captured["prices"]
    assert prices[(hour - datetime.timedelta(hours=3)).timestamp()] == pytest.approx(1.3)


def test_hourly_means_are_time_weighted_and_only_for_hours_that_are_known_all_the_way() -> None:
    from custom_components.cable_juice_planner.coordinator.refresh import hourly_means  # noqa: PLC0415

    h = 3600.0
    rows = [(0.0, 1.0), (1.5 * h, 3.0), (4.0 * h, None), (5.0 * h, 2.0)]
    result = hourly_means(rows, 0.0, 8.0 * h)
    # hour 0: 1.0; hour 1: half 1.0 and half 3.0; hour 2 and 3: 3.0; hour 4: unknown (no hour is made up); hour 5-7: 2.0
    assert result == {0.0: 1.0, h: 2.0, 2 * h: 3.0, 3 * h: 3.0, 5 * h: 2.0, 6 * h: 2.0, 7 * h: 2.0}
    assert hourly_means([], 0.0, 4 * h) == {} and hourly_means([(2 * h, 5.0)], 0.0, 4 * h) == {2 * h: 5.0, 3 * h: 5.0}  # (nothing before the first state)


async def test_economy_fills_the_hours_the_statistics_lack_from_the_recorder_states_like_battmind(hass: HomeAssistant, loaded_entry) -> None:
    """The statistics hold only the newest days of a price entity (it got a state_class late); the older hours are in the raw history."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .conftest import PRICE  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    rows = [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 2.0} for h in range(48, 0, -1)]  # two days of statistics
    # the states: a price per hour for ten days, 1.0 + day number (so the overlap with the statistics can be told apart)
    raw = {PRICE: [
        State(PRICE, str(1.0 + (h // 24)), last_changed=hour - datetime.timedelta(hours=h), last_updated=hour - datetime.timedelta(hours=h))
        for h in range(240, 0, -1)
    ]}
    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    captured = {}
    original = coordinator.async_run_job

    async def run_job(name, *args, **kwargs):
        if name == "economy_update":
            captured.update(args[0])
        return await original(name, *args, **kwargs)

    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", side_effect=lambda _hass, _s, _e, ids, *_a, **_k: raw if PRICE in ids else {}),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=lambda *args, **kwargs: {PRICE: rows}),
        patch.object(coordinator, "async_run_job", side_effect=run_job),
    ):
        await coordinator._async_economy_refresh()
    prices = captured["prices"]
    assert prices[(hour - datetime.timedelta(hours=10)).timestamp()] == 2.0  # a statistic always wins
    assert prices[(hour - datetime.timedelta(hours=100)).timestamp()] == pytest.approx(1.0 + 100 // 24)  # older: from the states
    assert "price_sources" not in captured and "price_sources" not in coordinator.engine.economy_db


async def test_economy_does_not_read_the_recorder_states_when_the_statistics_cover_the_period(hass: HomeAssistant, loaded_entry) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .conftest import PRICE  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    from custom_components.cable_juice_planner.engine.economy import economy_keep_days  # noqa: PLC0415

    days = economy_keep_days(coordinator.config)
    rows = [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 1.5} for h in range(days * 24, 0, -1)]
    calls = []
    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", side_effect=lambda _hass, _s, _e, ids, *_a, **_k: calls.append(list(ids)) or {}),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=lambda *args, **kwargs: {PRICE: rows}),
    ):
        await coordinator._async_economy_refresh()
    assert [PRICE] not in calls  # nothing to fill: the (heavy) raw history of a year is not read for nothing


async def test_economy_prefers_stromligning_over_energi_data_service(hass: HomeAssistant, loaded_entry) -> None:
    """With both price providers the economy uses Strømligning per hour and Energi Data Service where it has none."""
    from types import SimpleNamespace  # noqa: PLC0415

    from .conftest import PRICE  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    coordinator.config["prices"]["entity_ids"]["stromligning_buy_current_price"] = "sensor.stromligning"
    # a changed configuration reloads the entry, which builds a new price provider
    coordinator.engine.price_provider = create_price_provider(coordinator.config)
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    queried = []

    def statistics(_hass, _start, _end, ids, period, *_args):
        if period != "hour":
            return {}
        queried.append(set(ids))
        return {
            "sensor.stromligning": [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 1.0} for h in range(1, 4)],
            PRICE: [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 2.0} for h in range(1, 7)],
        }

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    captured = {}
    original = coordinator.async_run_job

    async def run_job(name, *args, **kwargs):
        if name == "economy_update":
            captured.update(args[0])
        return await original(name, *args, **kwargs)

    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value={}),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
        patch.object(coordinator, "async_run_job", side_effect=run_job),
    ):
        await coordinator._async_economy_refresh()
    assert {"sensor.stromligning", PRICE} in queried
    prices = captured["prices"]
    assert prices[(hour - datetime.timedelta(hours=2)).timestamp()] == 1.0
    assert prices[(hour - datetime.timedelta(hours=5)).timestamp()] == 2.0


async def test_the_reset_button_is_only_for_a_virtual_ev_and_forgets_the_curve(hass: HomeAssistant) -> None:
    conftest.set_source_states(hass, ev=False)
    options = {**conftest.MOCK_OPTIONS, "usable_battery_level_entity_id": "", "estimated_battery_range_entity_id": "", "odometer_entity_id": ""}
    entry = conftest.make_entry(options=options)
    await conftest.async_setup(hass, entry)
    coordinator = entry.runtime_data
    button = f"button.{OBJECT_PREFIX}_reset_charging_curve"
    assert hass.states.get(button) is not None
    assert hass.states.get(f"button.{OBJECT_PREFIX}_recalculate_charging_loss") is None

    coordinator.engine.charging_loss_db["virtual_charge_end_kw"] = [0.4]
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.engine.charging_loss_db["virtual_charge_end_kw"] == []
    await conftest.async_unload_and_join(hass, entry)
