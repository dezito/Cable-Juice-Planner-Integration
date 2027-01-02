"""The charging history as a CSV file in Home Assistant (management/history_transfer.py) and what imported charges are part of
(engine/history/imported.py): the table and the monthly sums, never the price of what is in the battery now, the meter, what is
learned or the plan."""
from __future__ import annotations

import asyncio
import datetime
import json
import re
import threading
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest
import voluptuous as vol

from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_load_integrations
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.const import DOMAIN, LANGUAGES
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.history.imported import DB_KEY
from custom_components.cable_juice_planner.engine.planner import lookup
from custom_components.cable_juice_planner.management import history_transfer
from custom_components.cable_juice_planner.management.backup import BACKUP_DIR, async_export, async_import
from custom_components.cable_juice_planner.management.debug_export import async_debug_data, jsonable
from custom_components.cable_juice_planner.management.history_transfer import HISTORY_DIR
from custom_components.cable_juice_planner.utils.codec import decode, encode
from custom_components.cable_juice_planner.utils.formatting import load_texts, translate
from custom_components.cable_juice_planner.utils.history_csv import Currency, Limits, Row, entry_values, parse_csv, words, write_csv

from .conftest import OBJECT_PREFIX, PRICE
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, TZ, snapshot

ROOT = Path(__file__).parent.parent
NOW = datetime.datetime.combine(DAY, datetime.time(16, 20))  # 2026-10-22
FIRST = datetime.datetime(2026, 10, 12, 2, 0, 4)  # the first charge Cable Juice Planner recorded
WORDS = words(json.loads((ROOT / "custom_components" / DOMAIN / "texts" / f"{language}.json").read_text(encoding="utf-8")) for language in LANGUAGES)


def _t(key: str, default: str | None = None, **fmt) -> str:
    return translate(TEXTS, key, default, **fmt)


def _entry(**changes) -> dict:
    entry = {
        "ended": "03:59", "emoji": "2️⃣", "percentage": 12.0, "kWh": 8.0, "kWh_from_public": 0.0, "kWh_from_grid": 8.0,
        "kWh_from_local_energy": 0.0, "solar_kwh_of_local_energy": 0.0, "powerwall_kwh_of_local_energy": 0.0, "cost": 14.4,
        "public_cost": 0.0, "unit": 1.8, "start_charger_meter": 92.0, "end_charger_meter": 100.0, "charging_type": ["planned"], "odometer": 24000,
    }
    entry.update(changes)
    return entry


OWN = {
    FIRST: _entry(odometer=24000),
    FIRST + datetime.timedelta(days=5): _entry(odometer=24500, start_charger_meter=100.0, end_charger_meter=108.0),
    FIRST + datetime.timedelta(days=9): _entry(odometer=24900, start_charger_meter=108.0, end_charger_meter=116.0, cost=8.0, unit=1.0),
}


def _engine(entries: dict | None = None, options: dict | None = None) -> CJPEngine:
    engine = CJPEngine(const.build_config({**OPTIONS, **(options or {})}), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(NOW, **PLUGGED_IN), engine.startup, {}).error is None
    engine.charging_history_db = deepcopy(OWN if entries is None else entries)
    return engine


def _run(engine: CJPEngine, name: str, *args, now: datetime.datetime = NOW):
    result = engine.run_job(snapshot(now, **PLUGGED_IN), getattr(engine, name), *args)
    assert result.error is None, result.error
    return result.value


def _limits(now: datetime.datetime = NOW, distance_unit: str = "km") -> Limits:
    return Limits(now=now, tz=TZ, battery_kwh=75.0, distance_unit=distance_unit, currency=Currency("kr", lambda given: given == "kr"))


def _rows(text: str, now: datetime.datetime = NOW) -> list[Row]:
    parsed = parse_csv(text.encode(), WORDS, _limits(now))
    assert not parsed.problems, parsed.problems
    return parsed.rows


OLD = """start;end;kwh;cost;solar_kwh;battery_percent;odometer
2026-07-05 20:00;2026-07-06 02:00;20;40;5;25;20000
2026-07-20 20:00;2026-07-21 02:00;30;60;0;38;20600
2026-08-05 20:00;2026-08-06 02:00;40;60;0;50;21000
2026-09-05 20:00;2026-09-06 02:00;50;50;0;60;22500
"""


def _import(engine: CJPEngine, text: str = OLD, dry_run: bool = False) -> dict:
    return _run(engine, "import_history_rows", _rows(text), dry_run)


def _history(engine: CJPEngine) -> str:
    return engine.sensor_attrs["charging_history"]["history"]


# ---------------------------------------------------------------------- #
# Which charges can be added
# ---------------------------------------------------------------------- #


def test_older_charges_are_added_to_a_store_of_their_own() -> None:
    engine = _engine()
    before = deepcopy(engine.charging_history_db)
    assert _import(engine) == {"added": 4, "skipped": {}, "problems": [], "unknown": {}, "totals": {
        "from": "2026-07-05", "to": "2026-09-06", "kwh": 140.0, "cost": 210.0, "price": 1.5, "kwh_without_price": 0,
    }}
    assert engine.charging_history_db == before
    store = engine.analysis_db[DB_KEY]
    assert len(store) == 4 and list(store) == sorted(store) and store[datetime.datetime(2026, 7, 5, 20, 0)]["end"] == datetime.datetime(2026, 7, 6, 2, 0)
    assert decode(json.loads(json.dumps(encode(store)))) == store


def test_what_is_not_known_is_stored_as_not_known() -> None:
    engine = _engine()
    _import(engine, "start;kwh\n2026-07-05 20:00;20\n")
    [entry] = engine.imported_history().values()
    assert {key for key, value in entry.items() if value is None} == {
        "end", "percentage", "cost", "unit", "kWh_from_grid", "kWh_from_local_energy", "solar_kwh_of_local_energy", "powerwall_kwh_of_local_energy",
    }


def test_the_imported_charges_are_there_after_a_start() -> None:
    engine = _engine()
    _import(engine)
    databases = decode(json.loads(json.dumps(encode({"charging_history": engine.charging_history_db, "analysis": engine.analysis_db}))))
    again = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert again.run_job(snapshot(NOW, **PLUGGED_IN), again.startup, databases).error is None
    assert again.imported_history() == engine.imported_history() and again.charging_history_db.keys() == OWN.keys()
    assert "05/07 20:00" in _history(again) and "2026-07" in {row["month"] for row in again.economy_months}


@pytest.mark.parametrize("stored", [None, [], "x", {"x": {}}, {NOW: None}, {NOW: {"kWh": None}}, {NOW: {"kWh": float("nan")}}, {NOW.replace(tzinfo=TZ): {"kWh": 1.0}}])
def test_a_store_that_is_broken_is_no_import(stored) -> None:
    engine = _engine()
    _run(engine, "load_analysis_db", {"drives": [], DB_KEY: stored})
    assert DB_KEY not in engine.analysis_db and engine.imported_history() == {}
    good = {"kWh": 1.0}
    _run(engine, "load_analysis_db", {"drives": [], DB_KEY: {FIRST: good, "x": good}})  # what can be read is kept
    assert engine.imported_history() == {FIRST: good}


def test_imported_charges_are_removed_when_the_recorded_ones_of_that_time_are() -> None:
    engine = _engine({})
    _import(engine)
    months = engine.config["database"]["charging_history_db_data_to_save"]
    later = NOW + datetime.timedelta(days=30.5 * months)
    _run(engine, "save_charging_history", now=later)
    assert 0 < len(engine.imported_history()) < 4 and min(engine.imported_history()) > datetime.datetime(2026, 7, 21)
    _run(engine, "save_charging_history", now=later + datetime.timedelta(days=90))
    assert DB_KEY not in engine.analysis_db


def test_a_dry_run_changes_nothing() -> None:
    engine = _engine()
    before = deepcopy((engine.charging_history_db, engine.analysis_db))
    result = engine.run_job(snapshot(NOW, **PLUGGED_IN), engine.import_history_rows, _rows(OLD), True)
    assert result.value["added"] == 4 and (engine.charging_history_db, engine.analysis_db) == before and "analysis" not in result.db_saves


def test_importing_twice_adds_nothing() -> None:
    engine = _engine()
    _import(engine)
    before = deepcopy(engine.imported_history())
    assert _import(engine) == {"added": 0, "skipped": {"exists": 4}, "problems": [], "unknown": {}, "totals": None}
    assert engine.imported_history() == before


def test_what_is_recorded_is_never_doubled_or_changed() -> None:
    """From the first recorded charge on the meter chain has all charging at home: also a charge between two entries is counted."""
    engine = _engine()
    result = _import(engine, "start;end;kwh\n2026-10-12 02:00;2026-10-12 03:00;9\n2026-10-14 10:00;2026-10-14 11:00;9\n2026-10-12 01:00;2026-10-12 02:30;9\n2026-10-11 20:00;;9\n")
    assert result["added"] == 0 and result["skipped"] == {"exists": 1, "recorded": 3}
    assert engine.imported_history() == {}
    assert _import(engine, "start;end;kwh\n2026-10-12 01:00;2026-10-12 02:00;9\n")["added"] == 1  # (ended when the first one started)


def test_overlapping_charges_are_skipped() -> None:
    engine = _engine()
    _import(engine)
    result = _import(engine, (
        "start;end;kwh\n2026-07-06 01:00;2026-07-06 04:00;5\n2026-07-05 19:00;2026-07-05 20:30;5\n2026-07-05 18:00;2026-07-06 05:00;5\n2026-07-05 23:00;;5\n"
        "2026-07-06 02:00;2026-07-06 03:00;5\n2026-07-06 02:30;2026-07-06 04:00;5\n"
    ))
    assert result["added"] == 1 and result["skipped"] == {"overlap": 5}


def test_a_session_that_waits_for_its_price_or_cost_is_recorded_too() -> None:
    engine = _engine({})
    session = {"end_battery_level": 60.0, "added_percentage": 20.0, "timestamp": datetime.datetime(2026, 9, 5, 15, 0)}
    engine.public_charging_sessions = [{**session, "charger_meter": 50.0}]
    assert _import(engine, dry_run=True)["skipped"] == {"recorded": 1}
    engine.public_charging_sessions = [session]  # without a reading of the home meter the charging at home does not count on from it
    assert _import(engine, OLD + "2026-09-05 14:00;2026-09-05 15:00;15;60;;;\n".replace(";;;", ";0;20;22400"), dry_run=True)["skipped"] == {"public": 1}
    engine = _engine({})
    engine.retry_unbooked_sessions = lambda: None  # (it would drop one this old)
    engine.unbooked_sessions = [{"start": "2026-08-01T10:00:00", "end": "2026-08-01T11:00:00", "entry": {}, "tried": None}]
    assert _run(engine, "import_history_rows", _rows(OLD), True)["skipped"] == {"recorded": 2}


def test_an_empty_history_takes_everything_before_this_hour() -> None:
    engine = _engine({})
    result = _import(engine, "start;end;kwh\n2026-10-22 14:00;2026-10-22 16:00;5\n2026-10-22 16:01;2026-10-22 16:10;5\n2026-10-22 15:00;;5\n2025-01-02 15:00;;5\n2024-01-02 15:00;;5\n")
    assert result["added"] == 1 and result["skipped"] == {"now": 2, "old": 2}
    assert _import(engine)["added"] == 4


def test_an_odometer_that_goes_back_is_wrong_and_nothing_is_added() -> None:
    engine = _engine()
    for text, line in (
        ("start;kwh;odometer\n2026-07-05 20:00;20;25000\n", 2),  # above the first recorded one
        ("start;kwh;odometer\n2026-07-05 20:00;20;20000\n2026-08-05 20:00;20;19000\n", 3),
    ):
        result = _import(engine, text)
        assert [(problem.line, problem.text) for problem in result["problems"]] == [(line, "odometer_order")]
        assert engine.imported_history() == {}


def test_what_is_not_known_is_told() -> None:
    result = _import(_engine(), "start;kwh\n2026-07-05 20:00;20\n2026-08-05 20:00;20\n")
    assert result["unknown"] == {"cost": 2, "solar": 2, "end": 2, "level": 2, "odometer": 2}


def test_a_failure_leaves_the_history_as_it_was(monkeypatch) -> None:
    engine = _engine()
    _import(engine, "start;kwh\n2026-06-05 20:00;20\n")
    before, table = deepcopy(engine.imported_history()), _history(engine)
    real, calls = engine._history_totals, []

    def fail(*args):
        calls.append(args)
        return 1 / 0 if len(calls) == 1 else real(*args)

    monkeypatch.setattr(engine, "_history_totals", fail)
    result = engine.run_job(snapshot(NOW, **PLUGGED_IN), engine.import_history_rows, _rows(OLD), False)
    assert isinstance(result.error, ZeroDivisionError) and engine.imported_history() == before and _history(engine) == table


# ---------------------------------------------------------------------- #
# Public charges: they do not begin the counting at home, and are not doubled
# ---------------------------------------------------------------------- #


def _add_public(engine: CJPEngine, start: str, now: datetime.datetime = NOW) -> dict:
    return _run(engine, "manual_add_public_charging_session", datetime.datetime.fromisoformat(start), None, None, 20.0, None, 90.0, False, True, now=now)


def test_a_public_charge_added_by_hand_does_not_stop_the_import() -> None:
    engine = _engine()
    assert _add_public(engine, "2026-06-01T12:00")["status"] == "success"
    assert _import(engine)["added"] == 4


def test_a_public_charge_is_not_doubled_or_overlapped() -> None:
    engine = _engine()
    _add_public(engine, "2026-07-05T21:00")
    result = _import(engine, (
        "start;end;kwh;type\n2026-07-05 21:00;2026-07-05 21:30;15;public_charging\n2026-07-05 20:00;2026-07-05 20:30;15;public_charging\n"
        "2026-07-05 18:00;2026-07-05 23:00;15;\n2026-07-05 08:00;2026-07-05 10:00;9;\n2026-07-06 20:00;;15;public_charging\n"
    ))
    # (its length is not known: another public charge of that day can be the same one, a charge at home hours before it can't)
    assert result["added"] == 2 and result["skipped"] == {"exists": 1, "public": 2}


def test_no_public_charge_is_written_over_another_charge() -> None:
    engine = _engine()
    before = deepcopy(engine.charging_history_db)
    assert _add_public(engine, FIRST.replace(second=0).isoformat())["status"] == "error"  # (the same minute)
    _import(engine)
    for taken in ("2026-07-05T20:00", "2026-07-05T23:00"):
        assert _add_public(engine, taken)["status"] == "error", taken
    assert engine.charging_history_db == before and len(engine.imported_history()) == 4
    assert _add_public(engine, "2026-07-06T02:00")["status"] == "success"


METER = {"start_charger_meter": 50.0, "end_charger_meter": 50.0}
PUBLIC = {**_entry(emoji="🧾", kWh=30.0, kWh_from_public=30.0, kWh_from_grid=0.0, cost=120.0, public_cost=120.0, unit=4.0, charging_type="public_charging"), **METER}


@pytest.mark.parametrize(("public", "changes", "limit"), [
    # recorded by Cable Juice Planner: the next charge at home counts on from the reading of the home meter then
    ("2026-08-10T12:00", {}, "2026-08-10T12:00"),
    # added by hand before anything was charged at home: the meter was read when it was added
    ("2026-06-01T12:00", {"meter_read": datetime.datetime(2026, 8, 20, 9, 0)}, "2026-08-20T09:00"),
    # added by hand after it
    ("2026-06-01T12:00", {"start_charger_meter": 120.0, "end_charger_meter": 120.0, "meter_read": datetime.datetime(2026, 10, 20, 9, 0)}, "2026-10-12T02:00"),
    # ... by a version that did not store when: the reading is from after the first charge at home
    ("2026-06-01T12:00", {"start_charger_meter": 120.0, "end_charger_meter": 120.0}, "2026-10-12T02:00"),
    # no reading at all: nothing counts on from it
    ("2026-06-01T12:00", {"start_charger_meter": None, "end_charger_meter": None}, "2026-10-12T02:00"),
])
def test_the_limit_is_where_the_counting_at_home_begins(public: str, changes: dict, limit: str) -> None:
    engine = _engine({**OWN, datetime.datetime.fromisoformat(public): {**PUBLIC, **changes}})
    assert _run(engine, "_import_limit") == (datetime.datetime.fromisoformat(limit), "recorded")


def test_energy_the_next_charge_at_home_counts_is_not_imported_too() -> None:
    """The home meter stood at 50 kWh at the public charge. What was charged at home after it, before Cable Juice Planner recorded a
    session, is in the next session, which begins at 50 kWh: an import of it would count it twice."""
    public = datetime.datetime(2026, 8, 10, 12, 0)
    engine = _engine({public: PUBLIC})
    assert _run(engine, "_last_counted_meter") == 50.0
    result = _import(engine, "start;end;kwh\n2026-08-20 20:00;2026-08-20 23:00;10\n2026-08-05 20:00;2026-08-05 23:00;10\n")
    assert result["added"] == 1 and result["skipped"] == {"recorded": 1}


def _merged_public(*charges: tuple[int, float, bool]) -> tuple[CJPEngine, dict]:
    """The engine and the entry of a day with public charges, merged; charges: the hour, the reading of the home meter, whether it was added by
    hand (the meter was read later). The next charge at home counts on from 1000 kWh."""
    read = datetime.datetime(2026, 10, 20, 9, 0)
    own = {FIRST + datetime.timedelta(days=day): _entry(start_charger_meter=1000.0 + 8 * day, end_charger_meter=1008.0 + 8 * day) for day in range(8)}
    for hour, meter, by_hand in charges:
        own[datetime.datetime(2026, 8, 10, hour, 0)] = {**PUBLIC, "start_charger_meter": meter, "end_charger_meter": meter, **({"meter_read": read} if by_hand else {})}
    engine = _engine(own)
    _run(engine, "charging_history_combine_and_set")
    [entry] = [entry for start, entry in engine.charging_history_db.items() if start.month == 8]
    assert entry["kWh"] == 30.0 * len(charges)
    return engine, entry


@pytest.mark.parametrize(("charges", "limit"), [
    (((9, 1000.0, False), (15, 2000.0, True)), "2026-08-10T09:00"),
    (((9, 2000.0, True), (15, 1000.0, False)), "2026-08-10T15:00"),
    (((9, 2000.0, True), (12, 1000.0, False), (15, 2000.0, True)), "2026-08-10T12:00"),
    (((9, 2000.0, True), (15, 2000.0, True)), "2026-10-12T02:00"),  # both read after the first charge at home
])
def test_the_limit_is_safe_when_public_charges_of_a_day_are_merged(charges: tuple, limit: str) -> None:
    """One the charging at home counts on from, and one added by hand that is not."""
    engine, _merged = _merged_public(*charges)
    assert _run(engine, "_import_limit")[0] == datetime.datetime.fromisoformat(limit)


@pytest.mark.parametrize("meters", [(1000.0, 2000.0), (2000.0, 1000.0)])
def test_the_limit_is_safe_for_a_day_that_was_merged_without_the_time_of_the_reading(meters: tuple[float, float]) -> None:
    home = {FIRST: _entry(start_charger_meter=1000.0, end_charger_meter=1008.0)}
    engine = _engine({**home, datetime.datetime(2026, 8, 10, 9, 0): {**PUBLIC, "start_charger_meter": meters[0], "end_charger_meter": meters[1]}})
    assert _run(engine, "_import_limit") == (datetime.datetime(2026, 8, 10, 9, 0), "recorded")


NO_METER = {key: value for key, value in PUBLIC.items() if key not in METER}


@pytest.mark.parametrize("without", [15, 7])
def test_the_limit_is_safe_when_a_merged_public_charge_has_no_reading(without: int) -> None:
    """The merged day keeps the meter values only when its last charge has them: the time of the reading is kept all the same."""
    own = {FIRST + datetime.timedelta(days=day): _entry(start_charger_meter=1000.0 + 8 * day, end_charger_meter=1008.0 + 8 * day) for day in range(8)}
    own[datetime.datetime(2026, 8, 10, 9, 0)] = {**PUBLIC, "start_charger_meter": 1000.0, "end_charger_meter": 1000.0}
    own[datetime.datetime(2026, 8, 10, without, 0)] = NO_METER
    engine = _engine(own)
    for _again in range(2):
        _run(engine, "charging_history_combine_and_set")
        assert [entry["kWh"] for start, entry in engine.charging_history_db.items() if start.month == 8] == [60.0]
        assert _run(engine, "_import_limit") == (datetime.datetime(2026, 8, 10, min(9, without), 0), "recorded")
    assert _import(engine, "start;end;kwh\n2026-09-05 20:00;2026-09-06 02:00;20\n")["skipped"] == {"recorded": 1}


def test_public_charges_without_any_reading_do_not_limit() -> None:
    engine = _engine({**{FIRST + datetime.timedelta(days=day): _entry() for day in range(8)}, **{datetime.datetime(2026, 8, 10, hour, 0): NO_METER for hour in (9, 15)}})
    _run(engine, "charging_history_combine_and_set")
    [merged] = [entry for start, entry in engine.charging_history_db.items() if start.month == 8]
    assert "meter_read" not in merged and _run(engine, "_import_limit")[0] == datetime.datetime(2026, 10, 12, 2, 0)


def test_when_the_meter_was_read_is_kept_when_the_day_is_merged() -> None:
    day = datetime.datetime(2026, 7, 5, 10, 0)
    read = datetime.datetime(2026, 10, 20, 9, 0)
    public = {**PUBLIC, "meter_read": read}
    engine = _engine({**{FIRST + datetime.timedelta(days=day): _entry() for day in range(8)}, day: public, day + datetime.timedelta(hours=3): {**public, "meter_read": read + datetime.timedelta(hours=1)}})
    _run(engine, "charging_history_combine_and_set")
    entries = [entry for start, entry in engine.charging_history_db.items() if start.month == 7]
    assert [entry["meter_read"] for entry in entries] == [read] and entries[0]["kWh"] == 60.0


# ---------------------------------------------------------------------- #
# What imported charges are part of
# ---------------------------------------------------------------------- #


def test_the_table_and_the_months_have_them() -> None:
    engine = _engine()
    _import(engine)
    history = _history(engine)
    assert "05/07 20:00" in history and "**-4**" not in history
    # July: 600 km for 50 kWh and 100 kr, from the first odometer of the month to the first of August
    july = next(line for line in history.splitlines() if line.startswith("| Jul<br>2026"))
    assert "| 1000 | 20.0<br>(50.0) | 50.0<br>(5.0)<br>(10.0%) | 100.00<br>2.00<br>(0.10) |" in july
    months = {row["month"]: row for row in engine.economy_months}
    assert months["2026-07"]["cost"] == 100.0 and months["2026-07"]["kwh"] == 50.0 and months["2026-07"]["solar"] == 5.0
    assert months["2026-07"]["windows"] == 0 and months["2026-07"]["saving_daily"] is None


def test_an_unknown_value_is_a_dash_and_no_sum() -> None:
    engine = _engine()
    _import(engine, "start;kwh\n2026-07-05 20:00;20\n")
    [line] = [line for line in _history(engine).splitlines() if "05/07" in line]
    assert line == "| **05/07 20:00** |  | **–** | **20.0** | **–** (**–**) |"
    [july] = [line for line in _history(engine).splitlines() if line.startswith("| Jul<br>2026")]
    assert july.endswith("| 20.0 | –<br>– |")
    row = next(row for row in engine.economy_months if row["month"] == "2026-07")
    assert row["cost"] is None and row["unit_price"] is None and row["kwh_without_price"] == 20.0


def test_a_public_charge_without_a_cost_is_not_free() -> None:
    engine = _engine()
    _import(engine, "start;kwh;type\n2026-07-05 20:00;20;public_charging\n")
    [line] = [line for line in _history(engine).splitlines() if "20.0kWh" in line and "🧾" in line]
    assert "– 20.0kWh" in line and "0.0kr" not in line


def _totals_line(engine: CJPEngine) -> str:
    return next(line for line in _history(engine).splitlines() if line.startswith("| **") and "<br>" in line)


def test_charges_without_an_odometer_do_not_change_the_price_per_distance() -> None:
    engine = _engine()
    _run(engine, "charging_history_combine_and_set")
    before = _totals_line(engine).split("|")
    _import(engine, "start;kwh;cost\n2026-07-05 20:00;20;40\n2026-10-02 20:00;20;40\n")
    after = _totals_line(engine).split("|")
    assert before[2:4] == after[2:4] != ["", ""]  # the distance, and the distance per kWh
    assert before[5].split("(")[1] == after[5].split("(")[1]  # the price per km
    assert before[4] != after[4]  # (the kWh are in the sum)


def test_an_imported_month_with_a_gap_after_it_has_no_distance() -> None:
    engine = _engine()
    _import(engine, "start;kwh;cost;odometer\n2026-07-05 20:00;20;40;20000\n")
    [july] = [line for line in _history(engine).splitlines() if line.startswith("| Jul<br>2026")]
    assert july.split("|")[2].strip() == "0"  # (not the 5000 km to now)


def test_imported_charges_are_never_merged() -> None:
    engine = _engine()
    _import(engine, "start;end;kwh\n" + "".join(f"2026-07-05 {hour:02d}:00;2026-07-05 {hour + 1:02d}:00;2\n" for hour in range(12)))
    _run(engine, "charging_history_combine_and_set")
    assert len(engine.imported_history()) == 12 and _history(engine).count("05/07") == 12
    assert engine.charging_history_db.keys() == OWN.keys()


def test_a_charge_of_the_car_is_not_merged_with_an_imported_one_of_the_same_day() -> None:
    own = {FIRST: _entry(), **{FIRST + datetime.timedelta(days=day): _entry() for day in range(2, 9)}}
    engine = _engine(own)
    assert _import(engine, "start;end;kwh;cost\n2026-10-12 00:10;2026-10-12 01:30;5;9\n")["added"] == 1
    _run(engine, "charging_history_combine_and_set")
    assert engine.charging_history_db[FIRST]["kWh"] == 8.0 and engine.imported_history()[datetime.datetime(2026, 10, 12, 0, 10)]["kWh"] == 5.0


def test_the_recorded_charges_are_merged_as_without_an_import() -> None:
    """Also when imported ones lie between them, as public charges added by hand can be older than those."""
    public = {**PUBLIC, "start_charger_meter": 120.0, "end_charger_meter": 120.0, "meter_read": datetime.datetime(2026, 10, 20, 9, 0)}
    own = {**{FIRST + datetime.timedelta(hours=hour): _entry() for hour in range(0, 60, 5)}, datetime.datetime(2026, 6, 1, 10): public, datetime.datetime(2026, 6, 1, 14): public}
    plain, other = _engine(own), _engine(own)
    assert _import(other, OLD + "2026-06-01 02:00;2026-06-01 05:00;7;9;0;8;19000\n")["added"] == 5
    for engine in (plain, other):
        _run(engine, "charging_history_combine_and_set")
    assert len(plain.charging_history_db) < len(own) and _differences(plain.charging_history_db, other.charging_history_db) == []


def test_the_history_that_is_stored_never_has_an_imported_charge() -> None:
    """An older version knows nothing of the store: it must not be able to count them as its own."""
    plain, engine = _engine(), _engine()
    _import(engine, OLD + "2026-07-01 20:00;;5;;;;\n")
    for name in ("charging_history_combine_and_set", "save_charging_history", "publish_economy", "cron"):
        for each in (plain, engine):
            _run(each, name)
        assert engine.charging_history_db.keys() == OWN.keys(), name
        assert json.dumps(encode(engine.charging_history_db)) == json.dumps(encode(plain.charging_history_db)), name
    assert len(engine.imported_history()) == 5


def _published(engine: CJPEngine) -> dict:
    """What the engine shows and stores, apart from the history table and the months."""
    states = {key: value for key, value in engine.sensor_states.items() if key != "charging_history"}
    attributes = deepcopy({key: value for key, value in engine.sensor_attrs.items() if key != "charging_history"})
    for key in ("months", "total", "subscription_total", "subscription_chart_points"):
        attributes.get("economy", {}).pop(key, None)
    analysis = {key: value for key, value in engine.analysis_db.items() if key != DB_KEY}
    return {"states": states, "attributes": attributes, "economy": engine.economy_db, "analysis": analysis, "own": engine.charging_history_db}


def _differences(first, second, path: str = "") -> list[str]:
    """Where two values differ, so that a failure names the place."""
    if isinstance(first, dict) and isinstance(second, dict):
        return [line for key in {**first, **second} for line in _differences(first.get(key, "missing"), second.get(key, "missing"), f"{path}/{key}")]
    if isinstance(first, list) and isinstance(second, list) and len(first) == len(second):
        return [line for index, pair in enumerate(zip(first, second)) for line in _differences(*pair, f"{path}/{index}")]
    return [] if first == second else [f"{path}: {first!r} != {second!r}"]


def _same(engine: CJPEngine, other: CJPEngine, name: str, *args):
    """The same job in both, and the same answer."""
    first, second = _run(engine, name, *args), _run(other, name, *args)
    assert first == second, name
    return first


@pytest.mark.parametrize("own", [OWN, {FIRST + datetime.timedelta(days=9): OWN[FIRST + datetime.timedelta(days=9)]}], ids=["three charges", "one charge"])
def test_only_the_table_and_the_months_change(own: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """The price of what is in the battery, the meter chain, the connections, the analysis, What-if and the plan are the same with
    and without the imported charges. The battery (40 %) holds more than the recorded charges put in it (12 % each): the rest is
    not known, and is not priced by a charge from another system."""
    plain, other = _engine(own), _engine(own)
    assert _import(other, OLD.replace(";40;5;", ";4000;5;"))["added"] == 4
    _run(plain, "charging_history_combine_and_set")
    monkeypatch.setattr(lookup, "_utcnow", lambda: datetime.datetime(2026, 10, 22, 14, 20, tzinfo=datetime.UTC))  # (when the plan was made)
    windows = [{"start": datetime.datetime(2026, 7, 5, 19, tzinfo=TZ).timestamp(), "end": datetime.datetime(2026, 7, 6, 7, tzinfo=TZ).timestamp()},
               {"start": datetime.datetime(2026, 10, 21, 1, tzinfo=TZ).timestamp(), "end": datetime.datetime(2026, 10, 21, 7, tzinfo=TZ).timestamp()}]
    for engine in (plain, other):
        engine.economy_db["windows"] = deepcopy(windows)
        engine.analysis_db["planned_days"] = {"2026-07-05": 3.0, "2026-10-21": 7.0}
    expenses = _same(plain, other, "current_battery_level_expenses")
    assert expenses["battery_level_expenses_kwh"] == pytest.approx(8.0 * len(own)) and expenses["battery_level_expenses_unit"] < 2.0
    assert _same(plain, other, "last_metered_key") == max(own)
    _same(plain, other, "_last_counted_meter")
    assert [key for key, _entry in _same(plain, other, "_closed_entries")] == sorted(own, reverse=True)
    assert len(_same(plain, other, "_economy_sessions")) == len(own)
    _same(plain, other, "_solar_sessions")
    _same(plain, other, "history_keys_without_odometer")
    # (what the connections charged, the days split, and where the history begins; the two functions differ per call)
    connections = [_run(engine, "_what_if_recorded_charging", []) for engine in (plain, other)]
    assert connections[0][:2] == connections[1][:2] and connections[0][4] == connections[1][4] is not None
    _same(plain, other, "economy_update", {})
    _same(plain, other, "publish_analysis")
    _same(plain, other, "cron")
    assert _differences(_published(plain), _published(other)) == []


def test_the_next_charge_goes_on_from_the_recorded_ones() -> None:
    """With only imported charges in the history there is no meter to go on from: the session starts at the meter now."""
    engine = _engine({})
    _import(engine)
    assert _run(engine, "last_metered_key") is None
    assert _run(engine, "book_unbooked_charging", True) is False
    _run(engine, "charging_history", {"manual": True}, "manual")
    assert engine.current_charging_session["start"] is not None
    [entry] = engine.charging_history_db.values()  # the session is in the history, not only begun
    assert entry["ended"] == ">" and "manual" in entry["charging_type"] and len(engine.imported_history()) == 4
    _run(engine, "_mark_last_entry_closed")
    assert not any(entry.get("left_charger") for entry in engine.imported_history().values())


@pytest.mark.parametrize("own", [{}, {FIRST + datetime.timedelta(days=9): OWN[FIRST + datetime.timedelta(days=9)]}, OWN], ids=["none", "one", "three"])
def test_a_charge_starts_the_same_with_and_without_imported_charges(own: dict) -> None:
    plain, other = _engine(own), _engine(own)
    _import(other)
    for engine in (plain, other):
        _run(engine, "charging_history", {"manual": True}, "manual")
    assert plain.current_charging_session["start"] is not None
    assert _differences(plain.current_charging_session, other.current_charging_session) == []
    assert _differences(plain.charging_history_db, other.charging_history_db) == []


def test_the_history_with_only_imported_charges_has_no_newest_charge_of_the_car(caplog: pytest.LogCaptureFixture) -> None:
    engine = _engine({})
    _import(engine, "start;kwh\n2026-07-05 20:00;5\n2026-07-06 20:00;5\n")
    before = deepcopy(engine.imported_history())
    caplog.clear()
    assert _run(engine, "book_unbooked_charging", True) is False
    _run(engine, "_mark_last_entry_closed")
    assert _run(engine, "history_keys_without_odometer") == []  # the odometer of a charge from another system is not looked up
    assert engine.imported_history() == before and engine.charging_history_db == {}
    assert [record.message for record in caplog.records if record.levelname in ("ERROR", "WARNING")] == []


def test_a_guest_that_moves_to_another_car_takes_no_imported_charge() -> None:
    engine = _engine()
    _import(engine, "start;end;kwh;guest\n2026-07-05 20:00;2026-07-05 21:00;5;yes\n")
    assert _run(engine, "export_guest_history", datetime.datetime(2026, 7, 1)) == {"state": "ok", "entries": []}


# ---------------------------------------------------------------------- #
# Out and in again
# ---------------------------------------------------------------------- #


def test_the_sums_of_the_file_are_those_of_the_dashboard() -> None:
    engine = _engine({**OWN, FIRST + datetime.timedelta(days=2): _entry(guest=True, percentage=0.0, kWh=100.0, cost=500.0),
                      FIRST + datetime.timedelta(days=3): _entry(kWh_unpriced=8.0, cost=0.0, unit=0.0)})
    _run(engine, "charging_history_combine_and_set")
    _run(engine, "publish_economy")
    content, count = write_csv(_run(engine, "history_rows"), "da", _t, TZ, "kr")
    rows = [row for row in parse_csv(content, WORDS, _limits()).rows if not row.entry.get("guest")]
    assert count == 5
    [month] = engine.economy_months
    assert sum(row.entry["kWh"] for row in rows) == pytest.approx(month["kwh"])
    assert sum(row.entry["cost"] or 0.0 for row in rows) == pytest.approx(month["cost"])
    assert sum(row.entry.get("kWh_unpriced", 0.0) for row in rows) == pytest.approx(month["kwh_without_price"])
    assert f"{round(month['kwh'], 1)}kWh" in _history(engine) and f"{month['cost']:.2f}kr" in _history(engine)


@pytest.mark.parametrize("language", LANGUAGES)
def test_an_export_into_an_empty_history_gives_the_same_table_and_sums(language: str) -> None:
    source = _engine({
        **OWN,
        FIRST + datetime.timedelta(days=1): _entry(kWh_unpriced=8.0, cost=0.0, unit=0.0),
        FIRST + datetime.timedelta(days=2): _entry(ended="02:00", emoji="🧾", kWh=30.0, kWh_from_public=30.0, kWh_from_grid=0.0, cost=120.5, public_cost=120.5,
                                                   unit=4.017, charging_type="public_charging", odometer=24100),
        FIRST + datetime.timedelta(days=3): _entry(guest=True, percentage=0.0, odometer=24200),
        FIRST + datetime.timedelta(days=3, hours=20): _entry(ended="05:00", emoji="⚡ ☀️ 🛢️", kWh_from_grid=3.0, kWh_from_local_energy=5.0, solar_kwh_of_local_energy=3.0,
                                                             powerwall_kwh_of_local_energy=2.0, odometer=24300),
        FIRST - datetime.timedelta(days=40): _entry(cost=-1.25, unit=-0.156, odometer=22000),
    })
    _run(source, "charging_history_combine_and_set")
    _run(source, "publish_economy")
    texts = load_texts(language, "DKK", "km")
    content, count = write_csv(_run(source, "history_rows"), language, lambda key, default=None, **fmt: translate(texts, key, default, **fmt), TZ, "kr")
    parsed = parse_csv(content, WORDS, _limits(distance_unit=texts["ui.common.distance_type"]))
    assert parsed.problems == [] and count == len(parsed.rows) == 8
    target = _engine({})
    result = _run(target, "import_history_rows", parsed.rows, False)
    assert (result["added"], result["skipped"], result["problems"]) == (8, {}, [])
    assert _history(target) == _history(source)
    assert target.economy_months == source.economy_months


def test_the_export_has_the_imported_charges_as_they_were() -> None:
    engine = _engine()
    _import(engine, OLD + "2026-07-01 20:00;;5;;;;\n")
    rows = _run(engine, "history_rows")
    assert [start for start, _entry_ in rows] == sorted([*OWN, *engine.imported_history()])
    content, count = write_csv(rows, "da", _t, TZ, "kr")
    parsed = parse_csv(content, WORDS, _limits())
    assert parsed.problems == [] and count == 8
    target = _engine({})
    assert _run(target, "import_history_rows", parsed.rows, False)["added"] == 8
    for start, entry in engine.imported_history().items():
        assert entry_values(start, target.imported_history()[start], TZ) == entry_values(start, entry, TZ)


def _out_and_in(entries: dict) -> dict:
    """The entries exported, and what an empty history has after the import of that file."""
    engine = _engine({**{FIRST + datetime.timedelta(days=day): _entry() for day in range(8)}, **entries})
    _run(engine, "charging_history_combine_and_set")
    content, count = write_csv(_run(engine, "history_rows"), "da", _t, TZ, "kr")
    parsed = parse_csv(content, WORDS, _limits())
    assert parsed.problems == [] and len(parsed.rows) == count
    target = _engine({})
    assert _run(target, "import_history_rows", parsed.rows, False)["added"] == count
    return {start: entry for start, entry in target.imported_history().items() if start.month != 10}


def test_a_merged_day_with_a_negative_price_at_home_can_be_read_again() -> None:
    [entry] = _out_and_in({
        datetime.datetime(2026, 9, 6, 2, 0): _entry(kWh=40.0, kWh_from_grid=40.0, cost=-4.8, unit=-0.12),
        datetime.datetime(2026, 9, 6, 12, 0): {**PUBLIC, "kWh": 10.0, "kWh_from_public": 10.0, "cost": 45.0, "public_cost": 45.0, "unit": 4.5},
    }).values()
    assert (entry["kWh"], entry["cost"], entry["public_cost"], entry["kWh_from_public"]) == (50.0, 40.2, 45.0, 10.0)


def test_an_old_public_charge_without_its_public_part_can_be_read_again() -> None:
    old = {key: value for key, value in PUBLIC.items() if key not in ("kWh_from_public", "public_cost")}
    [entry] = _out_and_in({datetime.datetime(2026, 9, 6, 12, 0): old}).values()
    assert (entry["kWh"], entry["kWh_from_public"], entry["cost"], entry["public_cost"]) == (30.0, 30.0, 120.0, 120.0)


@pytest.mark.parametrize(("home", "parts"), [
    ({}, (8.0, 0.0, 0.0)),
    ({"emoji": "2️⃣ ☀️", "kWh_from_grid": 5.0, "kWh_from_local_energy": 3.0, "solar_kwh_of_local_energy": 3.0}, (5.0, 3.0, 3.0)),
])
def test_an_old_day_with_charging_at_home_and_a_public_charge_can_be_read_again(home: dict, parts: tuple) -> None:
    """The public part was not stored: it is what is not from the grid or the house."""
    old = {key: value for key, value in PUBLIC.items() if key not in ("kWh_from_public", "public_cost")}
    [entry] = _out_and_in({datetime.datetime(2026, 9, 6, 2, 0): _entry(**home), datetime.datetime(2026, 9, 6, 12, 0): old}).values()
    assert (entry["kWh"], entry["kWh_from_public"], entry["cost"]) == (38.0, 30.0, 134.4)
    assert (entry["kWh_from_grid"], entry["kWh_from_local_energy"], entry["solar_kwh_of_local_energy"]) == parts


def test_the_end_of_a_merged_day_is_the_right_one_or_none() -> None:
    late, night = datetime.datetime(2026, 10, 3, 9, 0), datetime.datetime(2026, 10, 3, 22, 0)
    engine = _engine({**{FIRST + datetime.timedelta(days=day): _entry() for day in range(8)}, late: _entry(ended="12:00"), night: _entry(ended="10:30")})
    _run(engine, "charging_history_combine_and_set")
    merged = engine.charging_history_db[late]
    assert merged["kWh"] == 16.0 and merged["ended"] == "10:30" and merged["ended_next_day"] is True
    _run(engine, "charging_history_combine_and_set")  # (it stays when the day is gone through again)

    def end(entries: dict):
        engine.charging_history_db = entries
        [(start, entry)] = _run(engine, "history_rows")
        return entry_values(start, entry, TZ)["end"]

    assert end({late: engine.charging_history_db[late]}) == datetime.datetime(2026, 10, 4, 10, 30)
    # merged by an earlier version: 60 kWh in 1.5 hours is more than the charger can give, so the end was not that day
    assert end({late: _entry(ended="10:30", kWh=60.0)}) is None
    assert end({late: _entry(ended="10:30")}) == datetime.datetime(2026, 10, 3, 10, 30)
    # a public charger gives it
    assert end({late: _entry(ended="10:30", kWh=60.0, kWh_from_public=60.0)}) == datetime.datetime(2026, 10, 3, 10, 30)


def _docs_examples() -> list[str]:
    page = (ROOT / "docs" / "history-csv.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    return re.findall(r"```csv\n(.*?)```", page, re.DOTALL)


def test_the_examples_of_the_documentation_can_be_imported() -> None:
    smallest, full = _docs_examples()
    now = datetime.datetime(2026, 12, 1, 12, 0)
    for example, count in ((smallest, 3), (full, 4)):
        engine = _engine({})
        parsed = parse_csv(example.encode(), WORDS, _limits(now))
        assert parsed.problems == [] and parsed.unused == [] and len(parsed.rows) == count
        assert _run(engine, "import_history_rows", parsed.rows, False, now=now)["added"] == count
    assert smallest.splitlines()[0] == "start,kwh"


# ---------------------------------------------------------------------- #
# The services, the button, the link and Configure
# ---------------------------------------------------------------------- #


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    return tmp_path


BUTTON = {"entity_id": f"button.{OBJECT_PREFIX}_export_history"}


def _charge(entry, days: int = 2) -> None:
    key = (dt_util.now().replace(tzinfo=None) - datetime.timedelta(days=days)).replace(hour=3, minute=0, second=0, microsecond=0)
    entry.runtime_data.engine.charging_history_db[key] = _entry()


def _message(hass: HomeAssistant, kind: str) -> str:
    return hass.data["persistent_notification"][f"{OBJECT_PREFIX}_history_{kind}"]["message"]


def _put(config_dir: Path, text: str, name: str = "old.csv") -> None:
    (config_dir / HISTORY_DIR).mkdir(exist_ok=True)
    (config_dir / HISTORY_DIR / name).write_text(text, encoding="utf-8")


def _old_rows() -> str:
    month = (dt_util.now().replace(day=15) - datetime.timedelta(days=60)).strftime("%Y-%m")
    return f"start;end;kwh;cost\n{month}-05 20:00;{month}-06 02:00;20;40\n{month}-07 20:00;{month}-08 02:00;30;60\n"


async def _import_service(hass: HomeAssistant, entry, **data) -> dict:
    return await hass.services.async_call(
        DOMAIN, "import_history", {"config_entry_id": entry.entry_id, "file": "old.csv", **data}, blocking=True, return_response=True
    )


async def test_the_export_service_says_where_the_file_is(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _charge(loaded_entry)
    response = await hass.services.async_call(DOMAIN, "export_history", {}, blocking=True, return_response=True)
    assert response["rows"] == {OBJECT_PREFIX: 1}
    name = response["files"][OBJECT_PREFIX]
    assert re.fullmatch(rf"{HISTORY_DIR}/{OBJECT_PREFIX}_history_\d{{8}}_\d{{6}}\.csv", name)
    assert (config_dir / name).read_bytes().startswith("\ufeffStart (".encode()[:3])
    # nobody pressed: the file's name, and no link that opens the history
    assert name in _message(hass, "export") and "href" not in _message(hass, "export") and "authSig" not in _message(hass, "export")


async def test_a_person_gets_a_link_that_is_signed(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_admin_user, hass_client_no_auth) -> None:
    await async_setup_component(hass, "http", {})
    _charge(loaded_entry)
    await hass.services.async_call("button", "press", BUTTON, blocking=True, context=Context(user_id=hass_admin_user.id))
    [name] = [path.name for path in (config_dir / HISTORY_DIR).iterdir()]
    link = re.search(r'href="([^"]+)"', _message(hass, "export")).group(1)
    assert link.startswith(f"/api/{DOMAIN}/history/{name}?authSig=")
    client = await hass_client_no_auth()
    assert (await client.get(f"/api/{DOMAIN}/history/{name}")).status == 401
    download = await client.get(async_sign_path(hass, f"/api/{DOMAIN}/history/{name}", datetime.timedelta(minutes=5), use_content_user=True))
    assert download.status == 200 and (await download.read()).startswith(b"\xef\xbb\xbf")
    assert download.headers["Content-Type"] == "text/csv; charset=utf-8" and download.headers["Cache-Control"] == "no-store"
    assert download.headers["Content-Disposition"] == f'attachment; filename="{name}"'


async def test_a_user_who_is_no_administrator_can_not_download_a_history(
    hass: HomeAssistant, config_dir: Path, loaded_entry, hass_client, hass_read_only_access_token
) -> None:
    """The file is not anonymised, and its name can be guessed from the time."""
    await async_setup_component(hass, "http", {})
    _put(config_dir, "x")
    client = await hass_client(hass_read_only_access_token)
    assert (await client.get(f"/api/{DOMAIN}/history/old.csv")).status == 401


async def test_only_the_files_of_the_folder_can_be_downloaded(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_client) -> None:
    await async_setup_component(hass, "http", {})
    _put(config_dir, "x")
    _put(config_dir, "x", "other.txt")
    (config_dir / "secret.csv").write_text("x", encoding="utf-8")
    client = await hass_client()
    assert (await client.get(f"/api/{DOMAIN}/history/old.csv")).status == 200
    for name in ("other.txt", "missing.csv", "..%2Fsecret.csv", "..%5Csecret.csv", "old.csv%0A", "%2Fetc%2Fpasswd", ".csv%00"):
        assert (await client.get(f"/api/{DOMAIN}/history/{name}")).status in (400, 404), name  # (400: Home Assistant's own filter)


async def test_an_empty_history_writes_no_file(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(DOMAIN, "export_history", {}, blocking=True)
    assert error.value.translation_key == "history_empty"
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call("button", "press", BUTTON, blocking=True)
    assert error.value.translation_key == "history_empty"
    assert not (config_dir / HISTORY_DIR).exists()


async def test_a_history_that_is_not_loaded_is_not_an_empty_one(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    loaded_entry.runtime_data.started = False
    _put(config_dir, _old_rows())
    try:
        with pytest.raises(ServiceValidationError) as error:
            await hass.services.async_call(DOMAIN, "export_history", {}, blocking=True)
        assert error.value.translation_key == "history_not_ready"
        with pytest.raises(ServiceValidationError) as error:
            await _import_service(hass, loaded_entry)
        assert error.value.translation_key == "history_not_ready"
    finally:
        loaded_entry.runtime_data.started = True


async def test_a_file_that_can_not_be_written_is_told(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _charge(loaded_entry)
    with patch.object(history_transfer.os, "replace", side_effect=OSError(28, "No space left on device")), pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(DOMAIN, "export_history", {}, blocking=True)
    assert error.value.translation_key == "history_write_failed" and "No space left" in error.value.translation_placeholders["error"]
    assert list((config_dir / HISTORY_DIR).iterdir()) == []


async def test_the_five_newest_exports_are_kept_and_no_other_file_is_touched(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _charge(loaded_entry)
    others = {"old.csv", f"{OBJECT_PREFIX}_history_mine.csv", f"{OBJECT_PREFIX}_2_history_20200101_000000.csv"}
    for name in (*others, *(f"{OBJECT_PREFIX}_history_2020010{day}_000000.csv" for day in range(1, 8))):
        _put(config_dir, "x", name)
    response = await hass.services.async_call(DOMAIN, "export_history", {}, blocking=True, return_response=True)
    files = {path.name for path in (config_dir / HISTORY_DIR).iterdir()}
    assert files - others == {response["files"][OBJECT_PREFIX].split("/")[1], *(f"{OBJECT_PREFIX}_history_2020010{day}_000000.csv" for day in range(4, 8))}
    assert others <= files


async def test_two_exports_in_the_same_second_get_a_file_each(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    """And a failure of the second removes only what it wrote itself."""
    _charge(loaded_entry)
    now = dt_util.now()
    with patch.object(history_transfer.dt_util, "now", return_value=now):
        names = [name for name, _rows in await asyncio.gather(*(history_transfer.async_export_history(hass, loaded_entry.runtime_data) for _press in range(2)))]
        contents = {path.name: path.read_bytes() for path in (config_dir / HISTORY_DIR).iterdir()}
        assert len(set(names)) == 2 and set(contents) == set(names)
        with patch.object(history_transfer.os, "replace", side_effect=OSError(28, "No space left on device")), pytest.raises(HomeAssistantError):
            await history_transfer.async_export_history(hass, loaded_entry.runtime_data)
    assert {path.name: path.read_bytes() for path in (config_dir / HISTORY_DIR).iterdir()} == contents


async def test_the_export_just_written_is_kept_when_the_clock_was_set_back(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _charge(loaded_entry)
    for hour in range(5):
        _put(config_dir, "x", f"{OBJECT_PREFIX}_history_20990101_0{hour}0000.csv")
    name, _rows = await history_transfer.async_export_history(hass, loaded_entry.runtime_data)
    files = {path.name for path in (config_dir / HISTORY_DIR).iterdir()}
    assert name in files and len(files) == 5 and f"{OBJECT_PREFIX}_history_20990101_000000.csv" not in files


async def test_the_removal_of_the_car_waits_for_an_export_that_is_going_on(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    async with history_transfer.history_lock(hass, loaded_entry.entry_id):
        coordinator = loaded_entry.runtime_data
        removal = hass.async_create_task(hass.config_entries.async_remove(loaded_entry.entry_id))
        await asyncio.sleep(0.3)
        assert not removal.done() and not list(config_dir.glob(f"{BACKUP_DIR}/*_deleted.json"))
    await removal
    assert len(list(config_dir.glob(f"{BACKUP_DIR}/*_deleted.json"))) == 1 and coordinator.history_closed


async def test_the_import_checks_first_and_adds_when_asked(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _charge(loaded_entry)
    _put(config_dir, _old_rows())
    engine = loaded_entry.runtime_data.engine
    result = await _import_service(hass, loaded_entry)
    assert (result["dry_run"], result["rows"], result["can_be_added"], result["added"], result["backup"]) == (True, 2, 2, 0, None)
    assert engine.imported_history() == {} and not (config_dir / BACKUP_DIR).exists()
    assert _message(hass, "import") == result["text"]

    result = await _import_service(hass, loaded_entry, dry_run=False)
    assert (result["dry_run"], result["added"]) == (False, 2) and len(engine.imported_history()) == 2 and len(engine.charging_history_db) == 1
    backup = json.loads((config_dir / result["backup"]).read_text(encoding="utf-8"))
    assert backup["reason"] == "before_history_import" and DB_KEY not in backup["databases"]["analysis"]

    result = await _import_service(hass, loaded_entry, dry_run=False)
    assert (result["added"], result["skipped"], result["backup"]) == (0, {"exists": 2}, None)  # (nothing to add: no backup)


async def test_one_wrong_line_and_nothing_is_added(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    text = _old_rows() + "".join("2026-01-01 10:00;;x;1\n" for _line in range(12))
    _put(config_dir, text)
    result = await _import_service(hass, loaded_entry)
    assert (result["wrong"], result["can_be_added"], len(result["problems"])) == (12, 0, 11)
    assert result["problems"][0].startswith("Linje 4: ") and '"x"' in result["problems"][0] and "Energi" in result["problems"][0]
    with pytest.raises(ServiceValidationError) as error:
        await _import_service(hass, loaded_entry, dry_run=False)
    assert error.value.translation_key == "history_rows_wrong" and "Linje 4" in error.value.translation_placeholders["problems"]
    assert not loaded_entry.runtime_data.engine.imported_history() and not (config_dir / BACKUP_DIR).exists()


async def test_without_a_backup_nothing_is_imported(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _put(config_dir, _old_rows())
    with patch.object(history_transfer, "async_export", side_effect=OSError("disk full")), pytest.raises(ServiceValidationError) as error:
        await _import_service(hass, loaded_entry, dry_run=False)
    assert error.value.translation_key == "history_backup_failed"
    assert not loaded_entry.runtime_data.engine.imported_history()


@pytest.mark.parametrize(("name", "key"), [
    ("../secret.csv", "history_invalid_name"), ("a/b.csv", "history_invalid_name"), ("old.json", "history_invalid_name"),
    ("gamle opladninger.csv", "history_invalid_name"), ("missing.csv", "history_not_found"), ("big.csv", "history_too_large"),
])
async def test_the_name_and_the_size_of_the_file_are_checked(hass: HomeAssistant, config_dir: Path, loaded_entry, name: str, key: str) -> None:
    _put(config_dir, "x" * 2000, "big.csv")
    with patch.object(history_transfer, "MAX_FILE_BYTES", 1000), pytest.raises(ServiceValidationError) as error:
        await _import_service(hass, loaded_entry, file=name)
    assert error.value.translation_key == key


async def test_the_import_needs_an_administrator(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_admin_user) -> None:
    _put(config_dir, _old_rows())
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "import_history", {"config_entry_id": loaded_entry.entry_id, "file": "old.csv", "dry_run": False}, blocking=True, context=Context(user_id=user.id)
        )
    assert not loaded_entry.runtime_data.engine.imported_history()


async def test_configure_exports_and_shows_the_check_before_it_imports(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _charge(loaded_entry)
    _put(config_dir, _old_rows())
    engine = loaded_entry.runtime_data.engine

    async def choose(choice: str):
        result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
        assert "history" in result["menu_options"]
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "history"})
        assert result["step_id"] == "history" and result["description_placeholders"]["folder"] == HISTORY_DIR
        return await hass.config_entries.options.async_configure(result["flow_id"], {"history": choice})

    result = await choose("export")
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "history_exported"
    assert (config_dir / result["description_placeholders"]["file"]).is_file()

    result = await choose("old.csv")
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "history_confirm"
    assert "2 opladninger" in result["description_placeholders"]["result"] and engine.imported_history() == {}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "history_result" and len(engine.imported_history()) == 2
    result = await choose("old.csv")
    assert result["reason"] == "history_result"  # nothing to add: no question


@pytest.mark.parametrize("choice", ["export", "old.csv"])
async def test_in_configure_a_car_that_is_not_loaded_is_told_so(hass: HomeAssistant, config_dir: Path, loaded_entry, choice: str) -> None:
    await async_load_integrations(hass, {DOMAIN})  # (as Home Assistant does at the setup)
    _put(config_dir, _old_rows())
    result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "history"})
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"history": choice})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "history_failed"
    assert result["description_placeholders"]["error"] == f"{loaded_entry.title} is not ready yet. Try again when it has started" and not (config_dir / BACKUP_DIR).exists()


# --- the file that was checked is the one that is imported ---


async def test_the_service_refuses_a_file_that_changed_after_the_check(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _put(config_dir, _old_rows())
    checked = (await _import_service(hass, loaded_entry))["file_hash"]
    _put(config_dir, _old_rows().replace(";20;40", ";21;40"))
    with pytest.raises(ServiceValidationError) as error:
        await _import_service(hass, loaded_entry, dry_run=False, file_hash=checked)
    assert error.value.translation_key == "history_file_changed"
    assert not loaded_entry.runtime_data.engine.imported_history() and not (config_dir / BACKUP_DIR).exists()
    checked = (await _import_service(hass, loaded_entry, file_hash=checked))["file_hash"]  # (a check reads what is there)
    assert (await _import_service(hass, loaded_entry, dry_run=False, file_hash=checked.upper()))["added"] == 2


@pytest.mark.parametrize("file_hash", ["", " ", "abc", "g" * 64, "a" * 65, "a" * 64 + "\n"])
async def test_a_hash_that_is_none_is_refused(hass: HomeAssistant, config_dir: Path, loaded_entry, file_hash: str) -> None:
    _put(config_dir, _old_rows())
    with pytest.raises(vol.Invalid):
        await _import_service(hass, loaded_entry, dry_run=False, file_hash=file_hash)
    with pytest.raises(HomeAssistantError) as error:  # and not only by the service
        await history_transfer.async_import_history(hass, loaded_entry.runtime_data, "old.csv", False, file_hash)
    assert error.value.translation_key == "history_file_changed" and not loaded_entry.runtime_data.engine.imported_history()


async def test_configure_checks_a_changed_file_again(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _put(config_dir, _old_rows())
    engine, options = loaded_entry.runtime_data.engine, hass.config_entries.options
    result = await options.async_init(loaded_entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "history"})
    result = await options.async_configure(result["flow_id"], {"history": "old.csv"})
    changed = loaded_entry.runtime_data.t("ui.history_csv.changed")
    assert changed not in result["description_placeholders"]["result"]
    _put(config_dir, "\n".join(_old_rows().splitlines()[:2]))
    result = await options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "history_confirm" and engine.imported_history() == {}
    assert result["description_placeholders"]["result"].startswith(changed) and "20,0 kWh" in result["description_placeholders"]["result"]
    _put(config_dir, "start;kwh\nx;1\n")
    wrong = await options.async_configure(result["flow_id"], {})
    assert wrong["type"] is FlowResultType.ABORT and changed in wrong["description_placeholders"]["result"] and engine.imported_history() == {}


# --- what the check shows, and the currency ---


async def test_the_check_shows_the_period_and_the_sums(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    text = _old_rows()
    _put(config_dir, text + f"{text.splitlines()[1][:8]}10 20:00;;5;\n")
    result = await _import_service(hass, loaded_entry)
    month = text.splitlines()[1][:7]
    assert result["totals"] == {"from": f"{month}-05", "to": f"{month}-10", "kwh": 55.0, "cost": 100.0, "price": 2.0, "kwh_without_price": 5.0}
    message = _message(hass, "import")
    assert f"{month}-05" in message and f"{month}-10" in message and "55,0 kWh" in message and "100,00 kr + ? (2,00 kr/kWh)" in message
    t = loaded_entry.runtime_data.t
    assert t("ui.history_csv.totals.check") in message
    result = await _import_service(hass, loaded_entry, dry_run=False)
    assert "55,0 kWh" in result["text"] and t("ui.history_csv.totals.check") not in result["text"]
    _put(config_dir, "start;kwh\nx;1\n")
    assert (await _import_service(hass, loaded_entry))["totals"] is None


@pytest.mark.parametrize(("unit", "refused"), [
    ("kr/kWh", {"EUR", "€", "øre"}), ("kr./kWh", {"EUR", "€", "øre"}), ("DKK/kWh", {"SEK", "NOK", "ISK", "EUR", "€", "øre"}),
    ("SEK/kWh", {"DKK", "NOK", "ISK", "EUR", "€", "øre"}), ("EUR/kWh", {"kr", "DKK", "SEK", "NOK", "ISK", "øre"}), (None, {"øre"}),
])
async def test_the_currency_is_the_one_of_the_prices(hass: HomeAssistant, config_dir: Path, loaded_entry, unit: str | None, refused: set[str]) -> None:
    """Never Home Assistant's own setting (it is EUR by default). A bare "kr" does not say which krone."""
    hass.states.async_set(PRICE, "1.2", {**hass.states.get(PRICE).attributes, "unit_of_measurement": unit})
    names = ("kr", "DKK", "SEK", "NOK", "ISK", "EUR", "€", "øre")
    for ha_currency in ("EUR", "SEK"):
        hass.config.currency = ha_currency
        currency = history_transfer.price_currency(hass, loaded_entry.runtime_data)
        assert {name for name in names if not currency.accepts(name)} == refused, ha_currency
    for name in ("kr", "EUR"):
        _put(config_dir, _old_rows().replace("cost", f"Cost ({name})"))
        assert (await _import_service(hass, loaded_entry))["wrong"] == (name in refused), name


async def test_the_header_has_the_currency_of_the_prices(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _charge(loaded_entry)
    assert hass.config.currency == "EUR"
    for unit, expected in (("kr/kWh", " (kr)"), ("EUR/kWh", " (€)"), (None, "")):
        hass.states.async_set(PRICE, "1.2", {**hass.states.get(PRICE).attributes, "unit_of_measurement": unit})
        name, _rows_ = await history_transfer.async_export_history(hass, loaded_entry.runtime_data)
        columns = (config_dir / HISTORY_DIR / name).read_text(encoding="utf-8-sig").splitlines()[0].split(";")
        assert columns[10] == loaded_entry.runtime_data.t("ui.history_csv.columns.cost") + expected


# --- the import that can't be finished ---


def _stored(hass_storage: dict, entry) -> dict:
    return hass_storage[f"{DOMAIN}.{entry.entry_id}.analysis"]["data"]


def _fails_to_write_analysis(when=lambda: True):
    """Home Assistant's own Store logs a file it can't write and goes on."""
    real = Store._async_write_data

    async def write(self, data) -> None:
        if self.key.endswith(".analysis") and when():
            raise WriteError("No space left on device")
        await real(self, data)

    return patch.object(Store, "_async_write_data", write)


async def test_an_import_that_can_not_be_stored_is_told_and_taken_back(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    _charge(loaded_entry)
    _put(config_dir, _old_rows())
    coordinator, sensor = loaded_entry.runtime_data, f"sensor.{OBJECT_PREFIX}_charging_history"
    await coordinator.async_run_job("charging_history_combine_and_set")
    await coordinator.async_run_job("publish_economy")
    before = (hass.states.get(sensor).attributes["history"], deepcopy(hass_storage.get(f"{DOMAIN}.{loaded_entry.entry_id}.analysis")))
    months = deepcopy(coordinator.engine.economy_months)
    with _fails_to_write_analysis(), pytest.raises(ServiceValidationError) as error:
        await _import_service(hass, loaded_entry, dry_run=False)
    assert error.value.translation_key == "history_not_stored" and coordinator.engine.imported_history() == {}
    assert (hass.states.get(sensor).attributes["history"], hass_storage.get(f"{DOMAIN}.{loaded_entry.entry_id}.analysis")) == before
    assert coordinator.engine.economy_months == months and months
    assert f"{OBJECT_PREFIX}_history_import" not in hass.data.get("persistent_notification", {})
    assert (await _import_service(hass, loaded_entry, dry_run=False))["added"] == 2  # and it can be done again
    assert len(decode(_stored(hass_storage, loaded_entry))[DB_KEY]) == 2


async def test_a_file_that_was_not_written_right_is_put_back(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    """The file is read again after it was written, and the one from before is put back when the charges are not in it."""
    storage, key = loaded_entry.runtime_data.storage, f"{DOMAIN}.{loaded_entry.entry_id}.analysis"
    await storage.async_save("analysis", {"drives": [1]})
    real, writes = Store._async_write_data, []

    async def write(self, data) -> None:
        writes.append(data)
        await real(self, {**data, "data": {"drives": []}} if len(writes) == 1 else data)

    with patch.object(Store, "_async_write_data", write):
        assert await storage.async_save_checked("analysis", {"drives": [1], DB_KEY: {"x": 1}}, DB_KEY) is False
    assert hass_storage[key]["data"] == {"drives": [1]}
    assert await storage.async_save_checked("analysis", {"drives": [1], DB_KEY: {"x": 1}}, DB_KEY) is True


async def test_charges_that_are_stored_are_added_also_when_they_can_not_be_shown(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    _put(config_dir, _old_rows())
    coordinator = loaded_entry.runtime_data
    real = coordinator._async_publish

    async def publish(result, job_name) -> None:
        if job_name == "import_history_rows" and result.value and not result.value.get("dry_run"):
            raise RuntimeError("a sensor that can't be written")
        await real(result, job_name)

    with patch.object(coordinator, "_async_publish", publish):
        placed = await coordinator.async_import_history_rows((await hass.async_add_executor_job(
            history_transfer._read, str(config_dir / HISTORY_DIR), "old.csv", _limits(dt_util.now().replace(tzinfo=None)), None))[0].rows)
    assert placed["added"] == 2 and DB_KEY in _stored(hass_storage, loaded_entry)


def _block_worker(coordinator) -> threading.Event:
    """Keep the worker thread busy until the event is set."""
    release = threading.Event()
    coordinator._executor.submit(release.wait, 20)
    return release


async def _join(hass: HomeAssistant, coordinator) -> None:
    await hass.async_add_executor_job(coordinator._executor.shutdown, True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_reload_waits_for_the_import_that_is_going_on(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _put(config_dir, _old_rows())
    coordinator = loaded_entry.runtime_data
    release = _block_worker(coordinator)
    importing = hass.async_create_task(_import_service(hass, loaded_entry, dry_run=False))
    await asyncio.sleep(0.05)
    reloading = hass.async_create_task(hass.config_entries.async_reload(loaded_entry.entry_id))
    await asyncio.sleep(0.05)
    assert not reloading.done()
    release.set()
    assert (await importing)["added"] == 2 and await reloading
    await _join(hass, coordinator)
    assert loaded_entry.runtime_data is not coordinator and len(loaded_entry.runtime_data.engine.imported_history()) == 2
    history = hass.states.get(f"sensor.{OBJECT_PREFIX}_charging_history").attributes["history"]
    assert history.count("20:00**") == 2  # shown after the start, without waiting for a charge


@pytest.fixture
def short_limit():
    with patch("custom_components.cable_juice_planner.coordinator.history_import.HISTORY_UNLOAD_SECONDS", 0.2):
        yield


async def _hanging_import(hass: HomeAssistant, config_dir: Path, entry, phase: str) -> tuple[asyncio.Task, threading.Event]:
    """An import that waits for the worker thread, or whose own job hangs in it, until the event is set."""
    _put(config_dir, _old_rows())
    coordinator = entry.runtime_data
    if phase == "queued":
        release, hanging = _block_worker(coordinator), threading.Event()
        hanging.set()
    else:
        release, hanging, real = threading.Event(), threading.Event(), coordinator.engine.import_history_rows

        def hang(rows, dry_run=True):
            if not dry_run:
                hanging.set()
                release.wait(20)
            return real(rows, dry_run)

        coordinator.engine.import_history_rows = hang
    importing = hass.async_create_task(_import_service(hass, entry, dry_run=False))
    await asyncio.sleep(0.05)
    assert await asyncio.to_thread(hanging.wait, 5)
    return importing, release


@pytest.mark.parametrize("phase", ["queued", "adding"])
async def test_a_reload_does_not_wait_forever_for_a_job_that_hangs(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, short_limit, phase: str) -> None:
    coordinator = loaded_entry.runtime_data
    importing, release = await _hanging_import(hass, config_dir, loaded_entry, phase)
    try:
        async with asyncio.timeout(15):
            assert await hass.config_entries.async_reload(loaded_entry.entry_id)
        with pytest.raises(ServiceValidationError) as error:
            async with asyncio.timeout(2):
                await importing
        assert error.value.translation_key == "history_reloading"
    finally:
        release.set()
    await _join(hass, coordinator)
    # what the thread finished afterwards is in no database, and the new instance works
    assert loaded_entry.runtime_data is not coordinator and loaded_entry.runtime_data.engine.imported_history() == {}
    assert DB_KEY not in _stored(hass_storage, loaded_entry)
    assert (await _import_service(hass, loaded_entry, dry_run=False))["added"] == 2


async def test_an_import_cut_short_by_the_unload_takes_nothing_with_it(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    """The result of its job is thrown away, with the databases that could not be saved before: they are saved by the unload, without the
    imported charges."""
    _put(config_dir, _old_rows())
    coordinator = loaded_entry.runtime_data
    engine, real, save, written = coordinator.engine, coordinator.engine.import_history_rows, coordinator.storage.async_save, []

    def closed_meanwhile(rows, dry_run=True):
        result = real(rows, dry_run)
        if not dry_run:
            engine.analysis_db["planned_days"] = {"2026-07-05": 3.0}
            coordinator.history_closed = True
        return result

    async def full(name: str, encoded) -> None:
        if not coordinator.history_closed:
            raise OSError("the disk is full")
        written.append(name)
        await save(name, encoded)

    engine.import_history_rows = closed_meanwhile
    engine.save_again("runtime")
    with patch.object(coordinator.storage, "async_save", full):
        with pytest.raises(ServiceValidationError) as error:
            await _import_service(hass, loaded_entry, dry_run=False)
        assert error.value.translation_key == "history_reloading" and not written
        assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await _join(hass, coordinator)
    assert {"runtime", "analysis"} <= set(written)
    stored = _stored(hass_storage, loaded_entry)
    assert DB_KEY not in stored and stored["planned_days"] and loaded_entry.runtime_data.engine.imported_history() == {}


async def test_an_export_during_a_reload_that_did_not_wait_is_a_clear_error(hass: HomeAssistant, config_dir: Path, loaded_entry, short_limit) -> None:
    _charge(loaded_entry)
    coordinator = loaded_entry.runtime_data
    release = _block_worker(coordinator)
    exporting = hass.async_create_task(hass.services.async_call(DOMAIN, "export_history", {}, blocking=True))
    await asyncio.sleep(0.05)
    try:
        assert await hass.config_entries.async_reload(loaded_entry.entry_id)
        with pytest.raises(ServiceValidationError) as error:
            async with asyncio.timeout(2):
                await exporting
        assert error.value.translation_key == "history_reloading" and not (config_dir / HISTORY_DIR).exists()
        with pytest.raises(HomeAssistantError) as error:  # one that still holds the old instance
            await history_transfer.async_export_history(hass, coordinator)
        assert error.value.translation_key == "history_reloading"
    finally:
        release.set()
    await _join(hass, coordinator)


@pytest.mark.parametrize("name", ["export", "check"])
async def test_a_worker_that_is_closed_under_a_job_is_a_clear_error(hass: HomeAssistant, config_dir: Path, loaded_entry, name: str) -> None:
    """The unload closes the thread: the job that waits for it is cancelled, and the next one is refused with a RuntimeError."""
    _put(config_dir, _old_rows())
    coordinator = loaded_entry.runtime_data
    work = {"export": lambda: history_transfer._async_export(hass, coordinator), "check": lambda: history_transfer._async_import(hass, coordinator, "old.csv", True, None)}[name]
    release = _block_worker(coordinator)
    waiting = hass.async_create_task(work())
    await asyncio.sleep(0.2)
    coordinator.history_closed = True
    coordinator._executor.shutdown(wait=False, cancel_futures=True)
    release.set()
    with pytest.raises(HomeAssistantError) as error:
        await waiting
    assert error.value.translation_key == "history_reloading"

    coordinator._closing = True
    with patch.object(history_transfer, "_check_ready"), pytest.raises(HomeAssistantError) as error:  # (closed right after it was looked at)
        await work()
    assert error.value.translation_key == "history_reloading"


@pytest.mark.parametrize("ending", ["reload", "remove"])
async def test_a_file_that_is_being_written_is_waited_for(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, short_limit, ending: str) -> None:
    """The charges are stored, so the import is never told as one that was not made."""
    coordinator = loaded_entry.runtime_data
    _put(config_dir, _old_rows())
    real, writing, go_on = Store._async_write_data, asyncio.Event(), asyncio.Event()

    async def write(self, data) -> None:
        if self.key.endswith(".analysis"):
            writing.set()
            await go_on.wait()
        await real(self, data)

    with patch.object(Store, "_async_write_data", write):
        importing = hass.async_create_task(_import_service(hass, loaded_entry, dry_run=False))
        async with asyncio.timeout(5):
            await writing.wait()
        leaving = hass.async_create_task(getattr(hass.config_entries, f"async_{ending}")(loaded_entry.entry_id))
        await asyncio.sleep(0.6)
        try:
            assert not leaving.done()
        finally:
            go_on.set()
        assert (await importing)["added"] == 2
        await leaving
    await _join(hass, coordinator)
    if ending == "reload":
        assert len(loaded_entry.runtime_data.engine.imported_history()) == 2
    else:
        assert not [key for key in hass_storage if loaded_entry.entry_id in key and key.endswith(".analysis")]


async def test_a_removal_does_not_wait_forever_and_nothing_is_written_after_it(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, short_limit) -> None:
    coordinator = loaded_entry.runtime_data
    importing, release = await _hanging_import(hass, config_dir, loaded_entry, "adding")
    try:
        async with asyncio.timeout(15):
            await hass.config_entries.async_remove(loaded_entry.entry_id)
        with pytest.raises(ServiceValidationError):
            async with asyncio.timeout(2):
                await importing
    finally:
        release.set()
    await _join(hass, coordinator)
    assert not [key for key in hass_storage if loaded_entry.entry_id in key and key.endswith(".analysis")]


async def test_a_reload_while_an_import_is_taken_back_leaves_the_file_from_before(
        hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, short_limit) -> None:
    coordinator = loaded_entry.runtime_data
    _put(config_dir, _old_rows())
    release, hanging = threading.Event(), threading.Event()
    coordinator.engine.restore_imported_history = lambda before: (hanging.set(), release.wait(20))
    try:
        with _fails_to_write_analysis(lambda: not hanging.is_set()):
            importing = hass.async_create_task(_import_service(hass, loaded_entry, dry_run=False))
            assert await asyncio.to_thread(hanging.wait, 5)
            async with asyncio.timeout(15):
                assert await hass.config_entries.async_reload(loaded_entry.entry_id)
            with pytest.raises(ServiceValidationError) as error:
                await importing
        assert error.value.translation_key in ("history_reloading", "history_not_stored")
    finally:
        release.set()
    await _join(hass, coordinator)
    assert loaded_entry.runtime_data.engine.imported_history() == {} and DB_KEY not in _stored(hass_storage, loaded_entry)


async def test_a_backup_has_the_imported_charges_and_brings_them_back(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _charge(loaded_entry)
    _put(config_dir, _old_rows())
    await _import_service(hass, loaded_entry, dry_run=False)
    before = deepcopy(loaded_entry.runtime_data.engine.imported_history())
    name = await async_export(hass, loaded_entry, "export")
    backup = json.loads((config_dir / BACKUP_DIR / name).read_text(encoding="utf-8"))
    assert DB_KEY in backup["databases"]["analysis"] and DB_KEY not in json.dumps(backup["databases"]["charging_history"])
    first = next(path.name for path in (config_dir / BACKUP_DIR).iterdir() if "before_history_import" in path.name)
    for restored, expected in ((first, {}), (name, before)):  # the backup from before the import undoes it
        coordinator = loaded_entry.runtime_data
        await async_import(hass, loaded_entry, restored, False)
        await _join(hass, coordinator)
        assert loaded_entry.runtime_data is not coordinator and loaded_entry.runtime_data.engine.imported_history() == expected


async def test_the_backup_undoes_the_import_when_the_analysis_was_never_saved(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    await coordinator.storage._stores["analysis"].async_remove()
    _put(config_dir, _old_rows())
    result = await _import_service(hass, loaded_entry, dry_run=False)
    assert result["added"] == 2 == len(coordinator.engine.imported_history())
    await async_import(hass, loaded_entry, result["backup"].removeprefix(f"{BACKUP_DIR}/"), False)
    await _join(hass, coordinator)
    assert loaded_entry.runtime_data is not coordinator and loaded_entry.runtime_data.engine.imported_history() == {}


async def test_the_backup_has_the_analysis_of_the_engine_when_its_file_is_gone(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    """A file that became corrupt is moved away when it is read: the backup must not empty the data that is still in use."""
    coordinator = loaded_entry.runtime_data
    coordinator.engine.analysis_db["planned_days"]["2026-07-05"] = 3.0
    await coordinator.storage._stores["analysis"].async_remove()
    _put(config_dir, _old_rows())
    result = await _import_service(hass, loaded_entry, dry_run=False)
    await async_import(hass, loaded_entry, result["backup"].removeprefix(f"{BACKUP_DIR}/"), False)
    await _join(hass, coordinator)
    engine = loaded_entry.runtime_data.engine
    assert loaded_entry.runtime_data is not coordinator and engine.imported_history() == {}
    assert engine.analysis_db["planned_days"]["2026-07-05"] == 3.0


@pytest.mark.parametrize("reason", ["export", "before_import", "deleted"])
async def test_no_other_backup_makes_up_a_database_that_is_not_stored(hass: HomeAssistant, config_dir: Path, loaded_entry, reason: str) -> None:
    await loaded_entry.runtime_data.storage._stores["analysis"].async_remove()
    name = await async_export(hass, loaded_entry, reason)
    assert "analysis" not in json.loads((config_dir / BACKUP_DIR / name).read_text(encoding="utf-8"))["databases"]


async def test_the_debug_file_has_the_imported_charges(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    _put(config_dir, _old_rows())
    await _import_service(hass, loaded_entry, dry_run=False)
    data = await async_debug_data(hass, loaded_entry.runtime_data, dt_util.now())
    assert DB_KEY in json.dumps(jsonable(*data))


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_dry_run_has_one_name(language: str) -> None:
    texts = json.loads((ROOT / "custom_components" / DOMAIN / "translations" / f"{language}.json").read_text(encoding="utf-8"))
    service = texts["services"]["import_history"]
    name = service["fields"]["dry_run"]["name"].casefold()
    stem = {"pl": "prób", "uk": "пробн"}.get(language, name[:-2] if len(name) > 7 else name[:-1])  # (as the languages inflect it)
    assert stem in name
    for text in (service["description"], service["fields"]["file_hash"]["description"], texts["exceptions"]["history_file_changed"]["message"]):
        assert stem in text.casefold(), text


@pytest.mark.parametrize("file", ["strings.json", *(f"translations/{language}.json" for language in LANGUAGES)])
def test_every_error_has_a_text_home_assistant_can_show(file: str) -> None:
    """Home Assistant reads exceptions.<key>.message: a text in any other place is shown as the bare key."""
    folder = ROOT / "custom_components" / DOMAIN
    texts = json.loads((folder / file).read_text(encoding="utf-8"))["exceptions"]
    assert [key for key, value in texts.items() if not isinstance(value, dict) or not value.get("message")] == []
    used = set(re.findall(r'"(history_[a-z_]+)"', "".join(re.findall(r'_error\("history_[a-z_]+"', "".join((folder / path).read_text(encoding="utf-8") for path in ("management/history_transfer.py", "coordinator/history_import.py"))))))
    assert len(used) >= 9 and used <= texts.keys()
