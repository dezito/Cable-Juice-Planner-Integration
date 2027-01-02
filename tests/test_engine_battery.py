"""The battery levels the engine reads without Home Assistant: the car's, the simulated one and the home battery's."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, TZ, snapshot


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


def test_a_good_battery_level_is_used_as_it_is() -> None:
    assert _battery_level_with("62.5", [(3, "40"), (1, "55")]) == pytest.approx(62.5)


def test_the_battery_level_for_measurements_can_be_unknown_instead_of_0() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(12, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, **PLUGGED_IN)
    snap.states["sensor.ev_battery_level"] = "unavailable"
    assert engine.run_job(snap, engine.battery_level, True, None).value is None
    assert engine.run_job(snap, engine.battery_level, True).value == 0.0
    snap.states["sensor.ev_battery_level"] = "0"
    assert engine.run_job(snap, engine.battery_level, True, None).value == 0.0
