"""The charging history as CSV (utils/history_csv.py): how it is written, and what the import makes of a file."""
from __future__ import annotations

import csv
import datetime
import io
import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from custom_components.cable_juice_planner.const import CHARGING_TYPES, LANGUAGES
from custom_components.cable_juice_planner.utils.formatting import load_texts, translate
from custom_components.cable_juice_planner.utils.history_csv import (
    COLUMNS,
    Currency,
    Limits,
    Parsed,
    _fold,
    end_time,
    entry_values,
    header,
    parse_csv,
    safe_text,
    words,
    write_csv,
)

ROOT = Path(__file__).parent.parent
TEXTS = ROOT / "custom_components" / "cable_juice_planner" / "texts"
TZ = ZoneInfo("Europe/Copenhagen")
NOW = datetime.datetime(2026, 12, 1, 12, 0)
WORDS = words(json.loads((TEXTS / f"{language}.json").read_text(encoding="utf-8")) for language in LANGUAGES)


KRONER = Currency("kr", lambda given: given.casefold().rstrip(".") in ("kr", "dkk"))


def _t(language: str = "en"):
    texts = load_texts(language, "DKK", "km")
    return lambda key, default=None, **fmt: translate(texts, key, default, **fmt)


def _entry(**changes) -> dict:
    return {
        "ended": "05:30", "emoji": "⚡ ☀️", "percentage": 20.5, "kWh": 15.25, "kWh_from_public": 0.0, "kWh_from_grid": 10.25,
        "kWh_from_local_energy": 5.0, "solar_kwh_of_local_energy": 5.0, "powerwall_kwh_of_local_energy": 0.0, "cost": 22.875,
        "public_cost": 0.0, "unit": 1.5, "odometer": 12345, "start_charger_meter": 100.0, "end_charger_meter": 115.25,
        "charging_type": ["planned"], **changes,
    }


def _imported() -> dict:
    """An imported charge of which only the start and the energy are known."""
    [row] = _parse("start;kwh\n2026-03-02 14:05;3\n").rows
    return row.entry


START = datetime.datetime(2026, 11, 3, 2, 0, 7)


def _table(history: dict, language: str = "en") -> tuple[list[str], list[dict[str, str]]]:
    content, _count = write_csv(sorted(history.items()), language, _t(language), TZ, "kr")
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), delimiter="," if language in ("en", "en-GB") else ";"))
    return rows[0], [dict(zip(COLUMNS, row, strict=True)) for row in rows[1:]]


def _parse(text: str | bytes, **limits) -> Parsed:
    content = text if isinstance(text, bytes) else text.encode("utf-8")
    return parse_csv(content, WORDS, Limits(**{"now": NOW, "tz": TZ, "battery_kwh": 75.0, "distance_unit": "km", "currency": KRONER, **limits}))


def _problem(text: str | bytes, **limits) -> tuple[int, str, str]:
    parsed = _parse(text, **limits)
    assert len(parsed.problems) == 1 and not parsed.rows, parsed
    return parsed.problems[0].line, parsed.problems[0].column, parsed.problems[0].text


# ---------------------------------------------------------------------- #
# Export
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_format_follows_the_language(language: str) -> None:
    content, count = write_csv([(START, _entry())], language, _t(language), TZ, "kr")
    assert count == 1
    assert content.startswith(b"\xef\xbb\xbf") and content.count(b"\xef\xbb\xbf") == 1
    text = content.decode("utf-8-sig")
    assert text.count("\r\n") == text.count("\n") == 2 and text.endswith("\r\n")
    separator, decimal = (",", ".") if language in ("en", "en-GB") else (";", ",")
    names, values = (line.split(separator) for line in text.splitlines())
    assert len(names) == len(values) == len(COLUMNS) and len(set(names)) == len(names)
    row = dict(zip(COLUMNS, values, strict=True))
    assert row["start"] == "2026-11-03 02:00" and row["utc_offset"] == "UTC+01:00" and row["end"] == "2026-11-03 05:30"
    assert row["kwh"] == f"15{decimal}250" and row["price"] == f"1{decimal}500" and row["battery_percent"] == f"20{decimal}5"
    assert row["odometer"] == "12345" and row["guest"] == _t(language)("ui.history_csv.no")


def test_the_units_are_in_the_header_and_not_in_the_numbers() -> None:
    names = dict(zip(COLUMNS, header(_t(), "kr"), strict=True))
    assert names["kwh"] == "Energy (kWh)" and names["cost"] == "Cost (kr)" and names["price"] == "Price per kWh (kr/kWh)"
    assert names["odometer"] == "Odometer (km)" and names["battery_percent"] == "Battery level added (%)"
    names = dict(zip(COLUMNS, header(_t(), ""), strict=True))  # the price sensors do not say it: none is guessed
    assert (names["cost"], names["price"], names["public_cost"]) == ("Cost", "Price per kWh", "Cost of public charging")


def test_unknown_is_empty_and_zero_is_zero() -> None:
    _names, [free, unpriced, partly, old, imported] = _table({
        START: _entry(cost=0.0, unit=0.0),
        START + datetime.timedelta(days=1): _entry(cost=0.0, unit=0.0, kWh_unpriced=15.25),
        START + datetime.timedelta(days=2): _entry(cost=10.0, unit=1.0, kWh_unpriced=5.25),
        START + datetime.timedelta(days=3): {"ended": "03:00", "emoji": "", "kWh": 3.0, "cost": float("nan"), "unit": float("inf"), "percentage": None},
        START + datetime.timedelta(days=4): {**_imported(), "end": None},
    })
    assert (free["cost"], free["price"], free["unpriced_kwh"]) == ("0.000", "0.000", "")
    assert (unpriced["cost"], unpriced["price"], unpriced["unpriced_kwh"]) == ("", "", "15.250")
    assert (partly["cost"], partly["price"], partly["unpriced_kwh"]) == ("10.000", "1.000", "5.250")
    assert {key: value for key, value in old.items() if value} == {
        "start": "2026-11-06 02:00", "utc_offset": "UTC+01:00", "end": "2026-11-06 03:00", "kwh": "3.000", "guest": "No",
    }
    assert {key: value for key, value in imported.items() if value} == {
        "start": "2026-11-07 02:00", "utc_offset": "UTC+01:00", "kwh": "3.000", "public_kwh": "0.000", "unpriced_kwh": "3.000", "public_cost": "0.000", "guest": "No",
    }


def test_the_price_is_the_one_the_cost_was_made_of() -> None:
    values = entry_values(START, _entry(cost=30.0, unit=0.0), TZ)
    assert values["price"] == pytest.approx(30.0 / 15.25)


def test_the_shares_of_an_entry_from_before_they_were_kept_apart_are_unknown() -> None:
    values = entry_values(START, _entry(solar_kwh_of_local_energy=0.0), TZ)
    assert values["own_energy_kwh"] == 5.0 and values["solar_kwh"] is None and values["home_battery_kwh"] is None


def test_the_charge_going_on_now_is_left_out() -> None:
    _names, rows = _table({START: _entry(ended=">"), START - datetime.timedelta(days=1): _entry(), START - datetime.timedelta(days=2): _entry()})
    assert [row["start"] for row in rows] == ["2026-11-01 02:00", "2026-11-02 02:00"]


def test_parts_that_are_not_all_of_it_are_unknown() -> None:
    """A day merged of charges from before and after a part was stored: the import would refuse sums that do not fit."""
    values = entry_values(START, _entry(solar_kwh_of_local_energy=3.0), TZ)
    assert (values["own_energy_kwh"], values["solar_kwh"], values["home_battery_kwh"], values["grid_kwh"]) == (5.0, None, None, 10.25)
    values = entry_values(START, _entry(kWh_from_grid=2.0), TZ)
    assert (values["own_energy_kwh"], values["solar_kwh"], values["grid_kwh"]) == (5.0, 5.0, None)
    values = entry_values(START, _entry(kWh_from_public=15.25, kWh_from_grid=0.0, kWh_from_local_energy=0.0, solar_kwh_of_local_energy=0.0, public_cost=0.0), TZ)
    assert values["cost"] == 22.875 and values["public_cost"] is None


def test_a_charge_over_midnight_ends_the_next_day() -> None:
    _names, [row] = _table({START.replace(hour=22): _entry(ended="06:10")})
    assert (row["start"], row["end"]) == ("2026-11-03 22:00", "2026-11-04 06:10")
    # a day of several charges, of which the last went on past midnight (combine.py)
    assert end_time(START, {"ended": "05:30", "ended_next_day": True}) == datetime.datetime(2026, 11, 4, 5, 30)
    assert end_time(START, {"ended": "05:30"}) == datetime.datetime(2026, 11, 3, 5, 30)


def test_the_hour_that_comes_twice_has_both_offsets_unless_it_is_known() -> None:
    night = datetime.datetime(2026, 10, 25, 2, 30)
    _names, [first, second] = _table({night: _entry(ended="02:10"), datetime.datetime(2026, 10, 25, 4, 0): _entry()})
    assert (first["start"], first["utc_offset"], first["end"]) == ("2026-10-25 02:30", "UTC+02:00/+01:00", "2026-10-25 02:10")  # (the second 02:10)
    assert second["utc_offset"] == "UTC+01:00"
    _names, [known] = _table({night: _entry(utc_offset="UTC+02:00")})
    assert known["utc_offset"] == "UTC+02:00"
    _names, [summer] = _table({datetime.datetime(2026, 7, 1, 2, 30): _entry()})
    assert summer["utc_offset"] == "UTC+02:00"


@pytest.mark.parametrize("text", ["=1+1", "+45", "-2", "@SUM(A1)", "\tx", "\rx"])
def test_a_text_is_never_a_formula(text: str) -> None:
    assert safe_text(text) == f"'{text}"
    assert safe_text(f"a{text}") == f"a{text}"


def test_a_name_that_looks_like_a_formula_is_made_safe_and_a_negative_number_is_not_touched() -> None:
    texts = _t()

    def t(key: str, default=None, **fmt) -> str:
        return "=HYPERLINK(1)" if key == "charging_type.grid_charging.description" else texts(key, default, **fmt)

    content, _count = write_csv([(START, _entry(emoji="⚡", cost=-1.5, unit=-0.098))], "en", t, TZ, "kr")
    [row] = list(csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline="")))
    assert row["Charging type"] == "'=HYPERLINK(1)" and row["Cost (kr)"] == "-1.500"


# ---------------------------------------------------------------------- #
# Import
# ---------------------------------------------------------------------- #


def test_no_name_means_two_things_in_two_languages() -> None:
    for language in LANGUAGES:
        own = json.loads((TEXTS / f"{language}.json").read_text(encoding="utf-8"))
        assert {key: WORDS.columns[_fold(own["ui"]["history_csv"]["columns"][key])] for key in COLUMNS} == {key: key for key in COLUMNS}
        assert {key: WORDS.types[_fold(own["charging_type"][key]["description"])] for key in CHARGING_TYPES} == {key: key for key in CHARGING_TYPES}
        assert WORDS.answers[_fold(own["ui"]["history_csv"]["yes"])] is True and WORDS.answers[_fold(own["ui"]["history_csv"]["no"])] is False


HISTORY = {
    START: _entry(),
    START + datetime.timedelta(days=1): _entry(kWh_unpriced=15.25, cost=0.0, unit=0.0),
    START + datetime.timedelta(days=2): _entry(
        emoji="🧾", kWh=30.0, kWh_from_public=30.0, kWh_from_grid=0.0, kWh_from_local_energy=0.0, solar_kwh_of_local_energy=0.0,
        cost=120.5, public_cost=120.5, unit=4.017, charging_type="public_charging", ended="02:00"),
    START + datetime.timedelta(days=3): _entry(guest=True, percentage=0.0),
    datetime.datetime(2026, 11, 8, 22, 0): _entry(emoji="⚡ ☀️ 🛢️", powerwall_kwh_of_local_energy=2.0, solar_kwh_of_local_energy=3.0, cost=-3.333, unit=-0.219),
}


@pytest.mark.parametrize("language", LANGUAGES)
def test_an_export_can_be_read_again_in_every_language(language: str) -> None:
    content, count = write_csv(sorted(HISTORY.items()), language, _t(language), TZ, "kr")
    parsed = _parse(content, distance_unit=_t(language)("ui.common.distance_type"))
    assert parsed.problems == [] and parsed.unused == [] and len(parsed.rows) == count == len(HISTORY)
    for row, (key, entry) in zip(parsed.rows, sorted(HISTORY.items()), strict=True):
        unpriced = "kWh_unpriced" in entry
        assert row.start == key.replace(second=0) and {name for name, value in row.entry.items() if value is None} == ({"cost", "unit"} if unpriced else set())
        assert entry_values(row.start, row.entry, TZ) == entry_values(row.start, entry, TZ)


def test_the_marks_of_a_spreadsheet_do_not_matter() -> None:
    """Without the byte order mark, other line ends, another code page, dates turned round, names in another case."""
    expected = None
    for text in (
        "start,kwh,cost\n2026-03-02 14:05,12.5,30\n",
        "\ufeffSTART;Energy (kWh);Cost\r\n02-03-2026 14:05;12,5;30\r\n20-03-2026 14:05;0;0\r\n",
        "Start;kwh;cost\r02.03.2026 14.05;12,50;30,0\r",
        "sep=;\r\nStart;kwh;cost\r\n2026-03-02 14:05:59;12,5;30\r\n;;\r\n",
        "start;kwh;cost\n25/02/2026 10:00;0;0\n02/03/2026 14:05;12,5;30\n",
        'start,kwh,cost\n2026-03-02T13:05Z,"12,5",30\n',
        "start,kwh,cost\n3/2/2026 2:05 PM,12.5,30\n3/20/2026 2:05 PM,0,30\n",
    ):
        for encoding in ("utf-8", "utf-16"):
            parsed = _parse(text.encode(encoding))
            assert not parsed.problems, (text, parsed.problems)
            [row] = parsed.rows
            expected = expected or row.entry
            assert row.start == datetime.datetime(2026, 3, 2, 14, 5) and row.entry == expected, text
    assert expected["kWh"] == 12.5 and expected["cost"] == 30.0 and expected["unit"] == 2.4


def test_an_old_code_page_is_read() -> None:
    danish = json.loads((TEXTS / "da.json").read_text(encoding="utf-8"))["ui"]["history_csv"]["columns"]
    text = f"{danish['start']};{danish['kwh']};{danish['battery_percent']}\r\n2026-03-02 14:05;12,5;10\r\n"
    [row] = _parse(text.encode("cp1252")).rows
    assert row.entry["percentage"] == 10.0
    ukrainian = json.loads((TEXTS / "uk.json").read_text(encoding="utf-8"))["ui"]["history_csv"]["columns"]
    [row] = _parse(f"{ukrainian['start']};{ukrainian['kwh']}\r\n2026-03-02 14:05;12,5\r\n".encode("cp1251")).rows
    assert row.entry["kWh"] == 12.5


def test_only_the_start_and_the_energy_are_required_and_the_rest_is_unknown() -> None:
    [row] = _parse("start,kwh,Station\n2026-03-02 14:05,12.5,Home\n").rows
    assert row.end is None and row.entry["kWh"] == row.entry["kWh_unpriced"] == 12.5
    assert {key for key, value in row.entry.items() if value is None} == {
        "end", "percentage", "cost", "unit", "kWh_from_grid", "kWh_from_local_energy", "solar_kwh_of_local_energy", "powerwall_kwh_of_local_energy",
    }
    values = entry_values(row.start, row.entry, TZ)
    assert {key for key, value in values.items() if value is not None} == {"start", "utc_offset", "kwh", "public_kwh", "unpriced_kwh", "public_cost", "type", "guest"}
    assert _parse("start,kwh,Station\n2026-03-02 14:05,12.5,Home\n").unused == ["Station"]


def test_a_missing_column_is_named() -> None:
    assert _problem("start,cost\n2026-03-02 14:05,12.5\n") == (1, "kwh", "missing")
    assert [problem.column for problem in _parse("a,b\n1,2\n").problems] == ["start", "kwh"]
    assert [problem.text for problem in _parse(b"").problems] == ["missing", "missing"]
    assert _problem("start,kwh\n") == (1, "", "no_rows")
    assert _problem("start,Energy (kWh),kwh\n2026-03-02 14:05,1,1\n") == (1, "kwh", "twice")
    assert _problem("start,kwh\n" + "2026-03-02 14:05,1\n" * 5001) == (1, "", "too_many")


@pytest.mark.parametrize(("name", "column"), [
    ("Energy (Wh)", "Energy (Wh)"), ("Cost (kr/kWh)", "Cost (kr/kWh)"), ("Price per kWh (øre/kWh)", "Price per kWh (øre/kWh)"),
    ("Price per kWh (EUR/MWh)", "Price per kWh (EUR/MWh)"), ("Cost (EUR)", "Cost (EUR)"), ("Price per kWh (€/kWh)", "Price per kWh (€/kWh)"),
    ("Cost of public charging (SEK)", "Cost of public charging (SEK)"), ("Price per kWh (kr)", "Price per kWh (kr)"), ("Price per kWh (/kWh)", "Price per kWh (/kWh)"), ("Odometer (mi)", "Odometer (mi)"), ("End (UTC)", "End (UTC)"),
])
def test_another_unit_is_an_error(name: str, column: str) -> None:
    rest = [required for required in ("start", "kwh") if not (required == "kwh" and name.startswith("Energy"))]
    assert _problem(",".join([*rest, name]) + "\n" + ",".join(["1"] * (len(rest) + 1)) + "\n") == (1, column, "unit")


@pytest.mark.parametrize(("separator", "cell", "expected"), [
    (";", "1,5", 1.5), (";", "1.5", 1.5), (",", "1.5", 1.5), (",", "1,5", 1.5), (";", "0.125", 0.125), (";", "1.234,5", 1234.5), (",", "1,234.5", 1234.5),
    (";", "1 234,5", 1234.5), (";", "1\u00a0234", 1234.0), (";", "1,234", 1.234), (",", "1.234", 1.234), (";", "\u22121,5", -1.5),
    (";", "1.234", "ambiguous"), (",", "1,234", "ambiguous"), (";", "12.345.678", "ambiguous"), (";", "5 kr", "number"), (";", "nan", "number"),
    (";", "inf", "number"), (";", "1e3", "number"), (";", "1,2,3", "number"), (";", "#REF!", "number"),
])
def test_a_number_that_can_be_read_in_two_ways_is_never_guessed(separator: str, cell: str, expected) -> None:
    quoted = f'"{cell}"'
    text = separator.join(("start", "kwh", "cost")) + "\n" + separator.join(("2026-03-02 14:05", "10", quoted)) + "\n"
    if isinstance(expected, str):
        assert _problem(text) == (2, "cost", expected)
    else:
        assert _parse(text).rows[0].entry["cost"] == pytest.approx(expected)


@pytest.mark.parametrize(("cell", "text"), [
    ("2026-03-02", "date"), ("yesterday", "date"), ("2026-02-30 10:00", "date"), ("2026-03-02 25:00", "date"), ("46083,5868", "date"),
    ("02/03/2026 14:05", "date_order"), ("02-03-2026 14:05", "date_order"), ("2026-03-29 02:30", "time_gap"), ("29.03.2026 02:00", "time_gap"), ("2027-03-02 14:05", "future"), ("", "required"), ("2026-03-02 13:05 PM", "date"),
])
def test_a_time_that_is_not_clear_is_an_error(cell: str, text: str) -> None:
    assert _problem(f"start;kwh\n{cell};10\n") == (2, "start", text)


@pytest.mark.parametrize("cell", ["UTC+01:00", "+01:00", "'+01:00", "utc+1", "+0100", "UTC+1:00"])
def test_the_hour_that_comes_twice_takes_the_offset(cell: str) -> None:
    [row] = _parse(f"start;utc_offset;kwh\n2026-10-25 02:30;{cell};10\n").rows
    assert row.start == datetime.datetime(2026, 10, 25, 2, 30) and row.entry["utc_offset"] == "UTC+01:00"
    assert entry_values(row.start, row.entry, TZ)["utc_offset"] == "UTC+01:00"


@pytest.mark.parametrize("cell", ["UTC+02:00/+01:00", "UTC+02:00 / UTC+01:00", "utc+02:00/+01:00"])
def test_a_row_can_say_that_the_hour_is_not_known(cell: str) -> None:
    """As the export writes it: the history has the local time only. Both is what the row says, not a guess, and it stays both."""
    [row] = _parse(f"start;utc_offset;kwh\n2026-10-25 02:30;{cell};10\n").rows
    assert row.start == datetime.datetime(2026, 10, 25, 2, 30) and "utc_offset" not in row.entry
    assert entry_values(row.start, row.entry, TZ)["utc_offset"] == "UTC+02:00/+01:00"
    [row] = _parse(f"start;utc_offset;kwh\n2026-10-25T01:30:00Z;{cell};10\n").rows  # (the time tells which one it is)
    assert row.entry["utc_offset"] == "UTC+01:00"
    assert _problem(f"start;utc_offset;kwh\n2026-07-01 02:30;{cell};10\n") == (2, "utc_offset", "offset_format")


def test_both_offsets_must_be_the_two_of_the_time_zone() -> None:
    assert _problem("start;utc_offset;kwh\n2026-10-25 02:30;UTC+03:00/+02:00;10\n") == (2, "utc_offset", "offset_format")


def test_the_offset_is_needed_only_in_the_hour_that_comes_twice_and_must_be_the_time_zones() -> None:
    assert _problem("start;utc_offset;kwh\n2026-10-25 02:30;;10\n") == (2, "utc_offset", "offset_needed")
    assert _problem("start;kwh\n2026-10-25 02:30;10\n") == (2, "utc_offset", "offset_needed")
    assert _problem("start;utc_offset;kwh\n2026-10-25 02:30;UTC+03:00;10\n") == (2, "utc_offset", "offset")
    assert _problem("start;utc_offset;kwh\n2026-07-01 02:30;UTC+01:00;10\n") == (2, "utc_offset", "offset")
    assert _problem("start;utc_offset;kwh\n2026-07-01 02:30;summer;10\n") == (2, "utc_offset", "offset_format")
    for cell in ("", "UTC+02:00", "+02:00"):
        [row] = _parse(f"start;utc_offset;kwh\n2026-07-01 02:30;{cell};10\n").rows
        assert "utc_offset" not in row.entry
    [row] = _parse("start;kwh\n2026-10-25T00:30:00Z;10\n").rows  # (a time that tells its own offset needs no column)
    assert row.start == datetime.datetime(2026, 10, 25, 2, 30) and row.entry["utc_offset"] == "UTC+02:00"


@pytest.mark.parametrize(("columns", "cells", "column", "text"), [
    ("end", "2026-03-02 13:00", "end", "end_first"),
    ("cost;price", "25;1", "cost", "price_mismatch"),
    ("cost;unpriced_kwh", "25;10", "unpriced_kwh", "priced"),
    ("solar_kwh", "11", "solar_kwh", "part"),
    ("solar_kwh;home_battery_kwh", "6;6", "solar_kwh", "part"),
    ("own_energy_kwh;solar_kwh", "4;6", "solar_kwh", "part"),
    ("own_energy_kwh;public_kwh", "6;6", "public_kwh", "part"),
    ("public_kwh;cost", "6;20", "public_cost", "public_cost"),
    ("battery_percent", "301", "battery_percent", "too_high"),
    ("battery_percent", "-1", "battery_percent", "negative"),
    ("odometer", "0", "odometer", "odometer_zero"),
    ("solar_kwh;home_battery_kwh;grid_kwh", "3;2;4", "grid_kwh", "parts"),
    ("own_energy_kwh;grid_kwh", "3;8", "grid_kwh", "parts"),
    ("own_energy_kwh;grid_kwh;public_kwh;public_cost", "0;3;3;0", "grid_kwh", "parts"),
    ("solar_kwh;grid_kwh", "5;8", "grid_kwh", "parts"),
    ("own_energy_kwh;solar_kwh;home_battery_kwh", "6;3;2", "own_energy_kwh", "own_parts"),
    ("public_cost", "20", "cost", "only_public_cost"),
    ("public_kwh;public_cost", "6;20", "cost", "only_public_cost"),
    ("cost;public_cost", "20;5", "public_cost", "public_cost_mismatch"),
    ("cost;public_cost;type", "20;15;public_charging", "public_cost", "public_cost_mismatch"),
    ("cost;public_cost;public_kwh", "20;45;5", "public_cost", "public_cost_mismatch"),  # (-5 per kWh at home)
    ("type;public_kwh", "public_charging;0", "type", "public_none"),
    ("end", "2026-03-29 02:30", "end", "time_gap"),
    ("type", "Charger 7", "type", "type"),
    ("guest", "maybe", "guest", "yes_no"),
])
def test_values_that_can_not_be_right_are_an_error(columns: str, cells: str, column: str, text: str) -> None:
    assert _problem(f"start;kwh;{columns}\n2026-03-02 14:05;10;{cells}\n") == (2, column, text)


def test_the_energy_must_be_plausible_for_the_battery() -> None:
    assert _problem("start;kwh\n2026-03-02 14:05;12500\n") == (2, "kwh", "too_much")
    assert _problem("start;kwh\n2026-03-02 14:05;-1\n") == (2, "kwh", "negative")
    assert _problem("start;kwh\n2026-03-02 14:05;226\n") == (2, "kwh", "too_much")
    assert not _parse("start;kwh;guest\n2026-03-02 14:05;226;yes\n").problems  # (another battery)
    assert _parse("start;kwh\n2026-03-02 14:05;0\n").empty == 1


def test_a_cell_too_many_is_an_error_and_every_line_is_told() -> None:
    parsed = _parse("start,kwh,cost\n2026-03-02 14:05,12,5,30\n2026-03-03 14:05,5,1\n\n2026-03-04 14:05,x,1\n")
    assert [(problem.line, problem.text) for problem in parsed.problems] == [(2, "cells"), (5, "number")] and len(parsed.rows) == 1


def test_a_price_gives_the_cost_and_both_may_differ_by_the_rounding() -> None:
    [row] = _parse("start;kwh;price\n2026-03-02 14:05;10;1,25\n").rows
    assert row.entry["cost"] == 12.5 and row.entry["unit"] == 1.25 and "kWh_unpriced" not in row.entry
    assert not _parse("start;kwh;cost;price\n2026-03-02 14:05;33,33;41,3;1,24\n").problems


def test_a_public_charge_is_marked_and_costs_the_whole_amount() -> None:
    [row] = _parse("start;kwh;cost;type\n2026-03-02 14:05;30;120;Public charging\n".replace("Public charging", _t()("charging_type.public_charging.description"))).rows
    assert row.entry["charging_type"] == ["public_charging"] and row.entry["emoji"] == "🧾"
    assert row.entry["kWh_from_public"] == 30.0 and row.entry["public_cost"] == 120.0 and row.entry["kWh_from_grid"] == 0.0


def test_only_the_cost_of_public_charging_is_the_cost_of_a_public_charge() -> None:
    [row] = _parse("start;kwh;public_cost;type\n2026-03-02 14:05;30;120;public_charging\n").rows
    assert (row.entry["cost"], row.entry["public_cost"], row.entry["unit"]) == (120.0, 120.0, 4.0) and "kWh_unpriced" not in row.entry
    [row] = _parse("start;kwh;public_cost\n2026-03-02 14:05;30;0\n").rows  # (0 at home says nothing about the cost of the charge)
    assert row.entry["cost"] is None and row.entry["kWh_unpriced"] == 30.0


def test_a_part_that_is_not_there_is_worked_out_only_when_it_can_be() -> None:
    def parts(columns: str, cells: str) -> tuple:
        [row] = _parse(f"start;kwh;{columns}\n2026-03-02 14:05;10;{cells}\n").rows
        return tuple(row.entry[key] for key in ("kWh_from_local_energy", "solar_kwh_of_local_energy", "powerwall_kwh_of_local_energy", "kWh_from_grid"))

    assert parts("grid_kwh", "10") == (0.0, 0.0, 0.0, 10.0)
    assert parts("grid_kwh", "4") == (6.0, None, None, 4.0)
    assert parts("own_energy_kwh", "4") == (4.0, None, None, 6.0)
    assert parts("solar_kwh;home_battery_kwh", "3;2") == (5.0, 3.0, 2.0, 5.0)
    assert parts("solar_kwh;home_battery_kwh;grid_kwh", "3;2;5,1") == (5.0, 3.0, 2.0, 5.1)  # (rounded each on their own)
    assert parts("cost", "4") == (None, None, None, None)


def test_a_price_that_does_not_give_the_cost_is_not_exported() -> None:
    """The import reads it as strictly as it is written: with three decimals."""
    _names, [row] = _table({START: _entry(kWh=10.0, kWh_from_grid=5.0, cost=20.08, unit=2.0)})
    assert (row["cost"], row["price"]) == ("20.080", "2.008")
    for cost in (20.0, 20.01, 20.03, 20.08, 20.2):
        content, _count = write_csv([(START, _entry(kWh=10.00049, kWh_from_grid=5.0, cost=cost + 0.00049, unit=2.00049))], "en", _t(), TZ, "kr")
        assert not _parse(content).problems, cost


def test_the_lowest_price_at_home_follows_the_currency_and_the_energy() -> None:
    text = "start;kwh;cost;public_cost;public_kwh\n2026-03-02 14:05;50;{};45;10\n"
    assert not _parse(text.format("40,2")).problems and not _parse(text.format("-50")).problems
    assert _problem(text.format("-200")) == (2, "public_cost", "public_cost_mismatch")
    assert _problem(text.format("-50"), price_scale=0.134) == (2, "public_cost", "public_cost_mismatch")
    assert not _parse(text.format("40,2"), price_scale=0.134).problems


def test_a_public_part_costs_no_more_than_the_charge_but_for_negative_prices_at_home() -> None:
    assert not _parse("start;kwh;cost;public_cost;public_kwh\n2026-03-02 14:05;10;19;20;5\n").problems
    assert not _parse("start;kwh;cost;public_cost;public_kwh\n2026-03-02 14:05;10;30;20;5\n").problems


@pytest.mark.parametrize("text", [
    'start,kwh,note\n2026-03-01 14:05,1,a\n2026-03-02 14:05,5,"home\n2026-03-03 14:05,7,x\n2026-03-04 14:05,8,y\n',
    'start,kwh,note\n2026-03-01 14:05,1,a\n2026-03-02 14:05,5,"home\n2026-03-03 14:05,7,"x"\n',
    'start,kwh,note\n2026-03-01 14:05,1,a\n2026-03-02 14:05,5,"home" 2\n',
    'start,kwh,note\n2026-03-01 14:05,1,a\n2026-03-02 14:05,5,"home\n2026-03-03 14:05,7,x\n2026-03-04 14:05,8,y"\n',
    'kwh,start,note\n1,2026-03-01 14:05,a\n5,2026-03-02 14:05,"home\n7,2026-03-03 14:05,"\n',
])
def test_a_quotation_mark_that_is_not_closed_swallows_no_line(text: str) -> None:
    assert _problem(text) == (3, "", "quotes")


def test_a_note_of_several_lines_is_read() -> None:
    parsed = _parse('start,kwh,note\n2026-03-02 14:05,5,"at home\nwith 3 others"\n2026-03-03 14:05,7,x\n')
    assert not parsed.problems and [(row.line, row.entry["kWh"]) for row in parsed.rows] == [(2, 5.0), (4, 7.0)]


def test_a_value_that_is_too_long_is_told_with_its_line() -> None:
    assert _problem(f"start;kwh;note\n2026-03-01 14:05;1;a\n2026-03-02 14:05;5;{'x' * 140_000}\n") == (3, "", "too_long")


@pytest.mark.parametrize(("separator", "cell"), [(",", "15.230"), (";", "15.230"), (";", "15,230"), (",", '"15,230"')])
def test_an_odometer_of_fifteen_km_is_not_believed(separator: str, cell: str) -> None:
    assert _problem(separator.join(("start", "kwh", "odometer")) + "\n" + separator.join(("2026-03-02 14:05", "10", cell)) + "\n") == (2, "odometer", "ambiguous")
    [row] = _parse("start;kwh;odometer\n2026-03-02 14:05;10;15230,5\n").rows
    assert row.entry["odometer"] == 15230


@pytest.mark.parametrize(("dates", "expected"), [
    (("02-03-2026 14:05", "20-03-2026 14:05"), datetime.datetime(2026, 3, 2, 14, 5)),
    (("02-03-2026 14:05", "03-20-2026 14:05"), datetime.datetime(2026, 2, 3, 14, 5)),
    (("02.03.2026 14:05", "03.04.2026 14:05"), datetime.datetime(2026, 3, 2, 14, 5)),  # with dots the day is always first
    (("03-03-2026 14:05", "04-04-2026 14:05"), datetime.datetime(2026, 3, 3, 14, 5)),  # the same either way
])
def test_a_date_is_read_day_first_only_when_the_file_shows_it(dates: tuple[str, str], expected: datetime.datetime) -> None:
    parsed = _parse("start;kwh\n" + "".join(f"{date};5\n" for date in dates))
    assert not parsed.problems and parsed.rows[0].start == expected


def test_one_sign_does_not_tell_how_the_dates_with_another_are_written() -> None:
    assert _problem("start;end;kwh\n02-03-2026 14:05;20/03/2026 15:05;5\n") == (2, "start", "date_order")


def test_dates_that_speak_against_each_other_are_not_read() -> None:
    parsed = _parse("start;kwh\n20-03-2026 14:05;5\n03-20-2026 14:05;5\n")
    assert [problem.text for problem in parsed.problems] == ["date_order", "date_order"]


def test_a_time_with_its_offset_is_never_in_the_hour_that_is_skipped() -> None:
    [row] = _parse("start;kwh\n2026-03-29T01:30:00Z;5\n").rows
    assert row.start == datetime.datetime(2026, 3, 29, 3, 30)


def test_a_currency_that_is_not_known_takes_any_but_no_subunit() -> None:
    unknown = Currency("", lambda given: given in ("EUR", "kr"))
    assert not _parse("start;kwh;Cost (EUR)\n2026-03-02 14:05;5;10\n", currency=unknown).problems
    parsed = _parse("start;kwh;Cost (øre)\n2026-03-02 14:05;5;10\n", currency=unknown)
    assert [(problem.text, problem.values["expected"]) for problem in parsed.problems] == [("unit", "EUR")]


def test_every_text_of_a_problem_exists_and_is_filled_in_every_language() -> None:
    """The keys of the problems the parser and the placing can give, against the texts."""
    source = "".join((ROOT / "custom_components" / "cable_juice_planner" / path).read_text(encoding="utf-8") for path in ("utils/history_csv.py", "engine/history/imported.py"))
    used = set(re.findall(r'(?:_Wrong|Problem)\([^()"]*(?:"[a-z_]*"|column|key|name)(?:, )"([a-z_]+)"', source)) | {"no_rows", "too_many", "part", "date", "negative"}
    english = json.loads((TEXTS / "en.json").read_text(encoding="utf-8"))["ui"]["history_csv"]
    assert used <= set(english["problems"]), used - set(english["problems"])
    for language in LANGUAGES:
        own = json.loads((TEXTS / f"{language}.json").read_text(encoding="utf-8"))["ui"]["history_csv"]

        def fields(text):
            return sorted(re.findall(r"\{(\w+)\}", text)) if isinstance(text, str) else {key: fields(value) for key, value in text.items()}

        assert fields(own) == fields(english), language
