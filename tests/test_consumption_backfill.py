"""The consumption history: filled from the long-term statistics at start (engine/energy/power.py power_values_backfill)
and read by weekday (utils/consumption_history.py) by the solar surplus and the forecast analysis."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.energy.power import POWER_VALUE_KEYS, derive_power_values

from .engine_helpers import DAY, OPTIONS, TEXTS, TZ, snapshot

KEY = "power_consumption_without_all_exclusion"
NOW = datetime.datetime.combine(DAY, datetime.time(12))
BACKFILL_OPTIONS = {
    **OPTIONS,
    "powerwall_watt_flow_entity_id": "sensor.flow",
    "production_entity_id": "sensor.solar",
    "ignore_consumption_from_entity_ids": ["sensor.heat_pump"],
}
SENSORS = ("sensor.consumption", "sensor.heat_pump", "sensor.flow", "sensor.charger_power", "sensor.solar")


def _ts(days_back: int, hour: int) -> float:
    return datetime.datetime.combine(DAY - datetime.timedelta(days=days_back), datetime.time(hour), tzinfo=TZ).timestamp()


def _stamp(days_back: int, hour: int) -> datetime.datetime:
    return datetime.datetime.combine(DAY - datetime.timedelta(days=days_back), datetime.time(hour, 59))


def _engine(options: dict | None = None, now: datetime.datetime = NOW):
    engine = CJPEngine(const.build_config({**BACKFILL_OPTIONS, **(options or {})}), "cjp_test", TEXTS)
    snap = snapshot(now)
    for entity_id in SENSORS:
        snap.states.setdefault(entity_id, "0")
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


def _statistics(hours: list[tuple[int, int]], **values: float) -> dict:
    """The hourly means of every sensor at the hours (days back, hour); a value per sensor key (consumption=1600, ...)."""
    defaults = {"consumption": 1600.0, "heat_pump": 200.0, "flow": -300.0, "charger_power": 1000.0, "solar": 400.0}
    defaults.update(values)
    return {f"sensor.{name}": [(_ts(*hour), value) for hour in hours] for name, value in defaults.items()}


def test_derive_power_values_adjusts_for_the_battery_and_adds_in_order() -> None:
    home = {"power_consumption_entity_id_include_powerwall_discharging": False, "power_consumption_entity_id_include_powerwall_charging": True}
    values = derive_power_values(home, 1000.0, 100.0, 300.0, 50.0, 400.0, 250.0, (200.0, 10.0))
    assert set(values) == set(POWER_VALUE_KEYS)
    # 1000 + 50 (discharging not in the meter) - 300 (charging in the meter) + 200 + 10
    assert values["power_consumption"] == 960.0
    assert values["power_consumption_without_ignored"] == 860.0
    assert values["power_consumption_without_ignored_ev"] == 460.0
    assert values[KEY] == 460.0
    assert (values["ignored_consumption"], values["ev_used_consumption"], values["solar_production"]) == (100.0, 400.0, 250.0)
    # never below 0 for the forecast
    assert derive_power_values(home, 100.0, 0.0, 0.0, 0.0, 400.0, 0.0)[KEY] == 0.0


def test_backfill_adds_the_missing_days_of_an_hour_from_the_statistics() -> None:
    engine, snap = _engine()
    engine.power_values_db[10][KEY] = [[_stamp(1, 10), 111.0]]  # yesterday 10:00 is measured already
    statistics = _statistics([(1, 10), (2, 10), (4, 10), (0, 11), (0, 12)])
    statistics["sensor.solar"] = [row for row in statistics["sensor.solar"] if row[0] != _ts(2, 10)]  # no solar mean: not added
    statistics["sensor.consumption"].append((_ts(3, 10), 1600.0))  # the charger has no mean: not added

    result = engine.run_job(snap, engine.power_values_backfill, statistics, [])
    assert result.error is None, result.error
    assert result.value == 2  # 4 days ago 10:00 and today 11:00; the hour now (12:00) is not over
    assert "power_values" in result.db_saves
    assert engine.power_values_db[10][KEY] == [[_stamp(1, 10), 111.0], [_stamp(4, 10), 400.0]]  # newest first
    hour = {key: rows[-1][1] for key, rows in engine.power_values_db[10].items()}
    assert hour["power_consumption"] == 1600.0  # the battery's 300 W charging is not in the house meter
    assert hour["powerwall_charging_consumption"] == 300.0 and hour["powerwall_discharging_consumption"] == 0.0
    assert (hour["ignored_consumption"], hour["ev_used_consumption"], hour["solar_production"]) == (200.0, 1000.0, 400.0)
    assert hour["power_consumption_without_ignored"] == 1400.0
    assert engine.power_values_db[11][KEY] == [[_stamp(0, 11), 400.0]]
    assert engine.power_values_db[11]["solar_production"] == [[_stamp(0, 11), 400.0]]
    assert not engine.power_values_db[12]

    # the next start finds nothing new
    assert engine.run_job(snap, engine.power_values_backfill, statistics, []).value == 0


def test_backfill_keeps_the_length_of_the_history() -> None:
    engine, snap = _engine({"power_values_db_data_to_save": 3})
    statistics = _statistics([(back, 10) for back in range(1, 8)])
    assert engine.run_job(snap, engine.power_values_backfill, statistics, []).value == 3
    assert [row[0] for row in engine.power_values_db[10][KEY]] == [_stamp(1, 10), _stamp(2, 10), _stamp(3, 10)]


def test_backfill_adds_no_day_older_than_the_history_keeps() -> None:
    """Today's passed hours already have as many newer days as the history keeps: an older day would be cut off again at
    once, so it is not counted (and a start does not save and plan again for nothing)."""
    engine, snap = _engine({"power_values_db_data_to_save": 3})
    for key in POWER_VALUE_KEYS:
        engine.power_values_db[10][key] = [[_stamp(back, 10), 500.0] for back in (0, 1, 2)]
    assert engine.run_job(snap, engine.power_values_backfill, _statistics([(3, 10)]), []).value == 0
    assert [row[0] for row in engine.power_values_db[10][KEY]] == [_stamp(0, 10), _stamp(1, 10), _stamp(2, 10)]


def test_backfill_counts_only_the_days_it_keeps() -> None:
    """Today's passed hours have one day more in the window than the history keeps: the newest days are added first, so
    the oldest is not added (and counted) only to be cut off again."""
    engine, snap = _engine({"power_values_db_data_to_save": 3})
    assert engine.run_job(snap, engine.power_values_backfill, _statistics([(back, 10) for back in range(4)]), []).value == 3
    assert [row[0] for row in engine.power_values_db[10][KEY]] == [_stamp(0, 10), _stamp(1, 10), _stamp(2, 10)]


@pytest.mark.parametrize(
    ("charging_included", "discharging_included", "added"), [(False, False, 0), (True, False, 1), (False, True, 1), (True, True, 1)]
)
def test_an_hour_the_battery_both_charged_and_discharged_is_only_filled_when_its_net_mean_is_safe(
    charging_included: bool, discharging_included: bool, added: int
) -> None:
    """A house sensor without the battery needs its whole discharging, which the net mean of a mixed hour understates (too
    much solar surplus): not filled. With the other settings the net mean gives the same house, or more."""
    engine, snap = _engine({
        "power_consumption_entity_id_include_powerwall_charging": charging_included,
        "power_consumption_entity_id_include_powerwall_discharging": discharging_included,
    })
    result = engine.run_job(snap, engine.power_values_backfill, _statistics([(1, 10)]), [], [_ts(1, 10)])
    assert result.error is None, result.error
    assert result.value == added


def test_backfill_leaves_out_an_impossible_hour() -> None:
    """The charger drew more than the house sensor measured (with the charger in the house meter): a setting that does not
    fit the sensors. The hour is not stored as 0 W for weeks."""
    engine, snap = _engine()
    assert engine.run_job(snap, engine.power_values_backfill, _statistics([(1, 10)], charger_power=2000.0), []).value == 0
    assert not engine.power_values_db[10]


def test_backfill_needs_every_ignored_consumer_but_a_charger_left_out_by_itself() -> None:
    """A charger of another car that Cable Juice Planner leaves out by itself and that has no statistics does not stop every
    hour; one the user listed does."""
    options = {"ignore_consumption_from_entity_ids": ["sensor.heat_pump", "sensor.other_car"]}
    statistics = _statistics([(1, 10)])
    engine, snap = _engine(options)
    assert engine.run_job(snap, engine.power_values_backfill, statistics, []).value == 0
    engine, snap = _engine(options)
    assert engine.run_job(snap, engine.power_values_backfill, statistics, ["sensor.other_car"]).value == 1
    assert engine.power_values_db[10]["ignored_consumption"] == [[_stamp(1, 10), 200.0]]


def test_backfill_with_the_charger_on_its_own_meter_and_an_inverted_battery_flow() -> None:
    engine, snap = _engine({"charger_in_house_meter": False, "invert_powerwall_watt_flow_entity_id": True})
    statistics = _statistics([(1, 10)], flow=300.0)  # inverted: + is charging
    assert engine.run_job(snap, engine.power_values_backfill, statistics, []).value == 1
    hour = {key: rows[0][1] for key, rows in engine.power_values_db[10].items()}
    assert hour["powerwall_charging_consumption"] == 300.0
    assert hour["power_consumption"] == 2600.0  # the house meter plus the charger on its own meter
    assert hour[KEY] == 1400.0  # the same as with the charger in the house meter


def test_backfill_adds_the_chargers_of_the_cars_ahead_and_needs_their_means() -> None:
    engine, snap = _engine()
    engine.config["home"]["added_consumption"] = {"sensor.car_ahead": 11000.0}
    statistics = _statistics([(1, 10)])
    assert engine.run_job(snap, engine.power_values_backfill, statistics, []).value == 0  # its mean is missing: no hour
    statistics["sensor.car_ahead"] = [(_ts(1, 10), -500.0)]
    assert engine.run_job(snap, engine.power_values_backfill, statistics, []).value == 1
    assert engine.power_values_db[10]["power_consumption"] == [[_stamp(1, 10), 2100.0]]


def test_backfill_without_the_statistics_of_the_house_adds_nothing() -> None:
    engine, snap = _engine()
    statistics = _statistics([(1, 10)])
    statistics.pop("sensor.consumption")
    result = engine.run_job(snap, engine.power_values_backfill, statistics, [])
    assert result.error is None and result.value == 0
    assert not any(engine.power_values_db[hour] for hour in range(24))


def _weekday_history(hour: int) -> list:
    """4 Thursdays (DAY is one) at 2000 W and the 6 other days of last week at 500 W, newest first."""
    rows = [[_stamp(back, hour), 2000.0 if back % 7 == 0 else 500.0] for back in range(1, 29) if back % 7 == 0 or back < 7]
    return sorted(rows, key=lambda row: row[0], reverse=True)


def test_the_judged_forecast_of_an_hour_reads_the_same_weekday() -> None:
    engine, snap = _engine()
    engine.power_values_db[12][KEY] = _weekday_history(12)
    judged = []
    engine.analysis_consumption_forecast = lambda rows, value: judged.append(rows)
    assert engine.run_job(snap, engine.power_values_to_db, {KEY: 1900.0}).error is None
    assert [row[1] for row in judged[0]] == [2000.0] * 4
    assert engine.power_values_db[12][KEY][0][1] == 1900.0


def test_the_forecast_analysis_judges_a_falling_trend_as_0_like_the_surplus_uses_it() -> None:
    """4 Thursdays falling 2000 -> 400 W: the trend points to -150 W, the surplus uses 0 W, and the analysis judges 0 W."""
    engine, snap = _engine()
    falling = {7: 400.0, 14: 900.0, 21: 1500.0, 28: 2000.0}
    engine.power_values_db[12][KEY] = [[_stamp(back, 12), falling.get(back, 500.0)] for back in sorted({*falling, *range(1, 7)})]
    assert engine.get_forecast_value([[_stamp(back, 12), falling[back]] for back in sorted(falling)], "trend") < 0
    assert engine.run_job(snap, engine.power_values_to_db, {KEY: 600.0}).error is None
    day = engine.analysis_db["consumption_days"][DAY.isoformat()]
    assert day["trend"] == [pytest.approx(0.6), pytest.approx(-0.6)]  # (0 - 600 W), not (-150 - 600 W)


def test_the_solar_surplus_subtracts_the_consumption_of_the_same_weekday() -> None:
    options = {"production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.solcast_today"}
    engine, snap = _engine(options, now=datetime.datetime.combine(DAY, datetime.time(3, 30)))
    engine.power_values_db[12][KEY] = _weekday_history(12)
    snap.solcast = {"sensor.solcast_today": [{"period_start": NOW.replace(tzinfo=TZ), "pv_estimate": 3.0}]}
    engine.get_integration = lambda entity_id: "solcast_solar"
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert result.value[NOW][0] == pytest.approx(1.0)  # 3000 W sun - 2000 W of a Thursday


def test_a_falling_trend_over_4_weekdays_never_gives_more_surplus_than_the_sun() -> None:
    """The trend of 4 Thursdays falling 2000 -> 400 W points to -150 W: the consumption counts as 0, not as power given back."""
    options = {"production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.solcast_today"}
    engine, snap = _engine(options, now=datetime.datetime.combine(DAY, datetime.time(3, 30)))
    falling = {7: 400.0, 14: 900.0, 21: 1500.0, 28: 2000.0}
    engine.power_values_db[12][KEY] = [[_stamp(back, 12), falling.get(back, 500.0)] for back in sorted({*falling, *range(1, 7)})]
    snap.settings["forecast_type"] = "trend"
    engine.consumption_forecast_type = "trend"
    snap.solcast = {"sensor.solcast_today": [{"period_start": NOW.replace(tzinfo=TZ), "pv_estimate": 3.0}]}
    engine.get_integration = lambda entity_id: "solcast_solar"
    assert engine.get_forecast_value([[_stamp(back, 12), falling[back]] for back in sorted(falling)], "trend") < 0
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert engine.consumption_forecast_type == "trend"
    assert result.value[NOW][0] == pytest.approx(3.0)


def test_the_solar_surplus_reads_every_day_until_a_weekday_has_4_measurements() -> None:
    options = {"production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.solcast_today"}
    engine, snap = _engine(options, now=datetime.datetime.combine(DAY, datetime.time(3, 30)))
    engine.power_values_db[12][KEY] = [row for row in _weekday_history(12) if row[0] != _stamp(28, 12)]  # 3 Thursdays
    snap.solcast = {"sensor.solcast_today": [{"period_start": NOW.replace(tzinfo=TZ), "pv_estimate": 3.0}]}
    engine.get_integration = lambda entity_id: "solcast_solar"
    result = engine.run_job(snap, engine.get_solar_kwh_forecast)
    assert result.error is None, result.error
    assert result.value[NOW][0] > 1.0  # the other days' lower consumption counts too
