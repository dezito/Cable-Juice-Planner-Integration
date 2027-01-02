"""Cable Juice Planner's algorithm without Home Assistant: the worker jobs on a hand made Snapshot.

The scenarios set the time of day, the car's battery level, the charger status and the
dashboard settings directly, so a whole day can be checked in milliseconds.
"""
from __future__ import annotations

import datetime
import functools
import json
import math
import re
import zoneinfo
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from astral import Observer

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.utils.codec import decode
from custom_components.cable_juice_planner.utils.formatting import emoji_parse
from custom_components.cable_juice_planner.engine.control.preheat import preheat_lead_time
from custom_components.cable_juice_planner.engine import CJPEngine, Snapshot
from custom_components.cable_juice_planner.engine.planner.charge_plan import ChargePlan
from custom_components.cable_juice_planner.engine.planner.planner import Planner
from custom_components.cable_juice_planner.engine.pricing import Pricing
from custom_components.cable_juice_planner.engine.control.schedule import ControlSchedule

TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")
ASTRAL = Observer(57.02, 8.68, 0)
DAY = datetime.date(2026, 10, 22)  # a Thursday
EXPENSIVE_HOURS = set(range(17, 21))

OPTIONS = {
    **const.default_options(),
    "status_entity_id": "sensor.charger_status",
    "charger_power_entity_id": "sensor.charger_power",
    "kwh_meter_entity_id": "sensor.charger_kwh",
    "lifetime_kwh_meter_entity_id": "sensor.charger_lifetime_kwh",
    "usable_battery_level_entity_id": "sensor.ev_battery_level",
    "estimated_battery_range_entity_id": "sensor.ev_range",
    "odometer_entity_id": "sensor.ev_odometer",
    "charge_port_door_entity_id": "binary_sensor.ev_charge_port",
    "charging_limit_entity_id": "number.ev_charge_limit",
    "location_entity_id": "device_tracker.ev",
    "power_consumption_entity_id": "sensor.consumption",
    "energidataservice_buy_entity_id": "sensor.price",
    "power_voltage": 230.0,
    "charging_phases": 3.0,
    "charging_max_amp": 16.0,
    "battery_size": 75.0,
}
MAX_WATT = 230 * 3 * 16


@pytest.mark.parametrize(("thawing", "expected"), [(False, 15), (True, 30)])
def test_preheat_lead_time_doubles_for_frost(thawing: bool, expected: int) -> None:
    assert preheat_lead_time(15, thawing) == expected


def _texts() -> dict[str, str]:
    path = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner" / "texts" / "da.json"
    texts: dict[str, str] = {}

    def flatten(data: dict, prefix: str = "") -> None:
        for key, value in data.items():
            if isinstance(value, dict):
                flatten(value, f"{prefix}{key}.")
            else:
                texts[f"{prefix}{key}"] = value

    flatten(json.loads(path.read_text(encoding="utf-8")))
    return texts


TEXTS = _texts()


def default_settings() -> dict:
    """The values of the setting entities right after the first setup (car configured, no solar)."""
    settings: dict = {key: info["default"] for key, info in const.SWITCH_SETTINGS.items() if info.get("requires") is None}
    settings.update(
        {key: float(info["default"]) for key, info in const.NUMBER_SETTINGS.items() if info.get("requires") in (None, "ev", "public_charging")}
    )
    settings.update({key: info["default"] for key, info in const.SELECT_SETTINGS.items()})
    settings.update({key: datetime.time.fromisoformat(info["default"]) for key, info in const.TIME_SETTINGS.items()})
    settings.update(dict.fromkeys(const.DATETIME_SETTINGS))
    return settings


def _price_rows(day: datetime.date, base: float) -> list[dict]:
    rows = []
    for hour in range(24):
        price = base + (1.5 if hour in EXPENSIVE_HOURS else 0.6 if 7 <= hour <= 16 else 0.0) + hour / 100
        rows.append({"hour": datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ).isoformat(), "price": round(price, 3)})
    return rows


# The switches whose default was changed to on and that every car has (the others, which need a car, solar or a Powerwall, are only
# in the settings when a test sets them). The helper pins them off under the settings of a test, so a test that does not
# set them still plans as the plan did before they were on by default; a test of one of them sets it, and the tests of
# the defaults ask for features_off=False.
DEFAULT_ON_SWITCHES = ("learn_soc_charge_power", "auto_forecast_type")


def test_the_switches_whose_default_was_changed_are_on_by_default() -> None:
    for key in (*DEFAULT_ON_SWITCHES, "solar_charging", "learn_driving_distance", "temperature_efficiency"):
        assert const.SWITCH_SETTINGS[key]["default"] is True, key


def snapshot(
    now: datetime.datetime,
    *,
    level: float = 40,
    status: str = "disconnected",
    port: str = "off",
    power: float = 0,
    settings: dict | None = None,
    site: dict | None = None,
    circuit_linked: bool = False,
    features_off: bool = True,
) -> Snapshot:
    tomorrow = now.date() + datetime.timedelta(days=1)
    price = {
        "raw_today": _price_rows(now.date(), 1.0),
        "raw_tomorrow": _price_rows(tomorrow, 0.8),
        "tomorrow_valid": True,
        "forecast": _price_rows(tomorrow + datetime.timedelta(days=1), 0.9) + _price_rows(tomorrow + datetime.timedelta(days=2), 1.1),
    }
    states = {
        "sensor.charger_status": status,
        "sensor.charger_power": str(power),
        "sensor.charger_kwh": "0",
        "sensor.charger_lifetime_kwh": "1000",
        "sensor.ev_battery_level": str(level),
        "sensor.ev_range": str(level * 4.5),
        "sensor.ev_odometer": "25000",
        "binary_sensor.ev_charge_port": port,
        "number.ev_charge_limit": "80",
        "device_tracker.ev": "home",
        "sensor.consumption": "650",
        "sensor.price": "1.2",
    }
    return Snapshot(
        now=now,
        tz=TZ,
        settings={**default_settings(), **(dict.fromkeys(DEFAULT_ON_SWITCHES, False) if features_off else {}), **(settings or {})},
        states=states,
        attributes={"sensor.price": price},
        units={"sensor.charger_power": "W", "sensor.consumption": "W"},
        price_data={"attributes": {"sensor.price": price}, "values": {}},
        astral=ASTRAL,
        site=site,
        circuit_linked=circuit_linked,  # the real snapshot says True when it cannot tell; a car without a shared circuit is False
    )


def run(hour: int, databases: dict | None = None, **kwargs) -> tuple[CJPEngine, object]:
    """Start an engine and plan once at <hour>:30 on DAY."""
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    started = engine.run_job(snapshot(now, **kwargs), engine.startup, databases or {})
    assert started.error is None, started.error
    result = engine.run_job(snapshot(now, **kwargs), engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def charge_hours(engine: CJPEngine) -> list[datetime.datetime]:
    return sorted(ts for ts in engine.charge_hours if isinstance(ts, datetime.datetime))


PLUGGED_IN = {"status": "awaiting_start", "port": "on"}


def _charger_amps(result) -> list:
    return [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)]


def _circuit_amps(result) -> list:
    return [result.attributes["charger_action"][f"circuit_phase_{i}_amps"] for i in (1, 2, 3)]


@pytest.mark.parametrize("status", ["awaiting_start", "disconnected"])
def test_no_charging_mode_does_not_charge(status: str) -> None:
    """Every charging rule off (and no typical daily distance, which Foresighted AI charging charges for): nothing is charged,
    whether a car is plugged in or not."""
    engine, result = run(3, status=status, port="on", settings={"typical_daily_distance": 0.0})
    assert engine.charger_action == "stop"
    assert _charger_amps(result) == [0, 0, 0]
    assert min(_circuit_amps(result)) > 0, "the plan's stop leaves the circuit open"
    assert result.states["current_charging_rule"] == "⛔" + TEXTS["ui.charge_if_needed.no_charging_modes_active"]
    assert result.attributes["charger_action"]["mode"] == "normal"


def test_forced_charging_alone_is_a_charging_rule() -> None:
    """Forced charging is a rule the user turned on: with only it on, a battery under the daily minimum is charged."""
    engine, result = run(3, level=10, settings={"forced_charging_daily_battery_level": True, "typical_daily_distance": 0.0}, **PLUGGED_IN)
    assert engine.charger_action == "charge"
    assert result.states["charging_watts"] == MAX_WATT


def test_no_charging_mode_does_not_charge_after_the_restarts_gave_up() -> None:
    """The fail-safe after the restarts gave up charges whatever the plan says, but not with every rule turned off."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"typical_daily_distance": 0.0}, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine._charger_restart_gave_up = True
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "stop"
    assert _charger_amps(result) == [0, 0, 0]


def test_unplugged_stops() -> None:
    engine, result = run(3, settings={"charging_method": "weekly"})
    assert engine.charger_action == "stop"
    assert result.states["charger_phase_1_amps"] == 0


@pytest.mark.parametrize(
    ("status", "location"),
    [("disconnected", "home"), ("awaiting_start", "not_home"), ("unavailable", "home")],
    ids=["charger unplugged", "own car away", "charger status unavailable"],
)
def test_planned_solar_hour_when_not_ready_stops(monkeypatch: pytest.MonkeyPatch, status: str, location: str) -> None:
    """A solar surplus in a planned charge hour sets the amps to max before the branches are chosen: whatever makes the
    car not ready (the plan's not-ready branch), the action must still be stop at 0 A, like the rule says."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    hour = now.replace(minute=0)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"charging_method": "weekly"}, status=status)
    snap.states["device_tracker.ev"] = location
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.charge_hours = {hour: {"Price": 1.0, "Cost": 1.0, "kWh": 3.0, "battery_level": 10.0, "ChargingAmps": 16}}
    patches = {
        "cheap_grid_charge_hours": lambda *args, **kwargs: None,
        "max_local_energy_available_remaining_period": lambda: (5000.0, 5000.0),
        "current_hour_in_charge_hours": lambda: hour,
    }
    for name, func in patches.items():
        monkeypatch.setattr(engine, name, func)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "stop"
    assert _charger_amps(result) == [0, 0, 0]
    assert min(_circuit_amps(result)) > 0, "the plan's stop leaves the circuit open"


@pytest.mark.parametrize("hour", [3, 12, 18])
def test_fill_up_only_charges_in_planned_hours(hour: int) -> None:
    engine, result = run(hour, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    hours = charge_hours(engine)
    assert hours, "fill up from 40 % should plan charging hours"
    assert not [ts for ts in hours if ts.hour in EXPENSIVE_HOURS]
    in_plan = any(ts.date() == DAY and ts.hour == hour for ts in hours)
    assert (engine.charger_action == "charge") is in_plan


def test_fill_up_plans_the_cheapest_night() -> None:
    """Tomorrow's night (base 0.8) is cheaper than the rest of tonight (base 1.0)."""
    engine, _ = run(3, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    first = charge_hours(engine)[0]
    assert first.date() == DAY + datetime.timedelta(days=1)
    assert first.hour < 7


def test_low_battery_charges_unless_expensive() -> None:
    settings = {"charging_method": "weekly", "forced_charging_daily_battery_level": True}
    engine, result = run(12, level=10, settings=settings, **PLUGGED_IN)
    assert engine.charger_action == "charge"
    assert result.states["charging_limit"] == pytest.approx(90.0)

    engine, _ = run(18, level=10, settings=settings, **PLUGGED_IN)
    assert engine.charger_action == "stop"


def test_charging_without_rule_asks_for_stop_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The car/charger starts by itself when plugged in while the action already is stop.

    The action doesn't change, so the charger automation would never run: each forced stop
    counts stop_request up, which changes the decision the blueprint triggers on.
    """
    from custom_components.cable_juice_planner.engine.history.history import History
    from custom_components.cable_juice_planner.sensor import charger_decision

    monkeypatch.setattr(History, "get_average_value", lambda self, *args, **kwargs: 3000.0)
    kwargs = {"level": 80, "settings": {"charging_method": "weekly"}, "status": "charging", "port": "on", "power": 3000}
    engine, result = run(18, **kwargs)
    assert engine.charger_action == "stop"
    now = datetime.datetime.combine(DAY, datetime.time(18, 35))
    requests = [result.attributes["charger_action"]["stop_request"]]
    for _ in range(3):
        result = engine.run_job(snapshot(now, **kwargs), engine.charge_if_needed, True)
        assert result.error is None, result.error
        requests.append(result.attributes["charger_action"]["stop_request"])

    assert engine.charger_action == "stop"
    # first only counted (startup + the first plan), then a forced stop on every run while it charges
    assert requests == [0, 1, 2, 3]
    attributes = result.attributes["charger_action"]
    assert charger_decision("stop", attributes).endswith(", stop request 3")

    # not charging any more: nothing more is asked for
    kwargs = {**kwargs, "status": "awaiting_start", "power": 0}
    monkeypatch.setattr(History, "get_average_value", lambda self, *args, **kwargs: 0.0)
    result = engine.run_job(snapshot(now, **kwargs), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_stop_request == 3


def _no_rule_engine(monkeypatch: pytest.MonkeyPatch, start: datetime.datetime) -> tuple[CJPEngine, dict]:
    """An engine whose charger gives 3000 W (now and on average)."""
    from custom_components.cable_juice_planner.engine.history.history import History

    monkeypatch.setattr(History, "get_average_value", lambda self, *args, **kwargs: 3000.0)
    kwargs = {"level": 80, "status": "charging", "port": "on", "power": 3000, "settings": {"typical_daily_distance": 0.0}}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(start, **kwargs), engine.startup, {}).error is None
    return engine, kwargs


def _check_no_rule(engine: CJPEngine, at: datetime.datetime, kwargs: dict) -> bool:
    result = engine.run_job(snapshot(at, **kwargs), engine.charging_without_rule)
    assert result.error is None, result.error
    return result.value


def test_charging_with_every_rule_off_says_that_no_rules_are_active(monkeypatch: pytest.MonkeyPatch) -> None:
    """A car that starts by itself with every rule off: the alarm stays (stop again, its own rule text), and the rule
    sensor also says that no charging rules are active, before the alarm and with it."""
    start = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine, kwargs = _no_rule_engine(monkeypatch, start)
    no_rules = "⛔" + TEXTS["ui.charge_if_needed.no_charging_rules"]
    rules = []
    for cron in range(7):
        result = engine.run_job(snapshot(start + datetime.timedelta(minutes=5 * cron), **kwargs), engine.charge_if_needed, True)
        assert result.error is None, result.error
        assert engine.charger_action == "stop"
        rules.append(engine.last_charging_rule_text)
    assert rules[0].startswith(no_rules)
    alarm, reason = rules[-1].split("\n")
    assert alarm == f"{emoji_parse({'no_rule': True})}{TEXTS['ui.charging_without_rule.charging_no_rule'].format(watt=3000)}"
    assert reason == no_rules
    assert engine.charger_stop_request > 0


@pytest.mark.parametrize("minute", [0, 2, 4])
def test_charging_without_rule_is_seen_at_the_start_of_the_hour(monkeypatch: pytest.MonkeyPatch, minute: int) -> None:
    """No blind minutes after the hour: the car that started by itself is counted at once."""
    start = datetime.datetime.combine(DAY, datetime.time(12, minute))
    engine, kwargs = _no_rule_engine(monkeypatch, start)
    engine.charging_no_rule_count = 0
    assert _check_no_rule(engine, start, kwargs) is False
    assert engine.charging_no_rule_count == 1


def test_charging_just_after_a_stop_is_not_without_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """A planned hour ended: the charger still gives power until the stop has reached it."""
    stopped = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, kwargs = _no_rule_engine(monkeypatch, stopped - datetime.timedelta(hours=1))
    engine.run_job(snapshot(stopped - datetime.timedelta(hours=1), **kwargs), engine.start_charging)
    engine.run_job(snapshot(stopped, **kwargs), engine.stop_charging)
    assert engine.charger_stopped_at == stopped
    engine.charging_no_rule_count = 0

    # within the average's window (5 min): not counted
    for minutes in (0, 2, 4):
        assert _check_no_rule(engine, stopped + datetime.timedelta(minutes=minutes), kwargs) is False
    assert engine.charging_no_rule_count == 0

    # still charging after the window: it is
    assert _check_no_rule(engine, stopped + datetime.timedelta(minutes=5), kwargs) is False
    assert engine.charging_no_rule_count == 1

    # a stop that was already stop doesn't start a new window
    engine.run_job(snapshot(stopped + datetime.timedelta(minutes=6), **kwargs), engine.stop_charging)
    assert engine.charger_stopped_at == stopped


def test_stop_before_the_clock_went_back_does_not_hide_charging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local time: after the clock went back an hour, a stop at 02:58 lies "in the future"."""
    stopped = datetime.datetime.combine(DAY, datetime.time(2, 58))
    engine, kwargs = _no_rule_engine(monkeypatch, stopped)
    engine.charger_action = "charge"
    engine.run_job(snapshot(stopped, **kwargs), engine.stop_charging)
    engine.charging_no_rule_count = 0
    assert _check_no_rule(engine, datetime.datetime.combine(DAY, datetime.time(2, 10)), kwargs) is False
    assert engine.charging_no_rule_count == 1


def test_a_charging_without_rule_is_noted_once_per_run_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The alarm runs on every cron of one run of charging without a rule: the health checks count the run once."""
    start = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, kwargs = _no_rule_engine(monkeypatch, start)
    engine.charging_no_rule_count = 0
    noted: list[str] = []

    def crons(first: int, count: int, **power) -> None:
        for step in range(count):
            at = start + datetime.timedelta(minutes=first + 5 * step)
            result = engine.run_job(snapshot(at, **{**kwargs, **power}), engine.charging_without_rule)
            assert result.error is None, result.error
            noted.extend(result.charger_problems)

    crons(0, 8)  # the alarm from the fifth cron on, every cron after it too
    assert engine.charging_no_rule_count == 4 and noted == ["no_rule"]

    crons(40, 2, power=0)  # the charger stops using power: the run is over
    assert engine.charging_no_rule_count == 0
    crons(50, 8)  # a new run is one event again
    assert noted == ["no_rule", "no_rule"]


def test_a_charger_problem_is_not_noted_during_a_test_or_the_hour_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine, kwargs = _no_rule_engine(monkeypatch, now)

    def problems() -> list[str]:
        return engine.run_job(snapshot(now, **kwargs), lambda: engine._note_charger_problem("gave_up")).charger_problems

    assert problems() == ["gave_up"]
    engine._charger_test_released_at = now - datetime.timedelta(minutes=59)
    assert problems() == [], "the charger may still charge from the test"
    engine._charger_test_released_at = now - datetime.timedelta(minutes=60)
    assert problems() == ["gave_up"]
    engine._charger_hold = {"entity_id": "sensor.charger_action"}
    assert problems() == [], "a test holds the charger"
    engine._charger_hold = None
    engine._note_charger_problem("gave_up")  # outside a job there is nothing to publish to: no error
    assert engine.run_job(snapshot(now, **kwargs), engine.stop_charging).charger_problems == []


def test_charger_decision_without_stop_request_is_unchanged() -> None:
    from custom_components.cable_juice_planner.sensor import charger_decision

    attributes = {"mode": "normal", "charger_enabled": True, "phase_1_amps": 0, "charging_limit": 80, "stop_request": 0}
    assert charger_decision("stop", attributes) == "stop, enabled, mode normal, 0/0/0 A, circuit 0/0/0 A, limit 80 %"


def test_manual_charging() -> None:
    engine, result = run(12, settings={"allow_manual_charging_now": True}, **PLUGGED_IN)
    assert engine.charger_action == "charge"
    assert result.states["charging_watts"] == MAX_WATT


@pytest.mark.parametrize("switch", ["allow_manual_charging_now", "allow_manual_charging_solar"])
def test_manual_charging_with_the_charger_unplugged_does_not_charge(switch: str) -> None:
    """The switch can be on with nothing plugged into the charger (turned on before the plug-in). The action must be stop
    then: a charge that never starts made the charger automation restart the charger and send its "not charging" notice."""
    engine, result = run(12, settings={switch: True}, status="disconnected")
    assert engine.charger_action == "stop"
    assert _charger_amps(result) == [0, 0, 0]
    assert min(_circuit_amps(result)) > 0, "the plan's stop leaves the circuit open"
    assert result.states["current_charging_rule"] == TEXTS["ui.ready_to_charge.cable_disconnected"]


def test_manual_charging_with_the_charger_unplugged_ignores_a_planned_solar_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """A solar surplus in a planned charge hour sets the amps to max before the branches are chosen: with nothing plugged
    in, the unplugged branch must still publish stop at 0 A."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    hour = now.replace(minute=0)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"allow_manual_charging_now": True}, status="disconnected")
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.charge_hours = {hour: {"Price": 1.0, "Cost": 1.0, "kWh": 3.0, "battery_level": 10.0, "ChargingAmps": 16}}
    patches = {
        "cheap_grid_charge_hours": lambda *args, **kwargs: None,
        "max_local_energy_available_remaining_period": lambda: (5000.0, 5000.0),
        "current_hour_in_charge_hours": lambda: hour,
    }
    for name, func in patches.items():
        monkeypatch.setattr(engine, name, func)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "stop"
    assert [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)] == [0, 0, 0]


@pytest.mark.parametrize(
    ("location", "port"),
    [("not_home", "on"), ("home", "off"), ("not_home", "off")],
    ids=["own car away", "own car home, port closed", "own car away, port closed"],
)
def test_manual_charging_for_a_guest_whatever_the_own_car_does(location: str, port: str) -> None:
    """Manual charging is also for a guest's car: it only needs something plugged into the charger (its status), not the
    own car at home with its port open."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, settings={"allow_manual_charging_now": True}, status="awaiting_start", port=port)
    snap.states["device_tracker.ev"] = location
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "charge"
    assert result.states["charging_watts"] == MAX_WATT


def test_unplugging_the_charger_turns_the_manual_charging_off() -> None:
    """Manual charging ends with the connection, also a guest's: the switches go off when the charger is unplugged, and
    the forced charging switch is left to the plug-in."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    settings = {"allow_manual_charging_now": True, "allow_manual_charging_solar": True, "forced_charging_daily_battery_level": True}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now, settings=dict(settings), **PLUGGED_IN), engine.startup, {}).error is None
    result = engine.run_job(snapshot(now, settings=dict(settings), status="disconnected"), engine.charger_status_changed, "disconnected", "awaiting_start")
    assert result.error is None, result.error
    assert result.settings["allow_manual_charging_now"] is False
    assert result.settings["allow_manual_charging_solar"] is False
    assert "forced_charging_daily_battery_level" not in result.settings


@pytest.mark.parametrize("plan_first", [False, True], ids=["status event first", "a plan saw the plug-in first"])
def test_plugging_in_keeps_the_manual_charging_turned_on_before_it(plan_first: bool) -> None:
    """A switch turned on while nothing is plugged in (a guest is on the way) stays on at the plug-in, and charges then;
    the forced charging is still turned off at the plug-in."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    settings = {"allow_manual_charging_now": True, "forced_charging_daily_battery_level": True}
    snap = snapshot(now, settings=settings, **PLUGGED_IN)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    # started unplugged, or with a plan that saw the new status before the status event came
    before = PLUGGED_IN if plan_first else {"status": "disconnected"}
    assert engine.run_job(snapshot(now, settings=dict(settings), **before), engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charger_status_changed, "awaiting_start", "disconnected")
    assert result.error is None, result.error
    assert "allow_manual_charging_now" not in result.settings
    assert result.settings["forced_charging_daily_battery_level"] is False
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "charge"


def _plugged_in_engine(action: str = "stop") -> tuple[CJPEngine, datetime.datetime]:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now, status="disconnected"), engine.startup, {}).error is None
    engine.charger_action = action
    return engine, now


@pytest.mark.parametrize("value", ["awaiting_start", "charging", "completed"])
def test_plugging_in_asks_for_the_stop_again_while_the_plan_says_stop(value: str) -> None:
    """Easee resets the charger's own limit at the plug-in, so the car may charge although the action is stop. The action
    does not change, so the charger automation would not run: stop_request counts up, which the decision shows."""
    from custom_components.cable_juice_planner.sensor import charger_decision

    engine, now = _plugged_in_engine()
    assert engine.charger_stop_request == 0
    result = engine.run_job(snapshot(now, status=value, port="on"), engine.charger_status_changed, value, "disconnected")
    assert result.error is None, result.error
    assert result.value == "wait"
    assert engine.charger_action == "stop" and engine.charger_stop_request == 1
    attributes = result.attributes["charger_action"]
    assert attributes["stop_request"] == 1
    assert charger_decision("stop", attributes).endswith(", stop request 1")
    # another plug-in asks again
    result = engine.run_job(snapshot(now, status="disconnected"), engine.charger_status_changed, "disconnected", value)
    assert engine.charger_stop_request == 1  # the unplug asks for nothing
    result = engine.run_job(snapshot(now, status=value, port="on"), engine.charger_status_changed, value, "disconnected")
    assert engine.charger_stop_request == 2


def test_plugging_in_does_not_ask_for_a_stop_when_the_plan_charges() -> None:
    engine, now = _plugged_in_engine("charge")
    result = engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", "disconnected")
    assert result.error is None, result.error
    assert engine.charger_action == "charge" and engine.charger_stop_request == 0


@pytest.mark.parametrize(("value", "old"), [("completed", "charging"), ("charging", "awaiting_start"), ("disconnected", "awaiting_start")])
def test_only_a_plug_in_asks_for_the_stop_again(value: str, old: str) -> None:
    """Done, charging started and an unplug are no plug-in: the stop is not asked for (charging without a rule has its own)."""
    engine, now = _plugged_in_engine()
    result = engine.run_job(snapshot(now, status=value, port="on"), engine.charger_status_changed, value, old)
    assert result.error is None, result.error
    assert engine.charger_stop_request == 0


@pytest.mark.parametrize("old", ["unavailable", "unknown"])
def test_a_status_coming_back_from_unavailable_is_no_plug_in(old: str) -> None:
    """A charger integration that reloads (or a restart of Home Assistant) is no plug-in: nothing is asked for."""
    engine, now = _plugged_in_engine()
    result = engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", old)
    assert result.error is None, result.error
    assert result.value is None and engine.charger_stop_request == 0


def test_a_charger_the_restart_disabled_coming_back_is_no_plug_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """off/disconnected while the restart has the charger disabled is not an unplug, and the way back is no plug-in."""
    engine, now = _plugged_in_engine()
    monkeypatch.setattr(engine, "_charger_restart_disabling", lambda: True)
    result = engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", "off")
    assert result.error is None, result.error
    assert result.value is None and engine.charger_stop_request == 0


def test_plugging_in_does_not_ask_for_a_stop_while_the_charger_test_holds_the_charger() -> None:
    """The test decides what is published until it ends."""
    engine, now = _plugged_in_engine()
    held = engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_test_hold, "charge", 10, 3, 600)
    assert held.error is None, held.error
    engine.run_job(snapshot(now, **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", "disconnected")
    assert engine.charger_stop_request == 0


def test_a_plug_in_with_a_plan_that_charges_now_stops_and_then_charges() -> None:
    """The stop asked for at the plug-in is followed by the plan's own charge in the same minute."""
    engine, now = _plugged_in_engine()
    settings = {"allow_manual_charging_now": True}
    engine.run_job(snapshot(now, settings=dict(settings), **PLUGGED_IN), engine.charger_status_changed, "awaiting_start", "disconnected")
    assert engine.charger_stop_request == 1
    result = engine.run_job(snapshot(now, settings=dict(settings), **PLUGGED_IN), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "charge"


MANUAL_BOTH = {"allow_manual_charging_now": True, "allow_manual_charging_solar": True}


def _started(runtime: dict | None = None, **kwargs) -> tuple[CJPEngine, object, object]:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, **kwargs)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snap, engine.startup, {"runtime": runtime} if runtime is not None else {})
    assert result.error is None, result.error
    return engine, snap, result


def test_an_unplug_not_seen_before_a_restart_turns_the_manual_charging_off() -> None:
    """Plugged in before the restart, unplugged after it: no status event says so, the first plan must see it."""
    _, _, result = _started(runtime={"charger_plugged": True}, settings=dict(MANUAL_BOTH), status="disconnected")
    assert result.settings["allow_manual_charging_now"] is False
    assert result.settings["allow_manual_charging_solar"] is False


@pytest.mark.parametrize("hole", ["unavailable", "unknown"])
def test_an_unplug_across_an_unknown_status_turns_the_manual_charging_off(hole: str) -> None:
    """The charger's integration reloads while the car leaves: charging -> unavailable -> disconnected."""
    engine, _, _ = _started(settings=dict(MANUAL_BOTH), status="charging", port="on")
    now = datetime.datetime.combine(DAY, datetime.time(12, 35))
    for value, old in ((hole, "charging"), ("disconnected", hole)):
        result = engine.run_job(snapshot(now, settings=dict(MANUAL_BOTH), status=value), engine.charger_status_changed, value, old)
        assert result.error is None, result.error
    assert result.settings["allow_manual_charging_now"] is False
    assert result.settings["allow_manual_charging_solar"] is False


@pytest.mark.parametrize(("value", "old"), [("off", "disconnected"), ("disconnected", None), ("disconnected", "unavailable")])
def test_manual_charging_stays_on_while_nothing_was_plugged_in(value: str, old: str | None) -> None:
    """Turned on for a guest on the way: a change between two not-ready states (or from no state) is no unplug."""
    engine, snap, started = _started(runtime={"charger_plugged": False}, settings=dict(MANUAL_BOTH), status=value)
    result = engine.run_job(snap, engine.charger_status_changed, value, old)
    assert result.error is None, result.error
    for outcome in (started, result):
        assert "allow_manual_charging_now" not in outcome.settings
        assert "allow_manual_charging_solar" not in outcome.settings


def test_a_charger_the_restart_disabled_does_not_turn_the_manual_charging_off(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _, _ = _started(settings=dict(MANUAL_BOTH), status="awaiting_start", port="on")
    monkeypatch.setattr(engine, "_charger_restart_disabling", lambda: True)
    now = datetime.datetime.combine(DAY, datetime.time(12, 35))
    result = engine.run_job(snapshot(now, settings=dict(MANUAL_BOTH), status="disconnected"), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert "allow_manual_charging_now" not in result.settings


@pytest.mark.parametrize(("stored", "restored"), [(True, True), (False, False), ("yes", None), (1, None), (None, None)])
def test_the_plugged_state_survives_a_restart(stored, restored) -> None:
    # an unknown status: the first plan learns nothing, so what was restored is what is kept
    engine, _, _ = _started(runtime={"charger_plugged": stored}, status="unavailable")
    assert engine._runtime_state()["charger_plugged"] is restored


@pytest.mark.parametrize("status", ["unavailable", "unknown"])
def test_manual_charging_keeps_charging_while_the_charger_status_is_not_known(status: str) -> None:
    """Without any known status (no history) manual charging goes on: only a status that says unplugged stops it."""
    engine, result = run(12, settings={"allow_manual_charging_now": True}, status=status)
    assert engine.charger_action == "charge"
    assert result.states["charging_watts"] == MAX_WATT


@pytest.mark.parametrize(("last_known", "action"), [("awaiting_start", "charge"), ("charging", "charge"), ("disconnected", "stop")])
def test_manual_charging_follows_the_last_known_status_while_unavailable(last_known: str, action: str) -> None:
    """The status entity drops out for seconds when the charger's integration reloads: a charge for a guest goes on, and
    an unplugged charger does not start one (the charger automation would restart a charge that never starts)."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, settings={"allow_manual_charging_now": True}, status="unavailable")
    snap.buffers = {"sensor.charger_status": [(now.replace(tzinfo=TZ).timestamp() - 60, last_known)]}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == action
    assert "allow_manual_charging_now" not in result.settings, "only a known status turns the switch off"


def test_workday_departure_plans_before_departure() -> None:
    """Workplan: Friday 07:00 departure with 150 km needs charging before Friday morning."""
    settings = {
        "workplan_charging": True,
        "workday_friday": True,
        "workday_distance_needed_friday": 150.0,
    }
    engine, result = run(12, level=20, settings=settings, **PLUGGED_IN)
    friday_morning = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(7))
    assert [ts for ts in charge_hours(engine) if ts < friday_morning]
    # the dashboard chart: the 150 km on Friday, each planned charging with its end
    plan = result.attributes["current_charging_rule"]
    friday = [d for d in plan["distance_forecast"] if d["time"].startswith(str(DAY + datetime.timedelta(days=1)))]
    assert [d["km"] for d in friday] == [150]
    assert all(p["end"] > p["time"] for p in plan["charge_plan"])
    # BattMind reads the cost of each planned hour (its "Elbiler i perioden" table)
    assert sum(p["cost"] for p in plan["charge_plan"]) == pytest.approx(engine.charge_hours["total_cost"], abs=0.05)


def _forecast(result) -> dict[datetime.datetime, float]:
    flow = result.attributes["current_charging_rule"]["battery_forecast"]
    return {datetime.datetime.fromisoformat(p["time"]): p["battery_level"] for p in flow}


def _assert_drive_halves(flow: dict, goto: datetime.datetime, homecoming: datetime.datetime, used: float) -> None:
    """Half the driving on the way out, the level stays while away, the other half on the way home."""
    half_hour = datetime.timedelta(minutes=30)
    assert flow[goto] - flow[goto + half_hour] == pytest.approx(used / 2, abs=0.2)
    assert flow[homecoming - half_hour] == pytest.approx(flow[goto + half_hour], abs=0.1)
    assert flow[homecoming - half_hour] - flow[homecoming] == pytest.approx(used / 2, abs=0.2)


def test_battery_forecast_follows_the_plan_hour_by_hour() -> None:
    """The chart: a point every hour, charging up before the departure and the driving split in two."""
    settings = {
        "workplan_charging": True,
        "workday_friday": True,
        "workday_distance_needed_friday": 150.0,
    }
    engine, result = run(12, level=20, settings=settings, **PLUGGED_IN)
    flow = _forecast(result)
    times = sorted(flow)
    assert times[0] == datetime.datetime.combine(DAY, datetime.time(12, 30))
    assert flow[times[0]] == 20.0
    assert all(later - earlier <= datetime.timedelta(hours=1) for earlier, later in zip(times, times[1:]))
    friday = engine.charging_plan[1]
    # charged up to the planner's level before work, then the 150 km half out and half home
    assert flow[friday["work_goto"]] == pytest.approx(friday["battery_level_before_work_sum"], abs=0.5)
    _assert_drive_halves(flow, friday["work_goto"], friday["work_homecoming"], friday["work_battery_level_needed"])
    plan = result.attributes["current_charging_rule"]
    # the bars start and end at the plan's times: a point at each charging start/end and drive
    for entry in plan["charge_plan"] + plan["distance_forecast"]:
        for key in ("time", "end"):
            time = datetime.datetime.fromisoformat(entry[key])
            assert time < times[0] or time in flow
    # the work day's drive, and the typical daily distance on every day without work (today only what is left of it)
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    expected = []
    for day in range(8):
        plan_day = engine.charging_plan[day]
        if plan_day["workday"]:
            expected.append((plan_day["work_goto"].isoformat(), plan_day["work_homecoming"].isoformat()))
        else:
            expected.append((max(plan_day["start_of_day"].replace(hour=6), now).isoformat(), plan_day["end_of_day"].isoformat()))
    assert [(d["time"], d["end"]) for d in plan["distance_forecast"]] == expected


TRIP_GOTO = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(9))
TRIP_HOMECOMING = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(18))


@pytest.mark.parametrize("trip", [{"trip_range_needed": 300.0}, {"trip_charge_procent": 80.0}])
def test_battery_forecast_shows_charging_for_a_trip_tomorrow(trip: dict) -> None:
    settings = {"trip_date_time": TRIP_GOTO, "trip_homecoming_date_time": TRIP_HOMECOMING, **trip}
    engine, result = run(12, level=30, settings=settings, **PLUGGED_IN)
    flow = _forecast(result)
    plan_day = engine.charging_plan[1]
    assert plan_day["trip"]
    used = plan_day["trip_battery_level_needed"] + plan_day["trip_battery_level_above_max"] - engine.get_min_trip_battery_level()
    assert used > 0.0
    # charged up to the trip before leaving, not only at the end of the day
    # (not exactly: a day without work after the trip can have its charge planned in a cheaper night before it)
    assert flow[TRIP_GOTO] >= min(plan_day["trip_battery_level_needed"] + plan_day["trip_battery_level_above_max"], 100.0) - 1.0
    assert flow[TRIP_GOTO] > 30.0
    _assert_drive_halves(flow, TRIP_GOTO, TRIP_HOMECOMING, used)
    # the bar: the trip's distance, also for a trip set as a battery level
    km = trip.get("trip_range_needed") or round(engine.calc_battery_level_to_distance(used), 0)
    # the trip, and the typical daily distance on the days without work or trip (today only what is left of it)
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    expected = []
    for day in range(8):
        day_plan = engine.charging_plan[day]
        if day_plan["trip"]:
            expected.append({"time": TRIP_GOTO.isoformat(), "end": TRIP_HOMECOMING.isoformat(), "km": km})
        else:
            driving = day_plan["start_of_day"].replace(hour=6)
            part = 1.0 if now < driving else (day_plan["end_of_day"] - now) / (day_plan["end_of_day"] - day_plan["start_of_day"])  # (after noon)
            expected.append({"time": max(driving, now).isoformat(), "end": day_plan["end_of_day"].isoformat(), "km": round(50.0 * part, 0), "spread": True})
    assert result.attributes["current_charging_rule"]["distance_forecast"] == expected


@pytest.mark.parametrize("method", const.PLANNING_METHODS)
@pytest.mark.parametrize("trip_day", [1, 3])
def test_planned_driving_shows_every_active_rule(method: str, trip_day: int) -> None:
    """Every active rule, added up on the same day: the typical daily distance over each day without work or trip (today only
    the part that is left), the work plan and the trip (on a day off or a workday). Every charging method, with the work plan."""
    trip_goto = TRIP_GOTO + datetime.timedelta(days=trip_day - 1)
    trip_homecoming = TRIP_HOMECOMING + datetime.timedelta(days=trip_day - 1)
    settings = {
        "trip_date_time": trip_goto, "trip_homecoming_date_time": trip_homecoming, "trip_range_needed": 300.0,
        "typical_daily_distance": 40.0, "charging_method": method,
        "workplan_charging": True, "workday_saturday": True, "workday_distance_needed_saturday": 100.0,
        "workday_sunday": True, "workday_distance_needed_sunday": 60.0,
    }
    engine, result = run(12, level=30, settings=settings, **PLUGGED_IN)
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    today = engine.charging_plan[0]
    part = (today["end_of_day"] - now) / (today["end_of_day"] - today["start_of_day"])
    expected = []
    for day in range(8):  # Thursday to Thursday, Saturday and Sunday are workdays
        plan_day = engine.charging_plan[day]
        if not plan_day["workday"] and not plan_day["trip"]:  # (a work day and a trip's day are driven by their own distance)
            expected.append({"time": max(plan_day["start_of_day"].replace(hour=6), now).isoformat(), "end": plan_day["end_of_day"].isoformat(), "km": round(40.0 * (part if day == 0 else 1.0), 0), "spread": True})
        if day in (2, 3):
            expected.append({"time": plan_day["work_goto"].isoformat(), "end": plan_day["work_homecoming"].isoformat(), "km": 100.0 if day == 2 else 60.0})
        if day == trip_day:
            expected.append({"time": trip_goto.isoformat(), "end": trip_homecoming.isoformat(), "km": 300.0})
    assert result.attributes["current_charging_rule"]["distance_forecast"] == expected
    # the battery level drives today's part before tonight's charging
    flow = _forecast(result)
    assert flow[engine.charging_plan[1]["start_of_day"]] == pytest.approx(30.0 - engine.calc_distance_to_battery_level(40.0) * part, abs=0.1)


@pytest.mark.parametrize("hour", [6, 12])
def test_battery_forecast_away_on_a_workday_only_drives_home(hour: int) -> None:
    """Away from home: the way out is already in the battery level, the rest comes on the way home."""
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    settings = {"workplan_charging": True, "workday_thursday": True, "workday_distance_needed_thursday": 100.0}
    snap = snapshot(now, level=60, settings=settings)
    snap.states["device_tracker.ev"] = "not_home"
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None
    flow = _forecast(result)
    today = engine.charging_plan[0]
    homecoming = today["work_homecoming"]
    assert flow[homecoming - datetime.timedelta(minutes=30)] == 60.0
    assert flow[homecoming] == pytest.approx(60.0 - today["work_battery_level_needed"], abs=0.1)


def test_site_live_capacity_limits_amps() -> None:
    """Load balancing: only 10 A per phase left on the grid connection."""
    site = {"live": [10.0, 10.0, 10.0], "hour_capacity": {}, "urgent_hours": 12.0}
    engine, result = run(12, settings={"allow_manual_charging_now": True}, site=site, **PLUGGED_IN)
    assert engine.charger_action == "charge"
    assert [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)] == [10, 10, 10]
    assert result.site["request"] == [10, 10, 10]
    # what the plan asked for before the site's limit (BattMind keeps it free for a car ahead of the home battery)
    assert result.site["wish"] == [16, 16, 16]


def test_site_without_capacity_waits() -> None:
    site = {"live": [0.0, 0.0, 0.0], "hour_capacity": {}, "urgent_hours": 12.0}
    engine, result = run(12, settings={"allow_manual_charging_now": True}, site=site, **PLUGGED_IN)
    assert [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)] == [0, 0, 0]
    # stopped by the site, not by the plan: it still wants its current (BattMind keeps it free with cars first)
    assert engine.charger_action == "stop" and result.site["request"] == [0, 0, 0]
    assert result.site["wish"] == [16, 16, 16]


def test_a_plan_that_does_not_charge_wishes_nothing() -> None:
    site = {"live": [16.0, 16.0, 16.0], "hour_capacity": {}, "urgent_hours": 12.0}
    engine, result = run(12, level=60, settings={"charging_method": "weekly"}, site=site, **PLUGGED_IN)
    assert engine.charger_action == "stop" and result.site["wish"] == [0, 0, 0]


def test_site_urgent_when_under_daily_minimum() -> None:
    site = {"live": [16.0, 16.0, 16.0], "hour_capacity": {}, "urgent_hours": 12.0}
    _, result = run(12, level=10, settings={"charging_method": "weekly"}, site=site, **PLUGGED_IN)
    assert result.site["urgent"] is True
    _, result = run(12, level=60, settings={"charging_method": "weekly"}, site=site, **PLUGGED_IN)
    assert result.site["urgent"] is False


def test_hour_end_records_power_values_without_solar() -> None:
    """ev.py only recorded them with solar + Solcast; now the house consumption entity is enough."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 59))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {}).error is None
    hour_end = snapshot(now)
    # the house used 650 W the whole last two hours (recorder buffer: timestamp, state)
    two_hours_ago = (now - datetime.timedelta(hours=2)).replace(tzinfo=TZ).timestamp()
    hour_end.buffers = {"sensor.consumption": [(two_hours_ago, "650")]}
    result = engine.run_job(hour_end, engine.hour_end)
    assert result.error is None, result.error
    assert "power_values" in result.db_saves
    hour = decode(result.db_saves["power_values"])[12]
    assert hour["power_consumption"][0] == [now, 650.0]
    assert hour["solar_production"][0][1] == 0.0


def test_hour_end_does_not_subtract_battery_charging_twice() -> None:
    """The consumption sensor without battery charging: the charging is not taken off the house again."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 59))
    options = {**OPTIONS, "powerwall_watt_flow_entity_id": "sensor.battery_flow", "invert_powerwall_watt_flow_entity_id": True}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {}).error is None
    hour_end = snapshot(now)
    two_hours_ago = (now - datetime.timedelta(hours=2)).replace(tzinfo=TZ).timestamp()
    hour_end.buffers = {"sensor.consumption": [(two_hours_ago, "1000")], "sensor.battery_flow": [(two_hours_ago, "500")]}
    result = engine.run_job(hour_end, engine.hour_end)
    assert result.error is None, result.error
    hour = decode(result.db_saves["power_values"])[12]
    assert hour["powerwall_charging_consumption"][0][1] == 500.0
    assert hour["power_consumption_without_all_exclusion"][0][1] == hour["power_consumption_without_ignored_ev"][0][1]
    assert hour["power_consumption_without_all_exclusion"][0][1] > 0.0


def _home_battery_charging(
    monkeypatch: pytest.MonkeyPatch, hour: int, solar: float, charging: float = 7277.0, level_state: str | None = None
) -> tuple[str, float]:
    """The home battery charges `charging` W below the car's battery level limit, with `solar` W production and 600 W house.

    Its level is 63 %, or with `level_state` it is read from the level sensor in that state."""
    from custom_components.cable_juice_planner.engine.energy.power import POWER_VALUE_KEYS

    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    options = OPTIONS
    if level_state is not None:
        options = {**OPTIONS, "powerwall_watt_flow_entity_id": "sensor.home_battery_power", "powerwall_battery_level_entity_id": HOME_BATTERY_LEVEL}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {}).error is None
    house = 600.0
    values = dict.fromkeys(POWER_VALUE_KEYS, 0.0)
    values.update(
        power_consumption=house,
        power_consumption_without_ignored=house,
        power_consumption_without_ignored_ev=house,
        power_consumption_without_all_exclusion=house,
        powerwall_charging_consumption=charging,
        solar_production=solar,
    )
    patches = {
        "is_solar_configured": lambda: True,
        "is_powerwall_configured": lambda: True,
        "power_values": lambda **_: dict(values),
        "local_energy_available": lambda **_: max(solar - house, 0.0),
        "local_energy_prediction": lambda **_: {}.keys(),  # no hour where the battery is expected to charge from solar
        "get_powerwall_discharge_above_needed": lambda: False,
        "get_powerwall_battery_level": lambda: 63.0,
        "get_ev_charge_after_powerwall_battery_level": lambda: 90.0,
        "powerwall_max_charging_power": lambda **_: charging,
        "ready_to_charge": lambda: True,
        "current_hour_in_charge_hours": lambda: False,
    }
    snap = snapshot(now)
    if level_state is not None:
        del patches["get_powerwall_battery_level"]
        snap.states[HOME_BATTERY_LEVEL] = level_state
    for name, func in patches.items():
        monkeypatch.setattr(engine, name, func)
    result = engine.run_job(snap, engine.max_local_energy_available_remaining_period)
    assert result.error is None, result.error
    latest = engine.max_local_energy_available_history[max(engine.max_local_energy_available_history)]
    return engine.powerwall_charging_text, latest["5. powerwall_force_power"]


def test_home_battery_charging_without_solar_surplus_is_not_reported_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grid charging of the home battery (no solar surplus): nothing to give the car, so not "stopped"."""
    text, force_power = _home_battery_charging(monkeypatch, 0, solar=0.0)
    assert text == TEXTS["ui.max_local_energy_available_remaining_period.powerwall_charging"].format(powerwall_charging_consumption=7277)
    assert force_power == 0.0


def test_an_unknown_home_battery_level_is_not_reported_as_a_percentage(monkeypatch: pytest.MonkeyPatch) -> None:
    """"Home battery 0 % not charging" would state a level nobody measured: the 0 % fallback only steers the plan."""
    text, _ = _home_battery_charging(monkeypatch, 12, solar=3000.0, charging=0.0, level_state="63")
    assert text == TEXTS["ui.max_local_energy_available_remaining_period.powerwall_not_charging_but_should"].format(
        powerwall_battery_level=63.0, powerwall_reserved_battery_level=90.0
    )
    text, _ = _home_battery_charging(monkeypatch, 12, solar=3000.0, charging=0.0, level_state="unavailable")
    assert text == ""


def test_home_battery_charging_with_solar_surplus_is_reported_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Solar surplus that charges the home battery is moved to the car - at any time of day."""
    for hour in (12, 0):  # depends on the surplus, not on the clock
        text, force_power = _home_battery_charging(monkeypatch, hour, solar=3000.0)
        assert text == TEXTS["ui.max_local_energy_available_remaining_period.powerwall_force_stop"].format(powerwall_charging_consumption=7277)
        assert force_power == 2400.0  # min(solar surplus 3000 - 600, battery charging 7277)


def test_hour_end_without_consumption_entity_records_nothing() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 59))
    engine = CJPEngine(const.build_config({**OPTIONS, "power_consumption_entity_id": ""}), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {}).error is None
    result = engine.run_job(snapshot(now), engine.hour_end)
    assert result.error is None, result.error
    assert "power_values" not in result.db_saves


def test_existing_power_values_are_loaded_without_solar() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    stamp = now - datetime.timedelta(days=1)
    database = {"version": 1.0, 12: {"power_consumption": [[stamp, 900.0]]}}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {"power_values": database}).error is None
    assert engine.power_values_db[12]["power_consumption"] == [[stamp, 900.0]]


def test_startup_saves_every_database() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snapshot(now), engine.startup, {})
    assert set(result.db_saves) == set(const.DB_NAMES)
    assert decode(result.db_saves["runtime"])["charging_loss"] == OPTIONS["charging_loss"]


def test_startup_migrates_price_history_before_provider_is_available(caplog: pytest.LogCaptureFixture) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snapshot(now), engine.startup, {"kwh_avg_prices": {}})
    assert result.error is None, result.error
    assert "Can't append KWH avg prices" not in caplog.text


def _loss_job(engine: CJPEngine, hour: int, source: str, *args, level: float, kwh: float, status: str = "charging"):
    now = datetime.datetime.combine(DAY, datetime.time(hour, 0))
    snap = snapshot(now, level=level, status=status, port="on", settings={"calculate_charging_loss": True})
    snap.states["sensor.charger_kwh"] = str(kwh)
    result = engine.run_job(snap, engine.calculate_charging_loss, source, *args)
    assert result.error is None, result.error
    return result


def _loss_engine() -> CJPEngine:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {}).error is None
    return engine


@pytest.mark.parametrize("final_source", ["kwh_meter", "timeout"])
def test_charging_loss_measurement(final_source: str) -> None:
    """20% -> 80% of 75 kWh = 45 kWh in the car, 50 kWh from the charger: 11.1% loss."""
    engine = _loss_engine()
    _loss_job(engine, 1, "switch", True, level=20, kwh=100)
    assert _loss_job(engine, 6, "status", "completed", "charging", level=80, kwh=148, status="completed").value == "wait_for_meter"
    # the slow meter reports the rest later (or the coordinator's timeout reads it)
    args = ("150", "148") if final_source == "kwh_meter" else ()
    result = _loss_job(engine, 6, final_source, *args, level=80, kwh=150, status="completed")
    assert result.config_updates["charging_loss"] == pytest.approx(-0.1111, abs=1e-4)
    assert result.settings["calculate_charging_loss"] is False
    # the stored loss converts the car's 45 kWh back into the 50 kWh from the charger
    assert engine.percentage_to_kwh(60, include_charging_loss=True) == pytest.approx(50, abs=0.01)


def test_charging_loss_resumed_charging_keeps_measuring() -> None:
    engine = _loss_engine()
    _loss_job(engine, 1, "switch", True, level=20, kwh=100)
    _loss_job(engine, 5, "status", "completed", "charging", level=79, kwh=147, status="completed")
    _loss_job(engine, 5, "status", "charging", "completed", level=79, kwh=147)
    # a meter update while charging again does not finish the measurement
    assert "charging_loss" not in _loss_job(engine, 5, "kwh_meter", "148", "147", level=80, kwh=148).config_updates
    assert engine.charging_loss_car_begin_battery_level == 20


def test_charging_loss_needs_enough_charged() -> None:
    engine = _loss_engine()
    _loss_job(engine, 1, "switch", True, level=60, kwh=100)
    _loss_job(engine, 3, "status", "completed", "charging", level=80, kwh=117, status="completed")
    result = _loss_job(engine, 3, "timeout", level=80, kwh=117, status="completed")
    assert "charging_loss" not in result.config_updates
    assert result.settings["calculate_charging_loss"] is False
    assert engine.charging_loss_charger_begin_kwh == 0.0


def test_charging_loss_with_the_charger_unplugged_stops() -> None:
    """The measurement charges a car that is plugged in; with nothing plugged in the action must be stop."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"calculate_charging_loss": True}, status="disconnected")
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "stop"
    assert [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)] == [0, 0, 0]


def test_charging_loss_charges_to_the_car_limit() -> None:
    """A car limit above the recommended max is published, not the daily range level."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings={"calculate_charging_loss": True}, **PLUGGED_IN)
    snap.states["number.ev_charge_limit"] = "100"
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_action == "charge"
    assert result.states["charging_limit"] == 100


def test_cheap_grid_charging_alone_charges_to_the_cheap_levels() -> None:
    """Only "charge on cheap power": cheap hours up to the very/ultra cheap level, nothing else."""
    settings = {"cheap_grid_charging": True, "very_cheap_grid_charging_max_battery_level": 70.0, "ultra_cheap_grid_charging_max_battery_level": 80.0, "typical_daily_distance": 0.0}
    engine, result = run(12, settings=settings, **PLUGGED_IN)
    hours = charge_hours(engine)
    assert hours, "cheap hours should be planned from 40 %"
    assert not [ts for ts in hours if ts.hour in EXPENSIVE_HOURS]
    for ts in hours:
        hour = engine.charge_hours[ts]
        assert "under_min_avg_price" in hour or "half_min_avg_price" in hour, (ts, hour)
        assert "fill_up" not in hour
    # no hour is ultra cheap in the test prices: exactly up to the very cheap level, also
    # with the hours just after midnight (they once went uncounted and overcharged)
    assert 40 + engine.charge_hours["total_procent"] == pytest.approx(70, abs=0.5)
    assert not result.states["current_charging_rule"].startswith("⛔")


def test_cheap_rules_do_not_stick_to_later_hours() -> None:
    """The price rules of one hour used to leak into every later fill up hour."""
    engine, _ = run(3, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    prices = sorted(engine.get_grid_prices().values())[: engine.config["database"]["kwh_avg_prices_db_data_to_save"]]
    very_cheap = round(sum(prices) / len(prices), 3)
    for ts in charge_hours(engine):
        hour = engine.charge_hours[ts]
        assert ("under_min_avg_price" in hour or "half_min_avg_price" in hour) == (round(hour["Price"], 3) <= very_cheap), (ts, hour)


def _distance_engine(daily_km: dict[int, float], weeks: int = 4) -> CJPEngine:
    """An engine with odometer readings: daily_km per weekday (0 = monday) for <weeks> weeks up to DAY."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    odometer = 20000.0
    first = DAY - datetime.timedelta(weeks=weeks)
    for offset in range((DAY - first).days + 1):
        date = first + datetime.timedelta(days=offset)
        odometer += daily_km.get(date.weekday(), 0.0) if offset else 0.0
        engine.daily_odometer[date.isoformat()] = odometer
    return engine


def _distance_run(engine: CJPEngine, settings: dict | None = None):
    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)), settings=settings), engine.update_learned_distances)
    assert result.error is None, result.error
    return result


def test_learned_distance_is_only_suggested_by_default() -> None:
    engine = _distance_engine({0: 42, 1: 42, 2: 42, 3: 42, 4: 120, 5: 10, 6: 0})
    result = _distance_run(engine)
    assert result.attributes["workday_distance_needed_monday"]["learned_distance"] == 45
    assert result.attributes["workday_distance_needed_friday"]["learned_distance"] == 120
    assert result.attributes["workday_distance_needed_sunday"]["learned_distance"] == 0
    # 75th percentile of all days as the buffered typical day
    assert result.attributes["typical_daily_distance"]["learned_distance"] == 45
    assert not result.settings


def test_learned_distance_never_changes_the_numbers() -> None:
    engine = _distance_engine({0: 42, 1: 42, 2: 42, 3: 42, 4: 120, 5: 10, 6: 0})
    result = _distance_run(engine, {"learn_driving_distance": True})
    assert not result.settings
    assert engine.learned_distances["workday_distance_needed_friday"] == 120
    assert engine.learned_distances["typical_daily_distance"] == 45


def test_learned_distance_median_ignores_one_long_trip() -> None:
    engine = _distance_engine({0: 30})
    # one monday with a 400 km trip
    monday = min(date for date in engine.daily_odometer if datetime.date.fromisoformat(date).weekday() == 0 and date > (DAY - datetime.timedelta(weeks=4)).isoformat())
    for date in engine.daily_odometer:
        if date >= monday:
            engine.daily_odometer[date] += 370
    result = _distance_run(engine)
    assert result.attributes["workday_distance_needed_monday"]["learned_distance"] == 30


def test_learned_distance_needs_enough_days() -> None:
    engine = _distance_engine({0: 42}, weeks=1)
    result = _distance_run(engine, {"learn_driving_distance": True})
    assert result.attributes["workday_distance_needed_monday"]["learned_days"] == 1
    assert engine.learned_distances == {}


@pytest.mark.parametrize(("learn", "entered", "expected"), [(True, 50.0, 120), (True, 150.0, 150), (False, 50.0, 50)])
def test_plan_uses_the_higher_of_entered_and_learned_distance(learn: bool, entered: float, expected: float) -> None:
    """Regression: the chart showed the entered km with learning on; a higher entered day still counts."""
    settings = {"workplan_charging": True, "workday_friday": True, "workday_distance_needed_friday": entered}
    engine, _ = run(12, level=20, settings=settings, **PLUGGED_IN)
    engine.daily_odometer = _distance_engine({4: 120}).daily_odometer
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    assert engine.run_job(snapshot(now, level=20, settings=settings, **PLUGGED_IN), engine.update_learned_distances).error is None
    # turning the switch on recalculates the plan
    result = engine.run_job(snapshot(now, level=20, settings={**settings, "learn_driving_distance": learn}, **PLUGGED_IN), engine.recalculate)
    assert result.error is None, result.error
    assert "workday_distance_needed_friday" not in result.settings
    friday = [d for d in result.attributes["current_charging_rule"]["distance_forecast"] if d["time"].startswith(str(DAY + datetime.timedelta(days=1)))]
    assert [d["km"] for d in friday] == [expected]


def test_daily_odometer_is_recorded_at_the_end_of_the_day() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(23, 59))), engine.hour_end)
    assert result.error is None, result.error
    assert engine.daily_odometer == {DAY.isoformat(): 25000.0}
    assert "runtime" in result.db_saves


def test_distance_backfill_fills_only_the_missing_days() -> None:
    """Evenings CJP did not read itself come from the recorder; its own readings win, and today
    (a partial day), days older than the learning window and bad values are left out."""
    recorded = _distance_engine({0: 42, 1: 42, 2: 42, 3: 42, 4: 120, 5: 10, 6: 0}).daily_odometer
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    own_day = (DAY - datetime.timedelta(days=3)).isoformat()
    engine.daily_odometer = {own_day: recorded[own_day]}
    readings = {
        **recorded,
        own_day: recorded[own_day] + 999,  # the own reading wins
        DAY.isoformat(): recorded[DAY.isoformat()] - 10,  # today is left to hour_end
        (DAY - datetime.timedelta(weeks=9)).isoformat(): 1.0,  # older than the learning window
        (DAY - datetime.timedelta(weeks=5)).isoformat(): "unavailable",
        (DAY - datetime.timedelta(weeks=6)).isoformat(): float("nan"),
        "not a date": 1.0,
    }
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    result = engine.run_job(snapshot(now), engine.distance_backfill, readings)
    assert result.error is None, result.error
    assert engine.daily_odometer == {date: value for date, value in recorded.items() if date != DAY.isoformat()}
    assert "runtime" in result.db_saves
    # 28 evenings up to yesterday give 27 days
    assert result.attributes["typical_daily_distance"]["learned_days"] == 27
    assert result.attributes["workday_distance_needed_friday"]["learned_distance"] == 120

    # nothing new: nothing saved
    result = engine.run_job(snapshot(now), engine.distance_backfill, readings)
    assert result.error is None, result.error
    assert "runtime" not in result.db_saves


def test_fill_up_fills_to_max_in_the_cheapest_night_and_keeps_the_floor() -> None:
    """40 %: tonight only the floor would be needed, the cheap night tomorrow fills up to 90 %."""
    engine, _ = run(3, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    plan = engine.charging_plan
    tomorrow_night = [ts for ts in charge_hours(engine) if ts.date() == DAY + datetime.timedelta(days=1) and ts.hour < 7]
    assert tomorrow_night
    # day 1 reaches the max recommended level before its driving
    assert plan[1]["battery_level_at_midnight_sum"] + engine.charging_plan[1]["offday_battery_level_needed"] == pytest.approx(90, abs=0.5)
    # never below the daily minimum at midnight (the test has prices for 4 days)
    for day in range(4):
        assert plan[day]["battery_level_at_midnight_sum"] >= 30 - 0.5, day


def test_fill_up_follows_the_prices_not_the_clock() -> None:
    """Solar days: tomorrow's cheapest hours are at noon, not at night."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    snap = snapshot(now, settings={"charging_method": "weekly"}, **PLUGGED_IN)
    price = snap.attributes["sensor.price"]
    for row in price["raw_tomorrow"]:
        hour = datetime.datetime.fromisoformat(row["hour"]).hour
        row["price"] = round((0.3 if 10 <= hour <= 15 else 1.2) + hour / 100, 3)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    hours = charge_hours(engine)
    today = [ts for ts in hours if ts.date() == DAY]
    tomorrow = [ts for ts in hours if ts.date() == DAY + datetime.timedelta(days=1)]
    # today only the floor: 40 % does not cover today's 16.7 % driving + the 30 % minimum
    assert sum(engine.charge_hours[ts]["battery_level"] for ts in today) == pytest.approx(46.67 - 40, abs=0.5)
    # filling up waits for tomorrow's cheap noon
    assert tomorrow and all(10 <= ts.hour <= 15 for ts in tomorrow), tomorrow


def test_full_charge_recommended_charges_to_100() -> None:
    """Every 7 days, last full charge 10 days ago: tomorrow's plan reaches 100 %, above the max recommended 90 %."""
    last = datetime.datetime.combine(DAY - datetime.timedelta(days=10), datetime.time(8, 0))
    engine, _ = run(12, {"runtime": {"sensors": {"last_full_charge": last}}}, settings={"full_charge_recommended": 7.0, "typical_daily_distance": 0.0}, **PLUGGED_IN)
    hours = charge_hours(engine)
    assert hours and all("battery_health" in engine.charge_hours[ts] for ts in hours)
    assert 40 + engine.charge_hours["total_procent"] == pytest.approx(100, abs=0.5)


def test_full_charge_not_needed_after_a_recent_one() -> None:
    last = datetime.datetime.combine(DAY - datetime.timedelta(days=2), datetime.time(8, 0))
    engine, _ = run(12, {"runtime": {"sensors": {"last_full_charge": last}}}, settings={"full_charge_recommended": 7.0, "typical_daily_distance": 0.0}, **PLUGGED_IN)
    assert not [ts for ts in charge_hours(engine) if "battery_health" in engine.charge_hours[ts]]


def test_full_charge_is_registered_at_100() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(6, 0)), level=100), engine.is_battery_fully_charged)
    assert result.error is None
    assert "last_full_charge" in result.states
    assert "runtime" in result.db_saves
    assert "last_full_charge" not in result.settings


def test_full_charge_at_99_requires_30_minutes_stopped() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    started = datetime.datetime.combine(DAY, datetime.time(6, 0))
    first = engine.run_job(snapshot(started, level=99, status="awaiting_start"), engine.is_battery_fully_charged)
    assert first.error is None
    assert "last_full_charge" not in first.states
    assert engine.full_charge_99_since == started
    assert decode(first.db_saves["runtime"])["full_charge_99_since"] == started

    after_29_minutes = started + datetime.timedelta(minutes=29)
    waiting = engine.run_job(snapshot(after_29_minutes, level=99, status="awaiting_start"), engine.is_battery_fully_charged)
    assert waiting.error is None
    assert "last_full_charge" not in waiting.states

    after_30_minutes = started + datetime.timedelta(minutes=30)
    completed = engine.run_job(snapshot(after_30_minutes, level=99, status="awaiting_start"), engine.is_battery_fully_charged)
    assert completed.error is None
    assert completed.states["last_full_charge"] == after_30_minutes
    assert engine.full_charge_99_since is None


def test_full_charge_at_99_does_not_start_wait_while_charging() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.full_charge_99_since = datetime.datetime.combine(DAY, datetime.time(5, 45))
    result = engine.run_job(
        snapshot(datetime.datetime.combine(DAY, datetime.time(6, 0)), level=99, status="charging"),
        engine.is_battery_fully_charged,
    )
    assert result.error is None
    assert "last_full_charge" not in result.states
    assert engine.full_charge_99_since is None


def test_full_charge_at_99_is_not_retried_during_wait() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    since = now - datetime.timedelta(minutes=15)
    last = now - datetime.timedelta(days=10)
    engine, _ = run(
        12,
        {
            "runtime": {
                "sensors": {"last_full_charge": last},
                "full_charge_99_since": since,
            }
        },
        level=99,
        status="awaiting_start",
        settings={"full_charge_recommended": 7.0},
    )
    assert engine.full_charge_99_since == since
    assert not [ts for ts in charge_hours(engine) if "battery_health" in engine.charge_hours[ts]]
    assert engine.charger_action == "stop"


@pytest.mark.parametrize(("location", "hour", "expected_km"), [("not_home", 12, 50.0), ("not_home", 6, 50.0), ("home", 6, 100.0), ("home", 12, None)])
def test_away_on_a_workday_counts_half_the_distance(location: str, hour: int, expected_km: float | None) -> None:
    """Thursday 07:00-16:00, 100 km: away from home only the way back is left for today."""
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    settings = {"workplan_charging": True, "workday_thursday": True, "workday_distance_needed_thursday": 100.0}
    snap = snapshot(now, level=60, settings=settings)
    snap.states["device_tracker.ev"] = location
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    today = engine.charging_plan[0]
    if expected_km is None:
        # home again after the departure time: no driving left today (as before)
        assert not today["workday"]
    else:
        assert today["workday"]
        assert today["work_range_needed"] == expected_km
        # the day's driving is taken from the level before work (incl. charging planned before the departure)
        assert today["battery_level_after_work_sum"] == pytest.approx(today["battery_level_before_work_sum"] - today["work_battery_level_needed"], abs=0.1)


def test_virtual_car_reports_the_drive_after_unplugging_from_completed() -> None:
    """Without a car integration: unplugged long after charging completed, plugged in again and the level entered."""
    options = {**OPTIONS, **{key: "" for key in ("usable_battery_level_entity_id", "estimated_battery_range_entity_id", "odometer_entity_id", "charge_port_door_entity_id", "charging_limit_entity_id", "location_entity_id")}}
    options["battery_size"] = 9.9
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)

    def at(hour: int) -> datetime.datetime:
        return datetime.datetime.combine(DAY, datetime.time(hour, 0))

    def snap(hour: int, status: str, level: float, history: list[tuple[int, str]]) -> Snapshot:
        result = snapshot(at(hour), status=status, settings={"battery_level": level, "estimated_total_range": 60.0})
        result.buffers = {"sensor.charger_status": [(at(h).replace(tzinfo=TZ).timestamp(), value) for h, value in history]}
        return result

    def drive_notifications(result) -> list[dict]:
        return [n for n in result.mobile_notifications if TEXTS["ui.drive_efficiency.title"] in n["title"]]

    # first drive, unplugged while the charger still waited for the plan: 90 % -> 70 %
    history = [(0, "awaiting_start")]
    assert engine.run_job(snap(1, "awaiting_start", 90.0, history), engine.startup, {}).error is None
    assert engine.run_job(snap(1, "disconnected", 90.0, history), engine.charger_status_changed, "disconnected", "awaiting_start").error is None
    assert drive_notifications(engine.run_job(snap(2, "awaiting_start", 70.0, history), engine.emulated_battery_level_changed, 70.0, 0.0))
    assert engine.last_drive_efficiency_data["reported"] is True

    # charged to 80 %, completed at 05:00 and unplugged at 07:00: the level before the drive is still saved
    history = [(2, "awaiting_start"), (4, "charging"), (5, "completed")]
    assert engine.run_job(snap(7, "disconnected", 80.0, history), engine.charger_status_changed, "disconnected", "completed").error is None
    assert engine.sensor_states["drive_efficiency_last_battery_level"] == 80.0

    plugged = engine.run_job(snap(16, "awaiting_start", 50.0, history), engine.emulated_battery_level_changed, 50.0, 0.0)
    assert plugged.error is None
    assert drive_notifications(plugged)
    assert engine.last_drive_efficiency_data["usedBattery"] == 30.0
    assert engine.last_drive_efficiency_data["distance"] == 18.0

    # a level above the saved one is no drive
    history = [(16, "awaiting_start")]
    assert engine.run_job(snap(17, "disconnected", 50.0, history), engine.charger_status_changed, "disconnected", "awaiting_start").error is None
    higher = engine.run_job(snap(18, "awaiting_start", 60.0, history), engine.emulated_battery_level_changed, 60.0, 0.0)
    assert higher.error is None
    assert not drive_notifications(higher)


SIMULATION_OPTIONS = {**OPTIONS, "simulate_battery_level_while_charging": True}
# 7.5 kWh from the charger with the default 5 % charging loss in a 75 kWh battery
SIMULATED_PER_7_5_KWH = 7.5 / 1.05 / 75 * 100


def _simulated(engine: CJPEngine, hour: float, level: float, meter: float, status: str = "charging", entered: float | None = None):
    """Publish the simulated battery level (number.<prefix>_battery_level) with the car at level and the meter at meter kWh."""
    now = datetime.datetime.combine(DAY, datetime.time(int(hour), int(hour % 1 * 60)))
    snap = snapshot(now, level=level, status=status, settings={"battery_level": entered} if entered is not None else None)
    snap.states["sensor.charger_kwh"] = str(meter)
    result = engine.run_job(snap, engine.publish_simulated_battery_level)
    assert result.error is None, result.error
    return result


def test_simulated_battery_level_rises_with_the_meter_and_follows_the_car() -> None:
    engine = CJPEngine(const.build_config(SIMULATION_OPTIONS), "cjp_test", TEXTS)
    assert _simulated(engine, 10, 40, 0).settings["battery_level"] == 40
    result = _simulated(engine, 10.5, 40, 7.5)
    assert result.settings["battery_level"] == pytest.approx(40 + SIMULATED_PER_7_5_KWH, abs=0.05)
    attributes = result.attributes["battery_level"]
    assert attributes["real_battery_level"] == 40
    assert attributes["simulating"] is True
    assert attributes["kwh_since_car_update"] == 7.5
    # the car reports: corrected to its level, rising from there
    assert _simulated(engine, 11, 48, 7.5).settings["battery_level"] == 48
    assert _simulated(engine, 11.5, 48, 15).settings["battery_level"] == pytest.approx(48 + SIMULATED_PER_7_5_KWH, abs=0.05)
    # 1 % under the car's charging limit (80 %): the car confirms the end
    assert _simulated(engine, 13, 48, 60).settings["battery_level"] == 79
    # planning gets the simulated level, history the car's own
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(13, 5)), level=48, status="charging")
    snap.states["sensor.charger_kwh"] = "60"
    assert engine.run_job(snap, engine.battery_level).value == 79
    assert engine.run_job(snap, engine.battery_level, True).value == 48


def test_simulated_battery_level_entered_by_the_user() -> None:
    """Plugged in with the car's level 30 minutes behind: the entered level is simulated from until the car reports."""
    engine = CJPEngine(const.build_config(SIMULATION_OPTIONS), "cjp_test", TEXTS)
    assert _simulated(engine, 16, 60, 0, status="awaiting_start").settings["battery_level"] == 60
    entered = _simulated(engine, 16.1, 60, 0, status="awaiting_start", entered=50)
    assert entered.settings["battery_level"] == 50  # under the car's (stale) level is allowed
    assert entered.attributes["battery_level"]["entered"] is True
    assert _simulated(engine, 17, 60, 7.5, entered=50).settings["battery_level"] == pytest.approx(50 + SIMULATED_PER_7_5_KWH, abs=0.05)
    reported = _simulated(engine, 17.5, 62, 7.5)
    assert reported.settings["battery_level"] == 62
    assert reported.attributes["battery_level"]["entered"] is False


def test_simulated_battery_level_ignores_the_meter_without_the_car() -> None:
    engine = CJPEngine(const.build_config(SIMULATION_OPTIONS), "cjp_test", TEXTS)
    _simulated(engine, 10, 40, 0)
    level = _simulated(engine, 10.5, 40, 7.5).settings["battery_level"]
    # unplugged: another car may use the charger, the level is kept
    assert _simulated(engine, 11, 40, 20, status="disconnected").settings["battery_level"] == level
    # plugged in again: counts from the meter then, a meter reset is no drop either
    assert _simulated(engine, 12, 40, 27.5).settings["battery_level"] == pytest.approx(level + SIMULATED_PER_7_5_KWH, abs=0.05)
    assert _simulated(engine, 13, 40, 0).settings["battery_level"] == pytest.approx(level + SIMULATED_PER_7_5_KWH, abs=0.05)


def test_simulated_battery_level_off_uses_the_car() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = _simulated(engine, 10, 40, 0)
    assert "battery_level" not in result.settings
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 0)), level=40, status="charging")
    snap.states["sensor.charger_kwh"] = "30"
    assert engine.run_job(snap, engine.battery_level).value == 40


def test_simulated_battery_level_asks_at_plug_in() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(16, 30))
    snap = snapshot(now, level=55, **PLUGGED_IN)
    engine = CJPEngine(const.build_config(SIMULATION_OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charger_status_changed, "awaiting_start", "disconnected")
    assert result.error is None, result.error
    asks = [n for n in result.mobile_notifications if TEXTS["ui.notify_check_battery_level.title"] in n["title"]]
    assert len(asks) == 1
    assert "55 %" in asks[0]["message"]
    assert asks[0]["data"]["actions"][0]["uri"] == "entityId:number.cjp_test_battery_level"


def test_plug_in_under_daily_level_notifies_once() -> None:
    """The charger status and the car's charge port both report the plug-in: one notification."""
    now = datetime.datetime.combine(DAY, datetime.time(16, 30))
    snap = snapshot(now, level=20, **PLUGGED_IN)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None

    def daily_level_notifications(result) -> list[dict]:
        assert result.error is None, result.error
        return [n for n in result.mobile_notifications if TEXTS["ui.notify_battery_under_daily_battery_level.title"] in n["title"]]

    assert len(daily_level_notifications(engine.run_job(snap, engine.charger_connected, "awaiting_start"))) == 1
    assert not daily_level_notifications(engine.run_job(snap, engine.ev_port_changed, "on", "off"))


@pytest.mark.parametrize(
    ("status", "status_history", "cable", "cable_history", "home"),
    [
        ("awaiting_start", [], None, [], True),
        ("disconnected", [(10, "completed")], None, [], True),  # unplugged 2 hours after charging completed
        ("disconnected", [(11, "charging"), (11.95, "disconnected")], None, [], True),  # unplugged 3 minutes ago
        ("disconnected", [(10, "charging"), (11, "disconnected")], None, [], False),
        ("unavailable", [], None, [], False),
        ("disconnected", [(10, "disconnected")], "on", [], True),  # the cable says plugged in
        ("disconnected", [(10, "disconnected")], "off", [(11, "on"), (11.95, "off")], True),
        ("disconnected", [(10, "disconnected")], "off", [(10, "off")], False),
        (None, [], "off", [(10, "off")], False),  # cable only
        (None, [], "on", [], True),
        (None, [], None, [], True),  # nothing to go by
    ],
)
def test_without_location_home_follows_charger_status_and_cable(status, status_history, cable, cable_history, home: bool) -> None:
    options = {**OPTIONS, "location_entity_id": "", "status_entity_id": "sensor.charger_status" if status else "", "cable_connected_entity_id": "binary_sensor.charger_cable" if cable else ""}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))

    def rows(history: list[tuple[float, str]]) -> list[tuple[float, str]]:
        return [(now.replace(tzinfo=TZ).timestamp() - (12 - hour) * 3600, value) for hour, value in history]

    snap = snapshot(now, status=status or "disconnected")
    snap.states.pop("device_tracker.ev")
    if status is None:
        snap.states.pop("sensor.charger_status")
    if cable:
        snap.states["binary_sensor.charger_cable"] = cable
    snap.buffers = {"sensor.charger_status": rows(status_history), "binary_sensor.charger_cable": rows(cable_history)}
    result = engine.run_job(snap, engine.is_ev_home)
    assert result.error is None
    assert result.value is home


def _price_history() -> dict:
    """Price history where the price tells the weekday: 2.<weekday> in every hour."""
    history = {hour: {dow: [2.0 + dow / 10] * 3 for dow in range(7)} for hour in range(24)}
    return {"history": history, "history_sell": deepcopy(history), "max": [3.0], "mean": [2.0], "min": [1.0], "version": 2.0}


def test_missing_hours_are_filled_from_the_price_history() -> None:
    """Only today's prices are published: the rest of the plan (today + 7 days) uses the history of that weekday."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now)
    snap.price_data["attributes"]["sensor.price"].update(raw_tomorrow=[], tomorrow_valid=False, forecast=[])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history()}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None

    prices = engine.grid_price_cache["prices"]
    sources = engine.grid_price_cache["sources"]
    assert prices[now.replace(hour=17)] == pytest.approx(1.0 + 1.5 + 0.17)  # published price kept
    assert sources[now.replace(hour=17)] == "energidataservice:real"
    for days in (1, 4, 7):
        timestamp = now.replace(hour=17) + datetime.timedelta(days=days)
        assert sources[timestamp] == "database"
        assert prices[timestamp] == pytest.approx(round(2.0 + timestamp.weekday() / 10 + days / 30, 2))
    assert max(prices) == datetime.datetime.combine(DAY + datetime.timedelta(days=7), datetime.time(23))
    assert engine.grid_price_cache["using_offline_prices"] is False


def _short_of_hours_engine(
    departure: datetime.time, missing_hours: tuple[int, ...] = (), databases: dict | None = None, refund: float = 0.0, distance: float = 150.0
) -> CJPEngine:
    """Work plan whose need (150 km by default) cannot be met before departure: the planner then uses every hour until departure.

    Planned at 03:30 on DAY; missing_hours are left out of today's published prices."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {
        "workplan_charging": True,
        "workday_thursday": True,
        "workday_departure_thursday": departure,
        "workday_distance_needed_thursday": distance,
    }
    snap = snapshot(now, level=20, settings=settings, **PLUGGED_IN)
    attributes = snap.price_data["attributes"]["sensor.price"]
    attributes["raw_today"] = [row for row in attributes["raw_today"] if int(row["hour"][11:13]) not in missing_hours]
    engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, databases or {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    return engine


def test_an_hour_the_price_integrations_lack_is_planned_at_its_price_from_the_history() -> None:
    """With a stored price history the missing hour has a price (the same hour of the weekday), so it is planned like any other."""
    engine = _short_of_hours_engine(datetime.time(8, 0), missing_hours=(5,), databases={"kwh_avg_prices": _price_history()})
    timestamp = datetime.datetime.combine(DAY, datetime.time(5))
    assert engine.grid_price_cache["sources"][timestamp] == "database"
    assert timestamp in charge_hours(engine)
    assert engine.charge_hours[timestamp]["Price"] == pytest.approx(engine.grid_price_cache["prices"][timestamp], abs=0.011)
    assert engine.charge_hours[timestamp]["Price"] == pytest.approx(2.0 + DAY.weekday() / 10, abs=0.011)


@pytest.mark.parametrize("departure", [datetime.time(8, 0), datetime.time(7, 30)])
def test_hours_added_when_charging_falls_short_use_their_own_price(departure: datetime.time, caplog: pytest.LogCaptureFixture) -> None:
    """The last hours before departure are added without a price search: each keeps the price of its hour, not a price left over from the search.

    With a departure at 07:30 those hours are planned at :30 (the fallback does not align to clock hours),
    so the price must be looked up by the hour they are in. Do not assert those :30 slots themselves."""
    engine = _short_of_hours_engine(departure)
    prices = engine.grid_price_cache["prices"]
    hours = charge_hours(engine)
    assert hours
    # the planner reached the "add every hour until departure" step
    assert "Not enought charging planned" in caplog.text
    for timestamp in hours:
        price = prices[timestamp.replace(minute=0)]
        data = engine.charge_hours[timestamp]
        assert data["Price"] == pytest.approx(price, abs=0.011), timestamp
        assert data["Cost"] == pytest.approx(data["kWh"] * price, abs=0.02), timestamp


def test_an_hour_without_a_price_is_skipped_and_its_neighbours_keep_their_price() -> None:
    """One published hour is missing (no price database): it is not planned, the hours around it are."""
    engine = _short_of_hours_engine(datetime.time(8, 0), missing_hours=(5,))
    prices = engine.grid_price_cache["prices"]
    hours = charge_hours(engine)
    assert datetime.datetime.combine(DAY, datetime.time(5)) not in prices
    assert datetime.datetime.combine(DAY, datetime.time(5)) not in hours
    for hour in (4, 6, 7):
        timestamp = datetime.datetime.combine(DAY, datetime.time(hour))
        assert timestamp in hours
        assert engine.charge_hours[timestamp]["Price"] == pytest.approx(prices[timestamp], abs=0.011), timestamp


def test_no_hour_is_planned_without_a_price() -> None:
    """Only published price rows are planned; absent intervals are never priced as another hour."""
    now = datetime.datetime.combine(DAY, datetime.time(21, 30))
    snap = snapshot(now, **PLUGGED_IN, settings={"workplan_charging": True, "workday_friday": True})
    rows = snap.price_data["attributes"]["sensor.price"]["raw_today"]
    snap.price_data["attributes"]["sensor.price"].update(
        raw_today=[row for row in rows if int(row["hour"][11:13]) < 3], raw_tomorrow=[], tomorrow_valid=False, forecast=[]
    )
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    prices = engine.grid_price_cache["prices"]
    assert not [timestamp for timestamp in charge_hours(engine) if timestamp not in prices]
    assert not charge_hours(engine)


def test_price_period_capacity_tracks_each_interval_and_current_time() -> None:
    start = datetime.datetime.combine(DAY, datetime.time(12))
    prices = {
        start: 1.0,
        start + datetime.timedelta(minutes=15): 2.0,
        start + datetime.timedelta(minutes=45): 3.0,
        start + datetime.timedelta(hours=1): 4.0,
    }
    engine = SimpleNamespace(
        get_grid_prices=lambda: prices,
        now=lambda: start - datetime.timedelta(hours=1),
        hour_kwh_capacity=lambda _timestamp: MAX_WATT / 1000,
        period_solar_kwh=lambda _timestamp, _hours: 0.0,
    )
    engine.price_period_end = lambda timestamp: ChargePlan.price_period_end(engine, timestamp)
    engine.charge_plan_start = lambda timestamp: ChargePlan.charge_plan_start(engine, timestamp)
    engine.period_charge_capacity = lambda timestamp, battery_level=None: ChargePlan.period_charge_capacity(engine, timestamp, battery_level)

    assert ChargePlan.period_kwh_capacity(engine, start) == pytest.approx(MAX_WATT / 1000 * 0.25)
    assert ChargePlan.period_kwh_capacity(engine, start + datetime.timedelta(minutes=15)) == pytest.approx(MAX_WATT / 1000 * 0.5)

    engine.now = lambda: start + datetime.timedelta(minutes=30)
    assert ChargePlan.period_kwh_capacity(engine, start + datetime.timedelta(minutes=15)) == pytest.approx(MAX_WATT / 1000 * 0.25)
    assert ChargePlan.charge_plan_start(engine, start + datetime.timedelta(minutes=15)) == start + datetime.timedelta(minutes=30)
    assert ChargePlan.charge_plan_end(engine, start + datetime.timedelta(minutes=15), MAX_WATT / 1000 * 0.25) == start + datetime.timedelta(minutes=45)
    engine.now = lambda: start + datetime.timedelta(minutes=50)
    assert ChargePlan.period_kwh_capacity(engine, start + datetime.timedelta(minutes=15)) == 0.0


def test_charge_overview_merges_only_contiguous_actual_charging_periods() -> None:
    start = datetime.datetime.combine(DAY, datetime.time(12))
    timestamps = [start + datetime.timedelta(minutes=15 * index) for index in range(3)]
    now = start + datetime.timedelta(minutes=7)
    ends = {
        timestamps[0]: timestamps[1],
        timestamps[1]: timestamps[2],
        timestamps[2]: timestamps[2] + datetime.timedelta(minutes=15),
    }
    planner = SimpleNamespace(
        charge_plan_start=lambda timestamp: max(timestamp, now),
        charge_plan_end=lambda timestamp, _kwh: ends[timestamp],
    )
    periods = [
        (timestamp, {"kWh": 1.0, "Cost": index + 1.0, "Price": index + 1.0, "battery_level": 5.0})
        for index, timestamp in enumerate(timestamps)
    ]

    merged, has_combined = Planner.merge_charge_intervals(planner, periods)

    assert has_combined
    assert len(merged) == 1
    assert merged[0]["start"] == now
    assert merged[0]["end"] == ends[timestamps[-1]]
    assert merged[0]["unit"] == pytest.approx(2.0)

    ends[timestamps[0]] = start + datetime.timedelta(minutes=10)
    separated, has_combined = Planner.merge_charge_intervals(planner, periods[:2])
    assert has_combined is False
    assert len(separated) == 2
    assert separated[0]["start"] == now


def test_current_charging_slot_follows_the_active_price_interval() -> None:
    start = datetime.datetime.combine(DAY, datetime.time(12))
    prices = {
        start: 1.0,
        start + datetime.timedelta(minutes=15): 2.0,
        start + datetime.timedelta(minutes=45): 3.0,
    }
    active = start + datetime.timedelta(minutes=15)
    engine = SimpleNamespace(
        get_grid_prices=lambda: prices,
        now=lambda: start + datetime.timedelta(minutes=20),
        charge_hours={active: {"kWh": 1.0}},
    )

    assert ControlSchedule.current_hour_in_charge_hours(engine) == active


def test_expensive_hours_and_cheap_average_remain_hour_based() -> None:
    prices = {
        datetime.datetime.combine(DAY, datetime.time(hour, minute)): float(hour)
        for hour in range(24)
        for minute in (0, 15, 30, 45)
    }
    engine = SimpleNamespace(
        now=lambda: datetime.datetime.combine(DAY, datetime.time(11, 30)),
        get_grid_prices=lambda: prices,
        config={"database": {"kwh_avg_prices_db_data_to_save": 15}},
        buy_value=lambda price: price,
        open_hours=lambda hours: hours,  # no quiet or chosen hours
    )

    expensive = Pricing.get_expensive_hours(engine)
    assert len(expensive) == 4
    assert list(expensive) == [datetime.datetime.combine(DAY, datetime.time(hour)) for hour in (23, 22, 21, 20)]
    assert ChargePlan.cheap_price_check(engine, [], prices, 5.0) == [True, True]

    mixed_interval_prices = {
        datetime.datetime.combine(DAY, datetime.time(hour, minute)): float(hour)
        for hour in range(10)
        for minute in (0, 15, 30, 45)
    }
    mixed_interval_prices.update(
        {datetime.datetime.combine(DAY, datetime.time(hour)): float(hour) for hour in range(10, 24)}
    )
    assert ChargePlan.fill_up_price_limit(engine, [], mixed_interval_prices) == pytest.approx(6.0)


def test_scheduled_planner_books_quarter_hour_price_periods() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12))
    settings = {
        "workplan_charging": True,
        "workday_friday": True,
        "workday_distance_needed_friday": 150.0,
    }
    snap = snapshot(now, level=10, settings=settings, **PLUGGED_IN)
    rows = snap.price_data["attributes"]["sensor.price"]["raw_today"]
    snap.price_data["attributes"]["sensor.price"]["raw_today"] = [
        row for row in rows if int(row["hour"][11:13]) != 12
    ] + [
        {"hour": (now + datetime.timedelta(minutes=minute)).replace(tzinfo=TZ).isoformat(), "price": 0.1 + minute / 100}
        for minute in (0, 15, 30, 45)
    ]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None

    planned_periods = [timestamp for timestamp in charge_hours(engine) if timestamp.hour == 12]
    assert planned_periods
    assert any(timestamp.minute for timestamp in planned_periods)
    assert all(
        engine.charge_hours[timestamp]["kWh"] <= engine.hour_kwh_capacity(timestamp) * 0.25 + 0.01
        for timestamp in planned_periods
    )


def _workday_engine(
    now_time: datetime.time,
    *,
    buffer: int = 2,
    level: float = 25.0,
    km: float = 60.0,
    departure: datetime.time = datetime.time(7, 0),
    prices: dict[int, float] | None = None,
    settings: dict | None = None,
) -> tuple[CJPEngine, object]:
    """Work plan on DAY (a Thursday), planned at `now_time`, car plugged in at home.

    prices: price per hour of DAY for the hours given, every other hour costs 2.0."""
    now = datetime.datetime.combine(DAY, now_time)
    settings = {
        "workplan_charging": True,
        "workday_thursday": True,
        "workday_departure_thursday": departure,
        "workday_distance_needed_thursday": km,
        "typical_daily_distance": 0.0,  # (the days without work are driven by their own tests)
        **(settings or {}),
    }
    snap = snapshot(now, level=level, settings=settings, **PLUGGED_IN)
    if prices is not None:
        snap.price_data["attributes"]["sensor.price"]["raw_today"] = [
            {"hour": datetime.datetime.combine(DAY, datetime.time(hour), tzinfo=TZ).isoformat(), "price": prices.get(hour, 2.0)} for hour in range(24)
        ]
    engine = CJPEngine(const.build_config({**OPTIONS, "last_charging_hour_before_departure_buffer": float(buffer)}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def test_negative_prices_obey_max_recommended_level() -> None:
    engine, _ = _workday_engine(
        datetime.time(1, 30),
        level=25,
        km=300,
        prices={2: -1.0, 3: -0.9, 4: -0.8, 5: -0.7, 6: -0.6},
    )
    work_hours = [engine.charge_hours[timestamp] for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("first_workday_preparation")]
    assert engine.charging_plan[0]["work_battery_level_needed"] + engine.config["ev_car"]["min_daily_battery_level"] > 90
    assert sum(engine.charging_plan[0]["battery_level_before_work"]) == pytest.approx(90, abs=0.1)
    assert max(
        sum(engine.charging_plan[0][key])
        for key in ("battery_level_before_work", "battery_level_after_work", "battery_level_at_midnight")
    ) <= 90.1
    assert sum(hour["battery_level"] for hour in work_hours) == pytest.approx(65, abs=0.1)
    assert sum(hour["kWh"] for hour in work_hours) <= engine.percentage_to_kwh(65, include_charging_loss=True) + 0.1
    assert engine.charging_plan[0]["work_total_cost"] == pytest.approx(sum(hour["Cost"] for hour in work_hours), abs=0.05)
    assert engine.charge_hours["total_cost"] == pytest.approx(
        sum(engine.charge_hours[timestamp]["Cost"] for timestamp in charge_hours(engine)), abs=0.05
    )


def test_negative_prices_do_not_overcharge_when_workday_need_is_below_limit() -> None:
    engine, _ = _workday_engine(
        datetime.time(1, 30),
        level=25,
        km=50,
        prices={2: -1.0, 3: -0.9, 4: -0.8, 5: -0.7, 6: -0.6},
    )
    target = engine.charging_plan[0]["work_battery_level_needed"] + engine.config["ev_car"]["min_daily_battery_level"]
    assert target < 90
    level = sum(engine.charging_plan[0]["battery_level_before_work"])
    assert target <= level <= 90.1


def test_workday_need_above_100_percent_never_plans_past_battery_capacity() -> None:
    engine, _ = _workday_engine(
        datetime.time(1, 30),
        level=25,
        km=500,
        departure=datetime.time(10),
        prices={2: -1.0, 3: -0.9, 4: -0.8, 5: -0.7, 6: -0.6, 7: -0.5, 8: -0.4, 9: -0.3},
        settings={"max_recommended_charge_limit_battery_level": 100.0},
    )
    work_hours = [engine.charge_hours[timestamp] for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("first_workday_preparation")]
    assert engine.charging_plan[0]["work_battery_level_needed"] + engine.config["ev_car"]["min_daily_battery_level"] > 100
    assert sum(engine.charging_plan[0]["battery_level_before_work"]) <= 100.1
    assert sum(hour["battery_level"] for hour in work_hours) <= 75.1
    assert sum(hour["kWh"] for hour in work_hours) <= engine.percentage_to_kwh(75, include_charging_loss=True) + 0.1
    assert engine.charge_hours["total_cost"] == pytest.approx(
        sum(engine.charge_hours[timestamp]["Cost"] for timestamp in charge_hours(engine)), abs=0.05
    )


@pytest.mark.parametrize(
    ("work_need", "trip_need", "expected_work_cost", "expected_trip_cost"),
    [(100.0, 100.0, -30.0, 0.0), (40.0, 20.0, -20.0, -10.0)],
)
@pytest.mark.parametrize("trip_first", [False, True])
def test_scheduled_cost_split_uses_only_capacity_available_to_each_rule(
    monkeypatch: pytest.MonkeyPatch,
    work_need: float,
    trip_need: float,
    expected_work_cost: float,
    expected_trip_cost: float,
    trip_first: bool,
) -> None:
    if trip_first:
        # the earlier departure takes the capacity: an over-capacity trip need leaves nothing for work
        expected_work_cost, expected_trip_cost = (0.0, -30.0) if work_need == trip_need else (expected_work_cost, expected_trip_cost)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    monkeypatch.setattr(engine, "add_charging_session_to_day", lambda *args, **kwargs: "battery_level_before_work")
    monkeypatch.setattr(engine, "add_charging_to_days", lambda *args, **kwargs: None)
    ctx = SimpleNamespace(
        charging_plan={
            0: {
                "trip_battery_level_needed": trip_need,
                "trip_battery_level_above_max": 0.0,
                "work_battery_level_needed": work_need,
                "workday": True,
                "work_goto": datetime.datetime.combine(DAY, datetime.time(8)),
                "trip_goto": datetime.datetime.combine(DAY, datetime.time(6 if trip_first else 9)),
                "rules": ["trip", "first_workday_preparation"],
                "trip_total_cost": 0.0,
                "work_total_cost": 0.0,
                "trip_total_kwh": 0.0,
                "work_total_kwh": 0.0,
            }
        },
    )

    engine.scheduled_charging_added(
        ctx, 0, 0, datetime.datetime.combine(DAY, datetime.time(2)), "battery_level_before_work", 1.0, -30.0, 6.0
    )

    assert ctx.charging_plan[0]["work_total_cost"] == pytest.approx(expected_work_cost)
    assert ctx.charging_plan[0]["trip_total_cost"] == pytest.approx(expected_trip_cost)
    # the bought kWh are split like the cost
    assert ctx.charging_plan[0]["work_total_kwh"] == pytest.approx(expected_work_cost / -30.0 * 6.0)
    assert ctx.charging_plan[0]["trip_total_kwh"] == pytest.approx(expected_trip_cost / -30.0 * 6.0)


@pytest.mark.parametrize("buffer", [0, 1, 2, 3])
def test_charging_is_done_the_set_number_of_hours_before_departure(buffer: int) -> None:
    """Departure 07:00: the last hour that is charged ends `buffer` hours before it, also when a later hour is cheaper."""
    engine, _ = _workday_engine(datetime.time(1, 30), buffer=buffer, prices={6: 0.1, 5: 0.2, 4: 0.3})
    departure = datetime.datetime.combine(DAY, datetime.time(7))
    # the hours planned for this departure (the evening's charging to the daily level has its own hours)
    hours = [timestamp for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("first_workday_preparation")]
    assert hours
    assert max(hours) + datetime.timedelta(hours=1) <= departure - datetime.timedelta(hours=buffer)
    # the cheapest hour that is still allowed is used
    cheapest_allowed = datetime.datetime.combine(DAY, datetime.time(6 - buffer)) if buffer <= 2 else None
    assert cheapest_allowed is None or cheapest_allowed in hours


@pytest.mark.parametrize(
    ("now_time", "action"),
    [(datetime.time(7, 30), "charge"), (datetime.time(8, 30), "charge"), (datetime.time(9, 30), "stop")],
    ids=["30 min after departure", "90 min after departure", "150 min after departure"],
)
def test_charging_continues_up_to_2_hours_after_departure_when_the_target_is_not_reached(now_time: datetime.time, action: str) -> None:
    """The car is still plugged in at home after its departure and is below what the day needs: it keeps charging for 2 hours."""
    engine, _ = _workday_engine(now_time, level=20, km=150)
    assert engine.charger_action == action


@pytest.mark.parametrize("hour", [7, 8], ids=["30 min after", "90 min after"])
def test_trip_charging_continues_up_to_2_hours_after_departure(hour: int) -> None:
    """Trip departure 07:00 today, the car is still plugged in at home and below the trip's target (run() plans at :30).

    The trip is reset 2 hours after the departure, so there is no later case."""
    settings = {
        "trip_date_time": datetime.datetime.combine(DAY, datetime.time(7)),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(18)),
        "trip_charge_procent": 80.0,
    }
    engine, _ = run(hour, level=30, settings=settings, **PLUGGED_IN)
    assert engine.charger_action == "charge"


def test_charging_does_not_stop_in_the_departure_minute() -> None:
    """At 07:00 sharp (the cron runs at whole minutes) the car is still plugged in and below its level: it keeps charging."""
    for now_time in (datetime.time(6, 55), datetime.time(7, 0), datetime.time(7, 5)):
        engine, _ = _workday_engine(now_time, level=20, km=150)
        assert engine.charger_action == "charge", now_time


def test_a_trip_above_the_max_level_is_never_charged_in_hours_that_have_passed() -> None:
    """Trip at 09:00 to 100 % with the max level at 60 %, planned at 06:30 (inside the 2 hour buffer): only hours from now on."""
    settings = {
        "trip_date_time": datetime.datetime.combine(DAY, datetime.time(9)),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(18)),
        "trip_charge_procent": 100.0,
        "max_recommended_charge_limit_battery_level": 60.0,
    }
    engine, _ = run(6, level=40, settings=settings, **PLUGGED_IN)
    trip_hours = [timestamp for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("trip")]
    assert trip_hours
    assert min(trip_hours) >= datetime.datetime.combine(DAY, datetime.time(6)), trip_hours
    # the hours inside the buffer are used, up to the departure hour
    assert max(trip_hours) < datetime.datetime.combine(DAY, datetime.time(9)), trip_hours


def test_the_displays_show_the_set_departure_while_the_car_is_charged_after_it() -> None:
    """The plan's goto moves up to 2 hours later for a car still plugged in; the overview, the driving forecast and the attribute show the departure as set."""
    departure = datetime.datetime.combine(DAY, datetime.time(7))
    engine, result = _workday_engine(datetime.time(7, 30), level=20, km=150)
    today = engine.charging_plan[0]
    assert today["work_goto"] > departure and today["work_departure"] == departure
    assert str(departure) in str(result.attributes)
    attrs = str(result.attributes)
    moved = f"{today['work_goto']:%H:%M}"
    assert f"{DAY:%d/%m}***<br>***07:00-" in attrs, "today's row shows the departure as set"
    assert f"***{moved}" not in attrs and f"*{moved}*" not in attrs

    settings = {
        "trip_date_time": departure,
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(18)),
        "trip_charge_procent": 80.0,
    }
    engine, result = run(7, level=30, settings=settings, **PLUGGED_IN)
    today = engine.charging_plan[0]
    assert today["trip_goto"] > departure and today["trip_departure"] == departure
    assert str(departure) in str(result.attributes)


def test_the_departure_hour_is_not_booked_as_a_whole_hour() -> None:
    """Departure 09:30 planned at 09:10: only the 20 minutes left before the departure can be charged, not the rest of the 09:00 hour."""
    engine, _ = _workday_engine(datetime.time(9, 10), level=20, km=150, departure=datetime.time(9, 30))
    departure_hour = datetime.datetime.combine(DAY, datetime.time(9))
    assert engine.charge_hours[departure_hour]["kWh"] <= MAX_WATT / 1000 * (20 / 60) + 0.01


def test_a_short_workday_gives_a_shorter_extension_after_the_departure() -> None:
    """Departure 07:00, homecoming 08:30: the extension stops before the homecoming, it is not dropped."""
    settings = {"workday_homecoming_thursday": datetime.time(8, 30)}
    for now_time in (datetime.time(7, 30), datetime.time(8, 15)):
        engine, _ = _workday_engine(now_time, level=20, km=150, settings=settings)
        assert engine.charger_action == "charge", now_time
        plan = engine.charging_plan[0]
        assert plan["work_goto"] < plan["work_homecoming"]


def test_a_trip_after_work_is_not_charged_while_the_car_is_at_work() -> None:
    """Work 07:00-16:00 and a trip at 17:00 to 100 % (max level 60 %), planned at 05:30: no trip hour while the car is away."""
    settings = {
        "workplan_charging": True,
        "workday_thursday": True,
        "trip_date_time": datetime.datetime.combine(DAY, datetime.time(17)),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(21)),
        "trip_charge_procent": 100.0,
        "max_recommended_charge_limit_battery_level": 60.0,
    }
    engine, _ = run(5, level=40, settings=settings, **PLUGGED_IN)
    trip_hours = [timestamp for timestamp in charge_hours(engine) if engine.charge_hours[timestamp].get("trip")]
    assert trip_hours
    at_work = [timestamp for timestamp in trip_hours if datetime.datetime.combine(DAY, datetime.time(7)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(16))]
    assert not at_work, at_work


def _work_and_trip_settings(trip_goto: datetime.time, work_km: float) -> dict:
    return {
        "workplan_charging": True,
        "workday_thursday": True,
        "workday_departure_thursday": datetime.time(7),
        "workday_homecoming_thursday": datetime.time(14),
        "workday_distance_needed_thursday": work_km,
        "trip_date_time": datetime.datetime.combine(DAY, trip_goto),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(23)),
        "trip_charge_procent": 100.0,
        "max_recommended_charge_limit_battery_level": 100.0,
    }


def test_a_trip_before_the_workday_homecoming_is_charged_to_full_before_work() -> None:
    """Work 07:00-14:00 (20 %) and a trip at 13:00 to 100 %: the car cannot charge in between, so it is
    full at 07:00, work uses its 20 % and the trip leaves with the 80 % that is left."""
    engine, _ = run(1, level=30, settings=_work_and_trip_settings(datetime.time(13), 60.0), **PLUGGED_IN)
    plan = engine.charging_plan[0]
    hours = [timestamp for timestamp in charge_hours(engine) if timestamp.date() == DAY]
    assert plan["work_battery_level_needed"] == pytest.approx(20.0, abs=0.1)
    assert sum(plan["battery_level_before_work"]) == pytest.approx(100.0, abs=0.5)
    assert hours and max(hours) < datetime.datetime.combine(DAY, datetime.time(7))
    # the cost of the hours before work is split by the level each one gets: 20 % work, the rest the trip
    assert plan["work_total_cost"] / (plan["work_total_cost"] + plan["trip_total_cost"]) == pytest.approx(20 / 70, abs=0.01)


def test_a_trip_after_the_workday_homecoming_charges_the_rest_between_homecoming_and_departure() -> None:
    """Work 07:00-14:00 and a trip at 18:00 to 100 %: whatever is not reached before work is charged
    after the homecoming, up to the trip."""
    engine, _ = run(1, level=30, settings=_work_and_trip_settings(datetime.time(18), 100.0), **PLUGGED_IN)
    after_homecoming = [
        timestamp
        for timestamp in charge_hours(engine)
        if datetime.datetime.combine(DAY, datetime.time(14)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(18))
    ]
    assert after_homecoming
    assert all(engine.charge_hours[timestamp].get("trip") for timestamp in after_homecoming)
    assert not [
        timestamp
        for timestamp in charge_hours(engine)
        if datetime.datetime.combine(DAY, datetime.time(7)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(14))
    ]


def test_the_buffer_before_a_trip_is_used_when_the_target_is_not_reached_before_work() -> None:
    """Work 07:00-14:00 and a trip at 16:00 to 100 %: what the night cannot reach is charged after the
    homecoming, also inside the buffer before the trip."""
    engine, _ = run(1, level=5, settings=_work_and_trip_settings(datetime.time(16), 60.0), **PLUGGED_IN)
    after_homecoming = [
        timestamp
        for timestamp in charge_hours(engine)
        if datetime.datetime.combine(DAY, datetime.time(14)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(16))
    ]
    assert after_homecoming


def test_the_part_above_the_max_level_is_charged_after_the_homecoming_when_the_trip_is_later() -> None:
    """Work 07:00-14:00 and a trip at 16:00 to 100 % with a max recommended level of 80 %: the 20 % above it
    is charged after the homecoming (inside the buffer), not before work where the battery is already full."""
    settings = _work_and_trip_settings(datetime.time(16), 60.0)
    settings["max_recommended_charge_limit_battery_level"] = 80.0
    engine, _ = run(1, level=30, settings=settings, **PLUGGED_IN)
    after_homecoming = [
        timestamp
        for timestamp in charge_hours(engine)
        if datetime.datetime.combine(DAY, datetime.time(14)) <= timestamp < datetime.datetime.combine(DAY, datetime.time(16))
    ]
    assert len(after_homecoming) == 2


@pytest.mark.parametrize(("minutes", "booked", "room"), [
    # 1 phase: 3.68 kWh in an hour, 0.92 kWh in a quarter. A period has room while it has 1 kWh an hour left of it
    (60, 2.6, True),
    (60, 2.8, False),
    (15, 0.1, True),
    (15, 0.6, True),
    (15, 0.7, False),
    (30, 1.3, True),
    (30, 1.4, False),
])
def test_a_partly_booked_period_has_room_by_its_length(minutes: int, booked: float, room: bool) -> None:
    """The room asked for was 1 kWh for any period: a quarter that holds 0.92 kWh could never be topped up."""
    now = datetime.datetime.combine(DAY, datetime.time(1))
    stamp = datetime.datetime.combine(DAY, datetime.time(5))
    engine = CJPEngine(const.build_config({**OPTIONS, "charging_phases": 1.0}), "cjp_test", TEXTS)
    snap = snapshot(now, level=40, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None

    def job() -> list:
        engine.price_period_end = lambda start: start + datetime.timedelta(minutes=minutes)
        return engine.kwh_available_in_hour({stamp: {"kWh": booked}}, stamp)

    result = engine.run_job(snap, job)
    assert result.error is None, result.error
    assert result.value == [True, room]


@pytest.mark.parametrize("quarters", [False, True])
@pytest.mark.parametrize("level", [20, 22, 24, 25, 28, 30, 45])
def test_the_next_need_tops_up_a_cheap_hour_that_is_partly_booked(level: int, quarters: bool) -> None:
    """Plugged in at 22:30 before a long work day: the work day books the cheap hours and only a part of the last one, and
    the Smart method adds a little. What was booked in the last hour was taken from its room twice, so the little lay in the
    dearer hour now, or in the next dearer hour, while the cheap one had room. The live control charges a booked hour to its
    end, so the dear hour then took far more than its part. The quarters passed before
    too (the part is too small to see in one): they only guard the rule."""
    now, departure = _clock(22, 30), _clock(7) + datetime.timedelta(days=1)
    settings = {
        "charging_method": "smart", "workplan_charging": True, "workday_friday": True, "workday_distance_needed_friday": 170.0,
        "workday_departure_friday": datetime.time(7), "workday_homecoming_friday": datetime.time(16),
    }
    snap = snapshot(now, level=level, settings=settings, **PLUGGED_IN)
    if quarters:
        prices = snap.price_data["attributes"]["sensor.price"]
        for key in ("raw_today", "raw_tomorrow"):
            # (each quarter its own price: with the same one the rest lies as cheap in the quarter next to it)
            prices[key] = [
                {**row, "price": round(row["price"] + index % 4 * 0.03, 3)} for index, row in enumerate(_quarters(prices[key]))
            ]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    booked = {stamp: engine.charge_hours[stamp] for stamp in charge_hours(engine) if stamp < departure}
    assert len(booked) > 1
    period = datetime.timedelta(minutes=15 if quarters else 60)
    full = MAX_WATT / 1000 * (period / datetime.timedelta(hours=1))
    for stamp, hour in booked.items():
        # an hour with less than 1 kWh left counts as full, a quarter with less than the rules book (0.375 kWh: half a percent of the battery)
        with_room = [
            other for other, cheap in booked.items()
            if cheap["Price"] < hour["Price"] and cheap["kWh"] < full - (0.38 if quarters else 1.0)
        ]
        assert not with_room, (stamp, with_room, {key: (value["kWh"], value["Price"]) for key, value in booked.items()})
    # the car still leaves with what it needs, and not above the max recommended level
    assert _forecast(result)[departure] == pytest.approx(90.0, abs=0.7)


@pytest.mark.parametrize(("level", "booked", "expected"), [
    # 11.04 kWh in the hour; <level> has the booked kWh in it already. To 90 % in a 75 kWh battery
    (40.0, 0.0, 11.04),
    (40.0, 3.0, 8.04),  # only the free part of the hour
    (88.0, 0.0, 1.58),
    (88.0, 3.0, 1.58),  # the room to the max level, whatever is booked in the hour
    (90.0, 3.0, 0.0),
    (92.0, 3.0, 0.0),
])
def test_a_partly_booked_hour_takes_its_free_part_up_to_the_max_level(level: float, booked: float, expected: float) -> None:
    snap = snapshot(_clock(1), level=40, **PLUGGED_IN)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    stamp = _clock(3)
    plan = {stamp: {"Cost": booked, "kWh": booked, "battery_level": 0.0, "Price": 1.0, "ChargingAmps": 16.0}} if booked else {}

    def job() -> list:
        return engine.add_to_charge_hours(
            plan, {}, 20.0, 0.0, 0.0, stamp, 1.0, False, False, True, battery_level=level, max_recommended_battery_level=90.0,
        )

    result = engine.run_job(snap, job)
    assert result.error is None, result.error
    assert result.value[2] == pytest.approx(expected, abs=0.03)
    assert plan.get(stamp, {"kWh": 0.0})["kWh"] == pytest.approx(booked + expected, abs=0.03)


def _trip_after_work(*, homecoming: datetime.time, trip: datetime.time, quarters: bool) -> tuple[CJPEngine, object]:
    """From 40 % at 01:00: work 07:00 to <homecoming> using 20 %, then a trip to 100 % at <trip> the same day, with a max
    recommended level of 80 %. 11 kW into 75 kWh."""
    settings = {
        **_work_and_trip_settings(trip, 60.0), "workday_homecoming_thursday": homecoming,
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=40, settings=settings, **PLUGGED_IN)
    if quarters:
        prices = snap.price_data["attributes"]["sensor.price"]
        for key in ("raw_today", "raw_tomorrow"):
            prices[key] = _quarters(prices[key])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def _booked_today(engine: CJPEngine) -> list[datetime.datetime]:
    return sorted(stamp for stamp in charge_hours(engine) if stamp.date() == DAY and engine.charge_hours[stamp]["kWh"] > 0)


def _clock(hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(DAY, datetime.time(hour, minute))


@pytest.mark.parametrize("quarters", [False, True])
def test_a_trip_after_work_with_too_little_time_at_home_is_charged_to_full_before_work(quarters: bool) -> None:
    """User decision: what does not fit between the homecoming and the trip lies before work, to 100 % there if that is
    needed (above the max recommended level), and the rest right before the trip. Two hours at 11 kW give 29 %, less than
    the 20 % work uses plus the 20 % above the max level."""
    engine, result = _trip_after_work(homecoming=datetime.time(16), trip=datetime.time(18), quarters=quarters)
    flow = _forecast(result)
    assert flow[_clock(7)] == pytest.approx(100.0, abs=0.7)
    assert flow[_clock(18)] == pytest.approx(100.0, abs=0.7)
    booked = _booked_today(engine)
    assert not [stamp for stamp in booked if _clock(7) <= stamp < _clock(16)], booked
    assert [stamp for stamp in booked if _clock(16) <= stamp < _clock(18)], booked


def test_the_periods_of_the_departure_hour_that_end_in_time_are_used() -> None:
    """Home at 16:00, the trip at 16:30: the quarters from 16:00 and 16:15 end before the departure."""
    engine, _ = _trip_after_work(homecoming=datetime.time(16), trip=datetime.time(16, 30), quarters=True)
    booked = _booked_today(engine)
    assert [stamp for stamp in booked if stamp >= _clock(16)] == [_clock(16), _clock(16, 15)], booked


@pytest.mark.parametrize("quarters", [False, True])
def test_an_hour_the_car_comes_home_in_gives_only_the_time_at_home(quarters: bool) -> None:
    """Home at 16:30: the 16:00 hour counts with the half hour the car is at home (5.5 of 11 kWh), on hourly prices as on
    quarters, so what no longer fits after the homecoming is booked elsewhere."""
    engine, _ = _trip_after_work(homecoming=datetime.time(16, 30), trip=datetime.time(18), quarters=quarters)
    in_the_hour = [engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine) if stamp.hour == 16]
    assert sum(in_the_hour) == pytest.approx(11.04 / 2, abs=0.05), _booked_today(engine)


@pytest.mark.parametrize("quarters", [False, True])
def test_a_later_trip_still_uses_the_hour_the_car_comes_home_in(quarters: bool) -> None:
    """Home at 16:30, the trip at 20:00: the last charging hour (17:00) is after the homecoming, so the walk back from it
    passes the 16:00 hour, where the car is at work at the full hour but at home from 16:30."""
    engine, _ = _trip_after_work(homecoming=datetime.time(16, 30), trip=datetime.time(20), quarters=quarters)
    booked = _booked_today(engine)
    in_the_hour = sum(engine.charge_hours[stamp]["kWh"] for stamp in booked if stamp.hour == 16)
    assert 0 < in_the_hour <= 11.04 / 2 + 0.05, booked  # the 17:00 hour holds the rest of what is above the max level
    assert not [stamp for stamp in booked if _clock(7) <= stamp < _clock(16)], booked
    at_home = sum(engine.charge_hours[stamp]["kWh"] for stamp in booked if _clock(16) <= stamp < _clock(20))
    assert at_home >= const.build_config(OPTIONS)["ev_car"]["battery_size"] * 0.2, booked


@pytest.mark.parametrize("quarters", [False, True])
def test_the_half_hour_at_home_is_not_booked_twice(quarters: bool) -> None:
    """Home at 16:30, the trip at 20:00, work done with what the battery holds and 16:00 the cheapest hour: the normal
    planner books the hour from the homecoming (16:30), and the part above the max level must use that same booking, or the
    half hour holds twice what the charger can give."""
    settings = {
        **_work_and_trip_settings(datetime.time(20), 60.0), "workday_homecoming_thursday": datetime.time(16, 30),
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=80, settings=settings, **PLUGGED_IN)
    prices = snap.price_data["attributes"]["sensor.price"]
    prices["raw_today"] = [
        {**row, "price": 0.01} if datetime.datetime.fromisoformat(row["hour"]).hour == 16 else row
        for row in prices["raw_today"]
    ]
    if quarters:
        for key in ("raw_today", "raw_tomorrow"):
            prices[key] = _quarters(prices[key])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    in_the_hour = {stamp: engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine) if stamp.hour == 16}
    assert 0 < sum(in_the_hour.values()) <= 11.04 / 2 + 0.05, in_the_hour


@pytest.mark.parametrize("quarters", [False, True])
def test_a_later_days_trip_homecoming_does_not_move_todays_homecoming_booking(quarters: bool) -> None:
    """The trip comes home two days later at 16:50. Its minutes must not count today, where work ends at 16:30: the rest
    of the plan would book from 16:50 beside the booking from 16:30 and fill the same time twice."""
    settings = {
        **_work_and_trip_settings(datetime.time(20), 60.0), "workday_homecoming_thursday": datetime.time(16, 30),
        "max_recommended_charge_limit_battery_level": 80.0,
        "trip_homecoming_date_time": datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(16, 50)),
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=10, settings=settings, **PLUGGED_IN)
    if quarters:
        prices = snap.price_data["attributes"]["sensor.price"]
        for key in ("raw_today", "raw_tomorrow"):
            prices[key] = _quarters(prices[key])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    in_the_hour = {stamp: engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine) if stamp.hour == 16}
    assert 0 < sum(in_the_hour.values()) <= 11.04 / 2 + 0.05, in_the_hour


def test_only_the_quarters_after_the_homecoming_are_used() -> None:
    engine, _ = _trip_after_work(homecoming=datetime.time(16, 30), trip=datetime.time(18), quarters=True)
    assert not [stamp for stamp in _booked_today(engine) if _clock(7) <= stamp < _clock(16, 30)], _booked_today(engine)


@pytest.mark.parametrize("quarters", [False, True])
def test_in_the_departure_hour_nothing_after_the_departure_is_booked(quarters: bool) -> None:
    """07:05, a trip at 07:30 to 100 % from 95 %: the car charges now. Nothing from 07:30 on, and no more than the minutes
    that are left give."""
    departure = _clock(7, 30)
    settings = {
        "trip_date_time": departure, "trip_homecoming_date_time": _clock(18), "trip_charge_procent": 100.0,
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(_clock(7, 5), level=95, settings=settings, **PLUGGED_IN)
    if quarters:
        prices = snap.price_data["attributes"]["sensor.price"]
        prices["raw_today"] = _quarters(prices["raw_today"])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    booked = _booked_today(engine)
    assert booked and all(stamp < departure for stamp in booked), booked
    assert booked[0] <= _clock(7, 5), booked  # it charges now
    assert sum(engine.charge_hours[stamp]["kWh"] for stamp in booked) <= MAX_WATT / 1000 * 25 / 60 + 0.05, booked


def test_a_late_trip_after_work_has_its_part_above_the_max_level_after_the_homecoming() -> None:
    """Work 07:00-16:00 and a trip at 19:00 to 100 % from a max level of 80 %: the three hours at home hold the 20 % above
    it, as with a trip at 18:00. Before, the hours before work came ahead of the two hours inside the buffer, so part of
    it lay before work. (The charge to 100 % before work is the cheap one the plan chooses either way: work uses 20 %.)"""
    def booked(trip: datetime.time) -> dict:
        engine, _ = _trip_after_work(homecoming=datetime.time(16), trip=trip, quarters=False)
        return {stamp: engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine)}

    late = booked(datetime.time(19))
    assert late == booked(datetime.time(18))
    battery = const.build_config(OPTIONS)["ev_car"]["battery_size"]
    assert sum(kwh for stamp, kwh in late.items() if _clock(16) <= stamp < _clock(19)) >= battery * 0.2


def _work_then_trip(
    start: float, work_km: float, target: float, *, trip: int = 20, cheap: tuple[int, ...] = (),
) -> tuple[dict, float, float]:
    """From <start> % at 01:00: work 07:00-16:00 (60 km are 20 %), then a trip to <target> % the same day, max
    recommended 80 %, daily minimum 30 %. 11 kW into 75 kWh. cheap: hours with a price near 0.
    Returns (the plan day, the forecast level at 07:00, at the trip)."""
    settings = {
        **_work_and_trip_settings(datetime.time(trip), work_km), "workday_homecoming_thursday": datetime.time(16),
        "trip_charge_procent": target, "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=start, settings=settings, **PLUGGED_IN)
    prices = snap.price_data["attributes"]["sensor.price"]
    prices["raw_today"] = [
        {**row, "price": 0.01} if datetime.datetime.fromisoformat(row["hour"]).hour in cheap else row
        for row in prices["raw_today"]
    ]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    flow = _forecast(result)
    return engine.charging_plan[0], flow[_clock(7)], flow[_clock(trip)]


@pytest.mark.parametrize(("start", "work_km", "target"), [(40, 60.0, 60.0), (40, 60.0, 70.0), (40, 60.0, 80.0), (70, 60.0, 70.0)])
def test_a_trip_after_work_is_not_charged_with_the_work_day_twice(start: float, work_km: float, target: float) -> None:
    """The charge before work serves the work day and the trip: the plan arrives at the trip on its target, not on the
    target plus what the work day still lacked, and reports no shortfall."""
    plan_day, at_work, at_trip = _work_then_trip(start, work_km, target)
    assert at_work >= 49.5
    assert at_trip == pytest.approx(target, abs=0.7)
    assert plan_day.get("departure_shortfall") is None


@pytest.mark.parametrize(("start", "work_km"), [(20, 60.0), (40, 120.0)])
def test_a_trip_after_work_that_the_plan_reaches_has_no_shortfall(start: float, work_km: float) -> None:
    """Here the max level before work and the hours after it leave the car above the 70 % target."""
    plan_day, _, at_trip = _work_then_trip(start, work_km, 70.0)
    assert at_trip >= 69.3
    assert plan_day.get("departure_shortfall") is None


def test_a_trip_to_full_after_work_that_the_plan_reaches_has_no_shortfall() -> None:
    engine, _ = _trip_after_work(homecoming=datetime.time(16), trip=datetime.time(18), quarters=False)
    assert engine.charging_plan[0].get("departure_shortfall") is None


def test_cheap_hours_after_work_leave_the_work_day_its_charge_before_work() -> None:
    """From 46 % the work day lacks 4 %, and the hours after the homecoming are nearly free with room for all of the trip's
    charge: they take it less those 4 %, which are charged before work and count for the trip too."""
    plan_day, at_work, at_trip = _work_then_trip(46, 60.0, 80.0, trip=22, cheap=(16, 17, 18, 19))
    assert at_work == pytest.approx(50.0, abs=0.7)
    assert at_trip == pytest.approx(80.0, abs=0.7)
    assert plan_day.get("departure_shortfall") is None


@pytest.mark.parametrize(("start", "gap"), [(40, 22.0), (10, 27.8)])
def test_a_trip_after_work_that_is_out_of_reach_misses_what_the_forecast_lacks(start: float, gap: float) -> None:
    """A work day using 50 % and a trip to 100 % two hours after it: what is missing is the trip's gap, and the reason is
    the hours, as 100 % is not above the limit."""
    plan_day, _, at_trip = _work_then_trip(start, 150.0, 100.0, trip=18)
    shortfall = plan_day["departure_shortfall"]
    assert shortfall["kind"] == "trip"
    assert shortfall["missing"] == pytest.approx(100.0 - at_trip, abs=1.5)
    assert shortfall["missing"] == pytest.approx(gap, abs=1.5)
    assert shortfall["reason"] == "hours"


def _trip_over_the_night(back: datetime.datetime) -> tuple[CJPEngine, list[datetime.datetime]]:
    """From 10 % at 01:00: work 07:00-16:00 today and on Friday, and a trip to 100 % from 18:00 today until <back>.
    Returns the engine and the booked hours."""
    settings = {
        **_work_and_trip_settings(datetime.time(18), 60.0), "workday_homecoming_thursday": datetime.time(16),
        "workday_friday": True, "workday_departure_friday": datetime.time(7), "workday_homecoming_friday": datetime.time(16),
        "workday_distance_needed_friday": 60.0, "trip_homecoming_date_time": back,
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=10, settings=settings, **PLUGGED_IN)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    return engine, sorted(stamp for stamp in charge_hours(engine) if engine.charge_hours[stamp]["kWh"] > 0)


def test_nothing_is_booked_while_the_car_is_on_a_trip_over_a_workday() -> None:
    """Friday is a workday, and the car is away on the trip until Saturday: nothing to charge for it, and no notice that
    the car won't be ready for that work day."""
    back = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(16, 50))
    engine, booked = _trip_over_the_night(back)
    assert not [stamp for stamp in booked if datetime.datetime.combine(DAY, datetime.time(18)) <= stamp < back], booked
    assert engine.charging_plan[1].get("departure_shortfall") is None


def test_a_workday_after_a_trip_home_in_the_night_is_charged_after_the_homecoming() -> None:
    """Back Friday at 05:00, work at 07:00: the charging for work lies in the hours the car is home, also inside the buffer
    before the departure, not in the night it is still away."""
    back = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(5))
    _, booked = _trip_over_the_night(back)
    assert not [stamp for stamp in booked if datetime.datetime.combine(DAY, datetime.time(18)) <= stamp < back], booked
    assert [stamp for stamp in booked if back <= stamp < back + datetime.timedelta(hours=2)] == [back, back + datetime.timedelta(hours=1)], booked


def test_the_last_pass_does_not_book_an_earlier_days_work_hours() -> None:
    """Friday needs more than the nights hold at 1 phase: the hours the car is at work on Thursday are not for it."""
    settings = {
        "workplan_charging": True,
        "workday_thursday": True, "workday_departure_thursday": datetime.time(7), "workday_homecoming_thursday": datetime.time(16),
        "workday_distance_needed_thursday": 30.0,
        "workday_friday": True, "workday_departure_friday": datetime.time(7), "workday_homecoming_friday": datetime.time(16),
        "workday_distance_needed_friday": 180.0,
        "max_recommended_charge_limit_battery_level": 100.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1)), level=5, settings=settings, **PLUGGED_IN)
    engine = CJPEngine(const.build_config({**OPTIONS, "charging_phases": 1.0}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    booked = sorted(stamp for stamp in charge_hours(engine) if engine.charge_hours[stamp]["kWh"] > 0)
    assert not [stamp for stamp in booked if _clock(7) <= stamp < _clock(16)], booked


def test_the_last_pass_books_the_hours_before_a_night_shift() -> None:
    """A shift 22:00-06:00: it ends the next morning, so at 00:30 on its day the car is at home. 180 km at 1 phase need
    the hours before 06:00 too."""
    settings = {
        "workplan_charging": True, "workday_thursday": True, "workday_departure_thursday": datetime.time(22),
        "workday_homecoming_thursday": datetime.time(6), "workday_distance_needed_thursday": 180.0,
        "max_recommended_charge_limit_battery_level": 100.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(0, 30)), level=5, settings=settings, **PLUGGED_IN)
    engine = CJPEngine(const.build_config({**OPTIONS, "charging_phases": 1.0}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    booked = [stamp for stamp in charge_hours(engine) if engine.charge_hours[stamp]["kWh"] > 0]
    assert [stamp for stamp in booked if _clock(1) <= stamp < _clock(6)], sorted(booked)
    assert engine.charging_plan[0].get("departure_shortfall") is None


def test_the_part_above_the_max_level_before_work_counts_in_the_charge_before_work() -> None:
    """Work 07:00-17:00 and a trip at 18:00: one hour at home holds 14 % of the 20 % above the max level, the rest lies
    before work. It fills the battery there with the rest of the charge, never past 100 %, and the 6 % the trip then
    lacks are told."""
    engine, _ = _trip_after_work(homecoming=datetime.time(17), trip=datetime.time(18), quarters=False)
    battery = const.build_config(OPTIONS)["ev_car"]["battery_size"]
    before_work = sum(engine.charge_hours[stamp]["kWh"] for stamp in _booked_today(engine) if stamp < _clock(7))
    # 60 % from 40 to 100, with the charging loss (5 %)
    assert before_work <= battery * 0.6 * 1.05 + 0.1, _booked_today(engine)
    shortfall = engine.charging_plan[0]["departure_shortfall"]
    assert (shortfall["kind"], shortfall["reason"]) == ("trip", "hours")
    assert shortfall["missing"] == pytest.approx(6.0, abs=1.0)


def test_the_trip_is_told_when_the_work_day_has_already_left() -> None:
    """12:00 with the car at work on 35 %: nothing can be charged before that work day any more, and its notice is past.
    The trip at 18:00 is what can still be told."""
    settings = {
        **_work_and_trip_settings(datetime.time(18), 60.0), "workday_homecoming_thursday": datetime.time(16),
        "max_recommended_charge_limit_battery_level": 80.0,
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12)), level=15, settings=settings)
    snap.states["device_tracker.ev"] = "not_home"
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    shortfall = engine.charging_plan[0]["departure_shortfall"]
    assert shortfall["kind"] == "trip", shortfall
    assert shortfall["set_departure"] == _clock(18)


def test_the_analysis_saves_one_departure_as_set_while_the_car_is_charged_after_it() -> None:
    """The plan's goto moves up to 2 hours later for a car still plugged in; the analysis saves the set departure once, not a later one too."""
    settings = {"workplan_charging": True, "workday_thursday": True, "workday_distance_needed_thursday": 150.0}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    for index, now_time in enumerate((datetime.time(6, 55), datetime.time(7, 5), datetime.time(9, 0))):
        snap = snapshot(datetime.datetime.combine(DAY, now_time), level=20, settings=settings, **PLUGGED_IN)
        if index == 0:
            assert engine.run_job(snap, engine.startup, {}).error is None
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        assert engine.run_job(snap, engine.analysis_check_departure).error is None
    departures = engine.analysis_db["departures"]
    assert len(departures) == 1
    assert departures[0]["departure"] == datetime.datetime.combine(DAY, datetime.time(7)).replace(tzinfo=TZ).timestamp()


def test_no_charging_after_departure_when_the_target_is_reached() -> None:
    engine, _ = _workday_engine(datetime.time(7, 30), level=90, km=60)
    assert engine.charger_action == "stop"
    assert not charge_hours(engine)


@pytest.mark.parametrize("departure", [datetime.time(7, 0), datetime.time(7, 30)])
def test_hours_added_when_charging_falls_short_stay_within_the_hour_capacity(departure: datetime.time) -> None:
    """Also with a departure at 07:30 an hour is booked once: no slots at :30 on top of the whole hours (up to 16.5 kWh in one hour)."""
    engine = _short_of_hours_engine(departure)
    hours = [timestamp for timestamp in charge_hours(engine) if timestamp.date() == DAY]
    assert hours
    assert not [timestamp for timestamp in hours if timestamp.minute], hours
    assert max(engine.charge_hours[timestamp]["kWh"] for timestamp in hours) <= MAX_WATT / 1000 + 0.01


def _cheap_power_engine(tomorrow: dict[int, float], very: float = 40.0, ultra: float = 90.0) -> CJPEngine:
    """Only 'Charge on cheap power' is on; today costs 1.0 all day, tomorrow `tomorrow` (hour -> price, other hours 1.0)."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    settings = {
        "cheap_grid_charging": True,
        "very_cheap_grid_charging_max_battery_level": very,
        "ultra_cheap_grid_charging_max_battery_level": ultra,
        "max_recommended_charge_limit_battery_level": 100.0,
        "typical_daily_distance": 0.0,
    }
    snap = snapshot(now, level=10, settings=settings, **PLUGGED_IN)
    attributes = snap.price_data["attributes"]["sensor.price"]
    next_day = DAY + datetime.timedelta(days=1)
    attributes["raw_today"] = [{"hour": datetime.datetime.combine(DAY, datetime.time(hour), tzinfo=TZ).isoformat(), "price": 1.0} for hour in range(24)]
    attributes["raw_tomorrow"] = [
        {"hour": datetime.datetime.combine(next_day, datetime.time(hour), tzinfo=TZ).isoformat(), "price": tomorrow.get(hour, 1.0)} for hour in range(24)
    ]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    return engine


def test_ultra_cheap_is_cheaper_than_very_cheap_also_with_a_negative_average() -> None:
    """The 15 lowest prices average -2.0 (paid to charge). An hour at that average is very cheap, not ultra cheap:
    ultra cheap is 25 % under the average (-2.5), where 75 % of -2.0 (-1.5) would be above it."""
    engine = _cheap_power_engine({hour: -2.0 for hour in range(15)})
    hours = charge_hours(engine)
    assert hours
    assert all(engine.charge_hours[timestamp].get("under_min_avg_price") for timestamp in hours)
    assert not [timestamp for timestamp in hours if engine.charge_hours[timestamp].get("half_min_avg_price")]
    # so the plan only charges to the very cheap level (40 %), not to the ultra cheap level (90 %)
    assert 10 + sum(engine.charge_hours[timestamp]["battery_level"] for timestamp in hours) == pytest.approx(40.0, abs=1.5)


def test_ultra_cheap_hours_with_a_negative_average_are_25_percent_under_it() -> None:
    """2 hours at -5.0, 8 at -3.0, 5 at -0.5: the average is -2.43, ultra cheap starts at -3.04.
    The -5.0 hours are ultra cheap, the -3.0 hours only very cheap (with 75 % of the average, -1.83, they were ultra cheap too)
    and the -0.5 hours are not cheap at all. Very cheap power charges to 40 %, ultra cheap to 90 %."""
    engine = _cheap_power_engine({**{hour: -5.0 for hour in range(2)}, **{hour: -3.0 for hour in range(2, 10)}, **{hour: -0.5 for hour in range(10, 15)}})
    tomorrow = DAY + datetime.timedelta(days=1)
    hours = {timestamp: engine.charge_hours[timestamp] for timestamp in charge_hours(engine) if timestamp.date() == tomorrow}
    by_price = {price: [data for data in hours.values() if data["Price"] == price] for price in (-5.0, -3.0, -0.5)}
    assert by_price[-5.0] and all(data.get("half_min_avg_price") for data in by_price[-5.0])
    assert by_price[-3.0] and all(data.get("under_min_avg_price") and not data.get("half_min_avg_price") for data in by_price[-3.0])
    assert not by_price[-0.5]
    # 10 % + the two ultra cheap hours (28 %) + a little of the very cheap ones: the very cheap level
    assert 10 + sum(data["battery_level"] for data in hours.values()) == pytest.approx(40.0, abs=1.5)


def test_the_ultra_cheap_limit_keeps_the_75_percent_for_a_positive_average() -> None:
    from custom_components.cable_juice_planner.utils.helpers import ultra_cheap_limit

    assert ultra_cheap_limit(2.0) == 2.0 * 0.75
    assert ultra_cheap_limit(0.0) == 0.0
    assert ultra_cheap_limit(-2.0) == pytest.approx(-2.5)


def test_the_low_forecast_price_of_ultra_cheap_follows_the_same_limit() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, **PLUGGED_IN)
    engine.run_job(snap, engine.startup, {})
    for minimum, ultra in ((2.0, 1.5), (-2.0, -2.5)):
        engine.kwh_avg_prices_db = {"min": [minimum]}
        result = engine.run_job(snap, engine.set_low_forecast_price)
        assert result.error is None, result.error
        assert result.attributes["charge_ultra_cheap_battery_level"]["low_forecast_price"] == pytest.approx(ultra, abs=0.01)


def _battery_level_with(state: str, history: list[tuple[float, str]], real: bool = False) -> float:
    """The planning level (real: the car's own level for measurements) when the car sensor says `state` and has had `history` (hours ago, state) before."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, **PLUGGED_IN)
    snap.states["sensor.ev_battery_level"] = state
    snap.buffers = {
        "sensor.ev_battery_level": sorted(((now - datetime.timedelta(hours=hours)).replace(tzinfo=TZ).timestamp(), value) for hours, value in history)
    }
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = engine.run_job(snap, engine.battery_level, real)
    assert result.error is None, result.error
    return result.value


def test_the_cars_own_level_for_measurements_still_looks_a_day_back() -> None:
    """Only the level the plan starts from has the 6 hour limit for a broken value; drive and charging measurements keep the last value of the day."""
    assert _battery_level_with("unavailable", [(8, "55"), (7, "unavailable")], real=True) == pytest.approx(55.0)
    assert _battery_level_with("nan", [(8, "55"), (7, "nan")], real=True) == pytest.approx(55.0)
    assert _battery_level_with("nan", [(30, "55"), (29, "nan")], real=True) == 0.0


@pytest.mark.parametrize("state", ["nan", "inf", "-inf", "abc"])
def test_a_broken_battery_level_is_the_last_known_one_for_6_hours(state: str) -> None:
    # 55 % until 3 hours ago, then the sensor gave something that is not a number
    assert _battery_level_with(state, [(7, "55"), (3, state)]) == pytest.approx(55.0)
    # a level that has not changed since before the window counts too (55 % from 20 hours ago, broken since 4 hours ago)
    assert _battery_level_with(state, [(20, "55"), (4, state), (1, state)]) == pytest.approx(55.0)


@pytest.mark.parametrize("state", ["nan", "inf", "-inf", "abc"])
def test_a_broken_battery_level_for_more_than_6_hours_starts_from_0(state: str) -> None:
    assert _battery_level_with(state, [(8, "55"), (7, state)]) == 0.0
    assert _battery_level_with(state, []) == 0.0
    # a number that was recorded as nan/inf is not a level either
    assert _battery_level_with(state, [(2, "nan"), (1, "inf")]) == 0.0


@pytest.mark.parametrize("state", ["unavailable", "unknown"])
def test_an_unavailable_battery_level_is_the_last_known_one_for_a_day(state: str) -> None:
    """A car that is asleep is unavailable for hours: its last level counts for a day (as before), then the plan starts from 0 %."""
    assert _battery_level_with(state, [(8, "55"), (7, state)]) == pytest.approx(55.0)
    assert _battery_level_with(state, [(23, "55"), (22, state)]) == pytest.approx(55.0)
    assert _battery_level_with(state, [(30, "55"), (29, state)]) == 0.0
    assert _battery_level_with(state, []) == 0.0
    assert _battery_level_with(state, [(2, "nan"), (1, "inf")]) == 0.0


def test_a_car_integration_that_is_not_loaded_gives_the_last_known_level_of_the_day() -> None:
    """No state at all for the sensor (e.g. Home Assistant is starting): the history is used like for an unavailable car."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))

    def level(history: list[tuple[float, str]]) -> float:
        snap = snapshot(now, **PLUGGED_IN)
        snap.states.pop("sensor.ev_battery_level")
        snap.buffers = {"sensor.ev_battery_level": sorted(((now - datetime.timedelta(hours=h)).replace(tzinfo=TZ).timestamp(), v) for h, v in history)}
        engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
        result = engine.run_job(snap, engine.battery_level)
        assert result.error is None, result.error
        return result.value

    assert level([(0.2, "55")]) == pytest.approx(55.0)
    assert level([(30, "55"), (29, "unavailable")]) == 0.0
    assert level([]) == 0.0


HOME_BATTERY_LEVEL = "sensor.home_battery_level"
MISSING = object()  # the sensor has no state at all


def _home_battery_level_with(
    state: object, discharge_above_needed: bool, history: tuple = (), entity_id: str = HOME_BATTERY_LEVEL
) -> float:
    """get_powerwall_battery_level() with the sensor in this state; history is (hours ago, state)."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, settings={"powerwall_discharge_above_needed": discharge_above_needed}, **PLUGGED_IN)
    if state is not MISSING:
        snap.states[HOME_BATTERY_LEVEL] = state
    snap.buffers = {HOME_BATTERY_LEVEL: sorted(((now - datetime.timedelta(hours=h)).replace(tzinfo=TZ).timestamp(), v) for h, v in history)}
    options = {**OPTIONS, "powerwall_watt_flow_entity_id": "sensor.home_battery_power", "powerwall_battery_level_entity_id": entity_id}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    result = engine.run_job(snap, engine.get_powerwall_battery_level)
    assert result.error is None, result.error
    return result.value


@pytest.mark.parametrize(("discharge_above_needed", "expected"), [(True, 100.0), (False, 0.0)])
@pytest.mark.parametrize("state", ["unavailable", "unknown", MISSING, "nan", "inf", "-inf", "abc"])
def test_an_unreadable_home_battery_level_follows_the_discharge_switch(state: object, discharge_above_needed: bool, expected: float) -> None:
    """User decision: without any level, 100 % with powerwall_discharge_above_needed on and 0 % with it off."""
    assert _home_battery_level_with(state, discharge_above_needed) == expected


@pytest.mark.parametrize("discharge_above_needed", [True, False])
def test_a_readable_home_battery_level_does_not_depend_on_the_discharge_switch(discharge_above_needed: bool) -> None:
    assert _home_battery_level_with("63", discharge_above_needed, history=[(2, "55")]) == pytest.approx(63.0)
    assert _home_battery_level_with("0", discharge_above_needed, history=[(2, "55")]) == 0.0


@pytest.mark.parametrize("discharge_above_needed", [True, False])
def test_the_last_known_home_battery_level_comes_before_the_switch(discharge_above_needed: bool) -> None:
    """Like the car's level: a day back when unavailable, unknown or missing, 6 hours back for a broken value."""
    fallback = 100.0 if discharge_above_needed else 0.0
    for state in ("unavailable", "unknown", MISSING):
        # a level that had not changed for more than a day counts until the sensor has been gone for a day
        assert _home_battery_level_with(state, discharge_above_needed, history=[(30, "55"), (2, "unavailable")]) == pytest.approx(55.0)
        assert _home_battery_level_with(state, discharge_above_needed, history=[(23, "55"), (22, "unavailable")]) == pytest.approx(55.0)
        assert _home_battery_level_with(state, discharge_above_needed, history=[(30, "55"), (29, "unavailable")]) == fallback
    for state in ("nan", "inf", "abc"):
        assert _home_battery_level_with(state, discharge_above_needed, history=[(3, "55"), (2, state)]) == pytest.approx(55.0)
        assert _home_battery_level_with(state, discharge_above_needed, history=[(8, "55"), (7, state)]) == fallback


@pytest.mark.parametrize("discharge_above_needed", [True, False])
def test_a_home_battery_without_a_level_sensor_counts_as_full(discharge_above_needed: bool) -> None:
    """No level sensor is a setup, not a failure: the switch and the reserve don't exist, and nothing changes."""
    assert _home_battery_level_with(MISSING, discharge_above_needed, entity_id="") == 100.0


def test_not_finite_prices_in_the_saved_price_database_are_dropped_on_load() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    database = _price_history()
    database["min"] = [float("nan"), 1.0, float("inf")]
    database["history"][15][DAY.weekday()] = [float("nan"), 2.5]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {"kwh_avg_prices": database}).error is None
    assert all(math.isfinite(value) for value in engine.kwh_avg_prices_db["min"])
    assert 1.0 in engine.kwh_avg_prices_db["min"]
    assert 2.5 in engine.kwh_avg_prices_db["history"][15][DAY.weekday()]
    assert all(math.isfinite(value) for value in engine.kwh_avg_prices_db["history"][15][DAY.weekday()])


def test_cheap_price_check_falls_back_to_the_saved_low_prices_and_survives_missing_ones() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0))), engine.startup, {})
    engine.kwh_avg_prices_db = {"min": [2.0]}
    # a price that is not a number makes the normal route fail: the saved minimum is used
    assert engine.cheap_price_check([], None, 1.4) == [True, True]
    assert engine.cheap_price_check([], None, 1.8) == [True, False]
    assert engine.cheap_price_check([], None, 2.5) == [False, False]
    engine.kwh_avg_prices_db = {}
    assert engine.cheap_price_check([], None, 1.0) == [False, False]


def test_a_good_battery_level_is_used_as_it_is() -> None:
    assert _battery_level_with("62.5", [(3, "40"), (1, "55")]) == pytest.approx(62.5)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "-inf"])
def test_prices_that_are_not_finite_numbers_are_never_planned(bad: float) -> None:
    """nan/inf rows are dropped like missing hours (no price history here): not planned at all, and no nan/inf in the plan."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, **PLUGGED_IN, settings={"charging_method": "weekly"})
    attributes = snap.price_data["attributes"]["sensor.price"]
    for row in attributes["raw_tomorrow"]:
        if int(row["hour"][11:13]) in (1, 2, 3):
            row["price"] = bad
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    tomorrow = DAY + datetime.timedelta(days=1)
    assert not [hour for hour in (1, 2, 3) if datetime.datetime.combine(tomorrow, datetime.time(hour)) in engine.grid_price_cache["prices"]]
    hours = charge_hours(engine)
    assert hours
    for timestamp in hours:
        assert all(math.isfinite(engine.charge_hours[timestamp][key]) for key in ("Price", "Cost", "kWh")), timestamp
    assert math.isfinite(engine.charge_hours["total_cost"])


def test_offline_prices_use_the_same_weekday() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now)
    snap.price_data = {"attributes": {}, "values": {}}
    snap.attributes = {}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history()})
    engine.run_job(snap, engine.get_grid_prices, True)
    prices = engine.grid_price_cache["prices"]
    assert engine.grid_price_cache["using_offline_prices"] is True
    for days in range(7):
        timestamp = now + datetime.timedelta(days=days)
        assert prices[timestamp] == pytest.approx(round(2.0 + timestamp.weekday() / 10 + days / 30, 2))


def test_price_history_never_stores_the_filled_hours() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now)
    rows = snap.price_data["attributes"]["sensor.price"]["raw_today"]
    snap.price_data["attributes"]["sensor.price"]["raw_today"] = [row for row in rows if row["hour"][11:13] not in ("14", "15", "16")]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history()}).error is None
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    assert engine.grid_price_cache["sources"][now.replace(hour=15)] == "database"
    # 21 real hours: the day is not stored, so the filled hours never become history
    assert engine.kwh_avg_prices_db["history"][15][DAY.weekday()] == _price_history()["history"][15][DAY.weekday()]


def test_price_history_averages_mixed_intervals_by_covered_duration() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12))
    snap = snapshot(now)
    rows = snap.price_data["attributes"]["sensor.price"]["raw_today"]
    snap.price_data["attributes"]["sensor.price"]["raw_today"] = [
        row for row in rows if row["hour"][11:13] != "12"
    ] + [
        {"hour": (now + datetime.timedelta(minutes=minute)).replace(tzinfo=TZ).isoformat(), "price": price}
        for minute, price in ((0, 0.1), (15, 0.2), (45, 0.4))
    ]
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history()}).error is None
    assert engine.run_job(snap, engine.update_grid_prices).error is None

    assert engine.kwh_avg_prices_db["history"][12][DAY.weekday()][0] == pytest.approx(0.225)


def test_price_history_never_stores_a_forecast_as_a_real_price() -> None:
    """A market without published prices (Energy Price Forecast in Finland, ...): today is only a forecast, nothing is stored."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    # (before the startup: it stores the day already)
    engine.price_provider.get_buy_real_prices = lambda: {}
    engine.price_provider.get_sell_real_prices = lambda: {}
    assert engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history()}).error is None
    assert engine.price_provider.get_buy_prices()  # the prices are there for the plan, only not as real prices
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    assert engine.kwh_avg_prices_db["history"][12][DAY.weekday()] == _price_history()["history"][12][DAY.weekday()]


def _assert_price_history_repaired(engine: CJPEngine, good: dict) -> None:
    today, other = DAY.weekday(), (DAY.weekday() + 1) % 7
    for name in ("history", "history_sell"):
        history = engine.kwh_avg_prices_db[name]
        assert all(isinstance(history[h][d], list) for h in range(24) for d in range(7))
        assert history[15][other] == good[name][15][other]
    # today's prices are stored again, in front of the old ones
    assert engine.kwh_avg_prices_db["history"][15][today][1:] == good["history"][15][today]
    assert engine.kwh_avg_prices_db["last_save"].date() == DAY


def test_price_history_nested_twice_is_repaired(caplog: pytest.LogCaptureFixture) -> None:
    """A version 2.0 database that an earlier migration wrapped once more ({hour: {weekday: {weekday: [...]}}})."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now)
    snap.price_data["attributes"]["sensor.price"].update(raw_tomorrow=[], tomorrow_valid=False, forecast=[])
    good = _price_history()
    broken = deepcopy(good)
    for name in ("history", "history_sell"):
        broken[name] = {h: {d: deepcopy(good[name][h]) for d in range(7)} for h in range(24)}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    started = engine.run_job(snap, engine.startup, {"kwh_avg_prices": broken})
    assert started.error is None, started.error
    assert "kwh_avg_prices" in started.db_saves
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    assert "Can't append KWH avg prices" not in caplog.text
    _assert_price_history_repaired(engine, good)

    # the hours without a provider price get the history of that weekday, not 0 + the daily adder
    # (not day 7: today's weekday now starts with today's price)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    prices = engine.grid_price_cache["prices"]
    for days in (1, 6):
        timestamp = now.replace(hour=17) + datetime.timedelta(days=days)
        assert engine.grid_price_cache["sources"][timestamp] == "database"
        assert prices[timestamp] == pytest.approx(round(2.0 + timestamp.weekday() / 10 + days / 30, 2))


def test_price_history_version_1_is_transformed() -> None:
    """Version 1.0 had one list per hour; every weekday starts with that list."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    good = _price_history()
    old = {**deepcopy(good), "version": 1.0}
    for name in ("history", "history_sell"):
        old[name] = {h: [2.5] * 3 for h in range(24)}
        for h in range(24):
            good[name][h] = {d: [2.5] * 3 for d in range(7)}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {"kwh_avg_prices": old}).error is None
    assert engine.run_job(snapshot(now), engine.update_grid_prices).error is None
    _assert_price_history_repaired(engine, good)


def test_failed_price_append_leaves_the_database_unchanged(caplog: pytest.LogCaptureFixture) -> None:
    """max/mean/min are not changed when storing the day fails halfway (they used to gain today's value every hour)."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {"kwh_avg_prices": _price_history()}).error is None
    engine.kwh_avg_prices_db.pop("last_save", None)
    engine.kwh_avg_prices_db["history"][15] = None
    before = deepcopy(engine.kwh_avg_prices_db)
    result = engine.run_job(snapshot(now), engine.update_grid_prices)
    assert result.error is None
    assert "Can't append KWH avg prices" in caplog.text
    assert engine.kwh_avg_prices_db == before
    assert "kwh_avg_prices" not in result.db_saves


@pytest.mark.parametrize(("fixed", "sign"), [(-1.0, -1.0), (1.0, 1.0)], ids=["hourly sell price", "fixed solar sell price"])
def test_history_sell_prices_get_the_adder_that_makes_a_sale_worth_less(fixed: float, sign: float) -> None:
    """Hours filled from the price history get the same daily adder as the provider forecasts: a buy price goes
    up, a sell price down (with a fixed solar sell price a sold kWh is worth fixed - hourly, so it goes up)."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now)
    engine = CJPEngine(const.build_config({**OPTIONS, "solar_sell_fixed_price": fixed}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history()}).error is None
    target = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(12))  # a Saturday: 2.5 in the history
    buy = engine.run_job(snap, engine._database_prices, "history", {}, 4)
    sell = engine.run_job(snap, engine._database_prices, "history_sell", {}, 4)
    assert buy.error is None and sell.error is None, (buy.error, sell.error)
    assert buy.value[target] == pytest.approx(2.5 + 2 / 30, abs=0.006)
    assert sell.value[target] == pytest.approx(2.5 + sign * 2 / 30, abs=0.006)


def test_the_engine_gives_the_price_provider_home_assistants_time_zone() -> None:
    """Price rows in UTC give the same prices as the same rows in local time: the engine passes the snapshot's time zone on."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))

    def buy_prices(utc: bool) -> dict:
        snap = snapshot(now)
        if utc:
            for key in ("raw_today", "raw_tomorrow", "forecast"):
                for row in snap.attributes["sensor.price"][key]:
                    row["hour"] = datetime.datetime.fromisoformat(row["hour"]).astimezone(datetime.timezone.utc).isoformat()
        engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
        assert engine.run_job(snap, engine.startup, {}).error is None
        assert engine.run_job(snap, engine.update_grid_prices).error is None
        return dict(engine.price_provider.get_buy_prices())

    local = buy_prices(False)
    assert local and buy_prices(True) == local


def test_sell_value_with_fixed_solar_sell_price() -> None:
    """A fixed price settles the difference to the hourly price: fixed - hourly, also negative."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.sell_value(5.0) == pytest.approx(5.0)
    engine = CJPEngine(const.build_config({**OPTIONS, "solar_sell_fixed_price": 1.0}), "cjp_test", TEXTS)
    assert engine.sell_value(5.0) == pytest.approx(-4.0)
    assert engine.sell_value(0.5) == pytest.approx(0.5)


@pytest.mark.parametrize("fixed", [-1.0, 1.0])
def test_solar_sell_price_with_fixed_price(fixed: float) -> None:
    """The solar kWh is worth what selling it would earn: the hourly sell price, or fixed - hourly."""
    options = {**OPTIONS, "production_entity_id": "sensor.solar", "solar_sell_fixed_price": fixed}
    now = datetime.datetime.combine(DAY, datetime.time(18, 0))
    snap = snapshot(now)
    snap.states["sensor.solar"] = "0"
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.get_solar_sell_price)
    assert result.error is None, result.error
    hourly = engine.price_provider.get_sell_price(now)["price"]
    assert result.value == pytest.approx(hourly if fixed == -1.0 else 1.0 - hourly, abs=0.001)
    if fixed != -1.0:
        assert result.value < 0.0  # 18:00 sells for more than the fixed price


def test_solcast_alone_when_there_is_no_solar_history() -> None:
    """A new installation has no solar history: Solcast alone, not averaged with an unknown 0 (0.75 x Solcast)."""
    options = {**OPTIONS, "production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.solcast_today"}
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    noon = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(12))  # a Saturday, not a workday
    snap = snapshot(now)
    snap.states["sensor.solar"] = "0"
    daily = [{"datetime": datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)]
    snap.forecast_dict = {"hourly": [{"datetime": noon.isoformat(), "condition": "sunny"}], "daily": daily}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.get_solar_kwh_forecast = lambda: {noon: (2.0, 0.5)}
    result = engine.run_job(snap, engine.local_energy_prediction)
    assert result.error is None, result.error
    assert engine.local_energy_prediction_db["solar_prediction_timestamps"][noon] == pytest.approx(2.0)


def _as_utc(moment: datetime.datetime) -> datetime.datetime:
    return moment.replace(tzinfo=TZ).astimezone(datetime.timezone.utc)


def test_weather_forecast_times_are_read_in_the_home_assistant_time_zone() -> None:
    """Home Assistant gives forecast times in UTC: 12:00 local (CEST) is 10:00 UTC, and a day starts at 22:00 UTC the day before."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    tomorrow = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(0))
    hourly = {"datetime": _as_utc(tomorrow.replace(hour=12)).isoformat(), "condition": "sunny"}
    daily = {"datetime": _as_utc(tomorrow).isoformat(), "condition": "rainy"}
    snap = snapshot(now)
    snap.forecast_dict = {"hourly": [hourly], "daily": [daily]}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    for moment, expected in (
        (tomorrow.replace(hour=12), hourly),
        (tomorrow.replace(hour=5), daily),
        (tomorrow - datetime.timedelta(hours=1), None),  # 23:00 the evening before is still the day before
    ):
        result = engine.run_job(snap, engine.get_forecast, snap.forecast_dict, moment)
        assert result.error is None, result.error
        assert result.value == expected


@pytest.mark.parametrize("stamp", ["2026-10-23T00:00:00+00:00", "2026-10-23T04:00:00+00:00", "2026-10-23T00:00:00-04:00"])
def test_a_daily_forecast_keeps_its_day_west_of_utc(stamp: str) -> None:
    """New York: a daily row stamped with the date at 00:00Z, the local midnight in UTC (04:00Z) and the local midnight keep the 23rd."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    daily = {"datetime": stamp, "condition": "rainy"}
    snap = snapshot(now)
    snap.tz = zoneinfo.ZoneInfo("America/New_York")
    snap.forecast_dict = {"hourly": [], "daily": [daily]}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    for moment, expected in ((datetime.datetime(2026, 10, 23, 5), daily), (datetime.datetime(2026, 10, 22, 23), None)):
        result = engine.run_job(snap, engine.get_forecast, snap.forecast_dict, moment)
        assert result.error is None, result.error
        assert result.value == expected


@pytest.mark.parametrize("period_start", [
    lambda noon: noon.replace(tzinfo=TZ).astimezone(datetime.timezone.utc),
    lambda noon: noon.replace(tzinfo=TZ),
    lambda noon: noon.replace(tzinfo=TZ).astimezone(datetime.timezone.utc).isoformat(),
], ids=["utc", "local-offset", "text"])
def test_solcast_hours_are_read_in_the_home_assistant_time_zone(period_start) -> None:
    """Solcast's period_start has its own offset: the hour of the price is the one in Home Assistant's time zone."""
    options = {**OPTIONS, "production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.solcast_today"}
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    snap = snapshot(now)
    snap.states["sensor.solar"] = "0"
    snap.solcast = {"sensor.solcast_today": [{"period_start": period_start(noon), "pv_estimate": 2.0}]}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.get_integration = lambda entity_id: "solcast_solar"
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert list(result.value) == [noon]


def test_solcast_keeps_the_first_row_of_a_repeated_hour() -> None:
    """The repeated hour of the autumn change has one key: the first row wins, like in the weather forecast."""
    options = {**OPTIONS, "production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.solcast_today"}
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    noon = datetime.datetime.combine(DAY, datetime.time(12))
    snap = snapshot(now)
    snap.states["sensor.solar"] = "0"
    snap.solcast = {"sensor.solcast_today": [{"period_start": noon, "pv_estimate": 1.0}, {"period_start": noon, "pv_estimate": 3.0}]}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.get_integration = lambda entity_id: "solcast_solar"
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert result.value[noon][0] == pytest.approx(1.0)


def test_is_day_uses_the_sun_in_the_home_assistant_time_zone() -> None:
    """Copenhagen 22 October (CEST): the sun is up about 07:50-18:10 local time, not 05:50-16:10."""
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12)))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    for hour, minute, expected in ((7, 0, False), (12, 0, True), (17, 30, True), (19, 0, False)):
        result = engine.run_job(snap, engine.is_day, datetime.datetime.combine(DAY, datetime.time(hour, minute)))
        assert result.error is None, result.error
        assert result.value is expected, (hour, minute)


def test_a_manual_public_charging_session_start_with_an_offset_is_converted() -> None:
    """A start given in UTC ({{ utcnow() }}) is stored as Home Assistant's local time."""
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12)))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    start = datetime.datetime.combine(DAY, datetime.time(10, 30))
    result = engine.run_job(snap, engine.manual_add_public_charging_session, _as_utc(start), battery_level_added=10.0, total_charging_cost=25.0)
    assert result.error is None, result.error
    assert result.value["status"] == "success", result.value
    assert result.value["data"]["Charging Session Start"] == start.isoformat()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"battery_level_added": float("nan"), "total_charging_cost": 25.0},
        {"battery_kwh_added": float("inf"), "total_charging_cost": 25.0},
        {"battery_level_begin": 10.0, "battery_level_end": float("nan"), "total_charging_cost": 25.0},
        {"battery_level_added": 10.0, "total_charging_cost": float("nan")},
        {"battery_level_added": 10.0, "total_charging_cost": float("inf")},
        {"battery_level_added": 10.0, "total_charging_cost": True},
    ],
)
def test_a_manual_public_charging_session_refuses_nan_inf_and_booleans_in_the_engine(kwargs) -> None:
    """The service schema is the first gate, the engine is the second: nan and inf pass every `<= 0` check."""
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12)))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    start = datetime.datetime.combine(DAY, datetime.time(10, 30))
    result = engine.run_job(snap, engine.manual_add_public_charging_session, _as_utc(start), add_to_history=True, **kwargs)
    assert result.error is None, result.error
    assert result.value["status"] == "error", result.value
    assert not engine.charging_history_db


@pytest.mark.parametrize(
    "kwargs",
    [
        {"battery_kwh_added": 1e-300, "total_charging_cost": 1e9},
        {"battery_kwh_added": 0.0004, "total_charging_cost": 50.0},
        {"battery_level_added": 1e-300, "total_charging_cost": 50.0},
    ],
)
def test_a_manual_public_charging_session_of_almost_no_energy_is_refused(kwargs) -> None:
    """The energy is stored with 3 decimals and the cost per kWh is divided by it: a hair of energy must not book the full price (or inf)."""
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12)))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    start = datetime.datetime.combine(DAY, datetime.time(10, 30))
    result = engine.run_job(snap, engine.manual_add_public_charging_session, _as_utc(start), add_to_history=True, **kwargs)
    assert result.error is None, result.error
    assert result.value["status"] == "error", result.value
    assert not engine.charging_history_db


def test_a_waiting_public_charge_is_not_booked_with_a_cost_that_is_nan() -> None:
    """nan is neither below the minimum nor above the maximum (the entity refuses it, this is a second guard): the charge keeps waiting."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off")
    assert engine.sensor_states["public_charging_session_done"] == "on"
    _public_job(engine, 45, engine.add_public_charging_session, level=65, port="on", cost=float("nan"))
    assert not [row for row in engine.charging_history_db.values() if row.get("public_cost") is not None]
    assert engine.sensor_states["public_charging_session_done"] == "on"
    assert len(engine.public_charging_sessions) >= 1


def test_wake_up_when_the_cars_last_update_is_not_a_time() -> None:
    """A last update that cannot be read means unknown: the car is woken up, not skipped for ever."""
    options = {**OPTIONS, "last_update_entity_id": "sensor.car_last_update"}
    now = datetime.datetime.combine(DAY, datetime.time(12, 10))
    snap = snapshot(now)
    snap.states["sensor.car_last_update"] = "garbage"
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    requests: list = []
    engine.fire_ev_request = requests.append
    result = engine.run_job(snap, engine.wake_up_ev)
    assert result.error is None, result.error
    assert requests == ["wake_up"]


@pytest.mark.parametrize(("minutes_ago", "wakes_up"), [(5, False), (30, True)])
def test_wake_up_reads_the_cars_last_update_in_the_home_assistant_time_zone(minutes_ago: int, wakes_up: bool) -> None:
    """The car's timestamp sensor is in UTC (2 hours behind in CEST): an update 5 minutes ago is recent, not 125 minutes old."""
    options = {**OPTIONS, "last_update_entity_id": "sensor.car_last_update"}
    now = datetime.datetime.combine(DAY, datetime.time(12, 10))
    snap = snapshot(now)
    snap.states["sensor.car_last_update"] = _as_utc(now - datetime.timedelta(minutes=minutes_ago)).isoformat()
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    requests: list = []
    engine.fire_ev_request = requests.append
    result = engine.run_job(snap, engine.wake_up_ev)
    assert result.error is None, result.error
    assert requests == (["wake_up"] if wakes_up else [])


# ---------------------------------------------------------------------------------------------------------------- #
# The solar forecast sources: Solcast's detailedHourly, and Forecast.Solar / Helios Forecast normalised to the same rows
# by utils/solar_forecast.py (the coordinator puts them under the configured sensor)
# ---------------------------------------------------------------------------------------------------------------- #

# a Saturday: no work day takes hours out of the solar prediction, and a week before the clocks go back (25 October)
SAT = DAY - datetime.timedelta(days=5)
SOLAR_OPTIONS = {**OPTIONS, "production_entity_id": "sensor.solar", "enable_selling_during_expensive_hours": False}
HELIOS_SENSOR = "sensor.helios_forecast_power_now"
FORECAST_SOLAR_SENSOR = "sensor.energy_production_today"


def _sun_kw(day: int, hour: int) -> float:
    """A sunny day: 0 at night, up to 4 kW at noon, a little less every day."""
    return round(max(0.0, 4.0 - abs(hour - 12) * 0.9) * (1 - 0.1 * day), 3) if 9 <= hour <= 16 else 0.0


def _solcast_rows(days: int = 3) -> dict[str, list]:
    """The detailedHourly rows of Solcast's day sensors (period_start: a datetime with the local offset)."""
    rows = {}
    for day, ending in enumerate(("today", "tomorrow", "day_3", "day_4")[:days]):
        date = SAT + datetime.timedelta(days=day)
        rows[f"sensor.solcast_{ending}"] = [
            {
                "period_start": datetime.datetime.combine(date, datetime.time(hour), tzinfo=TZ),
                "pv_estimate": _sun_kw(day, hour),
                "pv_estimate10": round(_sun_kw(day, hour) * 0.7, 3),
            }
            for hour in range(24)
        ]
    return rows


def _helios_wh_hours(days: int = 3) -> dict[str, float]:
    """The same forecast as Helios Forecast gives the Energy dashboard: Wh per UTC hour, keyed by its start."""
    return {
        datetime.datetime.combine(SAT + datetime.timedelta(days=day), datetime.time(hour), tzinfo=TZ).astimezone(datetime.UTC).isoformat(): _sun_kw(day, hour) * 1000
        for day in range(days)
        for hour in range(24)
    }


def _forecast_solar_wh_hours(first_key: int = 11, days: int = 2) -> dict[str, float]:
    """Forecast.Solar's Energy dashboard forecast: the key is the END of its period, so the value at <hour> is the
    energy of the hour before it. Today starts at first_key (no row for the hours before it), the forecast ends after
    the sunset of the last day (the free plan: today and tomorrow)."""
    keys = {}
    for day in range(days):
        date = SAT + datetime.timedelta(days=day)
        for hour in range(first_key if day == 0 else 8, 19):
            keys[datetime.datetime.combine(date, datetime.time(hour), tzinfo=TZ).isoformat()] = _sun_kw(day, hour - 1) * 1000
    return keys


def _solar_engine(forecast_entity: str, platform: str | None, rows: dict[str, list], weather: bool = True, now: datetime.datetime | None = None):
    """A started engine and a snapshot with the given solar forecast rows (snapshot.solcast) and platform."""
    now = now or datetime.datetime.combine(SAT, datetime.time(3, 30))
    engine = CJPEngine(const.build_config({**SOLAR_OPTIONS, "forecast_entity_id": forecast_entity}), "cjp_test", TEXTS)
    snap = snapshot(now)
    snap.states["sensor.solar"] = "0"
    snap.platforms = {forecast_entity: platform}
    daily = [{"datetime": datetime.datetime.combine(SAT + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)]
    # without weather the coordinator still gives the dict (with no forecasts in it)
    snap.forecast_dict = {"hourly": [], "daily": daily if weather else []}
    snap.solcast = rows
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


def _prediction(engine: CJPEngine, snap: Snapshot) -> tuple:
    result = engine.run_job(snap, engine.local_energy_prediction)
    assert result.error is None, result.error
    return result.value, deepcopy(engine.local_energy_prediction_db)


def _rows_from(wh_hours: dict[str, float], semantics: str) -> list[dict]:
    from custom_components.cable_juice_planner.utils.solar_forecast import rows_from_wh_hours

    return rows_from_wh_hours([wh_hours], semantics, TZ)


def test_solcast_rows_are_read_as_before() -> None:
    """Regression: the Solcast surplus per hour from detailedHourly of every day sensor is pv_estimate (kW over the
    hour) minus the consumption history (none here), keyed by the local hour, for every hour with a price."""
    engine, snap = _solar_engine("sensor.solcast_today", "solcast_solar", _solcast_rows())
    forecast = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert forecast.error is None
    expected = {datetime.datetime.combine(SAT + datetime.timedelta(days=day), datetime.time(hour)): _sun_kw(day, hour) for day in range(3) for hour in range(24)}
    # the prices cover today, tomorrow and two forecast days: every Solcast hour has one
    assert {key: value[0] for key, value in forecast.value.items()} == expected
    # rows under the selected sensor alone are not Solcast's day sensors: a Solcast sensor reads only <base>_<day>
    engine, snap = _solar_engine("sensor.solcast_today", "solcast_solar", {"sensor.solcast_today_x": _solcast_rows()["sensor.solcast_today"]})
    assert engine.run_job(snap, engine.get_solar_kwh_forecast).value == {}


@pytest.mark.parametrize(("production_price", "expected"), [(-1.0, 2.5), (4.0, 1.5)])
def test_a_forecast_hour_of_quarter_prices_sells_at_their_average(monkeypatch: pytest.MonkeyPatch, production_price: float, expected: float) -> None:
    """Never the first quarter for the whole hour."""
    engine, snap = _solar_engine("sensor.solcast_today", "solcast_solar", _solcast_rows())
    engine.config["solar"]["production_price"] = production_price
    start = datetime.datetime.combine(SAT + datetime.timedelta(days=1), datetime.time(0))
    quarters = {start + datetime.timedelta(minutes=15 * slot): (1.0, 2.0, 3.0, 4.0)[slot % 4] for slot in range(96)}
    monkeypatch.setattr(engine, "get_sell_prices", lambda *args, **kwargs: quarters)
    forecast = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert forecast.error is None, forecast.error
    assert sorted(forecast.value) == [start + datetime.timedelta(hours=hour) for hour in range(24)]  # the same hours as before
    assert [value[1] for value in forecast.value.values()] == pytest.approx([expected] * 24)


def _without_lookup_clock(value: Any) -> Any:
    """A copy of value without the clock stamps of the AI lookup, which are taken when the plan is published."""
    if isinstance(value, dict):
        return {key: _without_lookup_clock(item) for key, item in value.items() if key not in ("confirmed_at", "calculated_at")}
    if isinstance(value, (list, tuple)):
        return type(value)(_without_lookup_clock(item) for item in value)
    return value


def test_energy_platform_rows_plan_like_the_same_solcast_rows() -> None:
    """Helios Forecast's wh_hours, normalised by utils/solar_forecast.py, give exactly the prediction and the plan of the
    same numbers from Solcast: the engine reads both the same way."""
    helios_rows = _rows_from(_helios_wh_hours(), "start")
    assert len(helios_rows) == 72
    results = []
    for entity_id, platform, rows in (
        ("sensor.solcast_today", "solcast_solar", _solcast_rows()),
        (HELIOS_SENSOR, "helios_forecast", {HELIOS_SENSOR: helios_rows}),
    ):
        engine, snap = _solar_engine(entity_id, platform, rows)
        prediction = _prediction(engine, snap)
        plan = engine.run_job(snap, engine.charge_if_needed, True)
        assert plan.error is None, plan.error
        results.append((prediction, plan.states, plan.attributes))
    # the AI lookup stamps the real clock when it is published (confirmed_at, calculated_at): the two runs differ by
    # microseconds there and nowhere else, so those two stamps are compared for presence only
    assert _without_lookup_clock(results[1]) == _without_lookup_clock(results[0])
    for prediction, _states, attributes in results:
        lookup = attributes["current_charging_rule"]["lookup"]
        assert lookup["confirmed_at"] is not None
        assert lookup["calculated_at"] is not None
    # the forecast is really used: the noon hour of tomorrow is the forecast alone (no solar history yet)
    timestamps = results[0][0][1]["solar_prediction_timestamps"]
    assert timestamps[datetime.datetime.combine(SAT + datetime.timedelta(days=1), datetime.time(12))] == pytest.approx(_sun_kw(1, 12))


def test_a_sensor_of_another_integration_without_rows_has_no_forecast() -> None:
    engine, snap = _solar_engine("sensor.other_forecast", "open_meteo_solar_forecast", {})
    assert engine.run_job(snap, engine.get_solar_kwh_forecast).value == {}


def test_forecast_solar_rows_from_after_sunrise_keep_every_hour_in_its_place() -> None:
    """Regression check for the positional-list hazard BattMind had: no weather and a Forecast.Solar forecast whose
    first row is 11:00. The hours before it have no value (no known sun) and every later hour keeps its own time:
    the planner reads them by time (solar_prediction_timestamps), the day is their sum."""
    rows = _rows_from(_forecast_solar_wh_hours(first_key=11), "end")
    # the key at 11:00 has no start: the first row is 11:00-12:00
    assert rows[0]["period_start"] == datetime.datetime.combine(SAT, datetime.time(11), tzinfo=TZ)
    engine, snap = _solar_engine(FORECAST_SOLAR_SENSOR, "forecast_solar", {FORECAST_SOLAR_SENSOR: rows}, weather=False)
    (output, _), db = _prediction(engine, snap)
    timestamps = db["solar_prediction_timestamps"]
    today = [key for key in timestamps if key.date() == SAT]
    assert sorted(key.hour for key in today) == [11, 12, 13, 14, 15, 16]
    for key in today:
        assert timestamps[key] == pytest.approx(_sun_kw(0, key.hour))
    assert timestamps[datetime.datetime.combine(SAT, datetime.time(12))] == pytest.approx(4.0)
    assert output[datetime.datetime.combine(SAT, datetime.time(0))] == pytest.approx(sum(_sun_kw(0, hour) for hour in range(11, 17)), abs=0.001)
    # tomorrow is complete (the night period covers the morning), every sun hour at its own time
    tomorrow = SAT + datetime.timedelta(days=1)
    assert {key.hour: value for key, value in timestamps.items() if key.date() == tomorrow} == pytest.approx(
        {hour: _sun_kw(1, hour) for hour in range(9, 17)}
    )


@pytest.mark.parametrize("now_hour", ["sunrise", 12])
def test_only_what_is_left_of_the_current_hour_of_today_is_counted_in_part(now_hour) -> None:
    """At half past an hour that hour of today counts half; every other hour, today and later days, counts in full. Also
    when the clock is in the sunrise hour, where every day starts."""
    rows = {"sensor.solcast_today": _solcast_rows()["sensor.solcast_today"], "sensor.solcast_tomorrow": _solcast_rows()["sensor.solcast_tomorrow"]}
    if now_hour == "sunrise":
        engine, snap = _solar_engine("sensor.solcast_today", "solcast_solar", rows, weather=False)
        now_hour = engine.run_job(snap, engine.get_sun_events).value["sunrise"].hour
    now = datetime.datetime.combine(SAT, datetime.time(now_hour, 30))
    engine, snap = _solar_engine("sensor.solcast_today", "solcast_solar", rows, weather=False, now=now)
    (output, _), db = _prediction(engine, snap)
    timestamps = db["solar_prediction_timestamps"]
    for day in range(2):
        date = SAT + datetime.timedelta(days=day)
        expected = {
            hour: _sun_kw(day, hour) * (0.5 if day == 0 and hour == now_hour else 1.0)
            for hour in range(9, 17) if day > 0 or hour >= now_hour
        }
        assert {key.hour: value for key, value in timestamps.items() if key.date() == date and value > 0.0} == pytest.approx(expected, abs=0.001), date
        assert output[datetime.datetime.combine(date, datetime.time(0))] == pytest.approx(sum(expected.values()), abs=0.005)


def test_a_missing_forecast_solar_hour_mid_day_is_no_sun_and_moves_no_other_hour() -> None:
    wh_hours = _forecast_solar_wh_hours()
    tomorrow = SAT + datetime.timedelta(days=1)
    wh_hours[datetime.datetime.combine(tomorrow, datetime.time(13), tzinfo=TZ).isoformat()] = math.nan  # the energy of 12:00-13:00
    engine, snap = _solar_engine(FORECAST_SOLAR_SENSOR, "forecast_solar", {FORECAST_SOLAR_SENSOR: _rows_from(wh_hours, "end")}, weather=False)
    (output, _), db = _prediction(engine, snap)
    found = {key.hour: value for key, value in db["solar_prediction_timestamps"].items() if key.date() == tomorrow}
    assert found == pytest.approx({hour: _sun_kw(1, hour) for hour in range(9, 17) if hour != 12})
    assert output[datetime.datetime.combine(tomorrow, datetime.time(0))] == pytest.approx(sum(_sun_kw(1, hour) for hour in range(9, 17) if hour != 12), abs=0.001)


def test_the_days_after_the_forecast_without_weather_have_no_known_sun() -> None:
    """Forecast.Solar's free plan covers today and tomorrow: without weather the later days are 0 kWh (no known sun),
    never another day's sun; with weather they are planned from the stored solar history as without a forecast."""
    rows = {FORECAST_SOLAR_SENSOR: _rows_from(_forecast_solar_wh_hours(first_key=8), "end")}
    engine, snap = _solar_engine(FORECAST_SOLAR_SENSOR, "forecast_solar", rows, weather=False)
    (output, _), db = _prediction(engine, snap)
    for day in range(2, 8):
        date = SAT + datetime.timedelta(days=day)
        assert output[datetime.datetime.combine(date, datetime.time(0))] == 0.0
        assert not [key for key in db["solar_prediction_timestamps"] if key.date() == date]
    # the same days with weather and no forecast integration at all are predicted the same way
    with_weather, snap = _solar_engine(FORECAST_SOLAR_SENSOR, "forecast_solar", rows)
    without_forecast, plain = _solar_engine("", None, {})
    (forecast_days, _), _ = _prediction(with_weather, snap)
    (plain_days, _), _ = _prediction(without_forecast, plain)
    for day in range(2, 8):
        date = datetime.datetime.combine(SAT + datetime.timedelta(days=day), datetime.time(0))
        assert forecast_days[date] == plain_days[date]


def _public_job(engine: CJPEngine, minute: int, func, *args, level: float, port: str, cost: float = 0.0, location: str = "not_home",
                location_history: list | None = None, odometer: float | str | None = None, when: datetime.datetime | None = None,
                charger_meter: float | None = None):
    now = when or datetime.datetime.combine(DAY, datetime.time(12, minute))
    snap = snapshot(now, level=level, port=port, settings={"public_charging_session_cost": cost})
    snap.states["device_tracker.ev"] = location
    if odometer is not None:
        snap.states["sensor.ev_odometer"] = str(odometer)
    if charger_meter is not None:
        snap.states["sensor.charger_kwh"] = str(charger_meter)
    if location_history is not None:
        # (minutes before now, state)
        snap.buffers = {"device_tracker.ev": [(now.replace(tzinfo=TZ).timestamp() - ago * 60, value) for ago, value in location_history]}
    result = engine.run_job(snap, func, *args)
    assert result.error is None, result.error
    return result


def test_public_charging_session_still_charging_is_not_in_the_queue() -> None:
    """A second public charge starts before the first one's cost is entered: only finished charges wait for a cost."""
    engine = _loss_engine()
    queue = lambda: engine.sensor_attrs.get("public_charging_session_done", {}).get("public_charging_session")  # noqa: E731
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off")
    assert engine.sensor_states["public_charging_session_done"] == "on"
    # plugged in again away from home, the first charge's cost not entered yet
    _public_job(engine, 40, engine.public_charging_session, "on", level=65, port="on")
    assert len(engine.public_charging_sessions) == 2
    assert [s["added_percentage"] for s in queue()] == [40]
    # a restart while charging: the queue still leaves out the charge in progress
    restarted = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    runtime = {"public_charging_session_done": "on", "public_charging_session": deepcopy(engine.public_charging_sessions)}
    assert _public_job(restarted, 41, restarted.startup, {"runtime": runtime}, level=66, port="on")
    assert [s["added_percentage"] for s in restarted.sensor_attrs["public_charging_session_done"]["public_charging_session"]] == [40]
    assert restarted.sensor_states["public_charging_session_done"] == "on"
    # entering the first cost adds it and keeps the charge in progress
    _public_job(engine, 45, engine.add_public_charging_session, level=65, port="on", cost=120.0)
    assert engine.sensor_states["public_charging_session_done"] == "off"
    assert engine.public_charging_sessions == [{"start_battery_level": 65.0, "start_odometer": 25000.0}]
    assert queue() is None
    public = [row for row in engine.charging_history_db.values() if row.get("public_cost")]
    assert [(row["percentage"], row["public_cost"]) for row in public] == [(40.0, 120.0)]
    # the second charge ends and waits for its cost
    _public_job(engine, 50, engine.public_charging_session, "off", level=90, port="off")
    assert engine.sensor_states["public_charging_session_done"] == "on"
    assert [s["added_percentage"] for s in queue()] == [25]


def _public_queue(engine: CJPEngine) -> list | None:
    return engine.sensor_attrs.get("public_charging_session_done", {}).get("public_charging_session")


def test_a_public_charging_session_left_open_at_home_is_not_reused_later() -> None:
    """The car integration reported the port before the location turned home (one update, 3 ms apart): a session
    started at home. Its end at home must drop it, so a port opened by mistake away from home days later doesn't
    measure from that old level (59 % -> 76 % without any charging)."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=59, port="on", odometer=25000)  # still not_home
    assert len(engine.public_charging_sessions) == 1
    _public_job(engine, 5, engine.public_charging_session, "off", level=59, port="off", location="home", odometer=25000)
    assert engine.public_charging_sessions == []
    # two days later: charged at home, driven 200 km, the port opened and closed by mistake at someone else's home
    later = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(10, 37, 16))
    _public_job(engine, 0, engine.public_charging_session, "on", level=76, port="on", odometer=25200, when=later)
    result = _public_job(engine, 0, engine.public_charging_session, "off", level=76, port="off", odometer=25200, when=later + datetime.timedelta(seconds=10))
    assert engine.public_charging_sessions == []
    assert engine.sensor_states.get("public_charging_session_done") != "on"
    assert not result.mobile_notifications


def test_a_session_still_open_when_plugged_in_at_home_is_dropped() -> None:
    """Plugged in at home while a session away from home is still open: the car charges at home, not away."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=59, port="on")
    _public_job(engine, 30, engine.public_charging_session, "on", level=59, port="on", location="home")
    assert engine.public_charging_sessions == []


@pytest.mark.parametrize(
    ("location", "location_history", "dropped"),
    [
        ("unknown", [], False),
        ("unavailable", [], False),
        ("unavailable", [(60, "not_home")], False),  # the last known location is away: the charge ends there
        ("unavailable", [(60, "home")], True),  # the last known location of the past day is home, like _is_not_home
    ],
)
def test_a_session_still_open_is_only_dropped_when_the_car_is_known_to_be_home(location: str, location_history: list, dropped: bool) -> None:
    """Only a car known to be home drops an open session; an unknown location changes nothing."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", location=location, location_history=location_history)
    if dropped:
        assert engine.public_charging_sessions == []
    elif location_history:
        assert [s["added_percentage"] for s in _public_queue(engine)] == [40]
    else:
        assert engine.public_charging_sessions == [{"start_battery_level": 30.0, "start_odometer": 25000.0}]


def test_only_the_open_session_is_dropped_at_home() -> None:
    """A charge waiting for its cost and a newer one still open: a port change at home drops only the open one."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off")
    waiting = deepcopy(_public_queue(engine))
    _public_job(engine, 40, engine.public_charging_session, "on", level=65, port="on")  # started away, location late
    result = _public_job(engine, 45, engine.public_charging_session, "off", level=65, port="off", location="home")
    assert engine.public_charging_sessions == waiting
    assert _public_queue(engine) == waiting
    assert engine.sensor_states["public_charging_session_done"] == "on"
    assert "runtime" in result.db_saves


def test_a_session_dropped_after_a_drive_is_saved_while_another_waits() -> None:
    """Dropping the open session after a drive is saved, also when a finished charge still waits for its cost."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", odometer=25000)
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", odometer=25000)
    waiting = deepcopy(_public_queue(engine))
    _public_job(engine, 40, engine.public_charging_session, "on", level=65, port="on", odometer=25010)
    result = _public_job(engine, 50, engine.public_charging_session, "off", level=80, port="off", odometer=25200)
    assert engine.public_charging_sessions == waiting
    assert engine.sensor_states["public_charging_session_done"] == "on"
    assert "runtime" in result.db_saves


def test_an_unavailable_odometer_at_the_end_is_not_its_last_known_value() -> None:
    """The odometer must be read live at both ends: a last known value from before the drive is not a drive."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", odometer=25200)
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, level=70, port="off")
    snap.states["device_tracker.ev"] = "not_home"
    snap.states["sensor.ev_odometer"] = "unavailable"
    snap.buffers = {"sensor.ev_odometer": [(now.replace(tzinfo=TZ).timestamp() - 3600, "25000")]}
    assert engine.run_job(snap, engine.public_charging_session, "off").error is None
    assert [s["added_percentage"] for s in _public_queue(engine)] == [40]


def test_a_public_charging_session_is_not_measured_across_a_drive() -> None:
    """A car can't drive while it charges: a moved odometer means the session's end was missed."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=59, port="on", odometer=25000)
    # the end was never seen (the car was offline); later it ends away from home after a drive
    result = _public_job(engine, 30, engine.public_charging_session, "off", level=76, port="off", odometer=25200)
    assert engine.public_charging_sessions == []
    assert engine.sensor_states.get("public_charging_session_done") != "on"
    assert not result.mobile_notifications
    # plugged in away while an old session is still open: the drive since starts a new session from the level now
    _public_job(engine, 35, engine.public_charging_session, "on", level=59, port="on", odometer=25200)
    _public_job(engine, 40, engine.public_charging_session, "on", level=50, port="on", odometer=25300)
    assert engine.public_charging_sessions == [{"start_battery_level": 50.0, "start_odometer": 25300.0}]
    _public_job(engine, 50, engine.public_charging_session, "off", level=80, port="off", odometer=25300.4)  # within the tolerance
    assert [s["added_percentage"] for s in _public_queue(engine)] == [30]


@pytest.mark.parametrize("odometer", ["unavailable", "not a number"])
def test_a_public_charging_session_without_an_odometer_is_measured(odometer: str) -> None:
    """No odometer reading is not a drive: the session counts like before."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", odometer=odometer)
    assert engine.public_charging_sessions == [{"start_battery_level": 30.0}]
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", odometer=25000)
    assert [s["added_percentage"] for s in _public_queue(engine)] == [40]


def test_a_finished_public_charge_waits_for_its_cost_at_home_and_days_later() -> None:
    """A charge that ended away from home keeps waiting for its cost: driving home, port changes at home and an
    end away from home without an open session don't change it, and its cost can be entered days later."""
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", odometer=25000)
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", odometer=25000, charger_meter=500)
    waiting = deepcopy(_public_queue(engine))
    assert [s["added_percentage"] for s in waiting] == [40]
    # driven home: plugged in and unplugged at home
    _public_job(engine, 50, engine.public_charging_session, "on", level=65, port="on", location="home", odometer=25040)
    _public_job(engine, 55, engine.public_charging_session, "off", level=80, port="off", location="home", odometer=25040)
    # a port closing away from home that never opened there (its opening came with an unknown location)
    _public_job(engine, 59, engine.public_charging_session, "off", level=75, port="off", odometer=25060)
    assert _public_queue(engine) == waiting
    assert engine.sensor_states["public_charging_session_done"] == "on"
    # the cost entered at home two days later
    later = datetime.datetime.combine(DAY + datetime.timedelta(days=2), datetime.time(19, 0))
    _public_job(engine, 0, engine.add_public_charging_session, level=60, port="on", location="home", odometer=25100, cost=120.0, when=later,
                charger_meter=530)
    assert engine.sensor_states["public_charging_session_done"] == "off"
    public = {key: row for key, row in engine.charging_history_db.items() if row.get("public_cost")}
    assert [(row["percentage"], row["public_cost"]) for row in public.values()] == [(40.0, 120.0)]
    # booked when the charge ended, with its own odometer and charger meter, not those of two days later
    ended = datetime.datetime.combine(DAY, datetime.time(12, 30))
    assert list(public) == [ended]
    assert public[ended]["ended"] == "12:30"
    assert public[ended]["odometer"] == 25000
    assert (public[ended]["start_charger_meter"], public[ended]["end_charger_meter"]) == (500.0, 500.0)


def test_a_waiting_public_charge_stored_without_odometer_is_booked_at_its_own_time() -> None:
    """A charge waiting from before its odometer and charger meter were stored (or restored from PyScript with an
    ISO time): booked at its own end time without the odometer of today, which the history fills in on start."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    waiting = [{"start_battery_level": 30.0, "end_battery_level": 70.0, "added_percentage": 40.0, "timestamp": "2026-10-20T18:15:00"}]
    runtime = {"public_charging_session_done": "on", "public_charging_session": waiting}
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {"runtime": runtime}).error is None
    _public_job(engine, 0, engine.add_public_charging_session, level=60, port="on", location="home", odometer=25100, cost=90.0)
    public = {key: row for key, row in engine.charging_history_db.items() if row.get("public_cost")}
    assert list(public) == [datetime.datetime(2026, 10, 20, 18, 15)]
    assert "odometer" not in public[datetime.datetime(2026, 10, 20, 18, 15)]


@pytest.mark.parametrize(
    ("ended", "expected"),
    [
        ("2026-10-22T08:15:00+00:00", datetime.datetime(2026, 10, 22, 10, 15)),  # aware: converted to local time (CEST)
        ("2026-10-23T09:00:00", None),  # in the future: booked now
        ("not a time", None),
        (None, None),
    ],
)
def test_the_booking_time_of_a_waiting_public_charge(ended: str | None, expected: datetime.datetime | None) -> None:
    """Without a usable end time the charge is booked when its cost is entered, like before; the charger meter then
    comes from now too."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    waiting = [{"start_battery_level": 30.0, "end_battery_level": 70.0, "added_percentage": 40.0, "timestamp": ended}]
    runtime = {"public_charging_session_done": "on", "public_charging_session": waiting}
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {"runtime": runtime}).error is None
    _public_job(engine, 40, engine.add_public_charging_session, level=60, port="on", location="home", cost=90.0, charger_meter=777)
    public = {key: row for key, row in engine.charging_history_db.items() if row.get("public_cost")}
    assert list(public) == [expected or datetime.datetime.combine(DAY, datetime.time(12, 40))]
    assert next(iter(public.values()))["start_charger_meter"] == 777.0


def test_the_recalculation_of_this_hour_leaves_a_public_charge_alone() -> None:
    """A public charge that ended earlier in the hour of a charge at home is not merged into it."""
    engine = _loss_engine()
    public_key = datetime.datetime.combine(DAY, datetime.time(12, 5))
    home_key = datetime.datetime.combine(DAY, datetime.time(12, 30))
    public_row = {
        "percentage": 40.0, "kWh": 30.0, "kWh_from_public": 30.0, "kWh_from_local_energy": 0.0, "solar_kwh_of_local_energy": 0.0,
        "powerwall_kwh_of_local_energy": 0.0, "cost": 120.0, "public_cost": 120.0, "unit": 4.0, "emoji": "🧾",
        "start_charger_meter": 500.0, "end_charger_meter": 500.0, "ended": "12:05", "charging_type": "public_charging",
    }
    engine.charging_history_db[public_key] = deepcopy(public_row)
    engine.charging_history_db[home_key] = {
        "percentage": 5.0, "kWh": 4.0, "cost": 8.0, "unit": 2.0, "emoji": "", "ended": "12:50",
        "start_charger_meter": 500.0, "end_charger_meter": 504.0, "charging_type": ["planned"],
    }
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 59)))
    snap.states["sensor.charger_kwh"] = "504"
    assert engine.run_job(snap, engine.charging_history_recalc_price).error is None
    assert engine.charging_history_db[public_key] == public_row
    assert engine.charging_history_db[home_key]["start_charger_meter"] == 500.0


def test_a_public_charge_never_overwrites_a_history_entry_at_the_same_time() -> None:
    engine = _loss_engine()
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on")
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off")
    ended = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine.charging_history_db[ended] = {"percentage": 5.0, "kWh": 4.0, "cost": 8.0, "unit": 2.0, "emoji": "", "ended": "12:45"}
    _public_job(engine, 40, engine.add_public_charging_session, level=70, port="off", cost=120.0)
    assert engine.charging_history_db[ended]["cost"] == 8.0
    assert engine.charging_history_db[ended + datetime.timedelta(seconds=1)]["public_cost"] == 120.0


def test_an_autumn_night_with_25_price_rows_is_planned_with_one_price_for_the_repeated_hour() -> None:
    """The clock repeats 02:00 once a year: both rows share one naive key, one of them is used and nothing breaks."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, **PLUGGED_IN, settings={"charging_method": "weekly"})
    rows = snap.price_data["attributes"]["sensor.price"]["raw_tomorrow"]
    stamp = [row["hour"] for row in rows if row["hour"][11:13] == "02"][0]
    rows.insert(3, {"hour": stamp, "price": 0.123})
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    tomorrow_2 = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(2))
    assert engine.grid_price_cache["prices"][tomorrow_2] in (pytest.approx(0.12, abs=0.01), pytest.approx(0.82, abs=0.01))
    hours = charge_hours(engine)
    assert hours
    assert math.isfinite(engine.charge_hours["total_cost"])


def _public_job_with_level(engine: CJPEngine, minute: int, state: str, *, level: str, port: str) -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, minute))
    snap = snapshot(now, port=port)
    snap.states["sensor.ev_battery_level"] = level
    snap.states["device_tracker.ev"] = "not_home"
    result = engine.run_job(snap, engine.public_charging_session, state)
    assert result.error is None, result.error


def test_a_car_driven_down_to_0_percent_counts_in_a_public_charging_session() -> None:
    engine = _loss_engine()
    _public_job_with_level(engine, 0, "on", level="0", port="on")
    _public_job_with_level(engine, 30, "off", level="60", port="off")
    assert [s["added_percentage"] for s in engine.sensor_attrs["public_charging_session_done"]["public_charging_session"]] == [60]


def test_a_public_charging_session_without_a_battery_level_is_not_measured() -> None:
    """No level at all (car integration down, nothing in the last day) is not a 0 % level."""
    engine = _loss_engine()
    _public_job_with_level(engine, 0, "on", level="unavailable", port="on")
    _public_job_with_level(engine, 30, "off", level="60", port="off")
    assert engine.public_charging_sessions == []
    assert engine.sensor_states.get("public_charging_session_done") != "on"
    _public_job_with_level(engine, 40, "on", level="30", port="on")
    _public_job_with_level(engine, 50, "off", level="unavailable", port="off")
    assert engine.public_charging_sessions == []
    assert engine.sensor_states.get("public_charging_session_done") != "on"


def test_the_battery_level_for_measurements_can_be_unknown_instead_of_0() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, **PLUGGED_IN)
    snap.states["sensor.ev_battery_level"] = "unavailable"
    assert engine.run_job(snap, engine.battery_level, True, None).value is None
    assert engine.run_job(snap, engine.battery_level, True).value == 0.0
    snap.states["sensor.ev_battery_level"] = "0"
    assert engine.run_job(snap, engine.battery_level, True, None).value == 0.0


@pytest.mark.parametrize(
    ("location_entity", "location", "location_history", "detected"),
    [
        ("device_tracker.ev", "not_home", None, True),
        ("device_tracker.ev", "Work", None, True),  # another zone is away too
        ("device_tracker.ev", "home", None, False),
        ("", "not_home", None, False),  # no location entity: the charger can't tell, its status comes minutes after the car's port
        ("device_tracker.missing", "not_home", None, False),  # the configured entity is gone from Home Assistant
        ("device_tracker.ev", "unknown", None, False),
        ("device_tracker.ev", "unavailable", [], False),
        ("device_tracker.ev", "unavailable", [(60, "home")], False),
        ("device_tracker.ev", "unavailable", [(60, "not_home")], True),  # the last known location
    ],
)
def test_public_charging_session_needs_a_known_location(location_entity: str, location: str, location_history: list | None, detected: bool) -> None:
    """Only a car known to be away gets a public charge; no or an unknown location never starts or ends one."""
    engine = CJPEngine(const.build_config({**OPTIONS, "location_entity_id": location_entity}), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {}).error is None
    _public_job(engine, 0, engine.public_charging_session, "on", level=30, port="on", location=location, location_history=location_history)
    assert bool(engine.public_charging_sessions) is detected
    _public_job(engine, 30, engine.public_charging_session, "off", level=70, port="off", location=location, location_history=location_history)
    assert (engine.sensor_states.get("public_charging_session_done") == "on") is detected
    assert bool(engine.sensor_attrs.get("public_charging_session_done", {}).get("public_charging_session")) is detected


def test_no_public_charging_without_a_location() -> None:
    """The location removed: a waiting session isn't restored (no entity to enter its cost), the port starts none."""
    engine = CJPEngine(const.build_config({**OPTIONS, "location_entity_id": ""}), "cjp_test", TEXTS)
    waiting = [{"start_battery_level": 30.0, "end_battery_level": 70.0, "added_percentage": 40.0, "timestamp": datetime.datetime.combine(DAY, datetime.time(0, 30))}]
    runtime = {"public_charging_session_done": "on", "public_charging_session": waiting}
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {"runtime": runtime}).error is None
    assert engine.public_charging_sessions == []
    assert not engine.get_public_charging_session_done()
    assert "public_charging_session_done" not in engine.sensor_states
    _public_job(engine, 0, engine.ev_port_changed, "on", "off", level=30, port="on")
    _public_job(engine, 30, engine.ev_port_changed, "off", "on", level=70, port="off")
    assert engine.public_charging_sessions == []
    assert "public_charging_session_done" not in engine.sensor_states


SOLAR_OPTIONS = {**OPTIONS, "production_entity_id": "sensor.solar", "allow_grid_charging_above_solar_available": -100.0}


def _amps_rows(table: str) -> list[tuple[int, int, int, int]]:
    import re

    return [tuple(int(v) for v in m.groups()) for m in re.finditer(r"^\| (\d+) W \| (\d+) A \| (\d) \| (\d+) W \|$", table, re.MULTILINE)]


def _check_table_against_schedule(engine: CJPEngine, limit: float, rows: list[tuple[int, int, int, int]]) -> None:
    """Every row is where calc_charging_amps (called with the inverter limit, like the schedule) switches to it."""
    previous_watt = 0
    for start, amps, _phase, watt in rows:
        above = engine.calc_charging_amps(start - 100.0 + 1, max_allowed=limit)
        below = engine.calc_charging_amps(start - 100.0 - 1, max_allowed=limit)
        assert (above[0], above[3]) == (amps, watt)
        assert below[3] == previous_watt
        previous_watt = watt
    # the last row takes every larger surplus: no step above it is ever chosen
    assert engine.calc_charging_amps(100000.0, max_allowed=limit)[3] == previous_watt


def test_charging_amps_table_follows_the_solar_steps() -> None:
    """The dashboard table starts each step where calc_charging_amps switches to it (surplus + allowed difference)."""
    engine = CJPEngine(const.build_config({**SOLAR_OPTIONS, "inverter_discharging_power_limit": 20000.0}), "cjp_test", TEXTS)
    table = engine.charging_amps_table()
    assert table is not None
    assert "-100 W" in table.splitlines()[0]
    rows = _amps_rows(table)
    # 1 phase 6-16 A on 230 V, then 3 phases from the first step above what 1 phase gives (3680 W)
    assert rows[0] == (1455, 6, 1, 1380)
    assert (4010, 6, 3, 4140) in rows
    assert rows[-1] == (10795, 16, 3, 11040)
    assert "| – | 0 A | – | 0 W |" in table
    _check_table_against_schedule(engine, 20000.0, rows)


def test_charging_amps_table_stops_at_the_inverter_limit() -> None:
    """The schedule passes the inverter limit as max_allowed, so steps above it can never be chosen."""
    engine = CJPEngine(const.build_config(SOLAR_OPTIONS), "cjp_test", TEXTS)
    limit = engine.config["solar"]["inverter_discharging_power_limit"]
    assert limit == 5000.0
    rows = _amps_rows(engine.charging_amps_table())
    assert rows[-1] == (4585, 7, 3, 4830)  # 8 A on 3 phases (5520 W) is above the limit
    assert all(watt <= limit for *_rest, watt in rows)
    _check_table_against_schedule(engine, limit, rows)


def test_charging_amps_table_with_an_inverter_limit_below_the_first_step() -> None:
    """calc_charging_amps raises a limit below the first step to the 0 A step: no charging, only the 0 A row."""
    engine = CJPEngine(const.build_config({**SOLAR_OPTIONS, "inverter_discharging_power_limit": 1000.0}), "cjp_test", TEXTS)
    table = engine.charging_amps_table()
    assert _amps_rows(table) == []
    assert "| – | 0 A | – | 0 W |" in table
    assert engine.calc_charging_amps(100000.0, max_allowed=1000.0)[3] == 0.0


def test_charging_amps_table_uses_the_allowed_difference() -> None:
    engine = CJPEngine(const.build_config({**SOLAR_OPTIONS, "allow_grid_charging_above_solar_available": 0.0}), "cjp_test", TEXTS)
    table = engine.charging_amps_table()
    assert _amps_rows(table)[0] == (1355, 6, 1, 1380)
    assert "0 W" in table.splitlines()[0]


@pytest.mark.parametrize(
    ("options", "watt"),
    [
        ({}, 1380.0),  # 3 phases: starts on 1 phase, 6 A
        ({"charging_phases": 1.0}, 1380.0),
        ({"charger_limit_phases": 1.0}, 1380.0),  # a 3 phase car on a 1 phase charger
        ({"charger_limit_phases": 1.0, "charging_single_phase_max_amp": 0.0}, 1150.0),  # the limit counts: 5 A on 1 phase
        ({"charging_single_phase_min_amp": 8.0, "charging_phases": 1.0}, 1840.0),
        ({"charging_single_phase_max_amp": 0.0}, 3450.0),  # no 1 phase charging: 5 A on 3 phases
        ({"charging_single_phase_max_amp": 0.0, "charging_phases": 1.0}, 1150.0),
        ({"charging_single_phase_min_amp": 0.0}, 230.0),  # the 0 W step is no charging
    ],
)
def test_the_solar_trigger_is_the_lowest_power_of_the_car(options: dict, watt: float) -> None:
    """volt x amps x phases of the car's own first solar step."""
    engine = CJPEngine(const.build_config({**SOLAR_OPTIONS, **options}), "cjp_test", TEXTS)
    assert engine.solar_charging_trigger_on == watt


@pytest.mark.parametrize(
    ("options", "kw"),
    [
        ({}, 2.53),  # 1 phase 6 to 16 A: the middle, 11 A
        ({"charging_phases": 1.0}, 2.53),
        ({"charging_single_phase_max_amp": 0.0}, 3.45),  # no 1 phase charging: its first step, 5 A on 3 phases (was 0.69)
        ({"charging_single_phase_max_amp": 0.0, "charging_phases": 1.0}, 1.15),
        ({"charger_limit_phases": 1.0, "charging_single_phase_max_amp": 0.0}, 1.15),
    ],
)
def test_the_typical_solar_charging_power_is_where_the_car_charges(options: dict, kw: float) -> None:
    engine = CJPEngine(const.build_config({**SOLAR_OPTIONS, **options}), "cjp_test", TEXTS)
    assert engine.solar_charging_kw() == pytest.approx(kw)


@pytest.mark.parametrize(("surplus", "allowed"), [(275.0, 0.0), (276.0, -100.0)])
def test_the_grid_allowance_starts_at_a_fifth_of_the_cars_lowest_power(monkeypatch: pytest.MonkeyPatch, surplus: float, allowed: float) -> None:
    engine = CJPEngine(const.build_config({**SOLAR_OPTIONS, "charging_phases": 1.0}), "cjp_test", TEXTS)
    monkeypatch.setattr(engine, "power_values", lambda **_: defaultdict(float))
    monkeypatch.setattr(engine, "local_energy_available", lambda **_: surplus)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 6)), **PLUGGED_IN)
    result = engine.run_job(snap, engine.max_local_energy_available_remaining_period)
    assert result.error is None, result.error
    [entry] = engine.max_local_energy_available_history.values()
    assert entry["2. allow_grid_charging_above_solar_available"] == allowed


def test_a_one_phase_car_is_priced_by_what_it_draws(monkeypatch: pytest.MonkeyPatch) -> None:
    """6 A on 1 phase is real charging: not replaced by a higher assumed power."""
    engine, run = _phase_run(monkeypatch, {"charging_phases": 1.0})
    run(0, 3000)
    monkeypatch.setattr(engine, "power_values", lambda **_: {"ev_used_consumption": 1380.0})
    monkeypatch.setattr(engine, "local_energy_available", lambda **_: (400.0, 400.0, 400.0, 0.0))
    monkeypatch.setattr(engine, "current_buy_price", lambda: 3.0)
    monkeypatch.setattr(engine, "get_solar_sell_price", lambda **_: 0.5)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 6)), **PLUGGED_IN)
    result = engine.run_job(snap, engine.calc_kwh_price, 5)
    assert result.error is None, result.error
    grid_share = round((1380 - 400) / 1380, 2)
    solar_share = round(400 / 1380, 2)
    assert result.value == pytest.approx(grid_share * (3.0 - engine.price_provider.refund) + solar_share * 0.5, abs=0.002)


def test_charging_amps_without_solar_only_in_the_startup_log() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.charging_amps_table() is None
    assert engine.charging_amps_report() == f"Max charging: 16.0A 3.0 phase = {float(MAX_WATT)}W"
    result = engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {})
    assert result.error is None
    assert "charging_amps_table" not in result.states


def test_startup_publishes_the_charging_amps_table_with_solar() -> None:
    engine = CJPEngine(const.build_config(SOLAR_OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0)))
    snap.states["sensor.solar"] = "0"
    result = engine.run_job(snap, engine.startup, {})
    assert result.error is None
    assert result.states["charging_amps_table"] == engine.charging_amps_table()
    assert result.value["amps_report"] == engine.charging_amps_table()


# --- solar: damping of the switch from 1 to 3 phases --------------------------------------------------------------
# With the defaults 3900 W is closest to 16 A on 1 phase (3680 W) and 4100 W to 6 A on 3 phases (4140 W).

ONE_PHASE = [16, 0, 0]
THREE_PHASES = [6, 6, 6]


def _phase_run(monkeypatch: pytest.MonkeyPatch, options: dict | None = None, fields: dict | None = None):
    """A car waiting on solar charging. The returned run(minute, watt, **settings) plans once at 11:00 + minute with that
    solar surplus and gives the amps per phase; the circuit limit must always follow them."""
    options = {**OPTIONS, "production_entity_id": "sensor.solar", "enable_selling_during_expensive_hours": False, **(options or {})}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    surplus = {"watt": 0.0}
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda: (surplus["watt"], surplus["watt"]))
    start = datetime.datetime.combine(DAY, datetime.time(11, 0))

    def snap(minute, settings: dict, site: dict | None = None):
        now = minute if isinstance(minute, datetime.datetime) else start + datetime.timedelta(minutes=minute)
        result = snapshot(now, settings={"solar_charging": True, "typical_daily_distance": 0.0, **settings}, site=site, **PLUGGED_IN)
        result.states["sensor.solar"] = "5000"
        for name, value in (fields or {}).items():
            setattr(result, name, value)
        return result

    assert engine.run_job(snap(0, {}), engine.startup, {}).error is None

    def run(minute, watt: float, site: dict | None = None, **settings) -> list[int]:
        surplus["watt"] = watt
        result = engine.run_job(snap(minute, settings, site), engine.charge_if_needed, True)
        assert result.error is None, result.error
        assert engine.charger_mode == "normal"
        amps = [int(a) for a in _charger_amps(result)]
        # not with load balancing: it makes the circuit limit from both the planned and the limited amps
        if sum(amps) > 0 and not settings.get("allow_manual_charging_now") and site is None:
            assert [int(a) for a in _circuit_amps(result)] == amps
        return amps

    return engine, run


def test_a_surplus_around_the_phase_boundary_does_not_switch_back_and_forth(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert [run(5 * i, watt) for i, watt in enumerate((3900, 4100, 3900, 4100, 3900, 4100))] == [ONE_PHASE] * 6


def test_a_surplus_that_lasts_switches_to_three_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE  # wanted from here
    assert run(10, 4100) == ONE_PHASE
    assert run(15, 4100) == THREE_PHASES  # 10 minutes later
    assert run(20, 4100) == THREE_PHASES


def test_a_falling_surplus_switches_to_one_phase_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Staying on 3 phases would buy grid power."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 4100) == THREE_PHASES  # nothing to switch from: no wait
    assert run(5, 3000) == [13, 0, 0]


def test_extra_planning_runs_do_not_shorten_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert [run(minute, 4100) for minute in (5, 6, 7, 8, 9, 14)] == [ONE_PHASE] * 6
    assert run(15, 4100) == THREE_PHASES


def test_a_run_a_few_seconds_early_still_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The planning jobs don't start on the same second every time."""
    _, run = _phase_run(monkeypatch)
    run(0, 3900)
    run(5 + 4 / 60, 4100)
    assert run(15, 4100) == THREE_PHASES


def test_an_interrupted_surplus_starts_the_wait_again(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    for minute, watt in ((0, 3900), (5, 4100), (10, 3900), (15, 4100), (20, 4100)):
        assert run(minute, watt) == ONE_PHASE, minute
    assert run(25, 4100) == THREE_PHASES


def test_after_a_stop_there_is_nothing_to_switch_from(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    off = {"solar_start_stop_damping": False}  # the phase damping alone: with it on, a stop is waited out
    assert run(0, 3900, **off) == ONE_PHASE
    assert run(5, 4100, **off) == ONE_PHASE
    assert run(10, 0, **off) == [0, 0, 0]
    assert run(15, 4100, **off) == THREE_PHASES


def test_other_charging_is_not_damped_and_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE
    assert run(10, 4100, allow_manual_charging_now=True) == [16, 16, 16]
    assert run(15, 4100) == THREE_PHASES


def test_manual_solar_charging_is_damped_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    manual = {"allow_manual_charging_solar": True}
    assert run(0, 3900, **manual) == ONE_PHASE
    assert run(5, 4100, **manual) == ONE_PHASE
    assert run(15, 4100, **manual) == THREE_PHASES


def test_the_wait_is_two_planning_intervals_when_that_is_longer(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch, {"cron_interval": 15})
    assert run(0, 3900) == ONE_PHASE
    assert run(15, 4100) == ONE_PHASE
    assert run(30, 4100) == ONE_PHASE
    assert run(45, 4100) == THREE_PHASES


def test_a_charger_without_one_phase_charging_is_not_damped(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch, {"charging_single_phase_max_amp": 0.0})
    assert run(0, 3500) == [5, 5, 5]
    assert run(5, 4800) == [7, 7, 7]
    assert run(10, 3500) == [5, 5, 5]
    assert run(15, 4800) == [7, 7, 7]


def test_the_held_current_stays_under_the_inverter_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {"inverter_discharging_power_limit": 4200.0})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 9000) == ONE_PHASE  # the plan would take 6 A on 3 phases (4140 W): held on the highest 1-phase step
    assert sum(ONE_PHASE) * engine.config["charger"]["power_voltage"] <= 4200


def test_a_shared_circuit_on_three_phases_is_not_held_on_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The car ahead decides the circuit's phases: held on 1 phase, the load balancing would give this car nothing."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100, site={"live": [16, 16, 16], "circuit_phases": 3}) == THREE_PHASES


def test_a_circuit_on_one_phase_stays_on_one_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    site = {"live": [16, 16, 16], "circuit_phases": 1}
    assert run(0, 3900, site=site) == ONE_PHASE
    assert run(5, 4100, site=site) == ONE_PHASE
    assert run(15, 4100, site=site) == ONE_PHASE


def test_a_long_gap_between_plans_starts_the_wait_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two runs an hour apart say nothing about the hour between them."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE
    assert run(65, 4100) == ONE_PHASE
    assert run(70, 4100) == ONE_PHASE
    assert run(75, 4100) == THREE_PHASES


def test_the_wait_is_in_real_minutes_when_the_clock_goes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    day = datetime.datetime(2026, 10, 25)
    assert run(day.replace(hour=2, minute=45), 3900) == ONE_PHASE
    assert run(day.replace(hour=2, minute=50), 4100) == ONE_PHASE
    assert run(day.replace(hour=2, minute=55), 4100) == ONE_PHASE
    assert run(day.replace(hour=2, minute=0, fold=1), 4100) == THREE_PHASES


def test_the_wait_counts_the_planning_runs_that_really_happen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The planning runs at least every 15 minutes, also with a longer interval chosen: two of them is 30 minutes."""
    engine, run = _phase_run(monkeypatch, {"cron_interval": 30})
    assert engine.solar_phase_up_wait() == datetime.timedelta(minutes=30)
    assert run(0, 3900) == ONE_PHASE
    assert [run(minute, 4100) for minute in (15, 30)] == [ONE_PHASE] * 2
    assert run(45, 4100) == THREE_PHASES


def test_a_charger_test_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 6)), settings={"solar_charging": True}, **PLUGGED_IN)
    result = engine.run_job(snap, engine.charger_test_hold, "charge", 6, 1, 120)
    assert result.error is None, result.error
    assert result.value["status"] == "ok"
    assert (engine.solar_phases, engine.solar_phases_up_since) == (0, None)


DAMPING_OFF = {"solar_phase_damping": False}


def test_the_phase_damping_is_a_solar_switch_that_is_on_by_default() -> None:
    """User decision: on unless switched off."""
    assert const.SWITCH_SETTINGS["solar_phase_damping"] == {"default": True, "requires": "solar"}


def test_with_the_damping_off_the_phases_follow_the_surplus_at_every_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    amps = [run(5 * i, watt, **DAMPING_OFF) for i, watt in enumerate((3900, 4100, 3900, 4100))]
    assert amps == [ONE_PHASE, THREE_PHASES, ONE_PHASE, THREE_PHASES]


def test_turning_the_damping_off_switches_at_once_and_on_again_knows_the_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3900) == ONE_PHASE
    assert run(5, 4100) == ONE_PHASE  # held
    assert run(6, 4100, **DAMPING_OFF) == THREE_PHASES
    assert run(10, 3900, **DAMPING_OFF) == ONE_PHASE
    assert run(11, 4100, solar_phase_damping=True) == ONE_PHASE  # the car is on 1 phase: the wait starts here
    assert run(15, 4100, solar_phase_damping=True) == ONE_PHASE
    assert run(21, 4100, solar_phase_damping=True) == THREE_PHASES


def test_the_charging_steps_leave_the_wait_out_when_the_inverter_stops_below_three_phases() -> None:
    engine = CJPEngine(const.build_config({**SOLAR_OPTIONS, "inverter_discharging_power_limit": 4000.0}), "cjp_test", TEXTS)
    assert TEXTS["ui.charging_amps.phase_wait"].format(minutes=10) not in engine.charging_amps_table()


def test_the_charging_steps_explain_the_wait_only_where_phases_switch() -> None:
    wait = TEXTS["ui.charging_amps.phase_wait"].format(minutes=10)
    options = {**SOLAR_OPTIONS}
    assert wait in CJPEngine(const.build_config(options), "cjp_test", TEXTS).charging_amps_table()
    one_phase_off = CJPEngine(const.build_config({**options, "charging_single_phase_max_amp": 0.0}), "cjp_test", TEXTS)
    assert wait not in one_phase_off.charging_amps_table()


# --- load balancing: the circuit limit is never below what the charger is given -----------------------------------
# A 3 phase solar step is a low current (6 A); moved to 1 phase it is a high one (16 A). The circuit limit has to follow.

ALL_FREE = {"live": [16, 16, 16], "circuit_phases": None}
L2_FULL = {"live": [16, 4, 16], "circuit_phases": None}


def _site_snapshot(site: dict, minute: int = 1) -> object:
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, minute)), settings={"solar_charging": True}, site=site, **PLUGGED_IN)
    snap.states["sensor.solar"] = "5000"
    return snap


@pytest.mark.parametrize(
    ("watt", "settings", "site"),
    [
        (4140, {}, L2_FULL),
        (4830, {}, L2_FULL),
        (4140, {"allow_manual_charging_solar": True}, L2_FULL),
        (4140, {}, {"live": [16, 16, 16], "circuit_phases": 1}),
    ],
    ids=["solar 6 A step", "solar 7 A step", "manual solar only", "circuit on one phase"],
)
def test_the_circuit_limit_follows_a_charge_the_load_balancing_moves_to_one_phase(
    monkeypatch: pytest.MonkeyPatch, watt: int, settings: dict, site: dict
) -> None:
    engine, run = _phase_run(monkeypatch)
    assert run(0, watt, site=site, **settings) == ONE_PHASE
    assert engine.current_circuit_amps == ONE_PHASE


def test_the_circuit_limit_follows_when_the_site_job_moves_the_charge(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    assert run(0, 4140, site=ALL_FREE) == THREE_PHASES
    assert engine.current_circuit_amps == THREE_PHASES
    for minute, site, expected in ((1, L2_FULL, ONE_PHASE), (2, ALL_FREE, THREE_PHASES)):
        result = engine.run_job(_site_snapshot(site, minute), engine.site_limit)
        assert result.error is None, result.error
        assert (engine.current_charging_amps, engine.current_circuit_amps) == (expected, expected)


def test_the_circuit_limit_follows_a_held_test_current(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = _phase_run(monkeypatch)
    result = engine.run_job(_site_snapshot(L2_FULL), engine.charger_test_hold, "charge", 6, 3, 120)
    assert result.error is None, result.error
    assert result.value["published"] == ONE_PHASE
    assert engine.current_circuit_amps == ONE_PHASE


@pytest.mark.parametrize(
    ("watt", "settings", "live", "expected"),
    [
        (0, {"allow_manual_charging_now": True}, [10, 10, 10], [10, 10, 10]),
        (0, {"allow_manual_charging_now": True}, [16, 4, 16], ONE_PHASE),
        (6900, {}, [16, 16, 16], [10, 10, 10]),
        (6900, {}, [8, 8, 8], [8, 8, 8]),
        (4140, {}, [0, 0, 0], [0, 0, 0]),
    ],
    ids=["max charging, fewer amps", "max charging, one phase", "solar, free", "solar, fewer amps", "site stop"],
)
def test_the_circuit_limit_is_unchanged_where_it_was_already_right(
    monkeypatch: pytest.MonkeyPatch, watt: int, settings: dict, live: list, expected: list
) -> None:
    engine, run = _phase_run(monkeypatch, {"inverter_discharging_power_limit": 11000.0})
    assert run(0, watt, site={"live": live, "circuit_phases": None}, **settings) == expected
    assert engine.current_circuit_amps == expected


def test_a_limited_circuit_is_always_exactly_what_the_charger_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the load balancing changes: the circuit allows the charger's current, and never more than the site has."""
    engine, _ = _phase_run(monkeypatch)
    limited_cases = 0
    for requested in ([6, 6, 6], [7, 7, 7], [16, 16, 16], [13, 0, 0]):
        for live in ([16, 16, 16], [16, 4, 16], [10, 10, 10], [7, 16, 16], [4, 16, 16], [6, 0, 0], [0, 0, 0]):
            for circuit in (requested, [16, 16, 16]):
                job = functools.partial(engine._apply_site_limit, list(circuit), list(requested))
                result = engine.run_job(_site_snapshot({"live": live, "circuit_phases": None}), job)
                assert result.error is None, result.error
                published, charger = result.value
                if charger != requested:
                    limited_cases += 1
                    assert published == charger, (requested, live, circuit)
                    assert all(amps <= free for amps, free in zip(published, live)), (requested, live)
                else:
                    assert published == circuit, (requested, live, circuit)
    assert limited_cases > 20


# --- a stop leaves the circuit open, also when there is a solar surplus --------------------------------------------

OPEN_CIRCUIT = [16, 16, 16]
UNPLUGGED = {"status": "disconnected", "port": "off"}


@pytest.mark.parametrize(
    ("settings", "car", "level"),
    [
        ({}, PLUGGED_IN, 40),
        ({"solar_charging": True}, PLUGGED_IN, 95),
        ({"solar_charging": True}, UNPLUGGED, 40),
        ({"allow_manual_charging_solar": True}, UNPLUGGED, 40),
    ],
    ids=["every rule off", "battery at the max level", "solar, unplugged", "manual solar only, unplugged"],
)
@pytest.mark.parametrize("site", [None, ALL_FREE], ids=["no load balancing", "load balancing"])
def test_a_stop_with_a_solar_surplus_leaves_the_circuit_open(
    monkeypatch: pytest.MonkeyPatch, settings: dict, car: dict, level: int, site: dict | None
) -> None:
    """The surplus asks for 6 A on 3 phases, but nothing charges: the circuit must not be left at that step (a charger
    set by its circuit would be held there until the next change)."""
    engine, _ = _phase_run(monkeypatch)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 0)), level=level, settings=settings, site=site, **car)
    snap.states["sensor.solar"] = "5000"
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda: (4140.0, 4140.0))
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert (engine.charger_action, engine.current_charging_amps) == ("stop", [0, 0, 0])
    assert engine.current_circuit_amps == OPEN_CIRCUIT
    assert [int(a) for a in _circuit_amps(result)] == OPEN_CIRCUIT


def test_selling_the_surplus_in_an_expensive_hour_leaves_the_circuit_open(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {"enable_selling_during_expensive_hours": True, "production_price": -1.0})
    monkeypatch.setattr(engine, "is_solar_production_available", lambda *_: True)
    assert run(datetime.datetime.combine(DAY, datetime.time(18, 0)), 4140) == [0, 0, 0]
    sold = TEXTS["ui.charge_if_needed.solar_production_but_expensive"].split("{")[0]
    assert engine.charger_action == "stop" and engine.last_charging_rule_text.startswith(sold)
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_manual_solar_charging_without_a_surplus_leaves_the_circuit_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """A car on the charger at night with manual solar-only on: nothing charges, so the circuit is not closed either."""
    engine, run = _phase_run(monkeypatch)
    assert run(0, 0, allow_manual_charging_solar=True) == [0, 0, 0]
    assert engine.charger_action == "stop"
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_a_one_phase_chargers_open_circuit_has_one_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {"charging_phases": 1.0})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 3000, solar_charging=False) == [0, 0, 0]  # a surplus, but no rule that charges
    assert engine.current_circuit_amps == [16, 0, 0]


# --- close the circuit at a stop: only when the user said the charger is alone on its circuit --------------------------
# Easee resets the charger's own limit at every plug-in but not the circuit's: a closed circuit keeps a car that starts by
# itself from charging. Off by default, so every stop above still leaves the circuit open.

CLOSED_CIRCUIT = [0, 0, 0]
CLOSE_CIRCUIT = {"close_circuit_on_stop": True}
STOP_CASES = pytest.mark.parametrize(
    ("settings", "car", "level"),
    [
        ({}, PLUGGED_IN, 40),
        ({"solar_charging": True}, PLUGGED_IN, 95),
        ({"solar_charging": True}, UNPLUGGED, 40),
        ({"allow_manual_charging_solar": True}, UNPLUGGED, 40),
        ({"allow_manual_charging_now": True}, UNPLUGGED, 40),
    ],
    ids=["every rule off", "battery at the max level", "solar, unplugged", "manual solar only, unplugged", "manual, unplugged"],
)


def _stop_with_a_surplus(
    monkeypatch: pytest.MonkeyPatch, options: dict, settings: dict, car: dict, level: int, site: dict | None, linked: bool = False
):
    """The same stops as test_a_stop_with_a_solar_surplus_leaves_the_circuit_open, with the options given."""
    engine, _ = _phase_run(monkeypatch, options)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 0)), level=level, settings=settings, site=site, circuit_linked=linked, **car)
    snap.states["sensor.solar"] = "5000"
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda: (4140.0, 4140.0))
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert (engine.charger_action, engine.current_charging_amps) == ("stop", [0, 0, 0])
    return engine, result


def test_closing_the_circuit_at_a_stop_is_off_by_default_and_on_the_charger_specs_page() -> None:
    assert const.DEFAULT_CONFIG["charger"]["close_circuit_on_stop"] is False
    assert const.OPTION_PATHS["close_circuit_on_stop"] == "charger.close_circuit_on_stop"
    assert "close_circuit_on_stop" in const.FLOW_STEPS["charger_specs"]
    # an entry stored before the option existed keeps the circuit open
    assert const.build_config({})["charger"]["close_circuit_on_stop"] is False
    assert const.build_config(CLOSE_CIRCUIT)["charger"]["close_circuit_on_stop"] is True


@STOP_CASES
@pytest.mark.parametrize("site", [None, ALL_FREE], ids=["no load balancing", "load balancing"])
def test_a_stop_closes_the_circuit_when_the_charger_is_alone_on_it(
    monkeypatch: pytest.MonkeyPatch, settings: dict, car: dict, level: int, site: dict | None
) -> None:
    engine, result = _stop_with_a_surplus(monkeypatch, CLOSE_CIRCUIT, settings, car, level, site)
    assert engine.current_circuit_amps == CLOSED_CIRCUIT
    assert [int(a) for a in _circuit_amps(result)] == CLOSED_CIRCUIT


@STOP_CASES
def test_a_charger_on_a_linked_circuit_is_never_closed_by_the_option(
    monkeypatch: pytest.MonkeyPatch, settings: dict, car: dict, level: int
) -> None:
    """The site decides a linked circuit, and it may hold a charger that has no car here: it stays open. The site does not
    have to be loaded for that: the snapshot's circuit_linked comes from the site entry's options."""
    for site in (None, ALL_FREE):
        engine, result = _stop_with_a_surplus(monkeypatch, CLOSE_CIRCUIT, settings, car, level, site, linked=True)
        assert engine.current_circuit_amps == OPEN_CIRCUIT
        assert [int(a) for a in _circuit_amps(result)] == OPEN_CIRCUIT


def test_a_snapshot_that_cannot_tell_never_closes_the_circuit() -> None:
    """A real snapshot says True when the coordinator cannot judge it, and so does an engine without a snapshot."""
    assert Snapshot.__dataclass_fields__["circuit_linked"].default is True
    engine = CJPEngine(const.build_config({**OPTIONS, **CLOSE_CIRCUIT}), "cjp_test", TEXTS)
    assert engine._snap is None
    assert engine._stop_circuit_amps() == engine._max_amps()


@pytest.mark.parametrize("value", [False, "yes", 1, None], ids=["off", "text", "one", "none"])
def test_only_an_explicit_true_closes_the_circuit(monkeypatch: pytest.MonkeyPatch, value) -> None:
    engine, _ = _stop_with_a_surplus(monkeypatch, {"close_circuit_on_stop": value}, {}, PLUGGED_IN, 40, None)
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_a_one_phase_charger_closes_its_circuit_too(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {**CLOSE_CIRCUIT, "charging_phases": 1.0})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 3000, solar_charging=False) == [0, 0, 0]  # a surplus, but no rule that charges
    assert engine.current_circuit_amps == CLOSED_CIRCUIT


def test_a_charge_opens_a_closed_circuit_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The circuit is published with the charge (the blueprint sets it before it starts the charger), at the amps."""
    engine, run = _phase_run(monkeypatch, CLOSE_CIRCUIT)
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 3000, solar_charging=False) == [0, 0, 0]
    assert engine.current_circuit_amps == CLOSED_CIRCUIT
    assert run(10, 3000) == [13, 0, 0]  # run() checks that the circuit is exactly the charger's amps
    assert engine.current_circuit_amps == [13, 0, 0]
    assert run(15, 0, allow_manual_charging_now=True) == [16, 16, 16]
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_the_stop_of_the_charger_test_leaves_the_circuit_open_also_when_closing_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test's stop step tests the charger's own stop: the circuit stays open (documented), like before the option."""
    engine, _ = _phase_run(monkeypatch, CLOSE_CIRCUIT)
    result = engine.run_job(_site_snapshot(ALL_FREE), engine.charger_test_hold, "stop", 0, 0, 120)
    assert result.error is None, result.error
    assert engine.current_charging_amps == [0, 0, 0]
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_the_fail_safe_charges_at_max_with_the_circuit_open_also_when_closing_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The restarts gave up: CJP charges at full power whatever the plan says, and the circuit is open for it."""
    engine, run = _phase_run(monkeypatch, CLOSE_CIRCUIT)
    engine._charger_restart_gave_up = True
    assert run(0, 3000) == [16, 16, 16]  # run() checks that the circuit is exactly these amps
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_charging_without_a_rule_closes_the_circuit_when_closing_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case the option is for: the car charges by itself while the plan says stop (the forced stop is sent as well)."""
    engine, run = _phase_run(monkeypatch, CLOSE_CIRCUIT)
    monkeypatch.setattr(engine, "charging_without_rule", lambda: True)
    assert run(0, 0, solar_charging=False) == [0, 0, 0]
    assert engine.charger_action == "stop"
    assert engine.current_circuit_amps == CLOSED_CIRCUIT


def test_the_error_mode_charges_at_max_with_the_circuit_open_also_when_closing_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = _phase_run(monkeypatch, CLOSE_CIRCUIT)

    def broken(*args, **kwargs):
        raise RuntimeError("the plan failed")

    monkeypatch.setattr(engine, "cheap_grid_charge_hours", broken)
    result = engine.run_job(_site_snapshot(ALL_FREE), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_mode == "error" and engine.charger_action == "charge"
    assert engine.current_circuit_amps == OPEN_CIRCUIT


# --- solar: waiting before a stop and before the start after it (user decision: both) ------------------------------
# With the defaults the lowest step is 6 A on 1 phase (1380 W); 1000 W is under it.

LOWEST = [6, 0, 0]
STOP = [0, 0, 0]
START_STOP_OFF = {"solar_start_stop_damping": False}


def _rule_has(engine: CJPEngine, key: str, minutes: int = 10) -> bool:
    return TEXTS[f"ui.charge_if_needed.{key}"].format(minutes=minutes) in engine.last_charging_rule_text


def test_the_start_stop_damping_is_a_solar_switch_that_is_on_by_default() -> None:
    assert const.SWITCH_SETTINGS["solar_start_stop_damping"] == {"default": True, "requires": "solar"}


def test_a_short_lack_of_surplus_does_not_stop_the_solar_charging(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000) == LOWEST  # the lowest step, never what it charged with before: as little bought as possible
    assert (engine.charger_action, _rule_has(engine, "solar_holding")) == ("charge", True)
    assert run(10, 0) == LOWEST
    assert run(15, 1000) == STOP  # too little for 10 minutes
    assert engine.charger_action == "stop"
    assert engine.current_circuit_amps == OPEN_CIRCUIT


@pytest.mark.parametrize(("steps", "first_dip"), [(False, STOP), (True, LOWEST), (None, LOWEST)], ids=["none", "has them", "not known"])
def test_there_is_no_wait_before_a_stop_when_the_automation_cannot_set_the_current(
    monkeypatch: pytest.MonkeyPatch, steps: bool | None, first_dip: list
) -> None:
    """A charger that can only start and stop would charge at full power while CJP waits, with the rest of it bought."""
    _, run = _phase_run(monkeypatch, fields={"charger_amps_steps": steps})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000) == first_dip


def test_the_start_is_still_waited_out_when_the_automation_cannot_set_the_current(monkeypatch: pytest.MonkeyPatch) -> None:
    """Waiting before a start buys nothing."""
    engine, run = _phase_run(monkeypatch, fields={"charger_amps_steps": False})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000) == STOP
    assert [run(minute, 3000) for minute in (10, 15)] == [STOP] * 2
    assert _rule_has(engine, "solar_waiting_to_start")
    assert run(20, 3000) == [13, 0, 0]


def test_only_a_surplus_that_lasts_starts_the_stop_wait_again(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000) == LOWEST
    assert [run(minute, 3000) for minute in (10, 15, 20)] == [[13, 0, 0]] * 3  # lasted the wait
    assert run(25, 1000) == LOWEST  # a new wait
    assert run(30, 1000) == LOWEST
    assert run(35, 1000) == STOP


@pytest.mark.parametrize(
    "surplus",
    [lambda minute: 3000 if minute % 15 == 0 else 0, lambda minute: 3000 if minute % 10 == 0 else 1000],
    ids=["one run of sun in three", "every other run"],
)
def test_a_flickering_surplus_never_keeps_the_car_on_grid_power(monkeypatch: pytest.MonkeyPatch, surplus) -> None:
    """A single run of sun must not buy another wait: otherwise the car would never stop and buy for ever."""
    _, run = _phase_run(monkeypatch)
    amps = [run(minute, surplus(minute)) for minute in range(0, 125, 5)]
    assert amps.count(LOWEST) <= 2
    assert amps[-1] == STOP


@pytest.mark.parametrize("before_off", [False, True], ids=["off from the start", "switched off on the way"])
def test_the_hold_works_with_the_phase_damping_off(monkeypatch: pytest.MonkeyPatch, before_off: bool) -> None:
    _, run = _phase_run(monkeypatch)
    off = {"solar_phase_damping": False}
    assert run(0, 3000, **({} if before_off else off)) == [13, 0, 0]
    assert run(60, 3000, **off) == [13, 0, 0]
    assert run(65, 1000, **off) == LOWEST
    assert run(125, 1000, **off) == STOP  # a long pause is not held, with this switch off too


def test_a_car_the_load_balancing_gave_nothing_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """It did not charge on the surplus before: the hold would start it on grid power when the site has room."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 3000, site={"live": [0, 0, 0], "circuit_phases": None}) == STOP
    assert run(5, 1000, site=ALL_FREE) == STOP


@pytest.mark.parametrize(
    ("first", "watt", "second"),
    [
        (ALL_FREE, 3000, {"live": [4, 16, 16], "circuit_phases": None}),
        ({"live": [16, 16, 16], "circuit_phases": 3}, 4800, {"live": [16, 16, 16], "circuit_phases": 3}),
    ],
    ids=["no room on the phase", "a shared circuit on 3 phases"],
)
def test_there_is_no_hold_the_load_balancing_would_turn_into_nothing(
    monkeypatch: pytest.MonkeyPatch, first: dict, watt: int, second: dict
) -> None:
    engine, run = _phase_run(monkeypatch)
    assert sum(run(0, watt, site=first)) > 0
    assert run(5, 1000, site=second) == STOP
    assert not _rule_has(engine, "solar_holding")


@pytest.mark.parametrize("listed", [None, []], ids=["no list", "an empty list"])
def test_without_knowing_the_expensive_hours_no_power_is_bought_to_wait(monkeypatch: pytest.MonkeyPatch, listed: list | None) -> None:
    """The list is empty when no price of the day is known."""
    engine, run = _phase_run(monkeypatch)
    assert run(0, 3000) == [13, 0, 0]
    monkeypatch.setattr(engine, "cheap_grid_charge_hours", lambda *_: engine.charge_hours.update(expensive_hours=listed))
    assert run(5, 1000) == STOP


def test_the_start_after_a_stop_waits_for_a_surplus_that_lasts(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    for minute, watt in ((0, 3000), (5, 1000), (10, 1000), (15, 1000)):
        run(minute, watt)
    assert run(20, 3000) == STOP
    assert (engine.charger_action, _rule_has(engine, "solar_waiting_to_start")) == ("stop", True)
    assert run(25, 3000) == STOP
    assert run(30, 3000) == [13, 0, 0]


def test_an_interrupted_surplus_starts_the_start_wait_again_and_is_never_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a stop a blip must not buy another 10 minutes."""
    _, run = _phase_run(monkeypatch)
    for minute, watt in ((0, 3000), (5, 1000), (10, 1000), (15, 1000)):
        run(minute, watt)
    assert [run(minute, watt) for minute, watt in ((20, 3000), (25, 1000), (30, 3000), (35, 3000), (40, 3000))] == [
        STOP, STOP, STOP, STOP, [13, 0, 0],
    ]


def test_the_first_solar_start_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 0) == STOP
    assert run(5, 0) == STOP
    assert run(10, 3000) == [13, 0, 0]


def test_yesterdays_stop_does_not_delay_the_start_of_a_new_day(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    for minute, watt in ((0, 3000), (5, 1000), (10, 1000), (15, 1000)):
        run(minute, watt)
    tomorrow = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(11, 0))
    assert run(tomorrow, 3000) == [13, 0, 0]


@pytest.mark.parametrize(
    "other", [{"solar_charging": False}, {"allow_manual_charging_now": True}], ids=["every rule off", "another rule charges"]
)
def test_another_decision_ends_the_wait_and_is_never_held(monkeypatch: pytest.MonkeyPatch, other: dict) -> None:
    """Only too little surplus is waited out: anything else stops or starts at once, and solar starts at once after it."""
    _, run = _phase_run(monkeypatch)
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 1000, **other) == ([16, 16, 16] if "allow_manual_charging_now" in other else STOP)
    assert run(10, 1000) == STOP  # nothing was charging on the surplus just before
    assert run(15, 3000) == [13, 0, 0]


def test_turning_every_rule_off_during_a_hold_stops_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    run(0, 3000)
    assert run(5, 1000) == LOWEST
    assert run(6, 1000, solar_charging=False) == STOP


def test_a_battery_at_the_max_level_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    run(0, 3000)
    monkeypatch.setattr(engine, "get_max_recommended_charge_limit_battery_level", lambda: 30.0)
    assert run(5, 1000) == STOP


def test_an_unplugged_car_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    run(0, 3000)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 5)), settings={"solar_charging": True}, **UNPLUGGED)
    snap.states["sensor.solar"] = "5000"
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda: (1000.0, 1000.0))
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert (engine.charger_action, engine.current_charging_amps) == ("stop", STOP)


def test_no_power_is_bought_to_wait_in_an_expensive_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    at = datetime.datetime.combine(DAY, datetime.time(16, 55))
    assert run(at, 3000) == [13, 0, 0]
    assert run(at.replace(hour=17, minute=0), 1000) == STOP


def test_a_long_pause_between_plans_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    run(0, 3000)
    assert run(60, 1000) == STOP


def test_the_wait_follows_a_longer_planning_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {"cron_interval": 15})
    run(0, 3000)
    assert [run(minute, 1000) for minute in (15, 30)] == [LOWEST] * 2
    assert _rule_has(engine, "solar_holding", 30)
    assert run(45, 1000) == STOP


def test_the_hold_uses_the_lowest_step_also_from_three_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert run(0, 4800) == [7, 7, 7]
    assert run(5, 0) == LOWEST


def test_a_charger_that_only_uses_three_phases_is_held_on_its_lowest_step(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch, {"charging_single_phase_max_amp": 0.0})
    assert run(0, 4800) == [7, 7, 7]
    assert run(5, 0) == [5, 5, 5]


def test_manual_solar_only_never_buys_to_wait_but_waits_before_it_starts_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its name promises solar only, so it stops at once."""
    engine, run = _phase_run(monkeypatch)
    manual = {"allow_manual_charging_solar": True}
    assert run(0, 3000, **manual) == [13, 0, 0]
    assert run(5, 1000, **manual) == STOP
    assert run(10, 3000, **manual) == STOP
    assert _rule_has(engine, "solar_waiting_to_start")
    assert run(15, 3000, **manual) == STOP
    assert run(20, 3000, **manual) == [13, 0, 0]


def test_with_the_start_stop_damping_off_it_stops_and_starts_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    assert [run(minute, watt, **START_STOP_OFF) for minute, watt in ((0, 3000), (5, 1000), (10, 3000), (15, 0), (20, 3000))] == [
        [13, 0, 0], STOP, [13, 0, 0], STOP, [13, 0, 0],
    ]


def test_turning_the_start_stop_damping_off_ends_a_hold_and_a_start_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _, run = _phase_run(monkeypatch)
    run(0, 3000)
    assert run(5, 1000) == LOWEST
    assert run(6, 1000, **START_STOP_OFF) == STOP
    assert run(10, 3000) == [13, 0, 0]  # on again: the stop made while off is not waited out


def test_a_charger_test_ends_a_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    run(0, 3000)
    assert run(5, 1000) == LOWEST
    result = engine.run_job(_site_snapshot(ALL_FREE, 6), engine.charger_test_hold, "charge", 6, 1, 120)
    assert result.error is None and result.value["status"] == "ok", result.error
    assert (engine.solar_hold_since, engine.solar_stopped_at, engine.solar_phases) == (None, None, 0)


def test_grid_power_in_a_hold_is_priced_as_grid_power(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cost is split by what was measured: what a hold buys is never booked as free or as solar."""
    engine, run = _phase_run(monkeypatch)
    run(0, 3000)
    run(5, 400)
    monkeypatch.setattr(engine, "power_values", lambda **_: {"ev_used_consumption": 1380.0})
    monkeypatch.setattr(engine, "local_energy_available", lambda **_: (400.0, 400.0, 400.0, 0.0))
    monkeypatch.setattr(engine, "current_buy_price", lambda: 3.0)
    monkeypatch.setattr(engine, "get_solar_sell_price", lambda **_: 0.5)
    engine.solar_charging_trigger_on = 1380.0
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 6)), **PLUGGED_IN)
    result = engine.run_job(snap, engine.calc_kwh_price, 5)
    assert result.error is None, result.error
    grid_share = round((1380 - 400) / 1380, 2)
    solar_share = round(400 / 1380, 2)
    assert result.value == pytest.approx(grid_share * (3.0 - engine.price_provider.refund) + solar_share * 0.5, abs=0.002)


def test_the_charging_steps_explain_the_start_and_stop_wait() -> None:
    wait = TEXTS["ui.charging_amps.start_stop_wait"].format(minutes=10)
    assert wait in CJPEngine(const.build_config(SOLAR_OPTIONS), "cjp_test", TEXTS).charging_amps_table()


def _engine_with_a_price_sensor_in_ct(history: bool):
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    snap = snapshot(now, **PLUGGED_IN, settings={"charging_method": "weekly"})
    snap.price_data["attributes"]["sensor.price"]["unit_of_measurement"] = "øre/kWh"
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history()} if history else {}).error is None
    return engine, snap


def test_a_price_sensor_in_the_wrong_unit_is_planned_on_the_price_history_and_booked_at_its_price() -> None:
    """The only price sensor gives øre/kWh: no online prices. The plan runs on the price history (offline prices), the charger
    is not in the error mode, and the charging is booked at the price of the hour from the history, never at 0."""
    engine, snap = _engine_with_a_price_sensor_in_ct(history=True)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_mode != "error"
    assert engine.grid_price_cache["using_offline_prices"] is True
    assert charge_hours(engine)
    assert engine.run_job(snap, engine.calc_kwh_price).value > 0.0


def test_a_price_sensor_in_the_wrong_unit_without_any_price_history_is_the_error_mode_as_before() -> None:
    engine, snap = _engine_with_a_price_sensor_in_ct(history=False)
    engine.run_job(snap, engine.charge_if_needed, True)
    assert engine.charger_mode == "error"


def test_the_booking_at_a_history_price_does_not_take_the_refund_off_twice() -> None:
    """The price history is stored net of the refund: booked at it, the charging costs the history price, not less."""
    expected = {}
    for refund in (0.0, 0.5):
        now = datetime.datetime.combine(DAY, datetime.time(12, 30))
        snap = snapshot(now, **PLUGGED_IN, settings={"charging_method": "weekly"})
        snap.price_data["attributes"]["sensor.price"]["unit_of_measurement"] = "øre/kWh"
        engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund}), "cjp_test", TEXTS)
        assert engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history()}).error is None
        assert engine.run_job(snap, engine.get_grid_prices, True).error is None
        assert engine.grid_price_cache["using_offline_prices"] is True
        expected[refund] = engine.run_job(snap, engine.calc_kwh_price).value
    assert expected[0.0] == pytest.approx(2.0 + DAY.weekday() / 10, abs=0.01)
    assert expected[0.5] == pytest.approx(expected[0.0], abs=0.01)


def test_the_booking_at_an_hour_filled_from_the_history_costs_the_price_less_the_refund_once() -> None:
    """Online prices that only start later today: the hour of now comes from the history (source "database", not offline)."""
    for refund in (0.0, 0.5):
        now = datetime.datetime.combine(DAY, datetime.time(12, 30))
        snap = snapshot(now, **PLUGGED_IN, settings={"charging_method": "weekly"})
        attributes = snap.price_data["attributes"]["sensor.price"]
        attributes["raw_today"] = [row for row in attributes["raw_today"] if int(row["hour"][11:13]) > 13]
        engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund}), "cjp_test", TEXTS)
        assert engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history_net_of(refund)}).error is None
        assert engine.run_job(snap, engine.get_grid_prices, True).error is None
        assert engine.grid_price_cache["using_offline_prices"] is False
        assert engine.grid_price_cache["sources"][now.replace(minute=0)] == "database"
        # what CJP stored is the price less the refund, and that is what the charging costs
        assert engine.run_job(snap, engine.calc_kwh_price).value == pytest.approx(2.0 + DAY.weekday() / 10 - refund, abs=0.01)


def test_the_low_forecast_price_is_less_the_refund_after_a_start_too() -> None:
    """The saved low prices are without the refund, like the prices the planner compares with its limits."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config({**OPTIONS, "refund": 1.5}), "cjp_test", TEXTS)
    history = {**_price_history(), "min": [0.5], "last_save": now}  # saved today: nothing is stored again at this start
    result = engine.run_job(snapshot(now), engine.startup, {"kwh_avg_prices": history})
    assert result.error is None, result.error
    assert result.attributes["charge_very_cheap_battery_level"]["low_forecast_price"] == pytest.approx(0.5, abs=0.01)
    assert result.attributes["charge_ultra_cheap_battery_level"]["low_forecast_price"] == pytest.approx(0.375, abs=0.01)


def _price_history_net_of(refund: float) -> dict:
    """_price_history() as CJP stores it with a refund: the buy prices less the refund, the sell prices as they are."""
    database = _price_history()
    database["history"] = {
        hour: {dow: [price - refund for price in prices] for dow, prices in days.items()} for hour, days in database["history"].items()
    }
    for name in ("max", "mean", "min"):
        database[name] = [price - refund for price in database[name]]
    return database


def test_a_refund_never_changes_which_hours_a_departure_is_planned_in() -> None:
    """The refund is the same for every kWh from the grid: the plan has the prices less it. The history keeps the prices
    without it: next to the published prices an hour from the history must not look cheaper by it."""
    timestamp = datetime.datetime.combine(DAY, datetime.time(5))
    plans = {}
    for refund in (0.0, 1.5):  # 1.5: the kept price of the missing hour is below every published price
        engine = _short_of_hours_engine(
            datetime.time(11, 0), missing_hours=(5,), databases={"kwh_avg_prices": _price_history_net_of(refund)}, refund=refund, distance=40.0
        )
        assert engine.grid_price_cache["sources"][timestamp] == "database"
        assert engine.grid_price_cache["prices"][timestamp] == pytest.approx(2.0 + DAY.weekday() / 10, abs=0.011)
        plans[refund] = {hour: engine.charge_hours[hour]["Price"] for hour in charge_hours(engine)}
    assert plans[0.0] and timestamp not in plans[0.0]
    assert plans[1.5] == pytest.approx({hour: price - 1.5 for hour, price in plans[0.0].items()}, abs=0.011)


def test_the_refund_is_added_to_buy_prices_from_the_history_never_to_sell_prices() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    found = {}
    for refund in (0.0, 1.5):
        engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund}), "cjp_test", TEXTS)
        assert engine.run_job(snapshot(now), engine.startup, {"kwh_avg_prices": _price_history_net_of(refund)}).error is None
        found[refund] = [engine.run_job(snapshot(now), engine._database_prices, key, {}, 4).value for key in ("history", "history_sell")]
    for without, with_refund in zip(found[0.0], found[1.5]):
        assert without and with_refund == pytest.approx(without, abs=0.011)


def test_offline_prices_from_the_history_have_the_refund_in_them_like_the_online_ones() -> None:
    found = {}
    for refund in (0.0, 1.5):
        now = datetime.datetime.combine(DAY, datetime.time(12, 30))
        snap = snapshot(now)
        snap.price_data["attributes"]["sensor.price"]["unit_of_measurement"] = "øre/kWh"
        engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund}), "cjp_test", TEXTS)
        assert engine.run_job(snap, engine.startup, {"kwh_avg_prices": _price_history_net_of(refund)}).error is None
        found[refund] = engine.run_job(snap, engine.get_grid_prices, True).value
        assert engine.grid_price_cache["using_offline_prices"] is True
    assert found[0.0] and found[1.5] == pytest.approx(found[0.0], abs=0.011)


def test_the_saved_low_prices_are_compared_with_prices_less_the_refund() -> None:
    """The saved low prices are without the refund, and so are the prices the planner compares with them."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config({**OPTIONS, "refund": 1.5}), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {}).error is None
    engine.kwh_avg_prices_db = {"min": [0.5]}  # a published price of 2.0, less the refund
    assert engine.cheap_price_check([], None, 0.35) == [True, True]
    assert engine.cheap_price_check([], None, 0.45) == [True, False]
    assert engine.cheap_price_check([], None, 0.6) == [False, False]
    result = engine.run_job(snapshot(now), engine.set_low_forecast_price)
    assert result.error is None, result.error
    assert result.attributes["charge_very_cheap_battery_level"]["low_forecast_price"] == pytest.approx(0.5, abs=0.01)
    assert result.attributes["charge_ultra_cheap_battery_level"]["low_forecast_price"] == pytest.approx(0.375, abs=0.01)


def test_without_any_price_the_second_call_fails_like_the_first_not_with_a_key_error() -> None:
    """The last successful prices are only used when there are any: the sell side without prices and without history used to
    answer the first call with an error and the next ones with a KeyError that the planner swallowed (no plan, no error)."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 0))
    snap = snapshot(now)
    snap.price_data = {"attributes": {}, "values": {}}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    engine.run_job(snap, engine.startup, {})
    for _ in range(2):
        result = engine.run_job(snap, engine.get_hour_prices, True, True)
        assert isinstance(result.error, ValueError), repr(result.error)  # not the KeyError of a missing cached price


def test_every_price_update_publishes_the_prices_the_plan_is_made_on_for_the_price_chart() -> None:
    """Attribute price_chart of sensor.cjp_current_charging_rule, set with every price update (not by the plan, which may not run): one row
    per price period for 7 days, real and forecast in one list. The dashboard's price chart of every provider is drawn from it."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine, _ = run(12, level=20, **PLUGGED_IN)
    result = engine.run_job(snapshot(now, level=20, **PLUGGED_IN), engine.update_grid_prices)
    assert result.error is None, result.error
    rows = result.attributes["current_charging_rule"]["price_chart"]
    times = [datetime.datetime.fromisoformat(row["time"]) for row in rows]
    midnight = datetime.datetime.combine(DAY, datetime.time())
    assert times == sorted(set(times)) and times[0] == midnight and times[-1] < midnight + datetime.timedelta(days=7)
    provider = engine.price_provider.get_buy_prices()  # what the provider gives (the rows are the plan's prices: these, and the price history for the rest)
    sell = engine.get_sell_prices()
    for row, time in zip(rows, times):
        if time in provider:
            assert row["buy"] == pytest.approx(provider[time], abs=0.006)
        assert row["sell"] == (pytest.approx(sell[time], abs=0.006) if time in sell else None)
    # today and tomorrow are published prices, the days after a forecast
    assert not any(row["forecast"] for row, time in zip(rows, times) if time < midnight + datetime.timedelta(days=2))
    assert any(row["forecast"] for row in rows)
    # the sell price is the wholesale (here: the buy) price less the sell fee, once
    fee = abs(float(engine.config["prices"]["sell_fee"]))
    real = next(row for row in rows if not row["forecast"] and row["sell"] is not None)
    assert real["sell"] == pytest.approx(real["buy"] - fee, abs=0.011)
    # the next plan keeps it
    assert "price_chart" in engine.run_job(snapshot(now, level=20, **PLUGGED_IN), engine.charge_if_needed, True).attributes["current_charging_rule"]


def test_a_failed_price_update_publishes_what_the_plan_has_never_the_rows_of_an_earlier_update(monkeypatch) -> None:
    """A sell price that cannot be had is no sell price (never the buy price); without buy prices there is nothing to draw: the chart
    must not keep the rows of an update that worked."""
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine, _ = run(12, level=20, **PLUGGED_IN)

    def published() -> list:
        result = engine.run_job(snapshot(now, level=20, **PLUGGED_IN), engine.update_grid_prices)
        return result.attributes["current_charging_rule"]["price_chart"]

    rows = published()
    assert rows and any(row["sell"] is not None for row in rows)

    def fail(*args, **kwargs):
        raise ValueError("no prices")

    monkeypatch.setattr(engine, "get_sell_prices", fail)
    without_sell = published()
    assert [row["buy"] for row in without_sell] == [row["buy"] for row in rows] and all(row["sell"] is None for row in without_sell)
    monkeypatch.setattr(engine, "get_grid_prices", fail)
    assert published() == []
# --- providers with different price intervals are planned on one common interval ---


def _quarters(rows: list[dict], key: str = "hour") -> list[dict]:
    """Every hourly row as four 15 minute rows with the same price."""
    result = []
    for row in rows:
        start = datetime.datetime.fromisoformat(row[key])
        result.extend({**row, key: (start + datetime.timedelta(minutes=minute)).isoformat()} for minute in (0, 15, 30, 45))
    return result


def _mixed_provider_engine(hourly: dict[int, float], quarter_price: float, *, level: float = 25.0, km: float = 150.0) -> tuple[CJPEngine, object]:
    """Work plan at 01:30 on DAY: Strømligning has hourly prices for `hourly`, Energi Data Service every
    15 minutes (at quarter_price) for the whole day."""
    now = datetime.datetime.combine(DAY, datetime.time(1, 30))
    settings = {
        "workplan_charging": True,
        "workday_thursday": True,
        "workday_departure_thursday": datetime.time(7),
        "workday_distance_needed_thursday": km,
    }
    snap = snapshot(now, level=level, settings=settings, **PLUGGED_IN)
    eds = snap.price_data["attributes"]["sensor.price"]
    eds["raw_today"] = _quarters([{**row, "price": quarter_price} for row in eds["raw_today"]])
    snap.price_data["attributes"]["sensor.sl"] = {
        "prices": [
            {"start": datetime.datetime.combine(DAY, datetime.time(hour), tzinfo=TZ).isoformat(), "price": price}
            for hour, price in hourly.items()
        ]
    }
    engine = CJPEngine(const.build_config({**OPTIONS, "stromligning_buy_current_price": "sensor.sl"}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None
    return engine, result


def test_an_hourly_provider_is_planned_for_whole_hours_next_to_a_quarter_hour_provider() -> None:
    """The reported case: Strømligning has hourly prices (02-05 cheap), Energi Data Service 15 minute prices that are
    dearer. The cheap hours are charged for the whole hour, not for the first quarter of each hour."""
    engine, result = _mixed_provider_engine({2: 0.5, 3: 0.5, 4: 0.5, 5: 0.5}, 3.0, level=40, km=90.0)
    prices = engine.get_grid_prices()
    assert prices[datetime.datetime.combine(DAY, datetime.time(3, 45))] == pytest.approx(0.5)
    planned = {timestamp: engine.charge_hours[timestamp] for timestamp in charge_hours(engine) if timestamp.date() == DAY}
    assert planned
    assert all(data["Price"] == pytest.approx(0.5) for data in planned.values()), {t: d["Price"] for t, d in planned.items()}
    per_hour: dict[int, float] = {}
    for timestamp, data in planned.items():
        per_hour[timestamp.hour] = per_hour.get(timestamp.hour, 0.0) + data["kWh"]
    # the first hours of the plan are full hours at the charge power
    assert [round(kwh, 2) for kwh in sorted(per_hour.values(), reverse=True)[:2]] == [pytest.approx(MAX_WATT / 1000, abs=0.05)] * 2
    # the overview shows the quarters that follow each other as one window, never as 02:00-02:15
    overview = result.attributes["overview"]["overview"]
    assert re.search(r"02:00-0[3-5]:\d\d", overview), overview
    assert "02:00-02:15" not in overview and "02:15-02:30" not in overview


def _trip_plan(quarter: bool, target: float = 100.0) -> dict[datetime.datetime, float]:
    """The kWh per hour the planner books for a trip above the max level, on hourly or on 15 minute prices."""
    now = datetime.datetime.combine(DAY, datetime.time(6, 30))
    settings = {
        "trip_date_time": datetime.datetime.combine(DAY, datetime.time(9)),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(18)),
        "trip_charge_procent": target,
        "max_recommended_charge_limit_battery_level": 60.0,
    }
    snap = snapshot(now, level=40, settings=settings, **PLUGGED_IN)
    if quarter:
        eds = snap.price_data["attributes"]["sensor.price"]
        eds["raw_today"] = _quarters(eds["raw_today"])
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    per_hour: dict[datetime.datetime, float] = {}
    for timestamp in charge_hours(engine):
        if engine.charge_hours[timestamp].get("trip"):
            hour = timestamp.replace(minute=0)
            per_hour[hour] = per_hour.get(hour, 0.0) + engine.charge_hours[timestamp]["kWh"]
    return per_hour


@pytest.mark.parametrize("target", [100.0, 70.0], ids=["more than the hours before departure hold", "less than one hour holds"])
def test_a_trip_is_planned_the_same_on_15_minute_prices_as_on_hourly_prices(target: float) -> None:
    hourly = _trip_plan(quarter=False, target=target)
    quarters = _trip_plan(quarter=True, target=target)
    assert hourly
    assert sum(quarters.values()) == pytest.approx(sum(hourly.values()), abs=0.1)
    assert quarters == pytest.approx(hourly, abs=0.1)
