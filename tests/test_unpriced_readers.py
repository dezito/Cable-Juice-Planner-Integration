"""The readers of a cost that may be unknown (None): the departure plan, the last drive, the history's totals, the economy's total
and the deviations. Unknown is shown as a dash, never as 0, and never changes what is charged."""
from __future__ import annotations

import copy
import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .test_deviations import _engine as _deviation_engine
from .test_departure_totals import TEXTS, WORK, _departure_plan
from .test_economy import _engine as _economy_engine
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, snapshot
from .test_method_comparison import _at, _overview
from .test_unbooked_charging import LAST_KEY, _entry
from .test_unbooked_charging import _engine as _history_engine
from .test_unbooked_unpriced import _seeded


def _planned(history: dict, drive: dict | None = None):
    """A work plan made with the given charge in the battery (70 %) and the given last drive."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(_at(DAY, 21), level=70.0, settings={"charging_method": "fremsynet", **WORK}, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.charging_history_db = {_at(DAY, 2, 0): copy.deepcopy(history)}
    if drive is not None:
        engine.last_drive_efficiency_data = drive
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


PRICED = _entry(kWh=60.0, kWh_from_grid=60.0, percentage=70.0, cost=120.0, unit=2.0)
UNPRICED = {**PRICED, "cost": 0.0, "unit": 0.0, "kWh_unpriced": 60.0}
DRIVE = {"timestamp": _at(DAY, 16), "distance": 40.0, "usedkWh": 8.0, "usedBattery": 10.0, "cost": None, "efficiency": 95.0,
         "distancePerkWh": 5.0, "wh_km": 200.0, "reported": True}


def _rows(result) -> list[list[str]]:
    return [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in _departure_plan(result).splitlines() if line.startswith("|") and "<br>" in line]


def test_a_departure_on_energy_with_no_known_price_shows_a_dash_and_the_same_energy_and_plan(caplog) -> None:
    priced_engine, priced = _planned(PRICED)
    engine, unpriced = _planned(UNPRICED)
    assert engine.battery_level_expenses["battery_level_expenses_unit"] is None
    assert priced_engine.battery_level_expenses["battery_level_expenses_unit"] == pytest.approx(2.0)
    hours = [{key: value for key, value in item.charge_hours.items() if isinstance(key, datetime.datetime)} for item in (priced_engine, engine)]
    assert list(hours[0]) == list(hours[1]) and engine.charge_hours["total_kwh"] == priced_engine.charge_hours["total_kwh"]
    known, unknown = _rows(priced), _rows(unpriced)
    assert known and [row[:-1] for row in known] == [row[:-1] for row in unknown], "the energy, the icons and the levels are the same"
    changed = [(old[-1], new[-1]) for old, new in zip(known, unknown) if old[-1] != new[-1]]
    assert changed and all(new.startswith("**–**") for _, new in changed), changed
    assert "Failed to create work overview" not in caplog.text and "Cant create work overview" not in caplog.text


def test_the_kwh_bought_for_a_departure_keep_their_cost_beside_the_dash() -> None:
    """Only the energy in the battery has no known price: what is bought for the row has one, and it is shown."""
    engine, result = _planned(UNPRICED)
    bought = [
        (day["work_total_kwh"], day["work_total_cost"]) for key, day in sorted((k, v) for k, v in engine.charging_plan.items() if isinstance(k, int))
        if day["workday"] and day["work_total_kwh"] > 0.1
    ]
    dashes = [row[-1].replace(" kr", "kr") for row in _rows(result) if row[-1].startswith("**–**") and "købt" in row[-1]]
    assert dashes and all(cell in [f"**–**<br>købt {kwh:.1f}kWh {cost:.2f}kr" for kwh, cost in bought] for cell in dashes), (dashes, bought)


def test_the_battery_part_of_the_overview_shows_a_dash_for_its_cost() -> None:
    _, result = _planned(UNPRICED)
    text = _overview(result)
    expense = next(line for line in text.splitlines() if line.startswith("| **💰"))
    assert "**–**" in expense and "0.00" not in expense, expense


def test_the_battery_part_says_how_many_kwh_have_no_price_only_when_there_are_any() -> None:
    note = TEXTS["ui.common.kwh_without_price"].split("}")[1]
    assert f"30.0{note}" in _overview(_planned({**PRICED, "cost": 60.0, "kWh_unpriced": 30.0})[1])
    assert note not in _overview(_planned(PRICED)[1])


@pytest.mark.parametrize("distance", [40.0, 0.0])
def test_the_last_drive_is_shown_with_a_dash_when_its_cost_is_unknown(distance: float, caplog) -> None:
    _, result = _planned(PRICED, {**DRIVE, "distance": distance})
    block = _overview(result).split("***")[0]
    lines = block.splitlines()
    assert TEXTS["ui.cheap_grid_charge_hours.last_drive_efficiency.title"] in block
    [expense] = [line for line in lines if TEXTS["ui.common.expense"] in line]
    assert "**–** |" in expense
    assert any(TEXTS["ui.cheap_grid_charge_hours.last_drive_efficiency.distance_per_kwh"] in line for line in lines), "the whole block is there"
    assert "Failed to calculate last drive efficiency" not in caplog.text


def test_a_last_drive_with_an_unknown_cost_survives_a_restart_and_is_not_reported_again(monkeypatch) -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(_at(DAY, 21), **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.last_drive_efficiency_data = {}
    stored = {**DRIVE, "timestamp": DRIVE["timestamp"].isoformat()}
    monkeypatch.setattr(engine, "own_attr", lambda *args, **kwargs: {"last_drive_efficiency_data": stored})
    result = engine.run_job(snap, engine.drive_efficiency_save_car_stats, True)
    assert result.error is None, result.error
    assert engine.last_drive_efficiency_data["cost"] is None and engine.last_drive_efficiency_data["reported"] is True
    # plugged in (again) after the restart: the drive is reported already
    told: list = []
    monkeypatch.setattr(engine, "my_notify", lambda **kwargs: told.append(kwargs))
    before = dict(engine.last_drive_efficiency_data)
    assert engine.run_job(snap, engine.drive_efficiency, PLUGGED_IN.get("status", "awaiting_start")).error is None
    assert engine.last_drive_efficiency_data == before and not told


# --- the history's totals ------------------------------------------------------------------------------------------------


def _history(monkeypatch, *entries: dict) -> str:
    keys = [LAST_KEY + datetime.timedelta(hours=3 * index) for index in range(len(entries))]
    engine = _history_engine(monkeypatch, burst=None, entries=dict(zip(keys, entries)))
    engine.is_day = lambda when: True
    engine.charging_history_combine_and_set()
    return engine.sensor_attrs["charging_history"]["history"]


NO_PRICE = {"kWh": 8.0, "kWh_from_grid": 8.0, "cost": 0.0, "unit": 0.0, "kWh_unpriced": 8.0}


def test_no_amount_of_0_is_shown_when_no_kwh_has_a_price(monkeypatch) -> None:
    history = _history(monkeypatch, _entry(**NO_PRICE))
    assert "0.00" not in history, history


def test_the_amounts_of_a_history_without_the_key_are_as_before(monkeypatch) -> None:
    history = _history(monkeypatch, _entry())
    assert "14.40" in history and "(1.80)" in history and "–" not in history


def test_the_price_per_km_is_left_out_with_kwh_that_have_no_price(monkeypatch) -> None:
    first, second = _entry(odometer=1000.0), _entry(kWh=10.0, kWh_from_grid=10.0, cost=30.0, unit=3.0, ended="06:00", odometer=1000.0)

    def totals(*entries) -> str:
        keys = [LAST_KEY + datetime.timedelta(hours=3 * index) for index in range(len(entries))]
        engine = _history_engine(monkeypatch, burst=None, entries=dict(zip(keys, entries)))
        engine.is_day = lambda when: True
        engine.config["ev_car"]["entity_ids"]["odometer_entity_id"] = "sensor.odometer"
        original = engine.get_state
        monkeypatch.setattr(engine, "get_state", lambda entity, *args, **kwargs: 1100.0 if entity == "sensor.odometer" else original(entity, *args, **kwargs))
        engine.charging_history_combine_and_set()
        text = engine.sensor_attrs["charging_history"]["history"]
        return next(line for line in text.splitlines() if line.startswith(f"| **{TEXTS['ui.common.total']}**"))

    assert "(0.44)" in totals(first, second)  # 44.40 over 100 km
    line = totals(first, {**second, "kWh_unpriced": 5.0})
    assert "44.40" in line and "(0.44)" not in line, line


# --- the economy ---------------------------------------------------------------------------------------------------------


def _economy_total(history: dict) -> dict:
    engine, snap = _economy_engine()
    engine.charging_history_db.clear()
    engine.charging_history_db.update(history)
    result = engine.run_job(snap, engine.publish_economy)
    assert result.error is None, result.error
    return result.attributes["economy"]["total"]


THIS_MONTH = datetime.datetime.combine(DAY, datetime.time(2))
LAST_MONTH = datetime.datetime.combine(DAY.replace(day=1) - datetime.timedelta(days=1), datetime.time(2))
GRID = {"kWh": 10.0, "cost": 20.0, "kWh_from_grid": 10.0}
GRID_UNPRICED = {"kWh": 10.0, "cost": 0.0, "kWh_from_grid": 10.0, "kWh_unpriced": 10.0}


def test_a_month_with_no_price_does_not_take_the_other_months_total_away() -> None:
    total = _economy_total({LAST_MONTH: GRID, THIS_MONTH: GRID_UNPRICED})
    assert total["cost"] == pytest.approx(20.0) and total["kwh_without_price"] == pytest.approx(10.0)


def test_the_total_is_unknown_when_no_month_has_a_price_or_a_month_is_invalid() -> None:
    assert _economy_total({THIS_MONTH: GRID_UNPRICED})["cost"] is None
    assert _economy_total({LAST_MONTH: {**GRID, "cost": None}, THIS_MONTH: GRID})["cost"] is None


# --- what a later known price changes --------------------------------------------------------------------------------------


@pytest.mark.parametrize("hours", [(3, 25), (25,)])
@pytest.mark.parametrize("reason", ["no_power", "error", None])
def test_a_session_is_kept_at_the_last_try_whatever_it_waited_for(monkeypatch, reason, hours) -> None:
    """The power could not be read before (or the record is an old one with no reason); it can now, and there is no price."""
    engine, _ = _seeded(monkeypatch, price=None)
    engine.charger_meter_loaded = True
    start, end = _at(DAY, 16, 0), _at(DAY, 16, 30)
    engine.unbooked_sessions_load([{
        "start": start.isoformat(), "end": end.isoformat(), "tried": end.isoformat(), "power_entity": engine._configured_power_entity(),
        "problem": reason, "entry": _entry(kWh=0.0, cost=0.0, unit=0.0, ended=">", start_charger_meter=100.0, end_charger_meter=100.0),
    }])
    for later in hours:
        assert engine.run_job(snapshot(end + datetime.timedelta(hours=later), **PLUGGED_IN), engine.retry_unbooked_sessions).error is None
    assert engine.charging_history_db[start]["kWh_unpriced"] == pytest.approx(2.5)


def test_a_price_that_comes_later_replaces_the_unpriced_part_of_a_deviation_without_counting_the_session_twice() -> None:
    engine = _deviation_engine()
    engine.economy_db["deviations"]["since"] = "2026-09-01"
    start = datetime.datetime(2026, 10, 22, 16, 0)
    entry = {"kWh": 2.0, "cost": 0.0, "kWh_unpriced": 2.0, "charging_type": ["manual"]}
    engine.record_session_deviation(start, entry)
    assert engine.deviations_of_month("2026-10")["manual"]["kwh_unpriced"] == pytest.approx(2.0)
    entry.update(cost=6.0, kWh_unpriced=0.0)
    engine.record_session_deviation(start, entry)
    slot = engine.deviations_of_month("2026-10")["manual"]
    assert (slot["kwh"], slot["cost"], slot["sessions"], slot.get("kwh_unpriced", 0.0)) == (2.0, 6.0, 1, 0.0)


def test_a_failing_price_lookup_at_the_last_try_keeps_the_kwh(monkeypatch) -> None:
    engine, entry = _seeded(monkeypatch, price=None)

    def broken(start, now):
        raise TypeError("damaged price history")

    monkeypatch.setattr(engine, "_highest_buy_price", broken)
    start, end = _at(DAY, 16, 0), _at(DAY, 16, 30)
    assert engine._book_from_power(start, dict(entry), end) == (0.0, "error")
    kwh, problem = engine._book_from_power(start, entry, end, allow_unpriced=True)
    assert problem is None and entry["kWh_unpriced"] == pytest.approx(kwh) == pytest.approx(2.5)


def test_a_damaged_count_never_makes_the_merged_entry_count_twice() -> None:
    engine = _deviation_engine()
    start = datetime.datetime(2026, 10, 22, 16, 0)
    first = {"deviation": {"kind": "manual", "kwh": 2.0, "cost": 4.0, "kwh_unpriced": 0.0}}
    second = {"deviation": {"kind": "manual", "kwh": "x", "cost": 1.0, "kwh_unpriced": 0.0}}
    engine.merge_session_deviations([(start, first), (start.replace(minute=20), second)], 3.0)
    assert "deviation" not in first  # the caller skips an entry with no count
