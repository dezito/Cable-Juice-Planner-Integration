"""The charger blueprint (blueprints/control_charger.yaml): one automation per charger, on the charger's action sensor. It commands
the charger only; a failing charger action must not keep the rest from running."""
from __future__ import annotations

import asyncio
import datetime
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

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

ACTION = "sensor.cjp_charger_1_charger_action"
STATUS = "sensor.test_charger_status"
FILE = "control_charger.yaml"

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
    """test.<name> services; the ones named fail_* raise like a charger cloud that does not answer."""
    called: list[str] = []

    def handler(call: ServiceCall) -> None:
        called.append(call.service)
        if call.service.startswith("fail_"):
            raise HomeAssistantError("charger cloud timeout")

    for name in ("enable", "disable", "fail_amps", "charger_start", "fail_charger_stop", "circuit", "restart", "notify"):
        hass.services.async_register("test", name, handler)
    return called


def _service(name: str) -> list[dict[str, Any]]:
    return [{"action": f"test.{name}"}]


def _set_action(
    hass: HomeAssistant,
    state: str,
    circuit: list[int] | None = None,
    amps: list[int] | None = None,
    enabled: bool = True,
    stop_request: int = 0,
    mode: str = "normal",
    updated: datetime.datetime | None = None,
    **more: Any,
) -> None:
    """The charger's action as the integration publishes it, incl. the decision the blueprint triggers on."""
    attributes: dict[str, Any] = {
        "mode": mode,
        "charger_enabled": enabled,
        **{f"phase_{i}_amps": value for i, value in enumerate(amps or [16 if state == "charge" else 0, 0, 0], start=1)},
        **{f"circuit_phase_{i}_amps": value for i, value in enumerate(circuit or [], start=1)},
        "charging_limit": more.pop("limit", 0),
        "stop_request": stop_request,
        "updated": (updated or dt_util.now()).isoformat(),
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
                "alias": "charger",
                "use_blueprint": {
                    "path": f"{DOMAIN}/{FILE}",
                    "input": {
                        "action_sensor": ACTION,
                        "enable_actions": _service("enable"),
                        "amps_actions": _service("fail_amps"),
                        "start_actions": _service("charger_start"),
                        "stop_actions": _service("fail_charger_stop"),
                        **inputs,
                    },
                },
            }
        },
    )
    await hass.async_block_till_done()


async def _run_loop(hass: HomeAssistant) -> None:
    """Let the automation run until it waits (async_block_till_done would sit out the real delay)."""
    for _ in range(10):
        await asyncio.sleep(0.01)
        for _ in range(10):
            await asyncio.sleep(0)


def _short_checks(tmp_path: Path) -> None:
    """The 30 s checks as 1 s: their timeouts run on the event loop's clock, which the tests cannot advance."""
    blueprint = tmp_path / "blueprints" / "automation" / DOMAIN / FILE
    text = blueprint.read_text(encoding="utf-8")
    assert "check_seconds: 30" in text
    blueprint.write_text(text.replace("check_seconds: 30", "check_seconds: 1"), encoding="utf-8")


def test_the_blueprint_commands_the_charger_only() -> None:
    inputs = {name for section in yaml.load((SOURCE / FILE).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["blueprint"]["input"].values() for name in section["input"]}
    assert "action_sensor" in inputs and "start_actions" in inputs and "circuit_actions" in inputs
    assert not {name for name in inputs if name.startswith(("car_", "preheat", "wake", "defrost", "comfort"))}


@pytest.mark.parametrize(("file", "model"), [("control_charger.yaml", "Charger"), ("control_car.yaml", "Cable Juice Planner")])
def test_the_action_sensor_picker_offers_only_the_sensors_of_the_kind_the_blueprint_reads(file: str, model: str) -> None:
    """The charger blueprint offers the chargers' sensors, the car blueprint the cars' (the device model of each), not all of them."""
    from homeassistant.helpers import selector  # noqa: PLC0415

    sections = yaml.load((SOURCE / file).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["blueprint"]["input"]
    config = next(item["selector"] for section in sections.values() for name, item in section["input"].items() if name == "action_sensor")
    [entry] = config["entity"]["filter"]
    assert entry["device"] == {"integration": DOMAIN, "model": model}
    selector.validate_selector(config)  # Home Assistant accepts the filter (also when the blueprint is installed)


async def test_the_charger_is_started_after_a_failing_action(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop")
    await _setup(hass)
    calls.clear()

    _set_action(hass, "charge")
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_amps", "charger_start"]  # one run for the new action and its amps


async def test_the_charger_is_stopped_after_a_failing_stop(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "charge")
    await _setup(hass)
    calls.clear()

    _set_action(hass, "stop")
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_charger_stop", "fail_amps"]


async def test_a_change_of_the_charge_limit_alone_runs_nothing(hass: HomeAssistant, calls: list[str]) -> None:
    """The charge limit is the car's: it is in the decision, but the charger's automation does not act on it."""
    _set_action(hass, "charge", limit=80)
    await _setup(hass)
    calls.clear()

    _set_action(hass, "charge", limit=90)
    await hass.async_block_till_done()
    assert calls == []


async def test_a_new_car_on_the_charger_does_not_start_it_again(hass: HomeAssistant, calls: list[str]) -> None:
    """The action is still charge: another car on the charger (car_active only means something to a car) is no new decision."""
    _set_action(hass, "charge")
    await _setup(hass)
    calls.clear()

    _set_action(hass, "charge", car_active=False)
    await hass.async_block_till_done()
    assert calls == []


async def test_one_run_carries_out_everything_that_changed(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "charge", circuit=[16, 0, 0])
    await _setup(hass, circuit_actions=_service("circuit"))
    calls.clear()

    _set_action(hass, "charge", circuit=[10, 10, 10], amps=[10, 10, 10])
    await hass.async_block_till_done()
    assert calls == ["circuit", "fail_amps"]

    calls.clear()
    _set_action(hass, "charge", circuit=[10, 10, 10], amps=[10, 6, 10])  # phase 2 alone
    await hass.async_block_till_done()
    assert calls == ["fail_amps"]

    # only the heartbeat: no run at all
    calls.clear()
    last_triggered = hass.states.get("automation.charger").attributes["last_triggered"]
    _set_action(hass, "charge", circuit=[10, 10, 10], amps=[10, 6, 10])
    await hass.async_block_till_done()
    assert calls == []
    assert hass.states.get("automation.charger").attributes["last_triggered"] == last_triggered


async def test_charger_commands_wait_for_each_other(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop", circuit=[0, 0, 0])
    await _setup(hass, command_delay=5, circuit_actions=_service("circuit"))
    calls.clear()

    _set_action(hass, "charge", circuit=[16, 0, 0])
    await _run_loop(hass)
    assert calls == ["enable"]  # waiting before the next charger command

    await async_advance(hass, 20)  # (firing the time also runs the later pauses' timers)
    assert calls == ["enable", "circuit", "fail_amps", "charger_start"]


async def test_a_disabled_charger_is_switched_off(hass: HomeAssistant, calls: list[str]) -> None:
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


async def test_the_master_sets_the_shared_circuit_before_the_current(hass: HomeAssistant, calls: list[str]) -> None:
    circuits: list[dict[str, Any]] = []

    def circuit(call: ServiceCall) -> None:
        calls.append(call.service)
        circuits.append(dict(call.data))

    hass.services.async_remove("test", "circuit")
    hass.services.async_register("test", "circuit", circuit)
    _set_action(hass, "stop", circuit=[0, 0, 0])
    await _setup(hass, circuit_actions=[{"action": "test.circuit", "data": {f"p{i}": f"{{{{ circuit_phase_{i} }}}}" for i in (1, 2, 3)}}])
    calls.clear()

    _set_action(hass, "stop", circuit=[16, 16, 16])  # another charger on the circuit starts: only the circuit changes
    await hass.async_block_till_done()
    assert calls == ["circuit"]
    assert [int(circuits[0][f"p{i}"]) for i in (1, 2, 3)] == [16, 16, 16]

    calls.clear()
    circuits.clear()
    _set_action(hass, "charge", circuit=[32, 16, 16])
    await hass.async_block_till_done()
    assert calls[:3] == ["enable", "circuit", "fail_amps"]
    assert [int(circuits[0][f"p{i}"]) for i in (1, 2, 3)] == [32, 16, 16]


async def test_the_start_is_sent_once_more_when_it_does_not_charge(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    _short_checks(tmp_path)
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, charger_status=[STATUS])
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    assert calls == ["enable", "fail_amps", "charger_start"]

    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_amps", "charger_start", "fail_amps", "charger_start"]


@pytest.mark.parametrize("cut", ["amps", "circuit", "stop"])
async def test_less_current_does_not_wait_for_the_check(hass: HomeAssistant, calls: list[str], cut: str) -> None:
    """The check after a start takes 30 s: less current (for the main fuse) or a stop ends it and is sent at once."""
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, charger_status=[STATUS], circuit_actions=_service("circuit"))
    _set_action(hass, "charge", amps=[16, 16, 16], circuit=[20, 20, 20])
    await _run_loop(hass)
    calls.clear()

    _set_action(hass, "charge", amps=[20, 20, 20], circuit=[20, 20, 20])
    await _run_loop(hass)
    assert calls == []  # more current waits for the check
    if cut == "amps":
        _set_action(hass, "charge", amps=[16, 6, 16], circuit=[20, 20, 20])
    elif cut == "circuit":
        _set_action(hass, "charge", amps=[20, 20, 20], circuit=[20, 20, 10])
    else:
        _set_action(hass, "stop", circuit=[0, 0, 0])
    await _run_loop(hass)
    assert calls[0] == "fail_amps"  # the raise before it, in its turn (test_a_raise_in_the_queue_is_not_sent_after_a_cut)
    assert calls[1:] == {"amps": ["fail_amps"], "circuit": ["circuit"], "stop": ["enable", "fail_charger_stop", "fail_amps", "circuit"]}[cut]
    hass.states.async_set(STATUS, "disconnected")
    await hass.async_block_till_done()


def _record(hass: HomeAssistant) -> tuple[list[tuple[str, int]], dict[str, Any]]:
    """Every current that is sent, and the actions that send it."""
    sent: list[tuple[str, int]] = []
    hass.services.async_register("test", "set", lambda call: sent.append((call.data["what"], int(call.data["amps"]))))
    return sent, {
        "amps_actions": [{"action": "test.set", "data": {"what": "amps", "amps": "{{ max_phase }}"}}],
        "circuit_actions": [{"action": "test.set", "data": {"what": "circuit", "amps": "{{ circuit_phase_1 }}"}}],
    }


@pytest.mark.parametrize("last", [16, 6])
async def test_a_raise_in_the_queue_is_not_sent_after_a_cut(hass: HomeAssistant, calls: list[str], last: int) -> None:
    sent, actions = _record(hass)
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, charger_status=[STATUS], **actions)
    _set_action(hass, "charge", amps=[16, 16, 16], circuit=[16, 16, 16])
    await _run_loop(hass)
    sent.clear()
    _set_action(hass, "charge", amps=[20, 20, 20], circuit=[20, 20, 20])
    await _run_loop(hass)
    _set_action(hass, "charge", amps=[last] * 3, circuit=[last] * 3)
    await _run_loop(hass)
    hass.states.async_set(STATUS, "charging")
    await _run_loop(hass)
    assert sent == [("circuit", last), ("amps", last)] * 2


@pytest.mark.parametrize("newest", ["charge", "stop"])
async def test_a_cut_during_the_pause_between_commands(hass: HomeAssistant, calls: list[str], newest: str) -> None:
    sent, actions = _record(hass)
    _set_action(hass, "stop")
    await _setup(hass, command_delay=1, check_charging=False, **actions)
    calls.clear()
    sent.clear()
    _set_action(hass, "charge", amps=[16, 16, 16], circuit=[16, 16, 16])
    await asyncio.sleep(1.3)  # enable, the pause, the circuit, and in the next pause
    assert sent == [("circuit", 16)]
    if newest == "charge":
        _set_action(hass, "charge", amps=[6, 6, 6], circuit=[6, 6, 6])
    else:
        _set_action(hass, "stop", circuit=[0, 0, 0])
    await asyncio.sleep(1.1)
    assert sent[1] == ("amps", 6 if newest == "charge" else 0)
    await asyncio.sleep(5)
    await hass.async_block_till_done()
    assert ("charger_start" in calls) is (newest == "charge")
    assert all(amps <= 6 for _what, amps in sent[1:])


async def test_the_stop_is_repeated_when_a_lower_circuit_ends_its_check(hass: HomeAssistant, calls: list[str]) -> None:
    """The next run only sends the circuit: the charger still charges, so the stop is sent again before it."""
    hass.states.async_set(STATUS, "charging")
    _set_action(hass, "charge", circuit=[32, 32, 32])
    await _setup(hass, charger_status=[STATUS], circuit_actions=_service("circuit"))
    _set_action(hass, "stop", circuit=[16, 16, 16])
    await _run_loop(hass)
    calls.clear()
    _set_action(hass, "stop", circuit=[10, 10, 10])
    await _run_loop(hass)
    assert calls == ["fail_charger_stop", "fail_amps", "circuit"]


async def test_the_current_after_a_restart_is_the_one_of_now(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    blueprint = tmp_path / "blueprints" / "automation" / DOMAIN / FILE
    text = blueprint.read_text(encoding="utf-8")
    assert text.count("- delay: 60\n") == 1
    blueprint.write_text(text.replace("- delay: 60\n", "- delay: 1\n"), encoding="utf-8")
    sent: list[int] = []
    hass.services.async_register("test", "set_amps", lambda call: sent.append(int(call.data["amps"])))
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "charge", amps=[16, 16, 16])
    await _setup(
        hass, charger_status=[STATUS], restart_actions=_service("restart"), check_charging=False,
        amps_actions=[{"action": "test.set_amps", "data": {"amps": "{{ max_phase }}"}}],
    )
    later = dt_util.utcnow().replace(second=0, microsecond=0) + datetime.timedelta(minutes=15 - dt_util.utcnow().minute % 5)
    with patch("homeassistant.util.dt.utcnow", return_value=later), patch("homeassistant.util.dt.now", return_value=dt_util.as_local(later)):
        _set_action(hass, "charge", amps=[16, 16, 16], updated=later)
        async_fire_time_changed(hass, later)
        await _run_loop(hass)
    assert "restart" in calls
    sent.clear()
    _set_action(hass, "charge", amps=[6, 6, 6], updated=later)
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert sent and set(sent) == {6}


async def test_a_stop_during_the_restart_is_not_followed_by_a_start(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    blueprint = tmp_path / "blueprints" / "automation" / DOMAIN / FILE
    blueprint.write_text(blueprint.read_text(encoding="utf-8").replace("- delay: 60\n", "- delay: 1\n"), encoding="utf-8")
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "charge")
    await _setup(hass, charger_status=[STATUS], restart_actions=_service("restart"), check_charging=False)
    later = dt_util.utcnow().replace(second=0, microsecond=0) + datetime.timedelta(minutes=15 - dt_util.utcnow().minute % 5)
    with patch("homeassistant.util.dt.utcnow", return_value=later), patch("homeassistant.util.dt.now", return_value=dt_util.as_local(later)):
        _set_action(hass, "charge", updated=later)
        async_fire_time_changed(hass, later)
        await _run_loop(hass)
    assert "restart" in calls
    calls.clear()
    _set_action(hass, "stop", updated=later)
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert "charger_start" not in calls and "fail_charger_stop" in calls


async def test_the_start_is_not_repeated_while_it_charges(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    _short_checks(tmp_path)
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, charger_status=[STATUS])
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    hass.states.async_set(STATUS, "charging")
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_amps", "charger_start"]


async def test_the_stop_is_repeated_while_it_charges(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    _short_checks(tmp_path)
    hass.states.async_set(STATUS, "charging")
    _set_action(hass, "charge")
    await _setup(hass, charger_status=[STATUS])
    calls.clear()

    _set_action(hass, "stop")
    await _run_loop(hass)
    assert calls == ["enable", "fail_charger_stop", "fail_amps"]

    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_charger_stop", "fail_amps", "fail_charger_stop", "fail_amps"]


async def test_the_checks_can_be_turned_off(hass: HomeAssistant, calls: list[str], tmp_path: Path) -> None:
    _short_checks(tmp_path)
    hass.states.async_set(STATUS, "awaiting_start")
    _set_action(hass, "stop")
    await _setup(hass, charger_status=[STATUS], check_charging=False)
    calls.clear()

    _set_action(hass, "charge")
    await _run_loop(hass)
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert calls == ["enable", "fail_amps", "charger_start"]


async def test_stop_is_sent_again_on_a_stop_request(hass: HomeAssistant, calls: list[str]) -> None:
    """The car started by itself when plugged in while the action already was stop: the integration counts stop_request up."""
    _set_action(hass, "stop")
    await _setup(hass, check_charging=False)
    calls.clear()

    _set_action(hass, "stop", stop_request=1)
    await hass.async_block_till_done()
    assert calls == ["fail_charger_stop", "fail_amps"]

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


async def test_an_error_charges_with_the_max_current_and_notifies(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "charge")
    await _setup(hass, check_charging=False, notify_actions=_service("notify"))
    calls.clear()

    _set_action(hass, "charge", mode="error", amps=[32, 32, 32])
    await hass.async_block_till_done()
    assert calls == ["notify", "fail_amps", "charger_start"]


async def _watchdog(hass: HomeAssistant) -> None:
    """The check every 5 minutes: the next whole hour."""
    async_fire_time_changed(hass, (dt_util.utcnow() + datetime.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0))
    await hass.async_block_till_done()


async def test_the_fail_safe_charges_when_the_planner_has_not_calculated(hass: HomeAssistant, calls: list[str]) -> None:
    _set_action(hass, "stop", updated=dt_util.now() - datetime.timedelta(hours=1))
    await _setup(hass, check_charging=False, fail_safe_amps=10)
    calls.clear()

    await _watchdog(hass)
    assert calls == ["enable", "fail_amps", "charger_start"]


async def test_the_fail_safe_does_not_start_a_charger_that_charges(hass: HomeAssistant, calls: list[str]) -> None:
    hass.states.async_set(STATUS, "charging")
    _set_action(hass, "stop", updated=dt_util.now() - datetime.timedelta(hours=1))
    await _setup(hass, check_charging=False, charger_status=[STATUS])
    calls.clear()

    await _watchdog(hass)
    assert calls == []
