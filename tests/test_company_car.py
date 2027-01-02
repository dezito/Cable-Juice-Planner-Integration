"""The monthly report of a company car whose charging at home is reimbursed (engine/history/company_car.py, management/company_car.py,
utils/company_car_csv.py): which kWh, which month, which rate, and the file."""
from __future__ import annotations

import csv
import datetime
import io
import json
import re
from copy import deepcopy
from pathlib import Path

import pytest
import voluptuous as vol
import yaml

from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.const import DOMAIN, LANGUAGES
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.history.company_car import CHARGES_KEY, RATES_KEY, booked_start, clean_rates, company_car_rate, month_before
from custom_components.cable_juice_planner.flow.schema import build_schema, normalize_input
from custom_components.cable_juice_planner.management.company_car import async_export_company_car, last_month, months_to_choose
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard
from custom_components.cable_juice_planner.management.history_transfer import HISTORY_DIR, list_history_files
from custom_components.cable_juice_planner.utils.codec import decode, encode
from custom_components.cable_juice_planner.utils.company_car_csv import number, rate_text, write_report
from custom_components.cable_juice_planner.utils.formatting import load_texts, translate

from .conftest import MOCK_OPTIONS, OBJECT_PREFIX, PREFIX, async_setup, async_unload_and_join, form_defaults, make_entry, set_source_states
from .dashboard_helpers import _own
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, TZ, snapshot
from .test_this_charge import DATA, House

NOW = datetime.datetime.combine(DAY, datetime.time(16, 20))  # 2026-10-22
RATE = {"company_car_rate": 2.5}


def _at(month: int, day: int, hour: int, minute: int = 0, year: int = 2026) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, minute)


def _entry(ended: str = "02:59", kwh: float = 8.0, cost: float = 14.4, **changes) -> dict:
    return {
        "ended": ended, "emoji": "2️⃣", "percentage": 12.0, "kWh": kwh, "kWh_from_public": 0.0, "kWh_from_grid": kwh, "kWh_from_local_energy": 0.0,
        "solar_kwh_of_local_energy": 0.0, "powerwall_kwh_of_local_energy": 0.0, "cost": cost, "public_cost": 0.0, "unit": 1.8, "charging_type": ["planned"], **changes,
    }


def _engine(entries: dict, options: dict | None = None, now: datetime.datetime = NOW, analysis: dict | None = None) -> CJPEngine:
    engine = CJPEngine(const.build_config({**OPTIONS, **(RATE if options is None else options)}), "cjp_test", TEXTS)
    databases = {"charging_history": deepcopy(entries), **({"analysis": analysis} if analysis else {})}
    started = engine.run_job(snapshot(now, **PLUGGED_IN), engine.startup, databases)
    assert started.error is None, started.error
    engine.charging_history_db = deepcopy(entries)
    return engine


def _run(engine: CJPEngine, name: str, *args, now: datetime.datetime = NOW):
    result = engine.run_job(snapshot(now, **PLUGGED_IN), getattr(engine, name), *args)
    assert result.error is None, result.error
    return result.value


def _report(engine: CJPEngine, month: str, rate: float | None = None, now: datetime.datetime = NOW) -> dict:
    return _run(engine, "company_car_report", month, rate, now=now)


def _times(report: dict) -> list[tuple]:
    return [(line["start"], line["end"], line["kwh"]) for line in report["lines"]]


# ---------------------------------------------------------------------- #
# The charges and the sums
# ---------------------------------------------------------------------- #


def test_the_report_has_the_charges_of_the_month_and_the_sums() -> None:
    engine = _engine({_at(10, 20, 2): _entry(), _at(10, 21, 1): _entry("01:59", 4.0, 12.0), _at(9, 30, 2): _entry(kwh=99.0)})
    report = _report(engine, "2026-10")
    assert _times(report) == [(_at(10, 20, 2), _at(10, 20, 2, 59), 8.0), (_at(10, 21, 1), _at(10, 21, 1, 59), 4.0)]
    assert {key: report[key] for key in ("kwh", "cost", "rate", "reimbursement", "difference", "kwh_without_price", "left_out", "unfinished", "several")} == {
        "kwh": 12.0, "cost": 26.4, "rate": 2.5, "reimbursement": 30.0, "difference": 3.6, "kwh_without_price": 0, "left_out": 0, "unfinished": True, "several": False,
    }
    assert [(line["reimbursement"], line["difference"]) for line in report["lines"]] == [(20.0, 5.6), (10.0, -2.0)]


def test_a_month_without_a_charge_is_zero() -> None:
    report = _report(_engine({}), "2026-10")
    assert report["lines"] == [] and report["kwh"] == 0 and report["cost"] == 0.0 and report["reimbursement"] == 0.0


def _booked_over_the_month_end(monkeypatch, again: tuple[int, int] | None, rate: float = 2.5) -> House:
    """A night's charge at the end of October as CJP books it: hour_end at minute 59, and a session that begins again at the next plan.
    again: the minute and second of that plan, None: on the hour."""
    house = House(monkeypatch)
    house.engine.config["ev_car"]["company_car_rate"] = rate
    begin, meter = _at(10, 31, 21, 30), 100.0
    house.job(house.engine.start_company_car, _at(10, 31, 20), meter)
    for hour, kwh in enumerate((5.0, 10.0, 10.0, 10.0)):  # 21:30 to 01:20, at 10 kW
        end = _at(10, 31, 21, 59) + datetime.timedelta(hours=hour)
        house.job(house.engine.charging_history, begin, meter, dict(DATA), "planned")
        house.job(house.engine.hour_end, end, meter + kwh)
        meter += kwh
        begin = end + datetime.timedelta(minutes=1) if again is None else end.replace(minute=again[0], second=again[1])
    house.job(house.engine.charging_history, begin, meter, dict(DATA), "planned")
    house.job(house.engine.stop_current_charging_session, _at(11, 1, 1, 20), meter + 3.0)
    return house


@pytest.mark.parametrize("again", [None, (59, 0), (59, 20), (59, 59)])
def test_a_charge_over_the_end_of_the_month_is_split_at_midnight(monkeypatch, again: tuple[int, int] | None) -> None:
    """Also when a plan runs between the end of the session at 23:59:00 and midnight: the session it starts is keyed 23:59 and has the
    whole first hour of the next month."""
    house = _booked_over_the_month_end(monkeypatch, again)
    october, november = (house.job(house.engine.company_car_report, _at(11, 1, 12), 138.0, month, status="awaiting_start").value for month in ("2026-10", "2026-11"))
    starts = sorted(house.engine.charging_history_db)
    assert sum(start >= _at(11, 1, 0) for start in starts) == (2 if again is None else 1), starts  # what is stored is not changed
    assert _times(october) == [(_at(10, 31, 21, 30), _at(10, 31, 23, 59), 25.0)] and not october["several"]
    assert _times(november) == [(_at(11, 1, 0), _at(11, 1, 1, 20), 13.0)] and not november["several"]
    assert october["cost"] == 50.0 and november["cost"] == 26.0


def test_the_first_hour_gets_the_rate_of_its_own_month(monkeypatch) -> None:
    house = _booked_over_the_month_end(monkeypatch, (59, 20))
    house.engine.config["ev_car"]["company_car_rate"] = 4.0
    house.job(house.engine.company_car_new_month, _at(11, 1, 5), 138.0, status="awaiting_start")
    attrs = house.engine.sensor_attrs["company_car_report"]
    assert attrs["last_month"]["reimbursement"] == 62.5 and attrs["this_month"]["reimbursement"] == 52.0


def test_the_split_is_kept_when_the_day_is_merged(monkeypatch) -> None:
    house = _booked_over_the_month_end(monkeypatch, (59, 20))
    later = _at(11, 20, 12)
    house.engine.charging_history_db.update({_at(11, day, 2): _entry() for day in range(10, 18)})
    reports = [_run(house.engine, "company_car_report", month, now=later) for month in ("2026-10", "2026-11")]
    _run(house.engine, "charging_history_combine_and_set", now=later)
    assert sorted(start for start in house.engine.charging_history_db if start < _at(11, 9, 0)) == [_at(10, 31, 21, 30), _at(11, 1, 0, 59) + datetime.timedelta(seconds=20)]
    assert [_run(house.engine, "company_car_report", month, now=later) for month in ("2026-10", "2026-11")] == reports


def test_a_day_merged_without_a_rate_is_in_the_month_it_started(monkeypatch) -> None:
    house = _booked_over_the_month_end(monkeypatch, (59, 20), rate=0.0)
    house.engine.charging_history_db.update({_at(11, day, 2): _entry() for day in range(10, 18)})
    _run(house.engine, "charging_history_combine_and_set", now=_at(11, 20, 12))
    report = _run(house.engine, "company_car_report", "2026-10", now=_at(11, 20, 12))
    assert _times(report) == [(_at(10, 31, 21, 30), _at(11, 1, 0, 59), 35.0)] and report["several"]  # (documented: docs/company-car.md)


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (_at(10, 31, 23, 59), _at(11, 1, 0, 59), _at(11, 1, 0)), (_at(10, 31, 23, 58), _at(11, 1, 0, 59), _at(10, 31, 23, 58)),
        (_at(10, 31, 23, 59), _at(10, 31, 23, 59), _at(10, 31, 23, 59)), (_at(10, 31, 23, 59), None, _at(10, 31, 23, 59)),
        (_at(3, 29, 1, 59), _at(3, 29, 3, 59), _at(3, 29, 3)),  # the clock is set forward: there is no 02:00
    ],
)
def test_when_an_entry_counts_from(start: datetime.datetime, end: datetime.datetime | None, expected: datetime.datetime) -> None:
    assert booked_start(start, end, TZ) == expected


@pytest.mark.parametrize(
    ("first", "second", "joined"),
    [
        # spring: 02:00 does not exist, 01:59 goes on at 03:00
        ((_at(3, 29, 1), "01:59"), (_at(3, 29, 3), "03:59"), True),
        # autumn: 02:59 (the second time) goes on at 03:00
        ((_at(10, 25, 2), "02:59"), (_at(10, 25, 3), "03:59"), True),
        # any other night: an hour without charging is a pause
        ((_at(3, 28, 1), "01:59"), (_at(3, 28, 3), "03:59"), False),
    ],
)
def test_a_charge_goes_on_over_the_change_of_the_clock(first: tuple, second: tuple, joined: bool) -> None:
    now = first[0] + datetime.timedelta(days=2)
    engine = _engine({first[0]: _entry(first[1], 11.0, 20.0), second[0]: _entry(second[1], 9.0, 10.0)}, now=now)
    report = _report(engine, f"{now:%Y-%m}", now=now)
    assert len(report["lines"]) == (1 if joined else 2) and report["kwh"] == 20.0 and report["cost"] == 30.0


def test_a_guest_public_charging_and_a_charge_going_on_are_not_in_it() -> None:
    engine = _engine({
        _at(10, 20, 2): _entry(guest=True),
        _at(10, 20, 10): _entry("10:40", 30.0, 120.0, kWh_from_public=30.0, public_cost=120.0, charging_type=["public_charging"]),
        _at(10, 21, 2): _entry(kwh=20.0, cost=70.0, kWh_from_public=12.0, public_cost=55.6, charging_type=["planned", "public_charging"]),
        _at(10, 22, 16): _entry(">"),
    })
    report = _report(engine, "2026-10")
    assert [(line["kwh"], line["cost"]) for line in report["lines"]] == [(8.0, 14.4)] and report["left_out"] == 0


def test_a_day_whose_public_part_is_not_known_is_left_out_and_told() -> None:
    engine = _engine({_at(10, 2, 2): _entry(kwh=40.0, charging_type=["planned", "public_charging"]), _at(10, 3, 2): _entry()})
    report = _report(engine, "2026-10")
    assert report["left_out"] == 1 and report["kwh"] == 8.0


def test_kwh_without_a_known_price_are_never_free() -> None:
    engine = _engine({
        _at(10, 19, 2): _entry(kWh_unpriced=3.0, cost=9.0),  # 5 kWh with a price
        _at(10, 20, 2): _entry(cost=0.0),  # from the grid at 0: no price was known
        _at(10, 21, 2): _entry(kWh_unpriced=8.0, cost=0.0),
    })
    report = _report(engine, "2026-10")
    assert [(line["cost"], line["unpriced"]) for line in report["lines"]] == [(9.0, 3.0), (None, 8.0), (None, 8.0)]
    assert report["kwh"] == 24.0 and report["kwh_without_price"] == 19.0 and report["cost"] == 9.0 and report["reimbursement"] == 60.0
    assert report["difference"] == 3.5  # 5 kWh x 2.5 - 9
    assert [line["difference"] for line in report["lines"]] == [3.5, None, None]


def test_without_any_price_the_cost_and_the_difference_are_not_known() -> None:
    report = _report(_engine({_at(10, 20, 2): _entry(cost=0.0)}), "2026-10")
    assert report["cost"] is None and report["difference"] is None and report["reimbursement"] == 20.0


def test_free_solar_and_a_negative_price_are_known_prices() -> None:
    engine = _engine({_at(10, 20, 12): _entry("12:59", cost=0.0, kWh_from_grid=0.0, kWh_from_local_energy=8.0), _at(10, 21, 2): _entry(cost=-1.0)})
    report = _report(engine, "2026-10")
    assert report["cost"] == -1.0 and report["kwh_without_price"] == 0 and report["difference"] == 41.0


def test_imported_charges_are_in_their_month() -> None:
    start = _at(7, 31, 20)
    imported = {start: {**_entry(), "end": _at(8, 1, 2), "kWh": 20.0, "cost": 40.0}}
    engine = _engine({_at(10, 20, 2): _entry()})
    engine.analysis_db["imported_history"] = imported
    report = _report(engine, "2026-07", 2.0)
    assert _times(report) == [(start, _at(8, 1, 2), 20.0)] and report["reimbursement"] == 40.0
    assert _report(engine, "2026-08")["lines"] == []


def test_the_totals_are_the_sums_of_the_lines() -> None:
    """Three times 1.111 kWh x 2.345 is 7.816 from the sum, and 3 x 2.605 = 7.815 from the lines: the file must add up."""
    engine = _engine({_at(10, day, 2): _entry(kwh=1.111, cost=1.234) for day in (18, 19, 20)}, options={"company_car_rate": 2.345})
    report = _report(engine, "2026-10")
    assert round(report["kwh"] * 2.345, 3) == 7.816 and report["reimbursement"] == 7.815 and report["difference"] == 4.113
    rows = _csv(report, "en")
    columns = [[float(row[column]) for row in rows[1:5]] for column in (3, 5, 7, 8)]
    assert all(round(sum(lines), 3) == total for *lines, total in columns), columns
    _run(engine, "publish_company_car")
    shown = engine.sensor_attrs["company_car_report"]["this_month"]
    assert engine.sensor_states["company_car_report"] == 7.815 and all(shown[key] == report[key] for key in shown)


# ---------------------------------------------------------------------- #
# Merged days keep the charges
# ---------------------------------------------------------------------- #


def _two_in_a_day() -> dict:
    """Two charges on an old day, and enough newer entries that the day is merged."""
    old = {_at(10, 5, 1): _entry("01:59", 11.0, 11.0), _at(10, 5, 2): _entry("02:40", 7.0, 10.0), _at(10, 5, 13): _entry("13:59", 4.0, 12.0)}
    return {**old, **{_at(10, day, 2): _entry() for day in range(14, 22)}}


def test_a_merged_day_keeps_its_charges() -> None:
    engine = _engine(_two_in_a_day())
    before = _report(engine, "2026-10")
    _run(engine, "charging_history_combine_and_set")
    [(start, entry)] = [(at, data) for at, data in engine.charging_history_db.items() if at.day == 5]
    assert start == _at(10, 5, 1) and entry["kWh"] == 22.0 and len(entry[CHARGES_KEY]) == 2
    expected = [(_at(10, 5, 1), _at(10, 5, 2, 40), 18.0), (_at(10, 5, 13), _at(10, 5, 13, 59), 4.0)]
    after = _report(engine, "2026-10")
    assert _times(after)[:2] == expected == _times(before)[:2] and not after["several"]
    for _ in range(2):  # and again when it is merged once more, and after a restart
        _run(engine, "charging_history_combine_and_set")
        engine.charging_history_db = decode(json.loads(json.dumps(encode(engine.charging_history_db))))
    assert _report(engine, "2026-10") == after


def test_a_merged_day_that_was_corrected_shows_the_day() -> None:
    engine = _engine(_two_in_a_day())
    _run(engine, "charging_history_combine_and_set")
    engine.charging_history_db[_at(10, 5, 1)].update(kWh=12.0, cost=18.0)
    report = _report(engine, "2026-10")
    assert _times(report)[0] == (_at(10, 5, 1), _at(10, 5, 13, 59), 12.0) and report["several"]


CHARGE = {"start": _at(10, 5, 1), "end": _at(10, 5, 2), "kwh": 22.0, "cost": 33.0, "unpriced": 0.0}
BROKEN = [
    "x", [], [1], [{"start": "x"}], [{**CHARGE, "kwh": float("nan")}], *([{key: value for key, value in CHARGE.items() if key != missing}] for missing in CHARGE),
    [{**CHARGE, "start": CHARGE["start"].replace(tzinfo=TZ)}], [{**CHARGE, "end": CHARGE["end"].replace(tzinfo=TZ)}],
]


@pytest.mark.parametrize("broken", BROKEN)
def test_kept_charges_that_are_broken_are_not_used(broken) -> None:
    engine = _engine(_two_in_a_day())
    _run(engine, "charging_history_combine_and_set")
    engine.charging_history_db[_at(10, 5, 1)][CHARGES_KEY] = broken
    report = _report(engine, "2026-10")
    assert report["lines"][0]["kwh"] == 22.0 and report["several"]


@pytest.mark.parametrize("broken", BROKEN)
def test_broken_charges_never_stop_the_history(broken) -> None:
    """One more entry of the day is merged into the day that has them."""
    engine = _engine(_two_in_a_day())
    _run(engine, "charging_history_combine_and_set")
    engine.charging_history_db[_at(10, 5, 1)][CHARGES_KEY] = broken
    engine.charging_history_db[_at(10, 5, 20)] = _entry("20:59", 3.0, 3.0)
    _run(engine, "charging_history_combine_and_set")
    entry = engine.charging_history_db[_at(10, 5, 1)]
    assert entry["kWh"] == 25.0 and _at(10, 5, 20) not in engine.charging_history_db
    assert sum(charge["kwh"] for charge in entry[CHARGES_KEY]) == 25.0


def test_a_failure_costs_the_charges_and_not_the_history(monkeypatch, caplog) -> None:
    engine, plain = _engine(_two_in_a_day()), _engine(_two_in_a_day(), options={})

    def fail(*_args) -> None:
        raise TypeError("broken")

    monkeypatch.setattr(engine, "_joined", fail)
    for each in (engine, plain):
        _run(each, "charging_history_combine_and_set")
    assert engine.charging_history_db == plain.charging_history_db and len(engine.charging_history_db) == 9
    assert "not kept for the company car report" in caplog.text


def test_a_day_merged_without_a_rate_is_told() -> None:
    engine = _engine(_two_in_a_day(), options={})
    _run(engine, "charging_history_combine_and_set")
    assert not any(CHARGES_KEY in entry for entry in engine.charging_history_db.values())
    engine.config["ev_car"]["company_car_rate"] = 2.5
    report = _report(engine, "2026-10")
    assert report["several"] and report["lines"][0]["kwh"] == 22.0


# ---------------------------------------------------------------------- #
# The rate of a month
# ---------------------------------------------------------------------- #


def test_off_nothing_is_stored_or_shown() -> None:
    engine = _engine(_two_in_a_day(), options={})
    _run(engine, "charging_history_combine_and_set")
    _run(engine, "cron")
    assert RATES_KEY not in engine.analysis_db and "company_car_report" not in engine.sensor_states and "company_car_report" not in engine.sensor_attrs
    assert const.default_options()["company_car_rate"] == 0.0


@pytest.mark.parametrize("rate", [None, "", "2", 0, -1.0, float("nan"), float("inf"), True])
def test_a_rate_that_is_none_is_off(rate) -> None:
    assert company_car_rate({"ev_car": {"company_car_rate": rate}}) == 0.0


def test_the_sensor_has_this_month_and_the_one_before() -> None:
    engine = _engine({_at(10, 20, 2): _entry(), _at(9, 20, 2): _entry(kwh=10.0)}, analysis={"drives": [], RATES_KEY: {"2026-09": 2.0}})
    _run(engine, "publish_company_car")
    assert engine.sensor_states["company_car_report"] == 20.0
    attrs = engine.sensor_attrs["company_car_report"]
    assert attrs["this_month"]["month"] == "2026-10" and attrs["this_month"]["rate"] == 2.5
    assert attrs["last_month"]["month"] == "2026-09" and attrs["last_month"]["rate"] == 2.0 and attrs["last_month"]["reimbursement"] == 20.0


def test_a_changed_rate_never_changes_a_month_that_is_over() -> None:
    entries = {_at(9, 20, 2): _entry(), _at(10, 20, 2): _entry()}
    engine = _engine(entries, now=_at(9, 30, 12))
    assert engine.analysis_db[RATES_KEY] == {"2026-09": 2.5}
    stored = decode(json.loads(json.dumps(encode(engine.analysis_db))))
    later = _engine(entries, options={"company_car_rate": 4.0}, analysis=stored)
    assert later.analysis_db[RATES_KEY] == {"2026-09": 2.5, "2026-10": 4.0}
    assert _report(later, "2026-09")["reimbursement"] == 20.0 and _report(later, "2026-10")["reimbursement"] == 32.0
    off = _engine(entries, options={}, analysis=deepcopy(later.analysis_db))  # turned off: this month has none, the one before keeps its own
    assert off.analysis_db[RATES_KEY] == {"2026-09": 2.5}


def test_a_month_without_a_known_rate_is_not_guessed() -> None:
    engine = _engine({_at(9, 20, 2): _entry()})
    report = _report(engine, "2026-09")
    assert report["rate"] is None and report["reimbursement"] is None and report["difference"] is None and report["kwh"] == 8.0 and report["cost"] == 14.4


def test_a_rate_given_for_a_month_that_is_over_is_kept() -> None:
    engine = _engine({_at(9, 20, 2): _entry()})
    assert _report(engine, "2026-09", 3.0)["reimbursement"] == 24.0
    assert _report(engine, "2026-09")["reimbursement"] == 24.0 and engine.analysis_db[RATES_KEY] == {"2026-09": 3.0, "2026-10": 2.5}
    assert engine.sensor_attrs["company_car_report"]["last_month"]["reimbursement"] == 24.0


def test_a_month_without_a_charge_keeps_no_given_rate() -> None:
    engine = _engine({_at(9, 20, 2): _entry()})
    assert _report(engine, "2026-08", 3.0)["lines"] == [] and "2026-08" not in engine.analysis_db[RATES_KEY]


@pytest.mark.parametrize(("month", "rate"), [("2026-10", 3.0), ("2026-11", 3.0), ("2026-09", 0.0), ("2026-09", -1.0), ("2026-09", float("nan"))])
def test_a_wrong_rate_is_refused(month: str, rate: float) -> None:
    engine = _engine({_at(9, 20, 2): _entry()})
    before = dict(engine.analysis_db[RATES_KEY])
    result = engine.run_job(snapshot(NOW, **PLUGGED_IN), engine.company_car_report, month, rate)
    assert result.error is not None and engine.analysis_db[RATES_KEY] == before


def test_a_new_month_begins_with_the_rate_of_now() -> None:
    engine = _engine({_at(10, 20, 2): _entry()})
    november = _at(11, 1, 0, 0)
    _run(engine, "company_car_new_month", now=november)
    assert engine.analysis_db[RATES_KEY] == {"2026-10": 2.5, "2026-11": 2.5} and engine.sensor_states["company_car_report"] == 0.0
    assert engine.sensor_attrs["company_car_report"]["last_month"]["month"] == "2026-10"


def test_stored_rates_that_are_broken_are_dropped() -> None:
    assert clean_rates({"2026-09": 2, "2026-13": 1.0, "x": 1.0, 5: 1.0, "2026-08": "2", "2026-07": -1.0, "2026-06": float("nan"), "2026-05": True}) == {"2026-09": 2.0}
    assert clean_rates("x") == {} and clean_rates(None) == {}


def test_the_month_before() -> None:
    assert month_before("2026-01") == "2025-12" and month_before("2026-11") == "2026-10"


# ---------------------------------------------------------------------- #
# The file
# ---------------------------------------------------------------------- #


def _t(language: str):
    texts = load_texts(language)
    return lambda key, default=None, **fmt: translate(texts, key, default, **fmt)


def _csv(report: dict, language: str = "da", car: str = "Tesla", currency: str = "kr") -> list[list[str]]:
    content = write_report(report, car, language, _t(language), TZ, currency)
    assert content.startswith(b"\xef\xbb\xbf") and b"\r\n" in content
    return list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), delimiter="," if language.startswith("en") else ";"))


def test_the_file_is_written_as_the_language_writes_numbers() -> None:
    report = _report(_engine({_at(10, 20, 2): _entry(), _at(10, 21, 2): _entry(cost=0.0)}), "2026-10")
    danish, english = _csv(report), _csv(report, "en", currency="")
    assert danish[1] == ["2026-10-20 02:00", "UTC+02:00", "2026-10-20 02:59", "8,000", "0,000", "14,400", "2,50", "20,000", "5,600"]
    assert danish[2][5:] == ["", "2,50", "20,000", ""]  # not known is empty, never 0
    assert danish[3][3:] == ["16,000", "8,000", "14,400", "2,50", "40,000", "5,600"]
    assert english[1][3:] == ["8.000", "0.000", "14.400", "2.50", "20.000", "5.600"]
    assert danish[0][5:] == ["Omkostning (kr)", "Godtgørelse pr. kWh (kr/kWh)", "Godtgørelse (kr)", "Forskel (kr)"] and english[0][5] == "Cost"
    text = "\n".join(row[0] for row in danish[5:])
    for part in ("Måned", "8,000 kWh har ingen kendt pris", "ladetabet", "over midnat", "ikke slut"):
        assert part in text, part


def test_a_name_is_never_a_formula() -> None:
    report = _report(_engine({_at(10, 20, 2): _entry()}), "2026-10")
    [row] = [row for row in _csv(report, car='=HYPERLINK("x")') if row and row[0] == "Bil"]
    assert row[1][0] not in "=+-@" and "HYPERLINK" in row[1]


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_language_has_the_report(language: str) -> None:
    report = _report(_engine({_at(9, 20, 2): _entry(kWh_unpriced=1.0), _at(9, 2, 2): _entry(charging_type=["planned", "public_charging"])}), "2026-09")
    rows = _csv(report, language)
    assert len(rows[0]) == 9 and not any("ui." in cell or "{" in cell for row in rows for cell in row)
    assert sum(len(row) == 1 for row in rows) == 6  # no rate, no price, left out, and the three explanations


def test_numbers() -> None:
    assert number(None, ",") == "" and number(-0.0001, ".") == "0.000" and number(-1.5, ",", 2) == "-1,50"
    assert rate_text(None, ",") == "" and rate_text(2.0, ",") == "2,00" and rate_text(2.125, ".") == "2.125" and rate_text(150.0, ".") == "150.00"


# ---------------------------------------------------------------------- #
# In Home Assistant
# ---------------------------------------------------------------------- #

BUTTON, SENSOR = f"button.{OBJECT_PREFIX}_export_company_car_report", f"sensor.{OBJECT_PREFIX}_company_car_report"


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    return tmp_path


@pytest.fixture
async def company_car(hass: HomeAssistant, config_dir: Path):
    set_source_states(hass)
    entry = make_entry(options={**MOCK_OPTIONS, **RATE})
    await async_setup(hass, entry)
    yield entry
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_unload_and_join(hass, entry)


def _charge(entry, month: str | None = None, **changes) -> None:
    start = datetime.datetime.strptime(f"{month or last_month()}-10 02:00", "%Y-%m-%d %H:%M")
    entry.runtime_data.engine.charging_history_db[start] = _entry(**changes)


async def _service(hass: HomeAssistant, entry, context: Context | None = None, **data) -> dict:
    return await hass.services.async_call(
        DOMAIN, "export_company_car_report", {"config_entry_id": entry.entry_id, **data}, blocking=True, return_response=True, context=context
    )


def _message(hass: HomeAssistant) -> str:
    return hass.data["persistent_notification"][f"{OBJECT_PREFIX}_company_car_export"]["message"]


async def test_without_a_rate_there_is_no_button_or_sensor(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    assert hass.states.get(BUTTON) is None and hass.states.get(SENSOR) is None
    _charge(loaded_entry)
    with pytest.raises(ServiceValidationError) as raised:
        await _service(hass, loaded_entry)
    assert raised.value.translation_key == "company_car_off"
    menu = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    assert "company_car" not in menu["menu_options"]
    assert not (config_dir / HISTORY_DIR).exists()


async def test_the_action_writes_last_month(hass: HomeAssistant, config_dir: Path, company_car) -> None:
    _charge(company_car)
    response = await _service(hass, company_car, rate=3.0)
    assert re.fullmatch(rf"{HISTORY_DIR}/{OBJECT_PREFIX}_company_car_{last_month()}_\d{{8}}_\d{{6}}\.csv", response["file"])
    assert response["month"] == last_month() and response["kwh"] == 8.0 and response["reimbursement"] == 24.0 and response["rows"] == 1
    assert (config_dir / response["file"]).read_bytes().startswith(b"\xef\xbb\xbf")
    assert response["file"] in _message(hass) and "href" not in _message(hass)  # nobody pressed: no link that opens the file
    assert list_history_files(str(config_dir / HISTORY_DIR)) == []  # not a file the import can read
    assert (await _service(hass, company_car))["reimbursement"] == 24.0  # the rate is kept


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"month": "2026-13"}, "company_car_month"), ({"month": "../x"}, "company_car_month"), ({"month": "9999-01"}, "company_car_month"),
        ({"rate": 0.0}, "company_car_rate"), ({"rate": float("nan")}, "company_car_rate"), ({"month": "now", "rate": 2.0}, "company_car_rate"),
        ({"month": "2001-01"}, "company_car_empty"),
    ],
)
async def test_what_can_not_be_reported_is_told_and_writes_nothing(hass: HomeAssistant, config_dir: Path, company_car, data: dict, key: str) -> None:
    _charge(company_car)
    if data.get("month") == "now":
        data = {**data, "month": months_to_choose()[0]}
    with pytest.raises(ServiceValidationError) as raised:
        await _service(hass, company_car, **data)
    assert raised.value.translation_key == key and not (config_dir / HISTORY_DIR).exists()


async def test_the_car_must_be_given(hass: HomeAssistant, config_dir: Path, company_car) -> None:
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "export_company_car_report", {}, blocking=True)


async def test_a_file_that_can_not_be_written_is_told(hass: HomeAssistant, config_dir: Path, company_car) -> None:
    _charge(company_car)
    (config_dir / HISTORY_DIR).write_text("in the way", encoding="utf-8")
    with pytest.raises(HomeAssistantError) as raised:
        await async_export_company_car(hass, company_car.runtime_data)
    assert raised.value.translation_key == "history_write_failed"


async def test_the_five_newest_reports_of_a_month_are_kept(hass: HomeAssistant, config_dir: Path, company_car) -> None:
    _charge(company_car)
    folder = config_dir / HISTORY_DIR
    folder.mkdir()
    other = [f"{OBJECT_PREFIX}_history_20200101_000000.csv", f"{OBJECT_PREFIX}_company_car_2020-01_20200101_000000.csv", "own.csv"]
    for name in (*other, *(f"{OBJECT_PREFIX}_company_car_{last_month()}_2020010{day}_000000.csv" for day in range(1, 8))):
        (folder / name).write_text("x", encoding="utf-8")
    await async_export_company_car(hass, company_car.runtime_data)
    names = {path.name for path in folder.iterdir()}
    assert names >= set(other) and len(names - set(other)) == 5


async def test_the_button_and_the_action_need_an_administrator(hass: HomeAssistant, config_dir: Path, company_car, hass_admin_user) -> None:
    _charge(company_car)
    user = await hass.auth.async_create_user("Test user", group_ids=["system-users"])
    with pytest.raises(Unauthorized):
        await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True, context=Context(user_id=user.id))
    with pytest.raises(Unauthorized):
        await _service(hass, company_car, Context(user_id=user.id))
    assert not (config_dir / HISTORY_DIR).exists()
    await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True, context=Context(user_id=hass_admin_user.id))
    assert len(list((config_dir / HISTORY_DIR).iterdir())) == 1


async def test_configure_makes_the_report_of_a_chosen_month(hass: HomeAssistant, config_dir: Path, company_car) -> None:
    month = months_to_choose()[2]
    _charge(company_car, month)
    menu = await hass.config_entries.options.async_init(company_car.entry_id)
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "company_car"})
    assert form["type"] is FlowResultType.FORM and form_defaults(form)["month"] == last_month()
    done = await hass.config_entries.options.async_configure(form["flow_id"], {"month": month, "rate": 2.0})
    assert done["type"] is FlowResultType.ABORT and done["reason"] == "history_exported"
    assert done["description_placeholders"]["rows"] == "1" and month in done["description_placeholders"]["file"] and month in _message(hass)
    assert company_car.runtime_data.engine.analysis_db[RATES_KEY][month] == 2.0
    menu = await hass.config_entries.options.async_init(company_car.entry_id)
    form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "company_car"})
    failed = await hass.config_entries.options.async_configure(form["flow_id"], {"month": months_to_choose()[3]})
    assert failed["reason"] == "history_failed"


async def test_turned_off_the_entities_are_removed_and_the_months_keep_their_rate(hass: HomeAssistant, config_dir: Path, company_car) -> None:
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get(BUTTON) and ent_reg.async_get(SENSOR)
    _charge(company_car)
    await _service(hass, company_car, rate=3.0)
    hass.config_entries.async_update_entry(company_car, options={**company_car.options, "company_car_rate": 0.0})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ent_reg.async_get(BUTTON) is None and ent_reg.async_get(SENSOR) is None
    assert company_car.runtime_data.engine.analysis_db[RATES_KEY] == {last_month(): 3.0}
    # off: nothing is written without a rate, also for a month that has one; with a rate given the last month can still be made
    _charge(company_car)
    before = set((config_dir / HISTORY_DIR).iterdir())
    with pytest.raises(ServiceValidationError) as raised:
        await _service(hass, company_car)
    assert raised.value.translation_key == "company_car_off" and set((config_dir / HISTORY_DIR).iterdir()) == before
    response = await _service(hass, company_car, rate=3.5)
    assert response["reimbursement"] == 28.0 and (config_dir / response["file"]).is_file()
    assert company_car.runtime_data.engine.analysis_db[RATES_KEY] == {last_month(): 3.5} and hass.states.get(SENSOR) is None


def test_an_empty_field_is_off() -> None:
    [marker] = [key for key in build_schema(["company_car_rate"], const.default_options()).schema if key == "company_car_rate"]
    assert isinstance(marker, vol.Optional) and marker.description["suggested_value"] is None
    assert normalize_input(["company_car_rate"], {}) == {"company_car_rate": 0.0}
    assert normalize_input(["company_car_rate"], {"company_car_rate": 2.345}) == {"company_car_rate": 2.345}


@pytest.mark.parametrize("language", LANGUAGES)
async def test_the_dashboard_has_both_months(hass: HomeAssistant, language: str) -> None:
    config = const.build_config({**OPTIONS, **RATE, "language": language})
    texts = load_texts(language)
    existing = _own(PREFIX) | {"sensor.ev_battery_level"}
    content = render_dashboard(config, PREFIX, "entry1", existing | {SENSOR, BUTTON})
    without = render_dashboard(const.build_config({**OPTIONS, "language": language}), PREFIX, "entry1", existing | {SENSOR, BUTTON})  # (not removed from the registry yet)
    assert texts["dashboard.company_car_title"] in content and texts["dashboard.company_car_title"] not in without and BUTTON in content and BUTTON not in without
    [card] = [
        card for view in yaml.safe_load(content)["views"] for section in view.get("sections", []) for card in section["cards"]
        if "company_car_report" in str(card.get("content"))
    ]
    engine = _engine({_at(10, 20, 2): _entry(), _at(9, 20, 2): _entry(kWh_unpriced=2.0), _at(9, 2, 2): _entry(charging_type=["planned", "public_charging"])})
    _run(engine, "publish_company_car")
    hass.states.async_set(SENSOR, "20", engine.sensor_attrs["company_car_report"])
    text = Template(card["content"], hass).async_render(parse_result=False)
    lines = text.strip().split("\n")
    table = [line for line in lines if line.startswith("|")]
    assert table[0] == "| | 2026-10 | 2026-09 |" and len(table) == 8 and all(line.count("|") == 4 for line in table)
    assert lines.index(table[-1]) - lines.index(table[0]) == 7, text  # one table, no empty line in it
    assert "20.00" in text and "–" in text and "@@" not in text and texts["dashboard.company_car_left_out"] in text
    hass.states.async_remove(SENSOR)
    assert Template(card["content"], hass).async_render(parse_result=False).strip() == ""
