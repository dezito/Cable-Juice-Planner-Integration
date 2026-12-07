"""The charger control blueprint: a failing charger action must not keep the car from being told."""
from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Any

import pytest

from homeassistant.components.automation import DOMAIN as AUTOMATION
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util import yaml as yaml_util

from custom_components.cable_juice_planner.management.blueprint_install import SOURCE
from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.sensor import charger_decision

from .conftest import async_advance

ACTION = "sensor.cjp_test_charger_action"
# the blueprint the automation is made from (test_blueprint_preheat.py runs its tests on the car blueprint too)
BLUEPRINT_FILE = "charger_control.yaml"

# the watchdog time_pattern trigger keeps its timer until Home Assistant stops
pytestmark = pytest.mark.parametrize("expected_lingering_timers", [True])


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    """The default test config folder is shared, keep the blueprints out of it."""
    hass.config.config_dir = str(tmp_path)
    target = tmp_path / "blueprints" / "automation" / DOMAIN
    target.mkdir(parents=True)
    shutil.copy(SOURCE / "charger_control.yaml", target)


@pytest.fixture
def calls(hass: HomeAssistant) -> list[str]:
    """test.<name> services; the ones named fail_* raise like a charger cloud that does not answer."""
    called: list[str] = []

    def handler(call: ServiceCall) -> None:
        called.append(call.service)
        if call.service.startswith("fail_"):
            raise HomeAssistantError("charger cloud timeout")

    for name in ("enable", "disable", "fail_amps", "charger_start", "fail_charger_stop", "car_start", "car_stop", "car_limit", "circuit"):
        hass.services.async_register("test", name, handler)
    return called


def _set_action(
    hass: HomeAssistant,
    state: str,
    circuit: list[int] | None = None,
    amps: list[int] | None = None,
    enabled: bool = True,
    limit: int = 0,
    stop_request: int = 0,
    car_active: bool | None = None,  # only published on a charger several cars share
) -> None:
    """The charger action as the integration publishes it, incl. the decision the blueprint triggers on."""
    attributes: dict[str, Any] = {
        "mode": "normal",
        "charger_enabled": enabled,
        **{f"phase_{i}_amps": value for i, value in enumerate(amps or [16 if state == "charge" else 0, 0, 0], start=1)},
        **{f"circuit_phase_{i}_amps": value for i, value in enumerate(circuit or [], start=1)},
        "charging_limit": limit,
        "stop_request": stop_request,
        "updated": dt_util.now().isoformat(),
        **({} if car_active is None else {"car_active": car_active}),
    }
    attributes["decision"] = charger_decision(state, attributes)
    hass.states.async_set(ACTION, state, attributes)


def _defined_inputs() -> set[str]:
    """The inputs the blueprint has: the car blueprint has no charger inputs, so those are left out."""
    sections = yaml_util.parse_yaml((SOURCE / BLUEPRINT_FILE).read_text(encoding="utf-8"))["blueprint"]["input"]
    return {name for section in sections.values() for name in section["input"]}


async def _setup(hass: HomeAssistant, **inputs: Any) -> None:
    def service(name: str) -> list[dict[str, Any]]:
        return [{"action": f"test.{name}"}]

    assert await async_setup_component(
        hass,
        AUTOMATION,
        {
            AUTOMATION: {
                "alias": "charger control",
                "use_blueprint": {
                    "path": f"{DOMAIN}/{BLUEPRINT_FILE}",
                    "input": {
                        key: value
                        for key, value in {
                            "action_sensor": ACTION,
                            "enable_actions": service("enable"),
                            "amps_actions": service("fail_amps"),
                            "start_actions": service("charger_start"),
                            "stop_actions": service("fail_charger_stop"),
                            "car_start_actions": service("car_start"),
                            "car_stop_actions": service("car_stop"),
                            **inputs,
                        }.items()
                        if key in _defined_inputs()
                    },
                },
            }
        },
    )
    await hass.async_block_till_done()


async def test_car_is_started_after_a_failing_charger_action(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop")
    await _setup(hass)
    calls.clear()

    _set_action(hass, "charge")
    await hass.async_block_till_done()

    # one run for the new action and its amps
    assert calls == ["enable", "fail_amps", "charger_start", "car_start"]


async def test_car_is_stopped_after_a_failing_charger_stop(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "charge")
    await _setup(hass)
    calls.clear()

    _set_action(hass, "stop")
    await hass.async_block_till_done()

    assert calls == ["enable", "fail_charger_stop", "car_stop", "fail_amps"]


async def test_car_waits_for_the_charger(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop")
    await _setup(hass, car_start_delay=20)
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == ["enable", "fail_amps", "charger_start"]

    await async_advance(hass, 21)
    assert calls == ["enable", "fail_amps", "charger_start", "car_start"]


async def _run_loop(hass: HomeAssistant) -> None:
    """Let the automation run until it waits (async_block_till_done would sit out the real delay).

    Plain loop yields (sleep(0)) do not wait for the work the automation hands to other threads, so
    a fixed number of them only passed while the test run was slow. A few short real sleeps give
    that work time to finish, however fast the run is.
    """
    for _ in range(10):
        await asyncio.sleep(0.01)
        for _ in range(10):
            await asyncio.sleep(0)


async def test_charger_commands_wait_for_each_other(hass: HomeAssistant, calls: list[str]) -> None:
    """Wait between charger commands: a pause between two charger commands, none before the car."""
    _set_action(hass, "stop", circuit=[0, 0, 0])
    await _setup(hass, command_delay=5, circuit_actions=_service("circuit"), car_amps_actions=_service("car_amps"))
    hass.services.async_register("test", "car_amps", lambda call: calls.append(call.service))
    calls.clear()

    _set_action(hass, "charge", circuit=[16, 0, 0])
    await _run_loop(hass)
    assert calls == ["enable"]  # waiting before the next charger command

    # (firing the time also runs the later pauses' timers)
    await async_advance(hass, 20)
    assert calls == ["enable", "circuit", "fail_amps", "car_amps", "charger_start", "car_start"]


def _service(name: str) -> list[dict[str, Any]]:
    return [{"action": f"test.{name}"}]


async def test_one_run_carries_out_everything_that_changed(hass: HomeAssistant, calls: list[str]) -> None:
    """Amps on all phases, the circuit and the charge limit change in one calculation: one run, each once."""
    _set_action(hass, "charge", circuit=[16, 0, 0])
    await _setup(hass, circuit_actions=_service("circuit"), car_limit_actions=_service("car_limit"))
    calls.clear()

    _set_action(hass, "charge", circuit=[10, 10, 10], amps=[10, 10, 10], limit=80)
    await hass.async_block_till_done()
    assert calls == ["car_limit", "circuit", "fail_amps"]

    # a change on phase 2 alone
    calls.clear()
    _set_action(hass, "charge", circuit=[10, 10, 10], amps=[10, 6, 10], limit=80)
    await hass.async_block_till_done()
    assert calls == ["fail_amps"]

    # only the heartbeat: no run at all
    calls.clear()
    last_triggered = hass.states.get("automation.charger_control").attributes["last_triggered"]
    _set_action(hass, "charge", circuit=[10, 10, 10], amps=[10, 6, 10], limit=80)
    await hass.async_block_till_done()
    assert calls == []
    assert hass.states.get("automation.charger_control").attributes["last_triggered"] == last_triggered


async def test_disabled_charger_is_switched_off(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "charge")
    await _setup(hass, disable_actions=_service("disable"))
    calls.clear()

    _set_action(hass, "charge", enabled=False)
    await hass.async_block_till_done()
    assert calls == ["disable"]

    calls.clear()
    _set_action(hass, "charge")
    await hass.async_block_till_done()
    assert calls == ["enable"]


async def test_master_sets_the_shared_circuit(hass: HomeAssistant, calls: list[str]) -> None:
    """Another car on the circuit starts: only the circuit limit of the master's automation changes."""
    circuits: list[dict[str, Any]] = []

    def circuit(call: ServiceCall) -> None:
        calls.append(call.service)
        circuits.append(dict(call.data))

    hass.services.async_remove("test", "circuit")
    hass.services.async_register("test", "circuit", circuit)
    _set_action(hass, "stop", circuit=[0, 0, 0])
    circuit_action = [{"action": "test.circuit", "data": {f"p{i}": f"{{{{ circuit_phase_{i} }}}}" for i in (1, 2, 3)}}]
    await _setup(hass, circuit_actions=circuit_action)
    calls.clear()
    circuits.clear()

    _set_action(hass, "stop", circuit=[16, 16, 16])
    await hass.async_block_till_done()
    assert calls == ["circuit"]
    assert [int(circuits[0][f"p{i}"]) for i in (1, 2, 3)] == [16, 16, 16]

    # its own start sets the circuit before the charging current
    calls.clear()
    circuits.clear()
    _set_action(hass, "charge", circuit=[32, 16, 16])
    await hass.async_block_till_done()
    assert calls[:3] == ["enable", "circuit", "fail_amps"]
    assert [int(circuits[0][f"p{i}"]) for i in (1, 2, 3)] == [32, 16, 16]


async def test_a_stop_that_closes_the_circuit_sends_the_circuit_at_zero(hass: HomeAssistant, calls: list[str]) -> None:
    """Close the circuit when stopped: the blueprint needs no change for it. A stop whose circuit goes to 0 A sends the
    circuit on its own, and a stop after a charge sends it with the stop steps."""
    circuits: list[dict[str, Any]] = []

    def circuit(call: ServiceCall) -> None:
        calls.append(call.service)
        circuits.append(dict(call.data))

    hass.services.async_remove("test", "circuit")
    hass.services.async_register("test", "circuit", circuit)
    _set_action(hass, "stop", circuit=[16, 16, 16])
    circuit_action = [{"action": "test.circuit", "data": {f"p{i}": f"{{{{ circuit_phase_{i} }}}}" for i in (1, 2, 3)}}]
    await _setup(hass, circuit_actions=circuit_action)
    calls.clear()
    circuits.clear()

    # the option is turned on while the plan stops: only the circuit changes
    _set_action(hass, "stop", circuit=[0, 0, 0])
    await hass.async_block_till_done()
    assert calls == ["circuit"]
    assert [int(circuits[0][f"p{i}"]) for i in (1, 2, 3)] == [0, 0, 0]

    # a charge opens the circuit before the start, and the stop after it closes it again
    _set_action(hass, "charge", circuit=[16, 16, 16])
    await hass.async_block_till_done()
    calls.clear()
    circuits.clear()
    _set_action(hass, "stop", circuit=[0, 0, 0])
    await hass.async_block_till_done()
    assert "circuit" in calls
    assert [int(circuits[-1][f"p{i}"]) for i in (1, 2, 3)] == [0, 0, 0]


STATUS = "sensor.test_charger_status"


async def test_car_start_waits_for_a_ready_charger(hass: HomeAssistant, calls: list[str]) -> None:
    """The charger's cloud has not applied the current yet: the car is told to charge once it can."""
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, charger_status=STATUS)
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == ["enable", "fail_amps", "charger_start"]

    hass.states.async_set(STATUS, "ready_to_charge")
    await _run_loop(hass)
    assert calls == ["enable", "fail_amps", "charger_start", "car_start"]

    # it charges: start is not repeated
    hass.states.async_set(STATUS, "charging")
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_amps", "charger_start", "car_start"]


def _short_checks(tmp_path: Path) -> None:
    """The 30 s checks as 1 s: their timeouts run on the event loop's clock, which the tests cannot advance."""
    blueprint = tmp_path / "blueprints" / "automation" / DOMAIN / "charger_control.yaml"
    text = blueprint.read_text(encoding="utf-8")
    assert "check_seconds: 30" in text
    blueprint.write_text(text.replace("check_seconds: 30", "check_seconds: 1"), encoding="utf-8")


async def test_start_is_repeated_when_not_charging(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    """The charger never reports ready: the car is started after the wait, and the start is sent once more."""
    _short_checks(tmp_path)
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, charger_status=STATUS)
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == ["enable", "fail_amps", "charger_start"]

    await asyncio.sleep(1.2)
    await _run_loop(hass)
    assert calls == ["enable", "fail_amps", "charger_start", "car_start"]

    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_amps", "charger_start", "car_start", "fail_amps", "charger_start", "car_start"]


async def test_stop_is_repeated_while_charging(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    _short_checks(tmp_path)
    hass.states.async_set(STATUS, "charging")
    _set_action(hass, "charge")
    await _setup(hass, charger_status=STATUS)
    calls.clear()

    _set_action(hass, "stop")
    await _run_loop(hass)
    assert calls == ["enable", "fail_charger_stop", "car_stop", "fail_amps"]

    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_charger_stop", "car_stop", "fail_amps", "fail_charger_stop", "car_stop", "fail_amps"]


async def test_checks_can_be_turned_off(hass: HomeAssistant, calls: list[str]) -> None:
    """Without the wait for the charger and the check, the car is started at once and nothing is repeated."""
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, charger_status=STATUS, wait_for_charger=False, check_charging=False)
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == ["enable", "fail_amps", "charger_start", "car_start"]
    assert hass.states.get("automation.charger_control").attributes["current"] == 0


async def test_car_commands_wait_for_each_other(hass: HomeAssistant, calls: list[str]) -> None:
    """Wait between car commands: a pause between two car commands, none before the first one."""
    hass.services.async_register("test", "car_amps", lambda call: calls.append(call.service))
    _set_action(hass, "stop")
    await _setup(hass, car_command_delay=5, car_limit_actions=_service("car_limit"), car_amps_actions=_service("car_amps"))
    calls.clear()

    _set_action(hass, "charge", limit=80)
    await _run_loop(hass)
    assert calls == ["enable", "car_limit", "fail_amps"]  # waiting before the next car command

    # (firing the time also runs the later pauses' timers)
    await async_advance(hass, 20)
    assert calls == ["enable", "car_limit", "fail_amps", "car_amps", "charger_start", "car_start"]

    # without a charge limit the current is the car's first command: the pause comes before the start
    _set_action(hass, "stop")
    await hass.async_block_till_done()
    calls.clear()
    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == ["enable", "fail_amps", "car_amps", "charger_start"]

    await async_advance(hass, 20)
    assert calls == ["enable", "fail_amps", "car_amps", "charger_start", "car_start"]


async def test_one_of_several_entities_is_enough(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    """The charger's and the car's status and power: one of them charging or stopped is enough."""
    _short_checks(tmp_path)
    car = "binary_sensor.test_car_charging"
    power = ["sensor.test_charger_power", "sensor.test_car_power"]
    hass.states.async_set(STATUS, "ready_to_charge")
    hass.states.async_set(car, "off")
    hass.states.async_set(power[0], "unavailable", {"unit_of_measurement": "W"})
    hass.states.async_set(power[1], "0", {"unit_of_measurement": "kW"})
    _set_action(hass, "stop")
    await _setup(hass, charger_status=[STATUS, car], power_sensor=power)
    calls.clear()

    # the charger is ready although the car is not charging yet: no wait
    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == ["enable", "fail_amps", "charger_start", "car_start"]

    # only the car's power (in kW) shows it charging
    hass.states.async_set(power[1], "7.2", {"unit_of_measurement": "kW"})
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_amps", "charger_start", "car_start"]

    # on stop, the car's switch going off is enough, while the charger still reports charging
    hass.states.async_set(STATUS, "charging")
    hass.states.async_set(car, "on")
    calls.clear()
    _set_action(hass, "stop")
    await _run_loop(hass)
    assert calls == ["enable", "fail_charger_stop", "car_stop", "fail_amps"]
    hass.states.async_set(car, "off")
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_charger_stop", "car_stop", "fail_amps"]


async def test_stop_is_sent_again_on_a_stop_request(hass: HomeAssistant, calls: list[str]) -> None:
    """The car started by itself when plugged in while the action already was stop: the
    integration counts stop_request up, and stop and the current are sent once more."""
    _set_action(hass, "stop")
    await _setup(hass, check_charging=False, disable_actions=_service("disable"))
    calls.clear()

    _set_action(hass, "stop", stop_request=1)
    await hass.async_block_till_done()
    assert calls == ["fail_charger_stop", "car_stop", "fail_amps"]

    # every new request again
    calls.clear()
    _set_action(hass, "stop", stop_request=2)
    await hass.async_block_till_done()
    assert calls == ["fail_charger_stop", "car_stop", "fail_amps"]

    # back to 0 after a restart of the integration: nothing to stop
    calls.clear()
    _set_action(hass, "stop")
    await hass.async_block_till_done()
    assert calls == []

    # a disabled charger is disabled again
    _set_action(hass, "stop", enabled=False)
    await hass.async_block_till_done()
    calls.clear()
    _set_action(hass, "stop", enabled=False, stop_request=1)
    await hass.async_block_till_done()
    assert calls == ["fail_charger_stop", "car_stop", "fail_amps", "disable"]


async def test_a_car_that_is_not_on_a_shared_charger_gets_no_commands(hass: HomeAssistant, calls: list[str]) -> None:
    """The charger gets every command; the car only while it is the one on the charger."""
    _set_action(hass, "stop", car_active=False)
    await _setup(hass, check_charging=False, car_limit_actions=_service("car_limit"), car_amps_actions=_service("car_limit"))
    calls.clear()

    _set_action(hass, "charge", limit=80, car_active=False)
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_amps", "charger_start"]

    calls.clear()
    _set_action(hass, "stop", car_active=False)
    await hass.async_block_till_done()
    _set_action(hass, "stop", stop_request=1, car_active=False)
    await hass.async_block_till_done()
    assert calls and not [call for call in calls if call.startswith("car")]

    # it gets the charger while it charges: the whole start, now with the car's commands
    _set_action(hass, "charge", limit=80, car_active=False)
    await hass.async_block_till_done()
    calls.clear()
    _set_action(hass, "charge", limit=80, car_active=True)
    await hass.async_block_till_done()
    assert "car_start" in calls and "car_limit" in calls


async def test_stop_request_does_not_stop_charging(hass: HomeAssistant, calls: list[str]) -> None:
    """A stop request that arrives with (or after) charge doesn't stop it."""
    _set_action(hass, "charge")
    await _setup(hass, check_charging=False)
    calls.clear()

    _set_action(hass, "charge", stop_request=1)
    await hass.async_block_till_done()
    assert calls == []
