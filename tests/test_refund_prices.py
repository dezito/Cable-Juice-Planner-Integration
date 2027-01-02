"""Refund (user decision): every bought kWh gets it, so the planner and everything it shows work with the buy price less the
refund, on both sides of every comparison. And the price of the energy in the home battery: read at the clock hour, split
into grid and sun, and a price that is not there is never taken as 0."""
from __future__ import annotations

import datetime

import pytest
import yaml

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard
from custom_components.cable_juice_planner.utils.formatting import load_texts

from .dashboard_helpers import _own
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, _price_history_net_of, snapshot

NOW = datetime.datetime.combine(DAY, datetime.time(12, 30))
HOUR = NOW.replace(minute=0)
YESTERDAY_23 = datetime.datetime.combine(DAY - datetime.timedelta(days=1), datetime.time(23))


def _started(refund: float, now: datetime.datetime = NOW, options: dict | None = None, snap=None, databases: dict | None = None) -> CJPEngine:
    engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund, **(options or {})}), "cjp_test", TEXTS)
    result = engine.run_job(snap or snapshot(now), engine.startup, databases or {})
    assert result.error is None, result.error
    return engine


def _run(engine: CJPEngine, func, *args, now: datetime.datetime = NOW):
    result = engine.run_job(snapshot(now), func, *args)
    assert result.error is None, result.error
    return result.value


# --- the planner and what it shows ----------------------------------------------------------------------------------------


def _one_cheaper_hour(now: datetime.datetime):
    """Every hour costs 1.60, but 05:00 today 1.30 (no forecast after tomorrow)."""
    snap = snapshot(now, level=20, settings={"cheap_grid_charging": True, "typical_daily_distance": 0.0}, **PLUGGED_IN)
    attributes = snap.price_data["attributes"]["sensor.price"]
    for key in ("raw_today", "raw_tomorrow"):
        for row in attributes[key]:
            row["price"] = 1.6
    attributes["raw_today"][5]["price"] = 1.3
    attributes["forecast"] = []
    return snap


@pytest.mark.parametrize(("refund", "ultra"), [(0.0, False), (0.7, True)], ids=["no refund", "a refund"])
def test_ultra_cheap_is_judged_on_what_is_paid(refund: float, ultra: bool) -> None:
    """The average of the 15 lowest is 1.58, and 25 % under it 1.185: 1.30 is not ultra cheap. With a refund of 0.70 the
    average paid is 0.88 and the limit 0.66: the 0.60 paid is under it."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    snap = _one_cheaper_hour(now)
    engine = _started(refund, snap=snap)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    planned = engine.charge_hours[datetime.datetime.combine(DAY, datetime.time(5))]
    assert planned["Price"] == pytest.approx(1.3 - refund)
    assert planned["kWh"] > 0.0 and planned["Cost"] == pytest.approx(planned["kWh"] * (1.3 - refund), abs=0.02)
    assert bool(planned.get("half_min_avg_price")) is ultra and bool(planned.get("under_min_avg_price")) is not ultra


def test_a_price_of_0_with_a_refund_of_1_costs_minus_1_in_the_plan_the_chart_and_the_booking() -> None:
    """Never rounded up to 0: the plan, its cost, the price chart and what the charging is booked at are all -1.00."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    snap = snapshot(now, level=20, settings={"cheap_grid_charging": True, "typical_daily_distance": 0.0}, **PLUGGED_IN)
    attributes = snap.price_data["attributes"]["sensor.price"]
    for key in ("raw_today", "raw_tomorrow", "forecast"):
        for row in attributes[key]:
            row["price"] = 0.0
    engine = _started(1.0, snap=snap)
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    planned = [session for hour, session in engine.charge_hours.items() if isinstance(hour, datetime.datetime)]
    assert planned and all(session["Price"] == -1.0 and session["Cost"] == pytest.approx(-session["kWh"], abs=0.02) for session in planned)
    chart = engine.run_job(snap, engine.price_chart_rows).value
    assert chart and {row["buy"] for row in chart if not row["forecast"]} == {-1.0}
    assert engine.run_job(snap, engine.calc_kwh_price).value == pytest.approx(-1.0)


@pytest.mark.parametrize(
    ("cheapest", "price", "cheap_enough"),
    [(-0.20, -0.20, True), (-0.20, -0.19, True), (-0.20, -0.17, False), (0.0, 0.0, True), (0.0, 0.01, False),
     (0.20, 0.22, True), (0.20, 0.23, False)],
)
def test_filling_up_allows_ten_percent_over_the_cheapest_hour_ahead_at_any_price(cheapest: float, price: float, cheap_enough: bool) -> None:
    """10 % of the cheapest price's size: over -0.20 that is -0.18. (-0.20 x 1.1 = -0.22 refused even the cheapest hour itself.)"""
    engine = _started(0.0)
    grid = {HOUR: price, HOUR + datetime.timedelta(hours=3): cheapest}
    assert _run(engine, engine.fill_up_cheap_enough, [10.0], grid, HOUR, price) is cheap_enough


def test_the_prices_shown_and_noticed_have_the_refund_off_and_the_sell_prices_do_not_change() -> None:
    found = {}
    for refund in (0.0, 0.7):
        engine = _started(refund)
        found[refund] = {
            "chart": _run(engine, engine.price_chart_rows),
            "expensive": _run(engine, engine.get_expensive_hours),
            "notice": _run(engine, engine._price_interval, HOUR)[1],
            "published": _run(engine, engine.get_grid_prices),
        }
    without, with_refund = found[0.0], found[0.7]
    assert without["chart"] and [row["buy"] for row in with_refund["chart"]] == pytest.approx([row["buy"] - 0.7 for row in without["chart"]], abs=0.011)
    assert [row["sell"] for row in with_refund["chart"]] == [row["sell"] for row in without["chart"]]
    assert list(with_refund["expensive"]) == list(without["expensive"])
    assert list(with_refund["expensive"].values()) == pytest.approx([price - 0.7 for price in without["expensive"].values()])
    assert with_refund["notice"] == pytest.approx(without["notice"] - 0.7)
    assert with_refund["published"] == without["published"]  # the prices themselves stay as published


def test_the_table_of_hours_filled_from_the_history_shows_the_price_paid() -> None:
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {"workplan_charging": True, "workday_thursday": True, "workday_departure_thursday": datetime.time(11, 0),
                "workday_distance_needed_thursday": 40.0}
    snap = snapshot(now, level=20, settings=settings, **PLUGGED_IN)
    attributes = snap.price_data["attributes"]["sensor.price"]
    attributes["raw_today"] = [row for row in attributes["raw_today"] if int(row["hour"][11:13]) != 5]
    engine = _started(1.5, snap=snap, databases={"kwh_avg_prices": _price_history_net_of(1.5)})
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    published = 2.0 + DAY.weekday() / 10  # what the history makes of the missing hour, as published
    assert engine.grid_price_cache["missing_hours"][now.replace(hour=5, minute=0)] == pytest.approx(published, abs=0.011)
    overview = result.attributes["overview"]["overview"]
    assert f"**05:00** | *{published - 1.5:.2f}" in overview and f"**05:00** | *{published:.2f}" not in overview


@pytest.mark.parametrize(("refund", "key"), [(0.0, "incl_taxes"), (0.7, "incl_taxes_less_refund")], ids=["no refund", "a refund"])
def test_the_price_chart_names_the_refund_only_when_there_is_one(refund: float, key: str) -> None:
    config = const.build_config({**OPTIONS, "language": "da", "refund": refund})
    text = render_dashboard(config, "tesla", "entry1", _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.price"})
    texts = load_texts("da", "DKK", "km")
    assert yaml.safe_load(text) and texts[f"dashboard.{key}"] in text
    assert (texts["dashboard.incl_taxes_less_refund"] in text) is bool(refund)


# --- the price of the energy in the home battery --------------------------------------------------------------------------

POWERWALL = {"powerwall_watt_flow_entity_id": "sensor.powerwall_power", "powerwall_battery_size": 10.0, "powerwall_charging_power_limit": 5000.0}


def _history_by_clock_hour(base: float) -> dict:
    """A price that tells the clock hour and the weekday: base + hour / 10 + weekday / 100 (an older, other price behind it)."""
    return {hour: {weekday: [base + hour / 10 + weekday / 100, 99.0] for weekday in range(7)} for hour in range(24)}


def _empty_history() -> dict:
    return {hour: {weekday: [] for weekday in range(7)} for hour in range(24)}


def _battery(monkeypatch, charged: dict, prices: dict | None = None, sell: dict | None = None, history: dict | None = None,
             history_sell: dict | None = None, refund: float = 0.0, options: dict | None = None) -> CJPEngine:
    """charged: {hour: (charging W, solar W, consumption W)} as stored in the power values of the last day."""
    engine = _started(refund, options={**POWERWALL, **(options or {})})
    database: dict = {}
    for timestamp, (charging, solar, consumption) in charged.items():
        values = {"powerwall_charging_consumption": charging, "solar_production": solar, "power_consumption_without_all_exclusion": consumption,
                  "powerwall_discharging_consumption": 0.0}
        for key, value in values.items():
            database.setdefault(timestamp.hour, {}).setdefault(key, []).append([timestamp.replace(tzinfo=None), value])
    engine.power_values_db = database
    engine.kwh_avg_prices_db = {"history": history or _empty_history(), "history_sell": history_sell or _empty_history()}
    monkeypatch.setattr(engine, "get_grid_prices", lambda update_prices=False: prices or {})
    monkeypatch.setattr(engine, "get_sell_prices", lambda update_prices=False: sell or {})
    return engine


def _ago(hours: int) -> datetime.datetime:
    return HOUR - datetime.timedelta(hours=hours)


@pytest.mark.parametrize(("solar", "name"), [(0.0, "history"), (5000.0, "history_sell")], ids=["bought", "from the sun"])
def test_the_battery_price_reads_the_history_at_the_clock_hour(monkeypatch, solar: float, name: str) -> None:
    """23:00 yesterday is 13 hours back at 12:30: its price is the newest one of 23:00 on that weekday."""
    history = {name: _history_by_clock_hour(1.0)}
    engine = _battery(monkeypatch, {YESTERDAY_23: (1000.0, solar, 0.0)}, **history)
    assert _run(engine, engine.get_powerwall_kwh_price) == pytest.approx(3.3 + YESTERDAY_23.weekday() / 100, abs=0.001)


def test_an_hour_without_a_price_is_left_out_but_still_counts_as_energy_in_the_battery(monkeypatch) -> None:
    """1.5 kWh: the newest 1 kWh has no price, the one before 2.0 (1.5 with the refund). The older one at 9.0 is long used."""
    charged = {_ago(hours): (1000.0, 0.0, 0.0) for hours in (1, 2, 3)}
    engine = _battery(monkeypatch, charged, prices={_ago(2): 2.0, _ago(3): 9.0}, refund=0.5)
    assert _run(engine, engine.get_powerwall_kwh_price, 1.5) == pytest.approx(1.5)


def _quarters(*prices: float) -> dict:
    """The 15 minute prices of the hour before now."""
    return {_ago(1) + datetime.timedelta(minutes=15 * quarter): price for quarter, price in enumerate(prices)}


@pytest.mark.parametrize(
    ("prices", "sell", "options", "expected"),
    [
        ({_ago(1): 2.0}, {_ago(1): 0.4}, {}, 0.95),
        (_quarters(1.0, 2.0, 2.0, 3.0), _quarters(0.2, 0.4, 0.4, 0.6), {}, 0.95),
        ({_ago(1): 2.0}, {_ago(1): 0.4}, {"solar_sell_fixed_price": 1.0}, 1.05),
    ],
    ids=["hourly prices", "15 minute prices", "a fixed solar sell price"],
)
def test_an_hour_charged_from_both_grid_and_sun_is_priced_by_their_shares(
        monkeypatch, prices: dict, sell: dict, options: dict, expected: float) -> None:
    """2 kWh charged with 1 kWh of sun left over: half at the buy price 1.5 (2.0 less the refund), half at what a sale of the
    sun gave: the sell price 0.4, or with a fixed price of 1.0 what it settles, 0.6. An hour of 15 minute prices is their average."""
    engine = _battery(monkeypatch, {_ago(1): (2000.0, 1500.0, 500.0)}, prices=prices, sell=sell, refund=0.5, options=options)
    assert _run(engine, engine.get_powerwall_kwh_price) == pytest.approx(expected)


def test_the_published_figure_per_kwh_is_cost_per_kwh_not_per_hour(monkeypatch) -> None:
    charged = {_ago(1): (1000.0, 0.0, 0.0), _ago(2): (3000.0, 0.0, 0.0)}
    engine = _battery(monkeypatch, charged, prices={_ago(1): 1.0, _ago(2): 2.0})
    assert _run(engine, engine.get_powerwall_kwh_price) == pytest.approx(1.75)
    assert engine.local_energy_prices["powerwall_kwh_price"]["kr_per_kwh"] == pytest.approx(1.75)


@pytest.mark.parametrize("charged", [{}, {_ago(5): (1000.0, 0.0, 0.0)}], ids=["nothing charged", "no charge with a price"])
@pytest.mark.parametrize(("power", "expected"), [(5000.0, 1.0), (500.0, 2.5)], ids=["2 hours", "more hours than have a price"])
def test_without_a_priced_charge_the_cheapest_hours_of_the_last_day_give_the_battery_price(
        monkeypatch, charged: dict, power: float, expected: float) -> None:
    """10 kWh at 5 kW takes 2 hours: the two cheapest buy prices of the last 24 hours, less the refund of 0.5. What is paid:
    3.5 now, 2.5, 0.5, 4.5 and 1.5 (from the price history, stored without the refund). Later and older hours do not count."""
    history = _empty_history()
    history[_ago(4).hour][_ago(4).weekday()] = [1.5]
    prices = {HOUR: 4.0, _ago(1): 3.0, _ago(2): 1.0, _ago(3): 5.0, _ago(-1): -10.0, _ago(24): -10.0}
    engine = _battery(monkeypatch, charged, prices=prices, history=history, refund=0.5, options={"powerwall_charging_power_limit": power})
    assert _run(engine, engine.get_powerwall_kwh_price) == pytest.approx(expected)


def test_without_any_price_the_last_day_the_battery_price_stays_0(monkeypatch) -> None:
    engine = _battery(monkeypatch, {})
    assert _run(engine, engine.get_powerwall_kwh_price) == 0.0


def test_prices_that_can_not_be_read_do_not_stop_the_battery_price(monkeypatch) -> None:
    engine = _battery(monkeypatch, {YESTERDAY_23: (1000.0, 0.0, 0.0)}, history=_history_by_clock_hour(1.0))

    def broken(update_prices=False):
        raise ValueError("Offline prices error")

    monkeypatch.setattr(engine, "get_grid_prices", broken)
    monkeypatch.setattr(engine, "get_sell_prices", broken)
    assert _run(engine, engine.get_powerwall_kwh_price) == pytest.approx(3.3 + YESTERDAY_23.weekday() / 100, abs=0.001)
