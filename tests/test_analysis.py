"""Analysis: drives against the temperature, ready at departure, planned against charged, capacity."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.analysis.helpers import evaluate_price_day, find_drives, linear_fit, temperature_bins

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, TZ, _price_rows, snapshot

BATTERY = 75.0


def _ts(day: datetime.date, hour: int, minute: int = 0) -> float:
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=TZ).timestamp()


def _engine(hour: int = 12, settings: dict | None = None, **kwargs):
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(hour, 0)), settings=settings, **kwargs)
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


def test_find_drives_between_unplug_and_plug_in() -> None:
    status = [(_ts(DAY, 6), True), (_ts(DAY, 7), False), (_ts(DAY, 16), True), (_ts(DAY, 17), False), (_ts(DAY, 17, 10), True)]
    odometer = [(_ts(DAY, 0), 1000.0), (_ts(DAY, 8), 1040.0), (_ts(DAY, 15), 1080.0), (_ts(DAY, 17, 5), 1082.0)]
    soc = [(_ts(DAY, 0), 80.0), (_ts(DAY, 15), 64.0), (_ts(DAY, 17, 5), 63.0)]
    drives = find_drives(status, odometer, soc)
    # the short drive at 17:00 (2 km, 1 %) is not a drive
    assert drives == [{"start": _ts(DAY, 7), "end": _ts(DAY, 16), "km": 80.0, "used": 16.0, "temp": None}]


def test_temperature_fit_shows_what_cold_costs() -> None:
    # 6 km/kWh at 20 °C, 0.05 km/kWh less per degree colder
    points = [{"temp": t, "km": 50.0, "kwh": 50.0 / (5.0 + 0.05 * t), "km_per_kwh": 5.0 + 0.05 * t} for t in (-5, 0, 5, 10, 15, 20)]
    fit = linear_fit(points)
    assert fit["per_degree"] == pytest.approx(0.05)
    assert fit["at_0"] == pytest.approx(5.0) and fit["at_20"] == pytest.approx(6.0)
    assert fit["cold_cost"] == pytest.approx(1 - 5.0 / 6.0, abs=0.001)
    bins = temperature_bins(points)
    assert [b["from"] for b in bins] == [-5.0, 0.0, 5.0, 10.0, 15.0, 20.0]
    assert linear_fit(points[:3]) is None


def test_drives_get_the_outdoor_temperature() -> None:
    engine, snap = _engine()
    yesterday = DAY - datetime.timedelta(days=1)
    data = {
        "backfill": True,
        "status": [(_ts(yesterday, 7), False), (_ts(yesterday, 16), True)],
        "odometer": [(_ts(yesterday, 0), 1000.0), (_ts(yesterday, 15), 1080.0)],
        "soc": [(_ts(yesterday, 0), 80.0), (_ts(yesterday, 15), 64.0)],
        "temps": {_ts(yesterday, h): float(h) for h in range(24)},
    }
    result = engine.run_job(snap, engine.analysis_update, data)
    assert result.error is None, result.error
    drive = result.attributes["analysis"]["drives"][0]
    assert drive["temp"] == pytest.approx(sum(range(7, 17)) / 10)
    assert drive["km_per_kwh"] == pytest.approx(80 / (16 / 100 * BATTERY), abs=0.01)
    assert engine.analysis_backfilled()


def test_departure_is_saved_with_target_and_requirement() -> None:
    """Thursday 07:00, 50 km: before the departure the plan's target is remembered, after it saved."""
    settings = {"workplan_charging": True, "workday_thursday": True, "workday_distance_needed_thursday": 50.0}
    engine, snap = _engine(5, settings, level=60, **PLUGGED_IN)
    assert engine.run_job(snap, engine.charge_trigger).error is None
    pending = engine.analysis_db["pending_departure"]
    assert pending["required"] == pytest.approx(engine.charging_plan[0]["work_battery_level_needed"] + 30, abs=0.1)
    after = snapshot(datetime.datetime.combine(DAY, datetime.time(7, 5)), settings=settings, level=58)
    result = engine.run_job(after, engine.analysis_check_departure)
    assert result.error is None, result.error
    departure = engine.analysis_db["departures"][-1]
    assert departure["level"] == 58.0 and departure["met"] is (58.0 >= pending["required"] - 0.5)
    assert result.attributes["analysis"]["departures_count"] == 1
    assert "pending_departure" not in engine.analysis_db


def test_planned_against_actual_per_day() -> None:
    engine, snap = _engine(23)
    tomorrow = DAY + datetime.timedelta(days=1)
    engine.charge_hours = {datetime.datetime.combine(tomorrow, datetime.time(2)): {"kWh": 11.0}, datetime.datetime.combine(tomorrow, datetime.time(3)): {"kWh": 5.0}}
    assert engine.run_job(snap, engine.analysis_record_planned).error is None
    assert engine.analysis_db["planned_days"][tomorrow.isoformat()] == 16.0
    # the next evening: what was charged tomorrow, per kind
    engine.charging_history_db.update({
        datetime.datetime.combine(tomorrow, datetime.time(2)): {"kWh": 15.0, "charging_type": "planned"},
        datetime.datetime.combine(tomorrow, datetime.time(18)): {"kWh": 4.0, "charging_type": "manual"},
    })
    later = snapshot(datetime.datetime.combine(tomorrow + datetime.timedelta(days=1), datetime.time(12)))
    day = engine.run_job(later, engine.publish_analysis).attributes["analysis"]["planned_days"][-1]
    assert (day["date"], day["plan"], day["actual"]) == (tomorrow.isoformat(), 16.0, 19.0)
    assert day["planned"] == 15.0 and day["manual"] == 4.0


def test_capacity_per_month_counts_every_segment() -> None:
    from .test_charging_loss_model import _session  # noqa: PLC0415

    engine, snap = _engine()
    start = datetime.datetime.combine(DAY - datetime.timedelta(days=40), datetime.time(1), tzinfo=TZ).timestamp()
    for day in range(12):  # more than the 10 kept per group
        soc, meter, power = _session(start + day * 86400, 11.04, 3, 2)
        assert engine.run_job(snap, engine.charging_loss_update, {"soc": soc, "meter": meter, "power": power}).error is None
    result = engine.run_job(snap, engine.charging_loss_update, {})
    months = result.attributes["charging_loss_model"]["capacity_months"]
    assert sum(m["segments"] for m in months) > 10
    assert all(m["group"] == "> 7 kW" and m["kwh_per_percent"] > BATTERY / 100 for m in months)


def test_price_day_is_judged_per_days_ahead() -> None:
    rows = [{"real": hour / 10, "1": hour / 10 + 0.1, "2": (23 - hour) / 10, **({"3": 1.0} if hour < 10 else {})} for hour in range(24)]
    day = evaluate_price_day(rows)
    # 1 day ahead: 0.1 too high but the same order
    assert day["1"]["n"] == 24
    assert day["1"]["bias"] / 24 == pytest.approx(0.1)
    assert (day["1"]["cheap"], day["1"]["cheap_miss"]) == (4, 0.0)
    # 2 days ahead: the order turned around, the "cheap" hours were the 4 most expensive
    assert day["2"]["cheap"] == 0
    assert day["2"]["cheap_miss"] == pytest.approx(2.0)
    # 3 days ahead: too few hours
    assert "3" not in day


def _forecast_snapshot(now: datetime.datetime):
    """Tomorrow is only a forecast (0.1 above the real prices of snapshot())."""
    tomorrow = now.date() + datetime.timedelta(days=1)
    snap = snapshot(now)
    snap.price_data["attributes"]["sensor.price"].update(
        raw_tomorrow=[], tomorrow_valid=False,
        forecast=_price_rows(tomorrow, 0.9) + _price_rows(tomorrow + datetime.timedelta(days=1), 1.1),
    )
    return snap


def _hour_end(engine: CJPEngine, snap):
    assert engine.run_job(snap, engine.update_grid_prices).error is None
    result = engine.run_job(snap, engine.hour_end)
    assert result.error is None, result.error
    return result


def test_price_forecast_is_compared_with_the_real_prices() -> None:
    tomorrow = DAY + datetime.timedelta(days=1)
    morning = datetime.datetime.combine(DAY, datetime.time(10, 59))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(_forecast_snapshot(morning), engine.startup, {}).error is None
    _hour_end(engine, _forecast_snapshot(morning))
    hours = engine.analysis_db["price_hours"]
    forecast = {row["hour"][11:13]: row["price"] for row in _price_rows(tomorrow, 0.9)}
    # without the daily adder of the providers
    assert hours[f"{tomorrow.isoformat()}T05"]["1"] == pytest.approx(forecast["05"], abs=0.006)
    assert "real" not in hours[f"{tomorrow.isoformat()}T05"]

    # 13: the real prices of tomorrow are known
    afternoon = datetime.datetime.combine(DAY, datetime.time(13, 59))
    result = _hour_end(engine, snapshot(afternoon))
    judged = engine.analysis_db["price_days"][tomorrow.isoformat()]["1"]
    assert judged["n"] == 24
    assert judged["bias"] / 24 == pytest.approx(0.1, abs=0.006)
    assert judged["cheap"] == 4
    published = result.attributes["analysis"]["price_forecast"]
    assert published["last_30"][0]["lead"] == 1
    assert published["last_30"][0]["mae"] == pytest.approx(0.1, abs=0.006)
    assert published["last_30"][0]["correction"] is None  # 1 day measured


def test_price_forecast_correction_is_capped_in_the_currency_of_the_prices() -> None:
    """The cap is 0.5 kroner; with prices worth a fifth of that (price_scale 0.2) it is 0.1."""
    now = datetime.datetime.combine(DAY, datetime.time(10, 5))
    engine = CJPEngine(const.build_config({**OPTIONS, "price_scale": 0.2}), "cjp_test", TEXTS)
    snap = _forecast_snapshot(now)
    assert engine.run_job(snap, engine.startup, {}).error is None
    for back in range(1, 8):
        engine.analysis_db["price_days"][(DAY - datetime.timedelta(days=back)).isoformat()] = {
            "1": {"n": 24, "abs": 4.8, "bias": 4.8},  # 0.2 too high a day ahead: more than the cap
            "3": {"n": 24, "abs": 0.48, "bias": -0.48},  # 0.02 too low: below the cap, the same number in every currency
        }
    assert engine.run_job(snap, engine.price_forecast_corrections).value == {1: -0.1, 3: 0.02}


def test_price_forecast_is_corrected_with_its_bias() -> None:
    tomorrow = DAY + datetime.timedelta(days=1)
    now = datetime.datetime.combine(DAY, datetime.time(10, 5))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = _forecast_snapshot(now)
    assert engine.run_job(snap, engine.startup, {}).error is None
    for back in range(1, 8):
        engine.analysis_db["price_days"][(DAY - datetime.timedelta(days=back)).isoformat()] = {
            # 1 day ahead 0.2 too high; 3 days ahead 2.00 too low (capped at 0.5); 2 days ahead: too few days
            "1": {"n": 24, "abs": 4.8, "bias": 4.8},
            "3": {"n": 24, "abs": 48.0, "bias": -48.0},
            **({"2": {"n": 24, "abs": 2.4, "bias": 2.4}} if back <= 3 else {}),
        }
    # (inside a job, so that "today" is the snapshot's day and the 30 days are counted from it, not from the real clock)
    assert engine.run_job(snap, engine.price_forecast_corrections).value == {1: -0.2, 3: 0.5}

    assert engine.run_job(snap, engine.update_grid_prices).error is None
    provider = engine.price_provider.buy_prices
    prices = engine.run_job(snap, engine.get_grid_prices).value
    hour = datetime.datetime.combine(tomorrow, datetime.time(5))
    later = hour + datetime.timedelta(days=1)
    today = datetime.datetime.combine(DAY, datetime.time(15))
    assert prices[hour] == pytest.approx(provider[hour] - 0.2)
    assert prices[later] == provider[later]
    assert prices[today] == provider[today]  # real prices are never corrected

    published = engine.run_job(snap, engine.hour_end).attributes["analysis"]["price_forecast"]
    assert {entry["lead"]: entry["correction"] for entry in published["last_30"]} == {1: -0.2, 2: None, 3: 0.5}
    row = next(row for row in published["hours"] if row["t"] == f"{tomorrow.isoformat()}T05")
    assert row["corrected"] == pytest.approx(row["d1"] - 0.2)

    # the switch off: the cached prices are recalculated without a new price update
    snap.settings["price_forecast_correction"] = False
    assert engine.run_job(snap, engine.hour_end).error is None
    assert engine.run_job(snap, engine.price_forecast_corrections).value == {}
    assert engine.run_job(snap, engine.get_grid_prices).value[hour] == provider[hour]


def test_forecast_types_are_judged_against_the_measurements() -> None:
    """Before an hour / a drive is added to its history: what each forecast type predicted for it."""
    engine, snap = _engine()
    stamps = [datetime.datetime.combine(DAY - datetime.timedelta(days=back), datetime.time(12)) for back in range(1, 5)]
    history = [[stamp, watt] for stamp, watt in zip(stamps, (1000.0, 500.0, 500.0, 500.0))]  # newest first
    engine.power_values_db[12]["power_consumption_without_all_exclusion"] = list(history)
    predicted = {kind: engine.get_forecast_value(history, kind) for kind in ("ema", "trend", "average")}
    assert engine.run_job(snap, engine.power_values_to_db, {"power_consumption_without_all_exclusion": 600.0}).error is None
    day = engine.analysis_db["consumption_days"][DAY.isoformat()]
    assert (day["hours"], day["use"]) == (1, 0.6)
    assert day["average"] == [pytest.approx(0.025), pytest.approx(0.025)]  # the average of the history: 625 W
    assert day["ema"][1] == pytest.approx((predicted["ema"] - 600.0) / 1000.0, abs=0.001)
    engine.km_kwh_efficiency_db = [[stamps[0], 6.0], [stamps[1], 5.0]]
    assert engine.run_job(snap, engine.analysis_efficiency_forecast, engine.km_kwh_efficiency_db, 5.25).error is None

    # the next day: the closed day and the drive against the measurements
    later = snapshot(datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(12)))
    forecast = engine.run_job(later, engine.publish_analysis).attributes["analysis"]["forecast"]
    assert forecast["selected"] == "ema"
    consumption = forecast["consumption"]["last_30"]
    assert (consumption["hours"], consumption["actual"]) == (1, 0.6)
    assert consumption["average"] == {"mae": 0.025, "bias": 0.025, "relative": pytest.approx(0.042, abs=0.001), "forecast": 0.625}
    drives = forecast["drives"]["all"]
    assert (drives["drives"], drives["actual"]) == (1, 5.25)
    assert drives["average"]["forecast"] == 5.5 and drives["average"]["mae"] == 0.25
    assert forecast["drives"]["best"] == min(("ema", "trend", "average"), key=lambda kind: drives[kind]["mae"])


def test_forecast_published_at_startup_without_a_car() -> None:
    """The house consumption forecast does not need a car: published at startup, before the first hour end."""
    engine = CJPEngine(const.build_config({**OPTIONS, "usable_battery_level_entity_id": ""}), "cjp_test", TEXTS)
    assert not engine.is_ev_configured()
    yesterday = (DAY - datetime.timedelta(days=1)).isoformat()
    analysis = {"drives": [], "consumption_days": {yesterday: {"hours": 2, "use": 1.0, **{kind: [0.2, 0.1] for kind in ("ema", "trend", "average")}}}}
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)))
    result = engine.run_job(snap, engine.startup, {"analysis": analysis})
    assert result.error is None, result.error
    forecast = result.attributes["analysis"]["forecast"]
    assert (forecast["consumption"]["last_30"]["hours"], forecast["consumption"]["last_30"]["actual"]) == (2, 0.5)
    assert forecast["drives"]["all"] is None


def test_consumption_forecast_error_is_published_per_weekday_monday_first() -> None:
    """The forecast table per weekday: always 7 entries, Monday first, from the closed days of the last
    FORECAST_WEEKDAY_DAYS days; best is the type with the smallest error that weekday, a weekday without a recorded
    forecast has days 0 only, and today's open day and older days do not count."""
    from custom_components.cable_juice_planner.engine.analysis.helpers import FORECAST_WEEKDAY_DAYS

    engine, snap = _engine()
    days = engine.analysis_db["consumption_days"]
    days.clear()
    for back in range(1, FORECAST_WEEKDAY_DAYS + 1):
        date = DAY - datetime.timedelta(days=back)
        if date.weekday() == 2:
            continue  # no Wednesday recorded
        errors = {"ema": 0.3, "trend": 0.2, "average": 0.1} if date.weekday() >= 5 else {"ema": 0.1, "trend": 0.2, "average": 0.3}
        days[date.isoformat()] = {"hours": 24, "use": 12.0, **{kind: [24 * error, 24 * error] for kind, error in errors.items()}}
    # too old, and today's open day: neither counts
    days[(DAY - datetime.timedelta(days=FORECAST_WEEKDAY_DAYS + 1)).isoformat()] = {"hours": 24, "use": 12.0, "ema": [99, 99], "trend": [99, 99], "average": [99, 99]}
    days[DAY.isoformat()] = {"hours": 10, "use": 5.0, "ema": [99, 99], "trend": [99, 99], "average": [99, 99]}
    # a key that is no date (an imported database) is left out of the weekdays, never the whole analysis
    days[(DAY - datetime.timedelta(days=3)).isoformat() + "x"] = {"hours": 24, "use": 12.0, "ema": [99, 99], "trend": [99, 99], "average": [99, 99]}

    result = engine.run_job(snap, engine.publish_analysis)
    assert result.error is None, result.error
    consumption = result.attributes["analysis"]["forecast"]["consumption"]
    assert consumption["weekday_days"] == FORECAST_WEEKDAY_DAYS == 56
    weekdays = consumption["weekdays"]
    assert [entry["weekday"] for entry in weekdays] == list(range(7))
    assert weekdays[2] == {"weekday": 2, "days": 0}
    for entry in weekdays[:2] + weekdays[3:5]:
        assert (entry["days"], entry["best"], entry["ema"]["mae"], entry["average"]["mae"]) == (8, "ema", 0.1, 0.3)
    for entry in weekdays[5:]:
        assert (entry["days"], entry["best"], entry["average"]["mae"], entry["actual"]) == (8, "average", 0.1, 0.5)
    # the chart per day: the closed days of the last 30 with a forecast, oldest first (no Wednesday, no bad key, not today)
    expected = [DAY - datetime.timedelta(days=back) for back in range(30, 0, -1) if (DAY - datetime.timedelta(days=back)).weekday() != 2]
    assert [entry["date"] for entry in consumption["days"]] == [date.isoformat() for date in expected]
    for entry in consumption["days"]:
        weekend = datetime.date.fromisoformat(entry["date"]).weekday() >= 5
        assert (entry["ema"], entry["trend"], entry["average"]) == ((0.3, 0.2, 0.1) if weekend else (0.1, 0.2, 0.3))
    # a type without a recorded error is no point in the chart, never a perfect forecast
    yesterday = (DAY - datetime.timedelta(days=1 if (DAY - datetime.timedelta(days=1)).weekday() != 2 else 2)).isoformat()
    del days[yesterday]["trend"]
    consumption = engine.run_job(snap, engine.publish_analysis).attributes["analysis"]["forecast"]["consumption"]
    entry = next(entry for entry in consumption["days"] if entry["date"] == yesterday)
    assert entry["trend"] is None and entry["ema"] in (0.1, 0.3)


def test_forecast_type_is_chosen_automatically() -> None:
    """auto_forecast_type: the house consumption and the km/kWh each use the type that hit them best."""
    engine, snap = _engine()
    for back in range(1, 8):
        engine.analysis_db["consumption_days"][(DAY - datetime.timedelta(days=back)).isoformat()] = {
            "hours": 24, "use": 12.0, "ema": [4.8, 4.8], "trend": [2.4, 2.4], "average": [7.2, 7.2],
        }
    # the km/kWh: average 0.1 off, ema 0.3, trend 0.5 (only 9 drives: too few)
    engine.analysis_db["efficiency_drives"] = [{"date": "x", "actual": 6.0, "ema": 6.3, "trend": 6.5, "average": 6.1}] * 9

    # off (default): the selected type everywhere
    assert engine.run_job(snap, engine.get_forecast_type).value == "ema"
    assert (engine.consumption_forecast_type, engine.drive_forecast_type) == ("ema", "ema")
    assert "forecast_auto" not in engine.analysis_db

    snap.settings["auto_forecast_type"] = True
    # the planning uses the automatic types and publishes the analysis again, before the next hour end
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert result.attributes["analysis"]["forecast"]["consumption"]["selected"] == "trend"
    assert engine.run_job(snap, engine.get_forecast_type).value == "ema"  # the select's type (fallback prices, solar history)
    assert (engine.consumption_forecast_type, engine.drive_forecast_type) == ("trend", "ema")
    assert engine.analysis_db["forecast_auto"] == {"consumption": "trend"}
    forecast = engine.run_job(snap, engine.publish_analysis).attributes["analysis"]["forecast"]
    assert (forecast["selected"], forecast["auto"]) == ("ema", True)
    assert (forecast["consumption"]["selected"], forecast["consumption"]["auto_waiting"]) == ("trend", False)
    assert (forecast["drives"]["selected"], forecast["drives"]["auto_waiting"]) == ("ema", True)

    # the 10th drive: the km/kWh moves to the average
    engine.analysis_db["efficiency_drives"] = engine.analysis_db["efficiency_drives"] + [engine.analysis_db["efficiency_drives"][0]]
    assert engine.run_job(snap, engine.get_forecast_type).error is None
    assert engine.drive_forecast_type == "average"
    assert engine.analysis_db["forecast_auto"] == {"consumption": "trend", "drives": "average"}

    # less than FORECAST_AUTO_MARGIN better: the choice stays
    for day in engine.analysis_db["consumption_days"].values():
        day["ema"] = [2.3, 2.3]
    assert engine.run_job(snap, engine.get_forecast_type).error is None
    assert engine.consumption_forecast_type == "trend"
    for day in engine.analysis_db["consumption_days"].values():
        day["ema"] = [2.2, 2.2]
    assert engine.run_job(snap, engine.get_forecast_type).error is None
    assert engine.consumption_forecast_type == "ema"

    # off again: the selected type, and the next time it starts at the selected type again
    snap.settings["auto_forecast_type"] = False
    assert engine.run_job(snap, engine.get_forecast_type).error is None
    assert (engine.consumption_forecast_type, engine.drive_forecast_type) == ("ema", "ema")
    assert "forecast_auto" not in engine.analysis_db
