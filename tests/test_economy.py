"""Charging economy: achieved price compared with average, daily charging and the lowest possible."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.economy import average_price, fill_cheapest

from .engine_helpers import DAY, OPTIONS, TEXTS, TZ, snapshot

KW = 3 * 16 * 230 / 1000  # 11.04 kW, the test charger


def _ts(day: datetime.date, hour: int) -> float:
    return datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ).timestamp()


def test_fill_cheapest_takes_the_cheapest_hours_first() -> None:
    prices = {_ts(DAY, h): p for h, p in [(0, 1.0), (1, 0.5), (2, 2.0)]}
    # 15 kWh at 11.04 kW: the 0.5 hour full, the rest at 1.0
    assert fill_cheapest(prices, _ts(DAY, 0), _ts(DAY, 3), 15.0, KW) == pytest.approx(KW * 0.5 + (15 - KW) * 1.0)
    # more than fits in the window: the rest at the average price
    assert fill_cheapest(prices, _ts(DAY, 1), _ts(DAY, 2), 15.0, KW) == pytest.approx(KW * 0.5 + (15 - KW) * 0.5)
    assert average_price(prices, _ts(DAY, 0), _ts(DAY, 3)) == pytest.approx(3.5 / 3)
    assert fill_cheapest({}, 0.0, 3600.0, 1.0, KW) is None


def _engine(settings: dict | None = None, scale: float | None = None) -> tuple[CJPEngine, object]:
    engine = CJPEngine(const.build_config({**OPTIONS, **({"price_scale": scale} if scale else {})}), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)), settings=settings)
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


def test_month_compares_with_daily_and_lowest() -> None:
    """Plugged in Tuesday 17:00 to Thursday 08:00, departure Wednesday 07:00 in the work plan.
    CJP charged 22 kWh in Wednesday night's cheap hours (after the departure, the car stayed home)."""
    tuesday, wednesday = DAY - datetime.timedelta(days=2), DAY - datetime.timedelta(days=1)
    prices = {}
    for day, night in ((tuesday, 1.0), (wednesday, 0.4)):
        for hour in range(24):
            prices[_ts(day, hour)] = night if hour < 6 else 2.0
    engine, snap = _engine({"workplan_charging": True, "workday_wednesday": True, "workday_departure_wednesday": datetime.time(7, 0)})
    # CJP's charging history: two sessions in Wednesday night at 0.4
    wednesday_night = datetime.datetime.combine(wednesday, datetime.time(0))
    engine.charging_history_db.update({
        wednesday_night.replace(hour=1): {"kWh": 11.0, "cost": 4.4, "kWh_from_grid": 11.0},
        wednesday_night.replace(hour=2): {"kWh": 11.0, "cost": 4.4, "kWh_from_grid": 11.0},
    })
    window = (_ts(tuesday, 17), _ts(DAY, 8))
    result = engine.run_job(snap, engine.economy_update, {"prices": prices, "windows": [window], "odometer_months": {DAY.strftime("%Y-%m"): 440.0}})
    assert result.error is None, result.error
    month = result.attributes["economy"]["months"][-1]
    assert month["kwh"] == pytest.approx(22.0)
    assert month["achieved"] == pytest.approx(8.8)
    # daily charging: Wednesday's departure at 07:00, so Wednesday night 00-06 at 0.4 as well
    assert month["daily"] == pytest.approx(22.0 * 0.4)
    assert month["lowest"] == pytest.approx(22.0 * 0.4)
    assert month["average_unit"] > month["achieved_unit"]
    assert month["price_per_km"] == pytest.approx(8.8 / 440)
    assert result.states["economy"] == pytest.approx(0.0)


def test_daily_charging_cannot_wait_for_a_cheaper_night() -> None:
    """Departure Wednesday 07:00: daily charging must charge Tuesday night (1.0). The car stayed
    home on Wednesday and CJP waited for Wednesday night (0.4): saving and score 100 %."""
    tuesday, wednesday = DAY - datetime.timedelta(days=2), DAY - datetime.timedelta(days=1)
    prices = {}
    for day in (tuesday, wednesday, DAY):
        for hour in range(24):
            prices[_ts(day, hour)] = 2.0
    for hour in (22, 23):
        prices[_ts(tuesday, hour)] = 1.0
        prices[_ts(wednesday, hour)] = 0.4
    for hour in range(6):
        prices[_ts(wednesday, hour)] = 1.0
        prices[_ts(DAY, hour)] = 0.4
    engine, snap = _engine({"workplan_charging": True, "workday_wednesday": True, "workday_departure_wednesday": datetime.time(7, 0)})
    engine.charging_history_db[datetime.datetime.combine(wednesday, datetime.time(23))] = {"kWh": 11.0, "cost": 4.4, "kWh_from_grid": 11.0}
    window = (_ts(tuesday, 17), _ts(DAY, 8))
    month = engine.run_job(snap, engine.economy_update, {"prices": prices, "windows": [window]}).attributes["economy"]["months"][-1]
    assert month["daily"] == pytest.approx(11.0 * 1.0)
    assert month["lowest"] == pytest.approx(11.0 * 0.4)
    assert month["saving_daily"] == pytest.approx(11.0 - 4.4)
    assert month["score"] == pytest.approx(1.0)


@pytest.mark.parametrize(("scale", "score"), [(None, None), (0.01, 1.0)])
def test_a_month_with_almost_nothing_to_save_has_a_score_in_a_cheap_currency(scale, score) -> None:
    """The same month as above with prices 10000 times smaller: about 0.001 to save is below the 0.01 kroner limit, but not with a
    price scale of 0.01 (the limit is 0.0001 there; the prices are smaller still to keep the month's saving under 0.01)."""
    tuesday, wednesday = DAY - datetime.timedelta(days=2), DAY - datetime.timedelta(days=1)
    prices = {}
    for day in (tuesday, wednesday, DAY):
        for hour in range(24):
            prices[_ts(day, hour)] = 0.0002
    for hour in (22, 23):
        prices[_ts(tuesday, hour)] = 0.0001
        prices[_ts(wednesday, hour)] = 0.00004
    for hour in range(6):
        prices[_ts(wednesday, hour)] = 0.0001
        prices[_ts(DAY, hour)] = 0.00004
    engine, snap = _engine({"workplan_charging": True, "workday_wednesday": True, "workday_departure_wednesday": datetime.time(7, 0)}, scale)
    engine.charging_history_db[datetime.datetime.combine(wednesday, datetime.time(23))] = {"kWh": 11.0, "cost": 0.00044, "kWh_from_grid": 11.0}
    window = (_ts(tuesday, 17), _ts(DAY, 8))
    month = engine.run_job(snap, engine.economy_update, {"prices": prices, "windows": [window]}).attributes["economy"]["months"][-1]
    assert month["score"] == (pytest.approx(score) if score is not None else None)


def test_sources_per_month_and_public_charging() -> None:
    engine, snap = _engine()
    day = datetime.datetime.combine(DAY, datetime.time(2))
    engine.charging_history_db.update({
        day: {"kWh": 10.0, "cost": 5.0, "kWh_from_grid": 6.0, "kWh_from_local_energy": 4.0, "solar_kwh_of_local_energy": 3.0, "powerwall_kwh_of_local_energy": 1.0},
        day.replace(hour=14): {"kWh": 20.0, "cost": 60.0, "kWh_from_public": 20.0, "charging_type": "public_charging"},
    })
    month = engine.run_job(snap, engine.economy_update, {}).attributes["economy"]["months"][-1]
    assert (month["grid"], month["solar"], month["powerwall"], month["public"]) == (6.0, 3.0, 1.0, 20.0)
    assert month["public_cost"] == 60.0 and month["cost"] == 65.0
    # without connection windows there is nothing to compare
    assert month["score"] is None and month["saving_daily"] is None


def test_windows_are_recorded_from_the_charger_status() -> None:
    engine, snap = _engine()
    assert engine.run_job(snap, engine.charger_status_changed, "awaiting_start", "disconnected").error is None
    assert engine.economy_db["windows"][-1]["end"] is None
    assert engine.run_job(snap, engine.charger_status_changed, "disconnected", "completed").error is None
    assert engine.economy_db["windows"][-1]["end"] is not None


def test_own_prices_are_stored_and_used() -> None:
    """hour_end keeps the plan's prices of the passed hours; they win over the price sensor's history."""
    engine, snap = _engine()
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    stored = engine.economy_db["prices"]
    assert stored and max(stored) <= _ts(DAY, 12)
    assert all(ts <= _ts(DAY, 12) for ts in stored)
    yesterday = DAY - datetime.timedelta(days=1)
    engine.charging_history_db[datetime.datetime.combine(DAY, datetime.time(2))] = {"kWh": 11.0, "cost": 11.0, "kWh_from_grid": 11.0}
    window = (_ts(yesterday, 20), _ts(DAY, 8))
    # the sensor history says 9.0, the plan's own prices (from the test prices) win where they exist
    sensor_prices = {_ts(yesterday, h): 9.0 for h in range(20, 24)} | {_ts(DAY, h): 9.0 for h in range(8)}
    month = engine.run_job(snap, engine.economy_update, {"prices": sensor_prices, "windows": [window]}).attributes["economy"]["months"][-1]
    assert month["lowest"] < 11.0 * 9.0


def test_quarter_hour_prices_are_stored_as_hour_averages_and_estimates_are_not_kept() -> None:
    """A stored hour is the average of its intervals (not the last quarter), only when fully
    covered, and never a price that was filled from history or a forecast."""
    engine, snap = _engine()
    at = lambda hour, minute=0: datetime.datetime.combine(DAY, datetime.time(hour, minute))  # noqa: E731
    prices: dict = {}
    sources: dict = {}

    def add(hour: int, values: tuple, source: str, minutes: tuple = (0, 15, 30, 45)) -> None:
        for minute, price in zip(minutes, values):
            prices[at(hour, minute)] = price
            sources[at(hour, minute)] = source

    add(7, (9.0,), "")  # no known source: never kept as a measured price
    add(8, (1.0, 2.0, 3.0, 6.0), "p:real")  # kept as the average
    add(9, (4.0, 4.0, 4.0), "p:real", minutes=(0, 15, 45))  # 09:30 is missing: not stretched over the hole
    add(10, (5.0, 5.0, 5.0, 5.0), "database")  # filled from the price history
    add(11, (7.0, 7.0, 7.0, 7.0), "p:forecast")  # a forecast
    add(12, (2.0, 2.0, 2.0, 2.0), "p:real")  # the hour that is starting/ending when the job runs: kept
    add(13, (1.0,), "p:real")  # not started yet
    engine.get_grid_prices = lambda *args, **kwargs: prices  # type: ignore[method-assign]
    engine.grid_price_cache = {"sources": sources}
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    assert engine.economy_db["prices"] == {
        _ts(DAY, 8): pytest.approx((1.0 + 2.0 + 3.0 + 6.0) / 4),
        _ts(DAY, 12): pytest.approx(2.0),
    }
    assert "prices_averaged_since" in engine.economy_db


def test_score_when_the_window_ends_at_the_departure() -> None:
    """Plugged in in the evening, unplugged at the departure: daily = lowest, the score still shows
    how close CJP came to the cheapest hours, measured from the average."""
    yesterday = DAY - datetime.timedelta(days=1)
    prices = {_ts(yesterday, h): 2.0 for h in range(17, 24)} | {_ts(DAY, h): (0.5 if h < 4 else 1.5) for h in range(7)}
    engine, snap = _engine({"workplan_charging": True, "workday_thursday": True, "workday_departure_thursday": datetime.time(7, 0)})
    # CJP charged 11 kWh at 1.5 (not the cheapest 0.5 hours)
    engine.charging_history_db[datetime.datetime.combine(DAY, datetime.time(5))] = {"kWh": 11.0, "cost": 16.5, "kWh_from_grid": 11.0}
    month = engine.run_job(snap, engine.economy_update, {"prices": prices, "windows": [(_ts(yesterday, 17), _ts(DAY, 7))]}).attributes["economy"]["months"][-1]
    assert month["daily"] == pytest.approx(month["lowest"])
    average = sum(prices.values()) / len(prices)
    assert month["score"] == pytest.approx((average * 11 - 16.5) / (average * 11 - 0.5 * 11), abs=0.001)


def test_daily_without_prices_is_not_free() -> None:
    """Hours without a price after the departure were counted as 0: daily came out below the lowest."""
    yesterday = DAY - datetime.timedelta(days=1)
    # prices only until the departure at 01:00, the car stayed plugged in until 09:00 (no prices after)
    prices = {_ts(yesterday, h): 2.0 for h in range(22, 24)} | {_ts(DAY, 0): 2.0}
    engine, snap = _engine({"workplan_charging": True, "workday_thursday": True, "workday_departure_thursday": datetime.time(1, 0)})
    engine.charging_history_db[datetime.datetime.combine(DAY, datetime.time(3))] = {"kWh": 40.0, "cost": 80.0, "kWh_from_grid": 40.0}
    month = engine.run_job(snap, engine.economy_update, {"prices": prices, "windows": [(_ts(yesterday, 22), _ts(DAY, 9))]}).attributes["economy"]["months"][-1]
    assert month["daily"] >= month["lowest"] > 0
    assert month["daily_unit"] == pytest.approx(2.0)


# --- the refund: the cost is booked with it taken off (calc_kwh_price), so the compared prices must be too ----------------


def _refund_engine(refund: float, settings: dict | None = None) -> tuple[CJPEngine, object]:
    engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund}), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(23, 30)), settings=settings)
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


@pytest.mark.parametrize("refund", [0.0, 0.8], ids=["no refund", "a refund"])
def test_charging_in_the_dearest_hour_is_never_a_saving_because_of_the_refund(refund: float) -> None:
    yesterday = DAY - datetime.timedelta(days=1)
    gross = {18: 2.0, 19: 1.8, 20: 1.5}  # as the price sensor gives them
    engine, snap = _refund_engine(refund)
    engine.charging_history_db[datetime.datetime.combine(yesterday, datetime.time(18))] = {
        "kWh": 11.0, "cost": 11.0 * (gross[18] - refund), "kWh_from_grid": 11.0}
    data = {"prices": {_ts(yesterday, hour): price for hour, price in gross.items()}, "windows": [(_ts(yesterday, 18), _ts(yesterday, 21))]}
    result = engine.run_job(snap, engine.economy_update, data)
    assert result.error is None, result.error
    month = result.attributes["economy"]["months"][-1]
    assert month["lowest"] == pytest.approx(11.0 * (1.5 - refund))
    assert month["average"] == pytest.approx(11.0 * (sum(gross.values()) / 3 - refund), abs=0.001)
    assert month["daily"] == pytest.approx(month["lowest"])
    assert month["saving_daily"] == pytest.approx(-5.5)
    assert month["score"] == pytest.approx(-0.875, abs=0.001)


def test_the_refund_moves_every_compared_price_by_the_same_amount_per_kwh() -> None:
    """Also with a departure inside the window, more energy than fits before it and hours without a price: so the stored
    comparisons of an earlier version can be corrected without their prices."""
    yesterday = DAY - datetime.timedelta(days=1)
    prices = {_ts(yesterday, 22): 2.0, _ts(yesterday, 23): 1.0, _ts(DAY, 0): 3.0, _ts(DAY, 3): 0.2}
    found = {}
    for refund in (0.0, 0.8):
        engine, snap = _refund_engine(refund, {"workplan_charging": True, "workday_thursday": True, "workday_departure_thursday": datetime.time(1, 0)})
        engine.charging_history_db[datetime.datetime.combine(DAY, datetime.time(3))] = {"kWh": 40.0, "cost": 80.0, "kWh_from_grid": 40.0}
        assert engine.run_job(snap, engine.economy_update, {"prices": prices, "windows": [(_ts(yesterday, 22), _ts(DAY, 9))]}).error is None
        found[refund] = engine.economy_db["windows"][0]
    assert found[0.0]["kwh"] == found[0.8]["kwh"] == 40.0
    for key in ("average", "daily", "lowest"):
        assert found[0.0][key] - found[0.8][key] == pytest.approx(0.8 * 40.0, abs=0.002), key


def _stored_before_the_refund_fix() -> dict:
    hour = _ts(DAY, 10)
    return {
        "version": 2,
        "windows": [
            {"start": 1.0, "end": 2.0, "kwh": 11.0, "achieved": 13.2, "average": 19.433, "daily": 18.0, "lowest": 16.5},
            {"start": 3.0, "end": 4.0, "kwh": 0.0, "achieved": 0.0},
            {"start": 5.0, "end": None},
        ],
        "prices": {hour: 1.5},
        "prices_history": {hour + 3600.0: 2.5},
        "prices_dst_copy": {hour + 7200.0: 3.5},
    }


@pytest.mark.parametrize("refund", [0.0, 0.8], ids=["no refund", "a refund"])
def test_stored_comparisons_get_the_refund_taken_off_once(refund: float) -> None:
    """In place: calculating them again could move energy between connections (older charging is merged per day) and lose
    those whose prices are gone. The kept prices stay as they are."""
    engine, snap = _refund_engine(refund)
    assert engine.run_job(snap, engine.load_economy_db, _stored_before_the_refund_fix()).error is None
    expected = _stored_before_the_refund_fix()
    first = expected["windows"][0]
    for key in ("average", "daily", "lowest"):
        first[key] = pytest.approx(first[key] - refund * 11.0)
    assert engine.economy_db["windows"] == expected["windows"]
    for key in ("prices", "prices_history", "prices_dst_copy"):
        assert engine.economy_db[key] == expected[key]
    assert engine.economy_db["version"] == 3
    assert engine.run_job(snap, engine.load_economy_db, engine.economy_db).error is None  # the next start
    assert engine.economy_db["windows"] == expected["windows"]


def test_without_a_price_provider_nothing_is_corrected_or_compared() -> None:
    """The refund is not known then, and it is never taken as 0: the stored comparisons wait for a later start."""
    engine, snap = _refund_engine(0.8)
    provider, engine.price_provider = engine.price_provider, None
    assert engine.run_job(snap, engine.load_economy_db, _stored_before_the_refund_fix()).error is None
    assert engine.economy_db["windows"] == _stored_before_the_refund_fix()["windows"] and engine.economy_db["version"] == 2
    yesterday = DAY - datetime.timedelta(days=1)
    engine.economy_db["windows"] = []
    engine.charging_history_db[datetime.datetime.combine(yesterday, datetime.time(18))] = {"kWh": 11.0, "cost": 13.2, "kWh_from_grid": 11.0}
    data = {"prices": {_ts(yesterday, 18): 2.0}, "windows": [(_ts(yesterday, 18), _ts(yesterday, 19))]}
    result = engine.run_job(snap, engine.economy_update, data)
    assert result.error is None, result.error
    assert "lowest" not in engine.economy_db["windows"][0]
    engine.price_provider = provider
    assert engine.run_job(snap, engine.economy_update, data).error is None  # compared once the refund is known
    assert engine.economy_db["windows"][0]["lowest"] == pytest.approx(11.0 * 1.2)


# --- solar and home battery energy: Score and Lowest only count connections charged from the grid alone -------------------

GROSS = {18: 2.0, 19: 1.8, 20: 1.5}


def _booked(grid: float = 11.0, solar: float = 0.0, powerwall: float = 0.0, value: float = 0.0) -> dict:
    """11 kWh in the dearest hour as CJP books it: the grid share at the price, solar and the home battery at their own value."""
    local = solar + powerwall
    return {"kWh": grid + local, "cost": grid * GROSS[18] + local * value, "kWh_from_grid": grid,
            "kWh_from_local_energy": local, "solar_kwh_of_local_energy": solar, "powerwall_kwh_of_local_energy": powerwall}


def _compare(sessions: dict[int, dict]) -> tuple[CJPEngine, object]:
    """One connection 18-21 on each of the days `days before DAY` -> its charging at 18:00."""
    engine, snap = _refund_engine(0.0)
    engine.charging_history_db.clear()
    prices, windows = {}, []
    for days_ago, session in sorted(sessions.items(), reverse=True):
        day = DAY - datetime.timedelta(days=days_ago)
        engine.charging_history_db[datetime.datetime.combine(day, datetime.time(18))] = session
        prices |= {_ts(day, hour): price for hour, price in GROSS.items()}
        windows.append((_ts(day, 18), _ts(day, 21)))
    result = engine.run_job(snap, engine.economy_update, {"prices": prices, "windows": windows})
    assert result.error is None, result.error
    return engine, result


@pytest.mark.parametrize(
    ("session", "saved"),
    [
        (_booked(grid=5.5, solar=5.5, value=0.30), 3.85),
        (_booked(grid=5.5, powerwall=5.5, value=0.50), 2.75),
        (_booked(grid=9.9, solar=1.1, value=0.30), -3.63),
    ],
    ids=["half solar", "half home battery", "a tenth solar"],
)
def test_charging_with_local_energy_in_the_dearest_hour_gets_no_score(session: dict, saved: float) -> None:
    """The lowest price is all grid: next to a cost with solar or the home battery in it the score said nothing about the hours."""
    _engine_, result = _compare({1: session})
    month = result.attributes["economy"]["months"][-1]
    assert month["score"] is None and month["scored_lowest_unit"] is None
    assert (month["windows"], month["scored_windows"], month["left_out_windows"]) == (1, 0, 1)
    assert month["saving_daily"] == pytest.approx(saved, abs=0.006)  # Saved still compares every connection
    total = result.attributes["economy"]["total"]
    assert total["score"] is None and total["left_out_windows"] == 1


def test_a_trace_of_local_energy_does_not_leave_a_connection_out() -> None:
    _engine_, result = _compare({1: _booked(grid=10.996, solar=0.004, value=0.30)})
    month = result.attributes["economy"]["months"][-1]
    assert (month["scored_windows"], month["left_out_windows"]) == (1, 0)
    assert month["score"] == pytest.approx(-0.873, abs=0.001)


def test_score_and_lowest_come_from_the_grid_only_connections_of_the_month() -> None:
    engine, result = _compare({2: _booked(), 1: _booked(grid=5.5, solar=5.5, value=0.30)})
    month = result.attributes["economy"]["months"][-1]
    assert (month["windows"], month["scored_windows"], month["left_out_windows"]) == (2, 1, 1)
    assert month["score"] == pytest.approx(-0.875, abs=0.001)
    assert month["scored_kwh"] == pytest.approx(11.0) and month["scored_lowest_unit"] == pytest.approx(1.5)
    # everything else still covers both
    assert month["compared_kwh"] == pytest.approx(22.0) and month["saving_daily"] == pytest.approx(-5.5 + 3.85, abs=0.006)
    total = result.attributes["economy"]["total"]
    assert total["score"] == pytest.approx(-0.875, abs=0.003) and (total["windows"], total["left_out_windows"]) == (2, 1)
    assert [window["local_kwh"] for window in engine.economy_db["windows"]] == [0.0, 5.5]


def _publish_stored(history: list[dict]) -> tuple[CJPEngine, object, dict]:
    """A comparison stored before CJP kept the local energy of a connection, and the charging history as it is now."""
    engine, snap = _refund_engine(0.0)
    yesterday = DAY - datetime.timedelta(days=1)
    window = {"start": _ts(yesterday, 18), "end": _ts(yesterday, 21), "kwh": 11.0, "achieved": 22.0,
              "average": 19.433, "daily": 16.5, "lowest": 16.5}
    engine.economy_db["windows"] = [window]
    engine.charging_history_db.clear()
    for index, session in enumerate(history):
        engine.charging_history_db[datetime.datetime.combine(yesterday, datetime.time(18, index))] = session
    result = engine.run_job(snap, engine.publish_economy)
    assert result.error is None, result.error
    return engine, snap, result.attributes["economy"]["months"][-1]


def test_a_stored_comparison_gets_its_local_energy_from_the_same_charging() -> None:
    engine, snap, month = _publish_stored([_booked()])
    assert engine.economy_db["windows"][0]["local_kwh"] == 0.0
    assert month["score"] == pytest.approx(-0.875, abs=0.001) and month["left_out_windows"] == 0
    engine.charging_history_db.clear()  # kept with the comparison: a later merge of the history does not change it
    result = engine.run_job(snap, engine.publish_economy)
    assert result.attributes["economy"]["months"][-1]["score"] == pytest.approx(-0.875, abs=0.001)
    local = {**_booked(grid=5.5, solar=5.5, value=2.0), "cost": 22.0}
    engine, _snap, month = _publish_stored([local])
    assert engine.economy_db["windows"][0]["local_kwh"] == 5.5
    assert month["score"] is None and month["left_out_windows"] == 1


@pytest.mark.parametrize(
    "history",
    [[], [{**_booked(), "kWh": 16.0, "kWh_from_grid": 16.0}], [{**_booked(), "cost": 20.0}], [{**_booked(), "cost": None}]],
    ids=["no charging left", "merged with other charging of the day", "another cost", "no cost"],
)
def test_a_stored_comparison_without_its_own_charging_is_left_out_never_counted_as_grid_only(history: list[dict]) -> None:
    engine, _snap, month = _publish_stored(history)
    assert "local_kwh" not in engine.economy_db["windows"][0]
    assert month["score"] is None and month["left_out_windows"] == 1
    assert month["saving_daily"] == pytest.approx(-5.5)


@pytest.mark.parametrize("broken", [None, "0", float("nan")], ids=["null", "text", "nan"])
def test_a_broken_stored_local_energy_is_left_out_and_never_stops_the_start(broken) -> None:
    engine, snap, _month = _publish_stored([_booked()])
    engine.economy_db["windows"][0]["local_kwh"] = broken
    result = engine.run_job(snap, engine.publish_economy)
    assert result.error is None, result.error
    month = result.attributes["economy"]["months"][-1]
    assert month["score"] is None and month["left_out_windows"] == 1


def test_old_results_are_calculated_again() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)))
    old = {"windows": [{"start": 1.0, "end": 2.0, "kwh": 5.0, "achieved": 1.0, "daily": 0.1, "lowest": 0.5, "average": 2.0}]}
    assert engine.run_job(snap, engine.startup, {"economy": old}).error is None
    assert "daily" not in engine.economy_db["windows"][0] and engine.economy_db["version"] == 3

def test_subscription_compares_completed_recorded_months() -> None:
    """The fixed fee uses existing history cost, including local energy, and skips the current month."""
    engine, snap = _engine({"subscription_monthly_price": 100.0})
    previous = datetime.datetime.combine(DAY.replace(day=1) - datetime.timedelta(days=1), datetime.time(2))
    older = previous.replace(day=1) - datetime.timedelta(days=1)
    current = datetime.datetime.combine(DAY, datetime.time(2))
    engine.charging_history_db.update({
        older: {"kWh": 20.0, "cost": 140.0, "kWh_from_grid": 10.0, "kWh_from_local_energy": 10.0, "solar_kwh_of_local_energy": 10.0},
        previous: {"kWh": 10.0, "cost": 80.0, "kWh_from_public": 10.0, "charging_type": "public_charging"},
        current: {"kWh": 10.0, "cost": 200.0, "kWh_from_grid": 10.0},
    })

    attrs = engine.run_job(snap, engine.publish_economy).attributes["economy"]
    months = {row["month"]: row for row in attrs["months"]}
    assert months[older.strftime("%Y-%m")]["subscription_saving"] == 40.0
    assert months[previous.strftime("%Y-%m")]["subscription_saving"] == -20.0
    assert months[current.strftime("%Y-%m")]["subscription_status"] == "current"
    assert months[current.strftime("%Y-%m")]["subscription_saving"] is None
    assert attrs["subscription_total"] == {
        "enabled": True,
        "comparable_months": 2,
        "recorded_cost": 220.0,
        "price": 200.0,
        "saving": 20.0,
    }


def test_subscription_disabled_and_invalid_cost_is_incomplete() -> None:
    previous = datetime.datetime.combine(DAY.replace(day=1) - datetime.timedelta(days=1), datetime.time(2))
    engine, snap = _engine()
    engine.charging_history_db[previous] = {"kWh": 10.0, "cost": 50.0, "kWh_from_grid": 10.0}
    attrs = engine.run_job(snap, engine.publish_economy).attributes["economy"]
    assert attrs["months"][-1]["subscription_status"] == "disabled"
    assert attrs["subscription_total"]["enabled"] is False

    engine, snap = _engine({"subscription_monthly_price": 100.0})
    engine.charging_history_db[previous] = {"kWh": 10.0, "cost": float("nan"), "kWh_from_grid": 10.0}
    start = previous - datetime.timedelta(hours=1)
    end = previous + datetime.timedelta(hours=1)
    prices = {
        _ts(start.date(), start.hour): 1.0,
        _ts(previous.date(), previous.hour): 2.0,
    }
    attrs = engine.run_job(
        snap,
        engine.economy_update,
        {"prices": prices, "windows": [(_ts(start.date(), start.hour), _ts(end.date(), end.hour))]},
    ).attributes["economy"]
    month = next(row for row in attrs["months"] if row["month"] == previous.strftime("%Y-%m"))
    assert month["subscription_status"] == "incomplete"
    assert month["subscription_recorded_cost"] is None
    assert month["cost"] is None
    assert month["achieved_unit"] is None
    assert month["saving_daily"] is None
    assert month["score"] is None
    assert attrs["subscription_total"]["comparable_months"] == 0


def test_an_hour_with_only_its_first_quarter_on_a_quarter_hour_day_is_not_stored() -> None:
    engine, snap = _engine()
    at = lambda hour, minute=0: datetime.datetime.combine(DAY, datetime.time(hour, minute))  # noqa: E731
    prices = {at(8, m): 1.0 + m / 60 for m in (0, 15, 30, 45)}
    prices[at(9)] = 7.0  # only :00 of hour 9, while the day is quarter-hourly
    prices.update({at(10, m): 2.0 for m in (0, 15, 30, 45)})
    sources = {moment: "p:real" for moment in prices}
    engine.get_grid_prices = lambda *args, **kwargs: prices  # type: ignore[method-assign]
    engine.grid_price_cache = {"sources": sources}
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    assert set(engine.economy_db["prices"]) == {_ts(DAY, 8), _ts(DAY, 10)}


def test_the_repeated_autumn_hour_is_stored_for_both_real_hours_and_marked_copied() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    change = datetime.date(2026, 10, 25)  # clocks go back at 03:00 CEST: 02:00-03:00 happens twice
    snap = snapshot(datetime.datetime.combine(change + datetime.timedelta(days=1), datetime.time(12, 0)))
    assert engine.run_job(snap, engine.startup, {}).error is None
    prices = {datetime.datetime.combine(change, datetime.time(h)): 1.0 + h for h in range(24)}  # one price for the repeated 02:00
    engine.get_grid_prices = lambda *args, **kwargs: prices  # type: ignore[method-assign]
    engine.grid_price_cache = {"sources": {moment: "p:real" for moment in prices}}
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    first = datetime.datetime(2026, 10, 25, 0, tzinfo=datetime.UTC).timestamp()  # 02:00 CEST
    second = first + 3600.0  # 02:00 CET
    stored = engine.economy_db["prices"]
    assert stored[first] == 3.0 and stored[first + 7200.0] == 4.0  # 03:00 CET follows the second 02:00
    # the copy for the second 02:00 is kept apart: the monthly economy comparison never sees it
    assert second not in stored
    assert engine.economy_db["prices_dst_copy"] == {second: 3.0}


def test_the_daily_economy_update_keeps_the_price_sensor_statistics_for_the_what_if_replays() -> None:
    engine, snap = _engine()
    stored_hour, new_hour, old_hour = _ts(DAY, 10), _ts(DAY, 11), _ts(DAY - datetime.timedelta(days=500), 11)
    engine.economy_db["prices"] = {stored_hour: 1.5}
    result = engine.run_job(snap, engine.economy_update, {"prices": {stored_hour: 9.0, new_hour: 2.0, old_hour: 3.0}, "windows": [], "odometer_months": {}})
    assert result.error is None, result.error
    history = engine.economy_db["prices_history"]
    assert history[new_hour] == 2.0  # a price CJP did not store itself is kept
    assert stored_hour not in history  # a stored price always wins and is not duplicated
    assert old_hour not in history  # trimmed after 400 days
    # once CJP stores the hour itself, the history copy goes
    engine.economy_db["prices"][new_hour] = 2.5
    assert engine.run_job(snap, engine.economy_update, {"prices": {new_hour: 2.0}, "windows": [], "odometer_months": {}}).error is None
    assert new_hour not in engine.economy_db["prices_history"]


def _at(hour: int) -> datetime.datetime:
    return datetime.datetime.combine(DAY, datetime.time(hour))


def test_an_hour_filled_from_the_history_while_its_tariffs_are_lost_is_marked_and_no_other_history_hour_is() -> None:
    """The provider left the hour out for lost tariffs and the history filled it: the recorder must not fill it either."""
    engine, snap = _engine()
    prices = {_at(h): 1.0 for h in range(9)}
    sources = {_at(h): "p:real" for h in range(9)} | {_at(8): "database", _at(5): "database"}
    engine.get_grid_prices = lambda *args, **kwargs: prices  # type: ignore[method-assign]
    engine.grid_price_cache = {"sources": sources, "lost_tariffs": {_at(8): True}}
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    marks = engine.economy_db["prices_unmeasured"]
    assert _ts(DAY, 8) in marks
    assert _ts(DAY, 5) not in marks  # a history hour the provider had no tariff trouble with is the recorder's to fill


def test_a_window_with_an_unmeasured_hour_is_not_compared_so_its_saving_cannot_look_better() -> None:
    yesterday = DAY - datetime.timedelta(days=1)
    prices = {_ts(yesterday, h): 2.0 for h in range(17, 24)} | {_ts(DAY, h): (0.5 if h < 4 else 1.5) for h in range(7)}
    window = (_ts(yesterday, 17), _ts(DAY, 7))

    def compared(marks: dict) -> dict:
        engine, snap = _engine({"workplan_charging": True, "workday_thursday": True, "workday_departure_thursday": datetime.time(7, 0)})
        engine.charging_history_db[datetime.datetime.combine(DAY, datetime.time(5))] = {"kWh": 11.0, "cost": 16.5, "kWh_from_grid": 11.0}
        engine.economy_db["prices_unmeasured"] = marks
        assert engine.run_job(snap, engine.economy_update, {"prices": prices, "windows": [window]}).error is None
        return next(w for w in engine.economy_db["windows"] if w["start"] == window[0])

    assert "achieved" in compared({})  # the control: without a mark the window is compared
    assert "achieved" not in compared({_ts(DAY, 3): True})  # the hour 3 has no measured price: the window waits
    assert "achieved" not in compared({_ts(yesterday, 16) + 1800: True})  # an hour that ends inside the window counts too
    assert "achieved" in compared({_ts(yesterday, 16): True, _ts(DAY, 7): True})  # the hours before and after it do not


def test_an_hour_with_a_stored_real_price_is_not_marked_when_the_tariffs_are_lost_later_the_same_day() -> None:
    """After a restart in an outage every hour of today is corrected: the hours stored before the loss keep their real price."""
    engine, snap = _engine()
    engine.economy_db["prices"] = {_ts(DAY, 5): 1.25}
    prices = {_at(h): 1.0 for h in range(9)}
    engine.get_grid_prices = lambda *args, **kwargs: prices  # type: ignore[method-assign]
    engine.grid_price_cache = {"sources": {_at(h): "p:corrected" for h in range(9)}}
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    assert _ts(DAY, 5) not in engine.economy_db["prices_unmeasured"]
    assert engine.economy_db["prices"][_ts(DAY, 5)] == 1.25
    assert _ts(DAY, 6) in engine.economy_db["prices_unmeasured"]


def test_the_unmeasured_mark_of_an_hour_is_cleared_by_its_real_price_and_an_old_one_is_pruned() -> None:
    engine, snap = _engine()
    engine.economy_db["prices_unmeasured"] = {_ts(DAY, 8): True, _ts(DAY - datetime.timedelta(days=500), 8): True}
    prices = {_at(8): 1.0}
    engine.get_grid_prices = lambda *args, **kwargs: prices  # type: ignore[method-assign]
    engine.grid_price_cache = {"sources": {_at(8): "p:real"}}
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    assert engine.economy_db["prices_unmeasured"] == {}
    assert _ts(DAY, 8) in engine.economy_db["prices"]


def test_unmeasured_marks_that_are_not_a_dict_or_not_hours_are_read_as_no_marks() -> None:
    engine, _snap = _engine()
    engine.economy_db["prices_unmeasured"] = "junk"
    assert engine._unmeasured_marks() == {}
    assert engine.economy_db["prices_unmeasured"] == {}
    engine.economy_db["prices_unmeasured"] = {"not an hour": True, _ts(DAY, 8): True}
    assert engine._unmeasured_marks() == {_ts(DAY, 8): True}
