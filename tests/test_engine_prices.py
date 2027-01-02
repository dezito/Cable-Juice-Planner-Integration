"""The prices of the engine without Home Assistant: the price history, the cheap limits, the refund and a price sensor in the wrong unit."""
from __future__ import annotations

import datetime
import math
from copy import deepcopy

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import (
    DAY,
    OPTIONS,
    PLUGGED_IN,
    TEXTS,
    TZ,
    _price_history,
    _price_history_net_of,
    _short_of_hours_engine,
    charge_hours,
    run,
    snapshot,
)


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
