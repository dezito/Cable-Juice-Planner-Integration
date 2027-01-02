"""The solar side of the engine without Home Assistant: the forecast sources, the weather, and the charging amps per solar step."""
from __future__ import annotations

import datetime
import math
import zoneinfo
from collections import defaultdict
from copy import deepcopy
from typing import Any

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine, Snapshot

from .engine_helpers import (
    DAY,
    MAX_WATT,
    OPTIONS,
    PLUGGED_IN,
    SAT,
    SOLAR_OPTIONS,
    TEXTS,
    TZ,
    _as_utc,
    _phase_run,
    _solar_engine,
    _solcast_rows,
    _sun_kw,
    snapshot,
)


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


# ---------------------------------------------------------------------------------------------------------------- #
# The solar forecast sources: Solcast's detailedHourly, and Forecast.Solar / Helios Forecast normalised to the same rows
# by utils/solar_forecast.py (the coordinator puts them under the configured sensor)
# ---------------------------------------------------------------------------------------------------------------- #

HELIOS_SENSOR = "sensor.helios_forecast_power_now"
FORECAST_SOLAR_SENSOR = "sensor.energy_production_today"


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
