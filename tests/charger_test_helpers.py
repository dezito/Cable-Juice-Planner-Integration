"""What the charger test tests share (test_charger_test*.py): a charger that follows the published action, and its result."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.cable_juice_planner.const import DOMAIN

from .conftest import CHARGER_POWER, CHARGER_STATUS, EV_LIMIT, MOCK_OPTIONS, async_setup, async_unload_and_join, make_entry, set_source_states

ACTION = "sensor.cjp_test_charger_action"
SWITCH = "switch.cjp_test_charger_test_run"
RESULT = "sensor.cjp_test_charger_test"
VOLTAGE = 230.0
FOUND = "custom_components.cable_juice_planner.coordinator.charger_test.automations_using_blueprint"


def _table_rows(markdown: str) -> list[list[str]]:
    rows = [line for line in markdown.splitlines() if line.startswith("| ") and "---" not in line][1:]  # without the header
    return [[cell.strip() for cell in row.strip("|").split("|")] for row in rows]


@pytest.fixture
def fast_runner():
    base = "custom_components.cable_juice_planner.coordinator.charger_test"
    with (
        patch(f"{base}.ATTEMPT_TIMEOUT", 0.3), patch(f"{base}.SETTLE_SECONDS", 0), patch(f"{base}.SAMPLE_SECONDS", 0.01),
        patch(f"{base}.OVERDRAW_AFTER_SECONDS", 0), patch(f"{base}.LIMIT_TIMEOUT", 0.3), patch(f"{base}.LIMIT_SAMPLE_SECONDS", 0.01),
        patch(f"{base}.LIMIT_PAUSE_SECONDS", 0),
    ):
        yield


def wire_charger(
    hass: HomeAssistant, max_amp: int = 16, min_amp: int = 6, working: bool = True, car_phases: int = 3, cap_w: float | None = None,
    three_phases_always: bool = False, power_at=None, limit_follows=lambda value: True, limits: list | None = None, on_limit=None,
    status_on_stop: str | None = None, status_on_charge: str | None = None, brief_on_restart: str | None = None,
):
    """The user's automation and charger: the power follows the published action and amps, like a charger would.

    car_phases: the phases the car's on-board charger uses. cap_w: the car takes no more (a full or cold battery).
    three_phases_always: an automation that does not switch the charger to one phase. power_at(amps, phases): the power
    of a charge instead (a charger that does something else). limit_follows(value): whether the car takes a published
    charge limit (the automation's *Set charge limit in the car*); limits gets (action, charge limit) of every publish, and
    on_limit(value) is called when the car took one. status_on_stop: the charger status after a stop that follows a charge
    (an automation that stops the charging in the car: the charger then reports what it reports for a full car).
    status_on_charge: the status at the test's first charge, which then gives no power (a car that is full at once). brief_on_restart: the status shown for a moment (0.05 s) at a charge that follows a stop, before the
    charging (a charger that reports its car as suspended while it starts)."""
    seen: list[tuple] = []
    test_charges: list[bool] = []
    stopped: list[bool] = [False]

    def update(_event=None) -> None:
        state = hass.states.get(ACTION)
        if state is None:
            return
        amps = [int(state.attributes.get(f"phase_{index}_amps") or 0) for index in (1, 2, 3)]
        held = [
            getattr(entry.runtime_data.engine, "_charger_hold", None)
            for entry in hass.config_entries.async_entries(DOMAIN) if hasattr(getattr(entry, "runtime_data", None), "engine")
        ]
        if status_on_stop is not None and any(held):
            # only the test's own charge and stop (not the plan's before the test). This runs in a worker thread (a plain
            # function), and the status has listeners in the event loop
            if state.state == "charge":
                test_charges.append(True)
                if brief_on_restart is not None and stopped[0]:
                    stopped[0] = False
                    hass.loop.call_soon_threadsafe(hass.states.async_set, CHARGER_STATUS, brief_on_restart)
                    hass.loop.call_soon_threadsafe(hass.loop.call_later, 0.05, hass.states.async_set, CHARGER_STATUS, "charging")
                else:
                    hass.loop.call_soon_threadsafe(hass.states.async_set, CHARGER_STATUS, "charging")
            elif test_charges:
                stopped[0] = True
                hass.loop.call_soon_threadsafe(hass.states.async_set, CHARGER_STATUS, status_on_stop)
        full = status_on_charge is not None and (bool(test_charges) or (state.state == "charge" and any(held)))
        if full and not test_charges:
            test_charges.append(True)
            hass.loop.call_soon_threadsafe(hass.states.async_set, CHARGER_STATUS, status_on_charge)
        seen.append((state.state, tuple(amps)))
        limit = state.attributes.get("charging_limit")
        if limits is not None:
            limits.append((state.state, limit))
        car = hass.states.get(EV_LIMIT)
        # only the limits of the test's limit step (the plan's own, sent with a new charge, is not what is tested here)
        engines = [entry.runtime_data.engine for entry in hass.config_entries.async_entries(DOMAIN) if hasattr(getattr(entry, "runtime_data", None), "engine")]
        testing = any("limit" in (getattr(engine, "_charger_hold", None) or {}) for engine in engines)
        if limit and testing and car is not None and car.state != str(limit) and limit_follows(limit):
            hass.states.async_set(EV_LIMIT, str(limit), dict(car.attributes))
            if on_limit is not None:
                on_limit(limit)
        power = 0.0
        if state.state == "charge" and working and not full:
            per_phase, phases = max(amps), sum(1 for value in amps if value)
            phases = min(3 if three_phases_always else phases, car_phases)
            power = 0.0 if per_phase < min_amp else min(per_phase, max_amp) * phases * VOLTAGE
            power = power if cap_w is None else min(power, cap_w)
            power = power if power_at is None else float(power_at(per_phase, phases))
        hass.states.async_set(CHARGER_POWER, str(power), {"unit_of_measurement": "W", "device_class": "power"})

    async_track_state_change_event(hass, ACTION, update)
    update()
    # the car is not charging when the test begins (else the start is not proven: see the test of that). The entity writes
    # its whole state on the next publish, so the test's first hold is a change the charger sees
    if (state := hass.states.get(ACTION)) is not None:
        hass.states.async_set(ACTION, "stop", dict(state.attributes))
    return seen


@pytest.fixture
async def charger_entry(hass: HomeAssistant):
    """A car on a charger that charges, without solar."""
    set_source_states(hass, charger_status="charging")
    entry = make_entry()
    await async_setup(hass, entry)
    yield entry
    if entry.state is ConfigEntryState.LOADED:
        await async_unload_and_join(hass, entry)


@pytest.fixture
async def solar_entry(hass: HomeAssistant):
    """The same with solar, so the plan steps by amps."""
    set_source_states(hass, charger_status="charging")
    hass.states.async_set("sensor.solar", "0", {"unit_of_measurement": "W", "device_class": "power"})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar"})
    await async_setup(hass, entry)
    yield entry
    if entry.state is ConfigEntryState.LOADED:
        await async_unload_and_join(hass, entry)


async def _finished(hass: HomeAssistant) -> None:
    """Wait until the test has ended (the release runs on the worker thread, which the HA waits do not see)."""
    for _ in range(3000):
        await hass.async_block_till_done(wait_background_tasks=True)
        if hass.states.get(RESULT).state != "running":
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the test did not end")


async def _start(hass: HomeAssistant) -> None:
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await _finished(hass)


def _steps_of(hass: HomeAssistant) -> dict[str, dict]:
    return {step["name"]: step for step in hass.states.get(RESULT).attributes["steps"]}


def _test_limit(hass: HomeAssistant) -> float:
    """The limit the step asks for: 10 % above the car's 80 %, unless the plan publishes that already (then 10 % below)."""
    return 70.0 if hass.states.get(ACTION).attributes.get("charging_limit") == 90 else 90.0
