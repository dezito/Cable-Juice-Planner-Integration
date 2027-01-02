"""Setup, entities, triggers, services and unload of a Cable Juice Planner entry."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.cable_juice_planner import _async_run_after_home_assistant_started
from custom_components.cable_juice_planner.coordinator import CJPCoordinator
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard
from custom_components.cable_juice_planner.coordinator import lifecycle
from custom_components.cable_juice_planner.const import (
    BUTTON_KEYS,
    DOMAIN,
    NUMBER_SETTINGS,
    SELECT_SETTINGS,
    SWITCH_SETTINGS,
    TIME_SETTINGS,
)

from . import conftest
from .conftest import (
    CHARGER_KWH,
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
