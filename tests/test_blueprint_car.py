"""The car blueprint (blueprints/control_car.yaml): one automation per car, on the car's action sensor. It commands the car only; the
charger it is on is read from the attributes of the action sensor, so it does not matter which one. (The preheating and wake-up
are tested for it in test_blueprint_preheat.py.)"""
from __future__ import annotations

import asyncio
import datetime
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from homeassistant.components.automation import DOMAIN as AUTOMATION
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.management.blueprint_install import SOURCE
from custom_components.cable_juice_planner.sensor import charger_decision

from .conftest import async_advance

ACTION = "sensor.cjp_test_charger_action"
FIRST_STATUS, FIRST_POWER = "sensor.first_charger_status", "sensor.first_charger_power"
SECOND_STATUS, SECOND_POWER = "sensor.second_charger_status", "sensor.second_charger_power"
CAR_STATUS = "sensor.test_car_status"
FILE = "control_car.yaml"

# the watchdog time_pattern trigger keeps its timer until Home Assistant stops
pytestmark = pytest.mark.parametrize("expected_lingering_timers", [True])


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation" / DOMAIN
    target.mkdir(parents=True)
    shutil.copy(SOURCE / FILE, target)


@pytest.fixture
def calls(hass: HomeAssistant) -> list[str]:
    """test.<name> services; the ones named fail_* raise like a car's cloud that does not answer."""
    called: list[str] = []

    def handler(call: ServiceCall) -> None:
        called.append(call.service)
        if call.service.startswith("fail_"):
            raise HomeAssistantError("car cloud timeout")

    for name in ("car_start", "car_stop", "fail_car_limit", "car_amps", "notify"):
        hass.services.async_register("test", name, handler)
    return called


def _service(name: str) -> list[dict[str, Any]]:
    return [{"action": f"test.{name}"}]


def _set_action(
    hass: HomeAssistant,
    state: str,
    amps: list[int] | None = None,
    limit: int = 0,
    stop_request: int = 0,
    mode: str = "normal",
    updated: datetime.datetime | None = None,
    status: str | None = FIRST_STATUS,
    power: str | None = FIRST_POWER,
    **more: Any,
) -> None:
    """The car's action as the integration publishes it, incl. the decision the blueprint triggers on and the charger it is on."""
    attributes: dict[str, Any] = {
        "mode": mode,
        "charger_enabled": True,
        **{f"phase_{i}_amps": value for i, value in enumerate(amps or [16 if state == "charge" else 0, 0, 0], start=1)},
        "charging_limit": limit,
        "stop_request": stop_request,
        "updated": (updated or dt_util.now()).isoformat(),
        "charger": "Charger 1",
        "charger_number": 1,
        "charger_status_entity": status,
        "charger_power_entity": power,
        **more,
    }
    attributes["decision"] = charger_decision(state, attributes)
    hass.states.async_set(ACTION, state, attributes)


async def _setup(hass: HomeAssistant, **inputs: Any) -> None:
    assert await async_setup_component(
        hass,
        AUTOMATION,
        {
            AUTOMATION: {
                "alias": "car",
                "use_blueprint": {
                    "path": f"{DOMAIN}/{FILE}",
                    "input": {
                        "action_sensor": ACTION,
                        "car_start_actions": _service("car_start"),
                        "car_stop_actions": _service("car_stop"),
                        "check_charging": False,  # the checks wait 30 s for a charger that is not there: only the tests of them have it
                        **inputs,
                    },
                },
            }
        },
    )
    await hass.async_block_till_done()


async def _run_loop(hass: HomeAssistant) -> None:
    for _ in range(10):
        await asyncio.sleep(0.01)
        for _ in range(10):
            await asyncio.sleep(0)


def _short_checks(tmp_path: Path) -> None:
    """The 30 s waits as 1 s: their timeouts run on the event loop's clock, which the tests cannot advance."""
    blueprint = tmp_path / "blueprints" / "automation" / DOMAIN / FILE
    text = blueprint.read_text(encoding="utf-8")
    assert "check_seconds: 30" in text
    blueprint.write_text(text.replace("check_seconds: 30", "check_seconds: 1"), encoding="utf-8")


async def _watchdog(hass: HomeAssistant) -> None:
    """The check every 5 minutes: the next whole hour."""
    async_fire_time_changed(hass, (dt_util.utcnow() + datetime.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0))
    await hass.async_block_till_done()


def test_the_blueprint_commands_the_car_only() -> None:
    sections = yaml.load((SOURCE / FILE).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["blueprint"]["input"]
    inputs = {name for section in sections.values() for name in section["input"]}
    assert {"action_sensor", "car_start_actions", "car_stop_actions", "car_amps_actions", "car_limit_actions"} <= inputs
    assert not inputs & {"start_actions", "stop_actions", "amps_actions", "circuit_actions", "enable_actions", "disable_actions", "command_delay"}


async def test_the_car_is_started_after_a_failing_action(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop")
    await _setup(hass, car_limit_actions=_service("fail_car_limit"), car_amps_actions=_service("car_amps"))
    calls.clear()

    _set_action(hass, "charge", limit=80)
    await hass.async_block_till_done()
    assert calls == ["fail_car_limit", "car_amps", "car_start"]  # one run: limit, current, start


async def test_the_car_is_stopped(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "charge")
    await _setup(hass)
    calls.clear()

    _set_action(hass, "stop")
    await hass.async_block_till_done()
    assert calls == ["car_stop"]


async def test_the_charger_alone_changing_runs_nothing(hass: HomeAssistant, calls: list[str]) -> None:
    """The circuit and the charger's enabled switch are the charger's: they are in the decision but not the car's."""
    _set_action(hass, "charge", circuit_phase_1_amps=16)
    await _setup(hass, car_limit_actions=_service("fail_car_limit"))
    calls.clear()

    _set_action(hass, "charge", circuit_phase_1_amps=10)
    await hass.async_block_till_done()
    assert calls == []
    _set_action(hass, "charge", circuit_phase_1_amps=10, charger_enabled=False)
    await hass.async_block_till_done()
    assert calls == []


async def test_one_run_carries_out_everything_that_changed(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "charge", limit=70)
    await _setup(hass, car_limit_actions=_service("fail_car_limit"), car_amps_actions=_service("car_amps"))
    calls.clear()

    _set_action(hass, "charge", amps=[10, 10, 10], limit=80)
    await hass.async_block_till_done()
    assert calls == ["fail_car_limit", "car_amps"]

    calls.clear()
    _set_action(hass, "charge", amps=[10, 10, 10], limit=90)  # the limit alone
    await hass.async_block_till_done()
    assert calls == ["fail_car_limit"]

    # only the heartbeat: no run at all
    calls.clear()
    last_triggered = hass.states.get("automation.car").attributes["last_triggered"]
    _set_action(hass, "charge", amps=[10, 10, 10], limit=90)
    await hass.async_block_till_done()
    assert calls == []
    assert hass.states.get("automation.car").attributes["last_triggered"] == last_triggered


async def test_the_car_commands_wait_for_each_other(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop")
    await _setup(hass, car_command_delay=5, car_limit_actions=_service("fail_car_limit"), car_amps_actions=_service("car_amps"))
    calls.clear()

    _set_action(hass, "charge", limit=80)
    await _run_loop(hass)
    assert calls == ["fail_car_limit"]  # waiting before the next car command

    await async_advance(hass, 20)  # (firing the time also runs the later pauses' timers)
    assert calls == ["fail_car_limit", "car_amps", "car_start"]


async def test_the_car_waits_for_the_charger_it_is_on(hass: HomeAssistant, calls: list[str]) -> None:
    """The charger's status is the one the car's action names: the car is told to charge once the charger can give power."""
    hass.states.async_set(FIRST_STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass)
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == []

    hass.states.async_set(FIRST_STATUS, "ready_to_charge")
    await _run_loop(hass)
    assert calls == ["car_start"]


async def test_it_does_not_matter_which_charger_the_car_is_on(hass: HomeAssistant, calls: list[str]) -> None:
    """Another charger with another status entity: the same automation waits for that one."""
    hass.states.async_set(FIRST_STATUS, "ready_to_charge")
    hass.states.async_set(SECOND_STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass)
    calls.clear()

    _set_action(hass, "stop", status=SECOND_STATUS, power=SECOND_POWER, charger="Charger 2", charger_number=2)  # the car is moved
    await hass.async_block_till_done()
    _set_action(hass, "charge", status=SECOND_STATUS, power=SECOND_POWER, charger="Charger 2", charger_number=2)
    await _run_loop(hass)
    assert calls == []  # the first charger is ready, the second is not

    hass.states.async_set(FIRST_STATUS, "awaiting_start")  # not the first one
    hass.states.async_set(SECOND_STATUS, "ready_to_charge")
    await _run_loop(hass)
    assert calls == ["car_start"]


async def test_the_car_is_not_waited_for_without_a_charger_status(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop", status=None, power=None)
    await _setup(hass)
    calls.clear()

    _set_action(hass, "charge", status=None, power=None)
    await _run_loop(hass)
    assert calls == ["car_start"]


async def test_the_wait_for_the_charger_can_be_turned_off(hass: HomeAssistant, calls: list[str]) -> None:
    hass.states.async_set(FIRST_STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, wait_for_charger=False)
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == ["car_start"]


async def test_the_start_is_sent_once_more_when_the_charger_does_not_give_power(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    """The charger's power (read from the action, nothing filled in) shows the charging: start is repeated when there is none."""
    _short_checks(tmp_path)
    hass.states.async_set(FIRST_STATUS, "ready_to_charge")
    hass.states.async_set(FIRST_POWER, "0", {"unit_of_measurement": "W"})
    _set_action(hass, "stop")
    await _setup(hass, check_charging=True)
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == ["car_start"]
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["car_start", "car_start"]


@pytest.mark.parametrize("cut", ["amps", "stop"])
async def test_less_current_does_not_wait_for_the_check(hass: HomeAssistant, calls: list[str], cut: str) -> None:
    hass.states.async_set(FIRST_STATUS, "ready_to_charge")
    hass.states.async_set(FIRST_POWER, "0", {"unit_of_measurement": "W"})
    _set_action(hass, "stop")
    await _setup(hass, check_charging=True, car_amps_actions=[{"action": "test.car_amps"}])
    _set_action(hass, "charge")
    await _run_loop(hass)
    calls.clear()
    _set_action(hass, *(("charge", [6, 0, 0]) if cut == "amps" else ("stop",)))
    await _run_loop(hass)
    assert calls == (["car_amps"] if cut == "amps" else ["car_stop"])


def _record(hass: HomeAssistant, calls: list[str]) -> list[dict[str, Any]]:
    """The car's current as "amps <A>" in calls."""
    hass.services.async_register("test", "set", lambda call: calls.append(f"amps {call.data['amps']}"))
    return [{"action": "test.set", "data": {"amps": "{{ max_phase }}"}}]


async def test_less_current_does_not_start_the_car_before_the_charger_is_ready(hass: HomeAssistant, calls: list[str]) -> None:
    hass.states.async_set(FIRST_STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, car_amps_actions=_record(hass, calls))
    calls.clear()
    _set_action(hass, "charge", [16, 0, 0])
    await _run_loop(hass)
    _set_action(hass, "charge", [10, 0, 0])
    await _run_loop(hass)
    assert calls == ["amps 16"]
    hass.states.async_set(FIRST_STATUS, "ready_to_charge")
    await _run_loop(hass)
    assert calls == ["amps 16", "amps 10", "car_start", "amps 10"]


@pytest.mark.parametrize("newest", ["charge", "stop"])
async def test_less_current_does_not_wait_for_the_time_before_the_start(hass: HomeAssistant, calls: list[str], newest: str) -> None:
    hass.states.async_set(FIRST_STATUS, "ready_to_charge")
    _set_action(hass, "stop")
    await _setup(hass, car_amps_actions=_record(hass, calls), car_start_delay=2)
    calls.clear()
    _set_action(hass, "charge", [16, 0, 0])
    await _run_loop(hass)
    _set_action(hass, *(("charge", [10, 0, 0]) if newest == "charge" else ("stop",)))
    await _run_loop(hass)
    assert calls == ["amps 16", "amps 10" if newest == "charge" else "car_stop"]
    await asyncio.sleep(2.2)
    await hass.async_block_till_done()
    assert calls[2:] == (["car_start", "amps 10"] if newest == "charge" else [])


async def test_two_cuts_do_not_shorten_the_time_before_the_start(hass: HomeAssistant, calls: list[str]) -> None:
    hass.states.async_set(FIRST_STATUS, "ready_to_charge")
    _set_action(hass, "stop")
    await _setup(hass, car_amps_actions=_record(hass, calls), car_start_delay=2)
    calls.clear()
    for amps in (16, 12, 8):
        _set_action(hass, "charge", [amps, 0, 0])
        await _run_loop(hass)
    assert calls == ["amps 16", "amps 12", "amps 8"]
    await asyncio.sleep(2.2)
    await hass.async_block_till_done()
    assert calls[3:] == ["car_start", "amps 8", "amps 8"]


@pytest.mark.parametrize("back", ["stop", None])
async def test_the_fail_safe_does_not_start_the_car_after_a_stop(hass: HomeAssistant, calls: list[str], tmp_path: Path, back: str | None) -> None:
    """The planner comes back with a stop while the fail-safe waits to start the car; without it the start is repeated."""
    _short_checks(tmp_path)
    hass.states.async_set(CAR_STATUS, "connected")
    _set_action(hass, "stop", updated=dt_util.now() - datetime.timedelta(hours=1))
    await _setup(
        hass, charger_status=[CAR_STATUS], check_charging=True, fail_safe_car=True, car_start_delay=1, car_amps_actions=_record(hass, calls)
    )
    calls.clear()
    async_fire_time_changed(hass, (dt_util.utcnow() + datetime.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0))
    await _run_loop(hass)
    assert len(calls) == 1 and calls[0].startswith("amps ")
    if back:
        _set_action(hass, "stop", stop_request=1)
    await asyncio.sleep(2.5)
    await hass.async_block_till_done()
    assert calls.count("car_start") == (0 if back else 2)
    assert "amps 0" not in calls
    assert ("car_stop" in calls) is bool(back)


async def test_a_car_that_waits_for_its_charger_is_not_started_after_a_stop(hass: HomeAssistant, calls: list[str]) -> None:
    hass.states.async_set(FIRST_STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass)
    calls.clear()
    _set_action(hass, "charge")
    await _run_loop(hass)
    assert "car_start" not in calls
    _set_action(hass, "stop")
    await _run_loop(hass)
    assert "car_start" not in calls and "car_stop" in calls


async def test_the_start_is_not_repeated_while_the_charger_gives_power(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    _short_checks(tmp_path)
    hass.states.async_set(FIRST_STATUS, "ready_to_charge")
    hass.states.async_set(FIRST_POWER, "0", {"unit_of_measurement": "kW"})
    _set_action(hass, "stop")
    await _setup(hass, check_charging=True)
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    hass.states.async_set(FIRST_POWER, "7.2", {"unit_of_measurement": "kW"})
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["car_start"]


async def test_the_cars_own_status_is_enough_too(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    _short_checks(tmp_path)
    hass.states.async_set(CAR_STATUS, "waiting")
    _set_action(hass, "stop", status=None, power=None)
    await _setup(hass, check_charging=True, charger_status=[CAR_STATUS])
    calls.clear()

    _set_action(hass, "charge", status=None, power=None)
    await _run_loop(hass)
    hass.states.async_set(CAR_STATUS, "charging")
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["car_start"]


async def test_the_stop_is_repeated_while_the_charger_gives_power(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    _short_checks(tmp_path)
    hass.states.async_set(FIRST_STATUS, "charging")
    hass.states.async_set(FIRST_POWER, "7200", {"unit_of_measurement": "W"})
    _set_action(hass, "charge")
    await _setup(hass, check_charging=True)
    calls.clear()

    _set_action(hass, "stop")
    await _run_loop(hass)
    assert calls == ["car_stop"]
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["car_stop", "car_stop"]


async def test_a_stop_request_stops_the_car_again(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop")
    await _setup(hass)
    calls.clear()

    _set_action(hass, "stop", stop_request=1)
    await hass.async_block_till_done()
    assert calls == ["car_stop"]

    calls.clear()
    _set_action(hass, "stop")  # back to 0 after a restart of the integration: nothing to stop
    await hass.async_block_till_done()
    assert calls == []

    # a stop request that arrives with charge doesn't stop it
    _set_action(hass, "charge")
    await hass.async_block_till_done()
    calls.clear()
    _set_action(hass, "charge", stop_request=1)
    await hass.async_block_till_done()
    assert calls == []


async def test_a_car_that_is_not_on_a_shared_charger_gets_no_commands(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop", car_active=False)
    await _setup(hass, car_limit_actions=_service("fail_car_limit"), car_amps_actions=_service("car_amps"))
    calls.clear()

    _set_action(hass, "charge", limit=80, car_active=False)
    await hass.async_block_till_done()
    assert calls == []

    _set_action(hass, "stop", car_active=False)
    await hass.async_block_till_done()
    _set_action(hass, "stop", stop_request=1, car_active=False)
    await hass.async_block_till_done()
    assert calls == []

    # it gets the charger while it charges: the whole start
    _set_action(hass, "charge", limit=80, car_active=False)
    await hass.async_block_till_done()
    calls.clear()
    _set_action(hass, "charge", limit=80, car_active=True)
    await hass.async_block_till_done()
    assert calls == ["fail_car_limit", "car_amps", "car_start"]


async def test_an_error_starts_the_car_with_max_current_and_notifies(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "charge")
    await _setup(hass, notify_actions=_service("notify"), car_amps_actions=_service("car_amps"))
    calls.clear()

    _set_action(hass, "charge", mode="error", amps=[32, 32, 32])
    await hass.async_block_till_done()
    assert calls == ["notify", "car_amps", "car_start"]


async def test_the_fail_safe_starts_the_car_with_the_fail_safe_current(hass: HomeAssistant, calls: list[str]) -> None:
    amps: list[int] = []
    hass.services.async_register("test", "car_amps", lambda call: amps.append(int(call.data["amps"])))
    _set_action(hass, "stop", updated=dt_util.now() - datetime.timedelta(hours=1))
    await _setup(hass, fail_safe_amps=10, car_amps_actions=[{"action": "test.car_amps", "data": {"amps": "{{ max_phase }}"}}])
    calls.clear()

    await _watchdog(hass)
    assert calls == ["car_start"]
    assert amps == [10]


async def test_the_fail_safe_can_leave_the_car_alone(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop", updated=dt_util.now() - datetime.timedelta(hours=1))
    await _setup(hass, fail_safe_car=False)
    calls.clear()

    await _watchdog(hass)
    assert calls == []


async def test_the_fail_safe_notifies_also_when_it_leaves_the_car_alone(hass: HomeAssistant, calls: list[str], freezer) -> None:
    """The planner has been gone for the fail-safe minutes: the notification is sent, the car is not started."""
    freezer.move_to(dt_util.now().replace(minute=1, second=0, microsecond=0))  # the notification comes in the first minutes of an hour
    _set_action(hass, "stop", updated=dt_util.now() - datetime.timedelta(hours=1))
    await _setup(hass, fail_safe_car=False, notify_actions=_service("notify"))
    calls.clear()

    await _watchdog(hass)
    assert calls == ["notify"]


@pytest.mark.parametrize(("car_active", "started"), [(True, True), (False, False)])
async def test_the_fail_safe_message_says_the_car_is_started_only_when_it_is(
    hass: HomeAssistant, calls: list[str], freezer, car_active: bool, started: bool
) -> None:
    freezer.move_to(dt_util.now().replace(minute=1, second=0, microsecond=0))
    messages: list[str] = []
    hass.services.async_register("test", "message", lambda call: messages.append(str(call.data["text"])))
    _set_action(hass, "stop", updated=dt_util.now() - datetime.timedelta(hours=1), car_active=car_active)
    await _setup(hass, notify_actions=[{"action": "test.message", "data": {"text": "{{ message }}"}}])
    messages.clear()

    await _watchdog(hass)
    assert len(messages) == 1  # the car on another charger is told about it too
    assert ("Starting the car with fail-safe" in messages[0]) is started


async def test_the_fail_safe_does_not_start_a_car_that_charges(hass: HomeAssistant, calls: list[str]) -> None:
    hass.states.async_set(FIRST_POWER, "7200", {"unit_of_measurement": "W"})
    _set_action(hass, "stop", updated=dt_util.now() - datetime.timedelta(hours=1))
    await _setup(hass)
    calls.clear()

    await _watchdog(hass)
    assert calls == []


async def test_the_fail_safe_does_not_start_a_car_that_is_not_on_the_shared_charger(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop", updated=dt_util.now() - datetime.timedelta(hours=1), car_active=False)
    await _setup(hass)
    calls.clear()

    await _watchdog(hass)
    assert calls == []
