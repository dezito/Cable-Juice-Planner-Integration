"""The preheating and wake-up of the blueprints (the earlier one and the car blueprint): runs of their own on the preheat and
wake_request attributes of the action sensor, never part of the charging."""
from __future__ import annotations

import datetime
import shutil
from pathlib import Path
from typing import Any

import pytest

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.management.blueprint_install import SOURCE
from custom_components.cable_juice_planner.sensor import charger_decision

from .conftest import async_advance
from . import test_blueprint_control
from .test_blueprint_control import ACTION, _run_loop, _service, _setup

CLIMATE = "climate.test_car"
# the charging part's services: a state back from unavailable sends the whole decision again (as before)
CHARGING = {"enable", "fail_amps", "charger_start", "fail_charger_stop", "car_start", "car_stop"}
# the watchdog time_pattern trigger keeps its timer until Home Assistant stops
pytestmark = pytest.mark.parametrize("expected_lingering_timers", [True])


@pytest.fixture(autouse=True, params=["charger_control.yaml", "control_car.yaml"])
def config_dir(hass: HomeAssistant, tmp_path: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation" / DOMAIN
    target.mkdir(parents=True)
    shutil.copy(SOURCE / request.param, target)
    monkeypatch.setattr(test_blueprint_control, "BLUEPRINT_FILE", request.param)


@pytest.fixture
def calls(hass: HomeAssistant) -> list[str]:
    """test.<name> services, and the climate services as climate.<service> (they set the climate's state like a car)."""
    called: list[str] = []

    def handler(call: ServiceCall) -> None:
        called.append(call.service)

    def climate(call: ServiceCall) -> None:
        called.append(f"climate.{call.service}")
        state = {"turn_on": "heat_cool", "turn_off": "off"}.get(call.service, call.data.get("hvac_mode"))
        if state:
            for entity_id in call.data["entity_id"]:
                hass.states.async_set(entity_id, state)

    for name in (
        "enable", "fail_amps", "charger_start", "fail_charger_stop", "car_start", "car_stop",
        "wake", "preheat_start", "preheat_stop", "defrost_on", "defrost_off", "comfort_on", "comfort_off",
    ):
        hass.services.async_register("test", name, handler)
    for name in ("turn_on", "turn_off", "set_hvac_mode", "set_temperature"):
        hass.services.async_register("climate", name, climate)
    return called


def _publish(
    hass: HomeAssistant,
    preheat: str | None = "off",
    *,
    state: str = "stop",
    started: datetime.datetime | None = None,
    until: datetime.datetime | None = None,
    defrost: bool = False,
    wake_request: int = 0,
    updated: datetime.datetime | None = None,
) -> None:
    """The charger action as the integration publishes it; preheat None leaves the preheat attributes out."""
    attributes: dict[str, Any] = {
        "mode": "normal", "charger_enabled": True, "phase_1_amps": 0, "phase_2_amps": 0, "phase_3_amps": 0, "charging_limit": 0,
        "stop_request": 0, "wake_request": wake_request, "updated": (updated or dt_util.now()).isoformat(),
    }
    if preheat is not None:
        now = dt_util.now()
        attributes |= {
            "preheat": preheat,
            "preheat_departure": (now + datetime.timedelta(minutes=20)).isoformat(),
            "preheat_started_at": (started or now).isoformat() if preheat != "off" else None,
            "preheat_until": (until or now + datetime.timedelta(minutes=90)).isoformat() if preheat != "off" else None,
            "preheat_defrost": defrost,
        }
    attributes["decision"] = charger_decision(state, attributes)
    hass.states.async_set(ACTION, state, attributes)


PREHEAT_INPUTS = {
    "preheat_climate": [CLIMATE],
    "preheat_start_actions": _service("preheat_start"),
    "preheat_stop_actions": _service("preheat_stop"),
    "defrost_on_actions": _service("defrost_on"),
    "defrost_off_actions": _service("defrost_off"),
    "comfort_on_actions": _service("comfort_on"),
    "comfort_off_actions": _service("comfort_off"),
    "wake_actions": _service("wake"),
}


def _car(calls: list[str]) -> list[str]:
    """The preheating's and the wake-up's calls, without the charging's."""
    return [call for call in calls if call not in CHARGING]


async def _ready(hass: HomeAssistant, calls: list[str], **inputs: Any) -> None:
    hass.states.async_set(CLIMATE, "off")
    _publish(hass)
    await _setup(hass, **{**PREHEAT_INPUTS, **inputs})
    calls.clear()


async def test_a_start_turns_on_the_climate_and_the_actions(hass: HomeAssistant, calls: list[str]) -> None:
    await _ready(hass, calls)
    _publish(hass, "on", defrost=True)
    await hass.async_block_till_done()
    assert calls == ["wake", "climate.turn_on", "preheat_start", "defrost_on", "comfort_on"]
    assert hass.states.get(CLIMATE).state == "heat_cool"


async def test_a_start_with_a_mode_and_a_temperature_and_no_defrost(hass: HomeAssistant, calls: list[str]) -> None:
    await _ready(hass, calls, preheat_hvac_mode="heat", preheat_temperature=21)
    _publish(hass, "on")
    await hass.async_block_till_done()
    assert calls == ["wake", "climate.set_hvac_mode", "climate.set_temperature", "preheat_start", "comfort_on"]


async def test_the_car_commands_wait_for_each_other(hass: HomeAssistant, calls: list[str]) -> None:
    """Wait between car commands: a pause between two commands to the car, none before the first one."""
    await _ready(hass, calls, car_command_delay=5)
    _publish(hass, "on")
    await _run_loop(hass)
    assert calls == ["wake"]  # waiting before the next car command
    # (firing the time also runs the later pauses' timers)
    await async_advance(hass, 20)
    assert calls == ["wake", "climate.turn_on", "preheat_start", "comfort_on"]


async def test_a_preheating_never_runs_the_charging_also_in_fail_safe(hass: HomeAssistant, calls: list[str]) -> None:
    """The planner has not calculated for an hour (fail-safe): a preheating run must not start the charging."""
    old = dt_util.now() - datetime.timedelta(hours=1)
    hass.states.async_set(CLIMATE, "off")
    _publish(hass, updated=old)
    await _setup(hass, **PREHEAT_INPUTS)
    calls.clear()
    started = dt_util.now()
    _publish(hass, "on", updated=old, started=started)
    await hass.async_block_till_done()
    assert calls == ["wake", "climate.turn_on", "preheat_start", "comfort_on"]
    calls.clear()
    _publish(hass, "on", updated=old, started=started, wake_request=1)
    await hass.async_block_till_done()
    assert calls == ["wake"]


async def test_cable_juice_planners_stop_turns_off_a_climate_in_the_cars_own_mode(hass: HomeAssistant, calls: list[str]) -> None:
    """Turn on was used and the car reports its own mode (a Cupra says heating): the stop still turns it off."""
    await _ready(hass, calls)
    _publish(hass, "on", defrost=True)
    await hass.async_block_till_done()
    hass.states.async_set(CLIMATE, "heating")
    calls.clear()
    _publish(hass, "stop", defrost=True)
    await hass.async_block_till_done()
    assert calls == ["climate.turn_off", "preheat_stop", "defrost_off", "comfort_off"]


async def test_a_car_that_drives_away_is_never_turned_off(hass: HomeAssistant, calls: list[str]) -> None:
    await _ready(hass, calls)
    _publish(hass, "on")
    await hass.async_block_till_done()
    calls.clear()
    _publish(hass, "off")  # unplugged: it drives
    await hass.async_block_till_done()
    assert calls == []
    assert hass.states.get(CLIMATE).state == "heat_cool"


async def test_a_preheating_that_comes_back_after_a_restart_is_not_started_again(hass: HomeAssistant, calls: list[str]) -> None:
    await _ready(hass, calls)
    for before in ("unavailable", "unknown"):
        hass.states.async_set(ACTION, before)
        await hass.async_block_till_done()
        _publish(hass, "on")
        await hass.async_block_till_done()
    # the attribute appears on a state that had none (an older integration, or before the first publish)
    _publish(hass, None)
    await hass.async_block_till_done()
    _publish(hass, "on")
    await hass.async_block_till_done()
    assert _car(calls) == []


async def test_a_lost_stop_after_a_restart_turns_off_only_what_is_as_set(hass: HomeAssistant, calls: list[str]) -> None:
    await _ready(hass, calls, preheat_hvac_mode="heat_cool")
    stopped = dt_util.now() - datetime.timedelta(minutes=5)
    hass.states.async_set(CLIMATE, "heat_cool")
    hass.states.async_set(ACTION, "unavailable")
    await hass.async_block_till_done()
    _publish(hass, "stop", until=stopped)
    await hass.async_block_till_done()
    assert _car(calls) == ["climate.turn_off", "preheat_stop", "comfort_off"]

    # the user changed the climate: it stays
    calls.clear()
    hass.states.async_set(CLIMATE, "heat")
    hass.states.async_set(ACTION, "unavailable")
    await hass.async_block_till_done()
    _publish(hass, "stop", until=stopped)
    await hass.async_block_till_done()
    assert _car(calls) == []

    # more than 30 minutes after the stop: nothing
    hass.states.async_set(CLIMATE, "heat_cool")
    hass.states.async_set(ACTION, "unavailable")
    await hass.async_block_till_done()
    _publish(hass, "stop", until=dt_util.now() - datetime.timedelta(minutes=31))
    await hass.async_block_till_done()
    assert _car(calls) == []


async def test_the_max_duration_stops_once_and_cable_juice_planners_stop_still_follows(hass: HomeAssistant, calls: list[str]) -> None:
    await _ready(hass, calls, preheat_max_minutes=5)
    started = dt_util.now() - datetime.timedelta(minutes=5, seconds=10)
    _publish(hass, "on", started=started)
    await hass.async_block_till_done()
    calls.clear()
    await async_advance(hass, 301)  # the next 5 minute check
    assert calls == ["climate.turn_off", "preheat_stop", "comfort_off"]

    # Cable Juice Planner's own stop after the max still turns off a climate that is on
    calls.clear()
    hass.states.async_set(CLIMATE, "heat_cool")
    _publish(hass, "stop", started=started)
    await hass.async_block_till_done()
    assert calls == ["climate.turn_off", "preheat_stop", "comfort_off"]


async def test_a_climate_in_the_cars_own_mode_left_by_the_max_is_turned_off_by_the_stop(hass: HomeAssistant, calls: list[str]) -> None:
    """A realistic lead time (CJP's stop about 4 x the lead after the start) is longer than the max: the max leaves a
    climate that reports the car's own mode (a Cupra says heating), CJP's stop turns it off."""
    await _ready(hass, calls, preheat_hvac_mode="heat_cool", preheat_max_minutes=5)
    started = dt_util.now() - datetime.timedelta(minutes=5, seconds=10)
    _publish(hass, "on", started=started)
    await hass.async_block_till_done()
    hass.states.async_set(CLIMATE, "heating")
    calls.clear()
    await async_advance(hass, 301)
    assert calls == []
    _publish(hass, "stop", started=started)
    await hass.async_block_till_done()
    assert calls == ["climate.turn_off", "preheat_stop", "comfort_off"]


async def test_a_second_preheating_the_same_day_is_started(hass: HomeAssistant, calls: list[str]) -> None:
    """preheat stays on (the climate was turned off, no stop was published) and a new start time comes: a start."""
    await _ready(hass, calls)
    _publish(hass, "on", started=dt_util.now() - datetime.timedelta(hours=7))
    await hass.async_block_till_done()
    hass.states.async_set(CLIMATE, "off")
    calls.clear()
    _publish(hass, "on")
    await hass.async_block_till_done()
    assert calls == ["wake", "climate.turn_on", "preheat_start", "comfort_on"]


async def test_the_max_duration_leaves_a_climate_the_user_changed(hass: HomeAssistant, calls: list[str]) -> None:
    await _ready(hass, calls, preheat_hvac_mode="heat_cool", preheat_max_minutes=5)
    _publish(hass, "on", started=dt_util.now() - datetime.timedelta(minutes=5, seconds=10))
    await hass.async_block_till_done()
    hass.states.async_set(CLIMATE, "heat")
    calls.clear()
    await async_advance(hass, 301)
    assert calls == []


async def test_a_car_without_a_climate_entity_uses_the_actions(hass: HomeAssistant, calls: list[str]) -> None:
    await _ready(hass, calls, preheat_climate=[])
    _publish(hass, "on")
    await hass.async_block_till_done()
    assert calls == ["wake", "preheat_start", "comfort_on"]
    calls.clear()
    _publish(hass, "stop")
    await hass.async_block_till_done()
    assert calls == ["preheat_stop", "comfort_off"]


async def test_a_wake_up_runs_on_each_new_request_only(hass: HomeAssistant, calls: list[str]) -> None:
    await _ready(hass, calls)
    _publish(hass, wake_request=1)
    await hass.async_block_till_done()
    assert calls == ["wake"]
    # 0 again after a restart of the integration, and back after unavailable: no wake-up
    calls.clear()
    _publish(hass, wake_request=0)
    await hass.async_block_till_done()
    hass.states.async_set(ACTION, "unavailable")
    await hass.async_block_till_done()
    _publish(hass, wake_request=1)
    await hass.async_block_till_done()
    assert _car(calls) == []


async def test_empty_inputs_do_nothing(hass: HomeAssistant, calls: list[str]) -> None:
    hass.states.async_set(CLIMATE, "off")
    _publish(hass)
    await _setup(hass)
    calls.clear()
    _publish(hass, "on", defrost=True, wake_request=1)
    await hass.async_block_till_done()
    _publish(hass, "stop", defrost=True, wake_request=1)
    await hass.async_block_till_done()
    assert calls == []
    assert hass.states.get(CLIMATE).state == "off"
