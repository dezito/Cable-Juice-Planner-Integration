"""The charging history as CSV: the columns, how the export writes them and how the import reads them.

Pure functions (no Home Assistant): management/history_transfer.py does the files and the messages, engine/history/imported.py
the history itself. The format for users is described in docs/history-csv.md, whose examples the
tests import.

A cell is empty when the value is not known, never 0. An imported entry has the keys of one Cable Juice Planner recorded, with None
where a number is not known, and its ``end`` as a time.

Read strictly: a value that can be read in two ways, or that does not fit the others, is an error of its line, never a guess.
"""
from __future__ import annotations

import csv
import datetime
import io
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from ..const import CHARGING_TYPES
from .formatting import emoji_sorting

# The internal keys: they work as column names in every language. The order is the order of the file.
COLUMNS = (
    "start", "utc_offset", "end", "kwh", "own_energy_kwh", "solar_kwh", "home_battery_kwh", "grid_kwh", "public_kwh", "unpriced_kwh",
    "cost", "price", "public_cost", "battery_percent", "odometer", "type", "guest",
)
REQUIRED = ("start", "kwh")
KWH_COLUMNS = tuple(key for key in COLUMNS if key == "kwh" or key.endswith("_kwh"))
# these languages write 1.5 and separate with a comma, the others write 1,5 and separate with a semicolon
POINT_LANGUAGES = ("en", "en-GB")
TIME_FORMAT = "%Y-%m-%d %H:%M"
TYPE_SEPARATOR = " + "
# what a spreadsheet would read as a formula
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
MAX_ROWS = 5000
TOLERANCE_KWH = 0.1 + 1e-9  # the kWh of a charge and its parts are rounded each on their own
TOLERANCE_COST = 0.02 + 1e-9
KWH_UNITS = {"kwh", "квт·год"}  # as the languages write it (ui.common.valuta_kwh)
# a day with several charges is one entry (combine.py), so it can be more than one battery
MAX_BATTERIES = 3
MAX_KWH_WITHOUT_BATTERY = 300.0
MAX_COST = 1_000_000_000
LOWEST_PRICE = -4.0  # kr per kWh (price_scale() for other currencies): the day-ahead market of Europe does not go below -0.50 EUR
MAX_ODOMETER = 10_000_000


class Currency(NamedTuple):
    """The currency of the prices (prices/currency.py). label: how it is written, "" when it is not known; accepts: whether a header may
    write it like this."""

    label: str
    accepts: Callable[[str], bool]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def twice(moment: datetime.datetime, tz: datetime.tzinfo | None) -> bool:
    """Whether the local time comes twice (the end of daylight saving time)."""
    if tz is None:
        return False
    return moment.replace(tzinfo=tz, fold=0).utcoffset() > moment.replace(tzinfo=tz, fold=1).utcoffset()


def offset_text(offset: datetime.timedelta) -> str:
    """UTC+01:00: a spreadsheet takes a bare +01:00 for a formula."""
    minutes = round(offset.total_seconds() / 60)
    return f"UTC{'-' if minutes < 0 else '+'}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def both_offsets(offsets: list[datetime.timedelta]) -> str | None:
    """UTC+01:00, or UTC+02:00/+01:00 for the hour that comes twice when it is not known which of the two it was."""
    return "/".join([offset_text(offsets[0]), *(offset_text(offset).removeprefix("UTC") for offset in offsets[1:])]) if offsets else None


def local_offsets(moment: datetime.datetime, tz: datetime.tzinfo | None) -> list[datetime.timedelta]:
    """The UTC offsets the local time can have: two in the hour that comes twice, else one."""
    if tz is None:
        return []
    first = moment.replace(tzinfo=tz, fold=0).utcoffset()
    return [first, moment.replace(tzinfo=tz, fold=1).utcoffset()] if twice(moment, tz) else [first]


def in_gap(moment: datetime.datetime, tz: datetime.tzinfo | None) -> bool:
    """Whether the local time does not exist (the hour that is skipped when daylight saving time begins)."""
    if tz is None:
        return False
    return moment.replace(tzinfo=tz, fold=0).utcoffset() < moment.replace(tzinfo=tz, fold=1).utcoffset()


# ---------------------------------------------------------------------- #
# Export
# ---------------------------------------------------------------------- #


def end_time(start: datetime.datetime, entry: dict, tz: datetime.tzinfo | None = None) -> datetime.datetime | None:
    """The end of an entry; None when it is not known. A recorded one stores only its hour and minute, and whether that was the next day
    when it can't be told from them (``ended_next_day``, engine/history/combine.py)."""
    if "end" in entry:
        return entry["end"]  # an imported charge
    start = start.replace(second=0, microsecond=0, tzinfo=None)
    try:
        hour, minute = (int(part) for part in str(entry.get("ended")).split(":")[:2])
        end = start.replace(hour=hour, minute=minute)
    except (TypeError, ValueError):
        return None
    if end >= start:
        return end + datetime.timedelta(days=1) if entry.get("ended_next_day") else end
    if start - end <= datetime.timedelta(minutes=5):
        return start  # a key that was moved seconds on, past its end
    if twice(start, tz) and twice(end, tz):
        return end  # 02:50 to 02:10 in the night with two 02:00 hours
    return end + datetime.timedelta(days=1)


def entry_values(start: datetime.datetime, entry: dict, tz: datetime.tzinfo | None = None) -> dict[str, Any]:
    """The values of a history entry by column, None where it is not known."""
    # the history is kept in local time: in the hour that comes twice only an imported charge can say which one it was
    offsets = local_offsets(start.replace(tzinfo=None), tz)
    values: dict[str, Any] = {
        "start": start.replace(tzinfo=None),
        "utc_offset": (entry.get("utc_offset") if len(offsets) > 1 else None) or both_offsets(offsets),
        "end": end_time(start, entry, tz),
        "kwh": _number(entry.get("kWh")),
        "own_energy_kwh": _number(entry.get("kWh_from_local_energy")),
        "solar_kwh": _number(entry.get("solar_kwh_of_local_energy")),
        "home_battery_kwh": _number(entry.get("powerwall_kwh_of_local_energy")),
        "grid_kwh": _number(entry.get("kWh_from_grid")),
        "public_kwh": _number(entry.get("kWh_from_public")),
        "unpriced_kwh": _number(entry.get("kWh_unpriced")),
        "cost": _number(entry.get("cost")),
        "price": _number(entry.get("unit")),
        "public_cost": _number(entry.get("public_cost")),
        "battery_percent": _number(entry.get("percentage")),
        "odometer": _number(entry.get("odometer")),
        "type": [key for key, kind in CHARGING_TYPES.items() if kind["emoji"] in str(entry.get("emoji") or "").split()],
        "guest": bool(entry.get("guest")),
    }
    if "public_charging" in values["type"] and not values["public_kwh"]:
        # from before the public part was stored: what was not from the grid or the house, when it was charged at home that day too
        at_home = (values["grid_kwh"] or 0.0) + (values["own_energy_kwh"] or 0.0)
        rest = round((values["kwh"] or 0.0) - at_home, 3)
        values["public_kwh"] = rest if at_home > 0.0 and rest > TOLERANCE_KWH else None
        if values["public_kwh"] is None and values["public_cost"] == 0.0 and values["cost"]:
            values["public_cost"] = None
    own, solar, battery = values["own_energy_kwh"], values["solar_kwh"], values["home_battery_kwh"]
    if own is not None and "end" not in entry and abs((solar or 0.0) + (battery or 0.0) - own) > TOLERANCE_KWH:
        values["solar_kwh"] = values["home_battery_kwh"] = None  # (partly) from before the two were kept apart
    grid = values["grid_kwh"]
    if None not in (own, grid, values["kwh"]) and abs(own + grid + (values["public_kwh"] or 0.0) - values["kwh"]) > TOLERANCE_KWH:
        values["grid_kwh"] = None  # a day with a part from before it was stored: what is known of it is not all of it
    if (values["public_kwh"] or 0.0) > 0.0 and values["public_kwh"] >= (values["kwh"] or 0.0) and values["public_cost"] == 0.0 and values["cost"]:
        values["public_cost"] = None  # from before it was stored
    priced = (values["kwh"] or 0.0) - (values["unpriced_kwh"] or 0.0)
    if values["unpriced_kwh"] and priced <= 1e-9:
        values["cost"] = values["price"] = None  # stored as 0, which is not a price
        if values["public_kwh"]:
            values["public_cost"] = None
    elif values["cost"] is None or priced <= 1e-9:
        values["price"] = None
    elif values["price"] is None or not _price_fits(values):
        values["price"] = values["cost"] / priced  # the cost is what the totals count
    if values["guest"]:
        values["battery_percent"] = None  # another car's battery
    return values


def _price_fits(values: dict[str, Any]) -> bool:
    """Whether the import takes the price and the cost together: as they are written, with three decimals."""
    kwh, unpriced, cost, price = (round(values[key] or 0.0, 3) for key in ("kwh", "unpriced_kwh", "cost", "price"))
    return abs(price * (kwh - unpriced) - cost) <= _price_tolerance(kwh - unpriced, price, 3, 3, 3)


def safe_text(text: str) -> str:
    """Text a spreadsheet does not take for a formula."""
    return f"'{text}" if text.startswith(_FORMULA_START) else text


def _cell(key: str, value: Any, decimal: str, t: Callable[..., str]) -> str:
    if value is None:
        return ""
    if key in ("start", "end"):
        return value.strftime(TIME_FORMAT)
    if key == "type":
        return safe_text(TYPE_SEPARATOR.join(t(f"charging_type.{name}.description") for name in value))
    if key == "utc_offset":
        return str(value)
    if key == "guest":
        return t("ui.history_csv.yes") if value else t("ui.history_csv.no")
    if key == "odometer":
        return f"{value:.0f}"
    text = f"{value:.{1 if key == 'battery_percent' else 3}f}"
    if float(text) == 0.0:
        text = text.removeprefix("-")
    return text.replace(".", decimal)


def dialect(language: str) -> tuple[str, str]:
    """(separator, decimal sign) of the language."""
    return (",", ".") if language in POINT_LANGUAGES else (";", ",")


def column_unit(key: str, t: Callable[..., str], currency: str) -> str:
    if key in KWH_COLUMNS:
        return "kWh"
    return {
        "cost": currency, "public_cost": currency, "price": f"{currency}/kWh" if currency else "",
        "battery_percent": "%", "odometer": t("ui.common.distance_type"),
    }.get(key, "")


def header(t: Callable[..., str], currency: str) -> list[str]:
    """currency: the label of the prices' currency; "" when it is not known, and then no currency is written (not one that is guessed)."""
    return [safe_text(t(f"ui.history_csv.columns.{key}") + (f" ({unit})" if (unit := column_unit(key, t, currency)) else "")) for key in COLUMNS]


def write_csv(
    history: Iterable[tuple[datetime.datetime, dict]], language: str, t: Callable[..., str], tz: datetime.tzinfo | None, currency: str,
) -> tuple[bytes, int]:
    """The file and its number of charges, in the order of history. A charge that goes on now is not in it: it has no end and no final
    numbers yet."""
    separator, decimal = dialect(language)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=separator, lineterminator="\r\n")
    writer.writerow(header(t, currency))
    count = 0
    for start, entry in history:
        if entry.get("ended") == ">":
            continue
        values = entry_values(start, entry, tz)
        writer.writerow([_cell(key, values[key], decimal, t) for key in COLUMNS])
        count += 1
    return buffer.getvalue().encode("utf-8-sig"), count


# ---------------------------------------------------------------------- #
# Import
# ---------------------------------------------------------------------- #


@dataclass(frozen=True)
class Problem:
    """What is wrong in a line. text: a key of ui.history_csv.problems, column: an internal key or the name in the file."""

    line: int
    column: str
    text: str
    values: dict[str, Any] = field(default_factory=dict)


@dataclass
class Row:
    line: int
    start: datetime.datetime
    end: datetime.datetime | None
    entry: dict[str, Any]


@dataclass
class Parsed:
    rows: list[Row] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    unused: list[str] = field(default_factory=list)  # columns of the file that are not read
    lines: int = 0  # lines with a charge, right or wrong
    empty: int = 0  # charges of 0 kWh


@dataclass(frozen=True)
class Words:
    """What the file may call things: folded name -> internal key, of every language."""

    columns: dict[str, str]
    types: dict[str, str]
    answers: dict[str, bool]


@dataclass(frozen=True)
class Limits:
    now: datetime.datetime  # naive local time
    tz: datetime.tzinfo | None
    battery_kwh: float | None
    distance_unit: str  # as the texts write it (km, км, mi)
    currency: Currency
    price_scale: float = 1.0  # how many of the currency's units one krone is worth (const.price_scale)


class _Wrong(Exception):
    def __init__(self, column: str, text: str, **values: Any) -> None:
        super().__init__(text)
        self.column, self.text, self.values = column, text, values


def _fold(text: str) -> str:
    return " ".join(text.replace("_", " ").replace("’", "'").replace("\u00a0", " ").casefold().split())


def _clean(cell: str) -> str:
    cell = cell.replace("\u00a0", " ").replace("\u202f", " ").strip()
    if cell.startswith("'") and cell[1:2] in _FORMULA_START:
        cell = cell[1:]  # put there by safe_text()
    return cell.strip()


def words(texts: Iterable[dict[str, Any]]) -> Words:
    """texts: the content of the texts/<language>.json files."""
    columns = {_fold(key): key for key in COLUMNS}
    types = {_fold(key): key for key in CHARGING_TYPES}
    answers = {"yes": True, "no": False, "true": True, "false": False, "1": True, "0": False}
    for text in texts:
        own = text["ui"]["history_csv"]
        columns.update({_fold(own["columns"][key]): key for key in COLUMNS})
        types.update({_fold(text["charging_type"][key]["description"]): key for key in CHARGING_TYPES})
        answers.update({_fold(own["yes"]): True, _fold(own["no"]): False})
    return Words(columns, types, answers)


def _split_unit(name: str) -> tuple[str, str]:
    match = re.fullmatch(r"(.*?)\s*[(\[]([^()\[\]]*)[)\]]", name.strip())
    return (match.group(1), match.group(2).strip()) if match and match.group(1) else (name, "")


def _unit_problem(key: str, unit: str, limits: Limits) -> str | None:
    """What the unit in a column's name should have been, None when it is right or none is given."""
    given = unit.replace(" ", "")
    folded = given.casefold()
    if not folded:
        return None
    if key in KWH_COLUMNS:
        return None if folded in KWH_UNITS else "kWh"
    if key == "battery_percent":
        return None if folded == "%" else "%"
    if key == "odometer":
        miles = {"mi", "mile", "miles", "ml"}
        right = miles if limits.distance_unit in miles else {"km", "км"}
        return None if folded in right else limits.distance_unit
    name = limits.currency.label or "EUR"  # (an example, when the currency of the prices is not known)
    if key in ("cost", "public_cost"):
        return None if limits.currency.accepts(given) else name
    if key == "price":
        money, _, energy = given.rpartition("/")
        return None if energy.casefold() in KWH_UNITS and limits.currency.accepts(money) else f"{name}/kWh"
    if key in ("start", "end"):
        return "YYYY-MM-DD HH:MM"  # e.g. "Start (UTC)"
    return None


def _decode(content: bytes) -> list[str]:
    """The readings of the file to try: UTF-8, else what a spreadsheet of Europe saves a plain CSV in."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return [content.decode("utf-16", errors="replace")]
    try:
        return [content.decode("utf-8-sig")]
    except UnicodeDecodeError:
        return [content.decode(name, errors="replace") for name in ("cp1252", "cp1250", "cp1251")]


def _lines(text: str) -> tuple[str, list[tuple[int, list[str]]], Problem | None]:
    """The separator, the rows that are not empty, each with its line number in the file, and what the csv module could not read."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    skipped = 0
    if match := re.match(r"\ufeff?sep=(.)\n", text, re.IGNORECASE):  # a line some spreadsheets write
        text, skipped = text[match.end():], 1
    first = next((line for line in text.split("\n") if line.strip()), "")
    separator = ";" if first.count(";") >= first.count(",") and ";" in first else ","
    # strict: a quotation mark that is not closed is an error, and does not swallow the lines after it
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=separator, strict=True)
    rows, before = [], 0
    try:
        for cells in reader:
            if any(_DATE.search(cell, cell.index("\n")) for cell in cells if "\n" in cell):
                # a line of the file inside a cell: the quotation mark was closed by one of a later line, which is no error to the module
                return separator, rows, Problem(before + 1 + skipped, "", "quotes")
            if any(cell.strip() for cell in cells):
                rows.append((before + 1 + skipped, cells))
            before = reader.line_num
    except csv.Error as err:
        # (a value above the module's limit has no error of its own, only its text)
        return separator, rows, Problem(before + 1 + skipped, "", "too_long" if "field limit" in str(err) else "quotes")
    return separator, rows, None


def _amount(column: str, cell: str, decimal: str) -> tuple[float, int] | None:
    """The number and its decimals; None for an empty cell. The file's own decimal sign is always a decimal sign. The other one is
    one only where it can't separate thousands."""
    text = _clean(cell).replace("−", "-")
    if not text:
        return None
    other = "." if decimal == "," else ","
    example = f"7{decimal}5"
    sign, digits = ("-", text[1:].strip()) if text.startswith("-") else ("", text)
    if re.fullmatch(rf"\d{{1,3}}(?:[{re.escape(other)} ]\d{{3}})+{re.escape(decimal)}\d+|\d{{1,3}}(?: \d{{3}})+", digits):
        digits = digits.replace(other, "").replace(" ", "")  # 1.234,5 in a file with decimal commas
    elif re.fullmatch(rf"[1-9]\d{{0,2}}(?:{re.escape(other)}\d{{3}})+", digits) or (column == "odometer" and re.fullmatch(r"[1-9]\d{0,2}[.,]\d{3}", digits)):
        raise _Wrong(column, "ambiguous", value=cell.strip(), decimal=decimal)
    if not re.fullmatch(r"\d+(?:[.,]\d+)?", digits):
        raise _Wrong(column, "number", value=cell.strip(), example=example)
    digits = digits.replace(",", ".")
    number = float(sign + digits)
    if not math.isfinite(number):
        raise _Wrong(column, "number", value=cell.strip()[:40], example=example)
    return number, len(digits.partition(".")[2])


_DATE = re.compile(
    r"(?:(?P<y>\d{4})[-/.](?P<m>\d{1,2})[-/.](?P<d>\d{1,2})|(?P<a>\d{1,2})(?P<s>[-/.])(?P<b>\d{1,2})(?P=s)(?P<y2>\d{4}))"
    r"(?:T|,?\s+)(?P<h>\d{1,2})[:.](?P<min>\d{2})(?:[:.]\d{2}(?:[.,]\d+)?)?\s*(?P<ap>[AaPp])?\.?(?:[Mm]\.?)?\s*(?P<z>Z|[+-]\d{2}:?\d{2})?"
)
_OFFSET = re.compile(r"(?:(?:utc|gmt)\s*)?([+-])(\d{1,2})(?::?(\d{2}))?", re.IGNORECASE)


def _date_order(cells: Iterable[str]) -> dict[str, str | None]:
    """dmy or mdy per sign: what the dates written with it in the whole file can be; None when no day above 12 shows it. With dots the
    day is always first."""
    pairs: dict[str, list[tuple[int, int]]] = {"/": [], "-": []}
    for cell in cells:
        if (match := _DATE.fullmatch(_clean(cell))) and match.group("s") in pairs:
            pairs[match.group("s")].append((int(match.group("a")), int(match.group("b"))))
    order: dict[str, str | None] = {".": "dmy"}
    for sign, dates in pairs.items():
        day_first, month_first = any(a > 12 for a, _ in dates), any(b > 12 for _, b in dates)
        order[sign] = None if day_first == month_first else "dmy" if day_first else "mdy"
    return order


def _offset(cell: str) -> datetime.timedelta | None:
    """UTC+01:00, +01:00 or UTC; None for an empty cell."""
    text = _clean(cell).replace("−", "-")
    if not text:
        return None
    if text.casefold() in ("utc", "gmt", "z"):
        return datetime.timedelta(0)
    if (match := _OFFSET.fullmatch(text)) is None or int(match.group(2)) > 14 or int(match.group(3) or 0) > 59:
        raise _Wrong("utc_offset", "offset_format", value=cell.strip())
    offset = datetime.timedelta(hours=int(match.group(2)), minutes=int(match.group(3) or 0))
    return -offset if match.group(1) == "-" else offset


def _moment(column: str, cell: str, order: dict[str, str | None], limits: Limits) -> tuple[datetime.datetime | None, datetime.timedelta | None]:
    """Naive local time without seconds, None for an empty cell, and its UTC offset when the cell itself tells it."""
    text = _clean(cell)
    if not text:
        return None, None
    wrong = _Wrong(column, "date", value=text[:40], example=limits.now.strftime(TIME_FORMAT))
    if (match := _DATE.fullmatch(text)) is None:
        raise wrong
    if match.group("y"):
        year, month, day = (int(match.group(name)) for name in ("y", "m", "d"))
    else:
        year, day, month = int(match.group("y2")), int(match.group("a")), int(match.group("b"))
        read = order[match.group("s")]
        if read is None and day != month:
            raise _Wrong(column, "date_order", value=text)
        if read == "mdy":
            day, month = month, day
    hour = int(match.group("h"))
    if half := match.group("ap"):
        if not 1 <= hour <= 12:
            raise wrong
        hour = hour % 12 + (12 if half in "Pp" else 0)
    try:
        moment = datetime.datetime(year, month, day, hour, int(match.group("min")))
        if zone := match.group("z"):
            offset = datetime.datetime.strptime("+0000" if zone == "Z" else zone.replace(":", ""), "%z").tzinfo
            local = moment.replace(tzinfo=offset).astimezone(limits.tz)
            return local.replace(tzinfo=None, fold=0), local.utcoffset()
    except (ValueError, OverflowError):
        raise wrong from None
    if in_gap(moment, limits.tz):
        raise _Wrong(column, "time_gap", value=moment.strftime(TIME_FORMAT))
    return moment, None


def _start_offset(start: datetime.datetime, own: datetime.timedelta | None, cell: str, tz: datetime.tzinfo | None) -> str | None:
    """Which of the two hours a start was in when the clock is set back, None at any other time (its offset is given by the
    time zone). An offset that is not the time zone's is wrong, and one that is needed is never guessed. None too for a cell with
    both, as the export writes a charge whose hour is not known (both_offsets)."""
    possible = local_offsets(start, tz)
    both = len(possible) > 1 and _clean(cell).replace(" ", "").upper().replace("/UTC", "/") == both_offsets(possible)
    if both and own is None:
        return None
    given = None if both else _offset(cell)
    if not possible:
        return None
    names = " / ".join(offset_text(offset) for offset in possible)
    for offset in (own, given):
        if offset is not None and offset not in possible or None not in (own, given) and own != given:
            raise _Wrong("utc_offset", "offset", value=offset_text(given if given is not None else offset), time=start.strftime(TIME_FORMAT), expected=names)
    known = own if own is not None else given
    if len(possible) == 1:
        return None
    if known is None:
        raise _Wrong("utc_offset", "offset_needed", time=start.strftime(TIME_FORMAT), expected=names)
    return offset_text(known)


def _price_tolerance(kwh: float, price: float, kwh_decimals: int, cost_decimals: int, price_decimals: int) -> float:
    """How far the cost may be from kWh x price when each is rounded to its decimals."""
    return 0.02 + 0.55 * (10.0 ** -cost_decimals + abs(kwh) * 10.0 ** -price_decimals + abs(price) * 10.0 ** -kwh_decimals)


def _entry(cells: dict[str, str], decimal: str, order: dict[str, str | None], known: Words, limits: Limits) -> tuple[datetime.datetime, datetime.datetime | None, dict]:
    """A line as a history entry. _Wrong for the first thing that is wrong in it."""
    start, own_offset = _moment("start", cells.get("start", ""), order, limits)
    if start is None:
        raise _Wrong("start", "required")
    end, _end_offset = _moment("end", cells.get("end", ""), order, limits)
    for column, moment in (("start", start), ("end", end)):
        if moment is not None and moment > limits.now:
            raise _Wrong(column, "future", value=moment.strftime(TIME_FORMAT))
    if end is not None and end < start and not (end.date() == start.date() and twice(start, limits.tz) and twice(end, limits.tz)):
        raise _Wrong("end", "end_first", value=end.strftime(TIME_FORMAT))
    offset = _start_offset(start, own_offset, cells.get("utc_offset", ""), limits.tz)

    numbers = {key: _amount(key, cells.get(key, ""), decimal) for key in COLUMNS if key not in ("start", "utc_offset", "end", "type", "guest")}
    values = {key: None if number is None else number[0] for key, number in numbers.items()}
    kwh = values["kwh"]
    if kwh is None:
        raise _Wrong("kwh", "required")
    for key in (*KWH_COLUMNS, "public_cost", "battery_percent", "odometer"):
        if (values[key] or 0.0) < 0.0:
            raise _Wrong(key, "negative", value=cells[key].strip())
    guest = False
    if answer := _clean(cells.get("guest", "")):
        if (guest := known.answers.get(_fold(answer))) is None:
            raise _Wrong("guest", "yes_no", value=answer)
    shown = cells["kwh"].strip()
    limit = MAX_KWH_WITHOUT_BATTERY if guest or not limits.battery_kwh else limits.battery_kwh * MAX_BATTERIES
    if kwh > limit:
        raise _Wrong("kwh", "too_much", value=shown, limit=f"{limit:.0f}")
    for key in KWH_COLUMNS:
        if (values[key] or 0.0) > kwh + TOLERANCE_KWH:
            raise _Wrong(key, "part", value=cells[key].strip(), total=shown)

    kinds = []
    for name in re.split(r"\s+\+\s+", _clean(cells.get("type", ""))):
        if not name:
            continue
        if (kind := known.types.get(_fold(name))) is None:
            raise _Wrong("type", "type", value=name)
        kinds.append(kind)

    def part(column: str, total: str) -> _Wrong:
        return _Wrong(column, "part", value=cells.get(column, "").strip() or shown, total=total)

    public = values["public_kwh"]
    if "public_charging" in kinds and public == 0.0:
        raise _Wrong("type", "public_none")
    if public is None:
        public = kwh if "public_charging" in kinds else 0.0
    all_public = public > 0.0 and public >= kwh - TOLERANCE_KWH
    solar, battery, own, grid = (values[key] for key in ("solar_kwh", "home_battery_kwh", "own_energy_kwh", "grid_kwh"))
    if (solar or 0.0) + (battery or 0.0) > (kwh if own is None else own) + TOLERANCE_KWH:
        raise part("solar_kwh" if solar else "home_battery_kwh", shown if own is None else cells["own_energy_kwh"].strip())
    if own is None:
        if None not in (solar, battery) or (grid is None and (solar, battery) != (None, None)):
            own = (solar or 0.0) + (battery or 0.0)
        elif all_public:
            own = 0.0  # no solar power of the house away from home
        elif grid is not None:
            own = max(kwh - grid - public, 0.0)  # what is not from the grid or a public charger
            if own <= TOLERANCE_KWH:
                own = 0.0
            if own + TOLERANCE_KWH < (solar or 0.0) + (battery or 0.0):
                raise _Wrong("grid_kwh", "parts", total=shown)
    elif None not in (solar, battery) and own > solar + battery + TOLERANCE_KWH:
        raise _Wrong("own_energy_kwh", "own_parts", value=cells["own_energy_kwh"].strip())
    if own == 0.0:
        solar, battery = solar or 0.0, battery or 0.0
    if (own or 0.0) + public > kwh + TOLERANCE_KWH:
        raise part("public_kwh", shown)
    if grid is not None and (own or 0.0) + public + grid > kwh + TOLERANCE_KWH or None not in (own, grid) and own + public + grid < kwh - TOLERANCE_KWH:
        raise _Wrong("grid_kwh", "parts", total=shown)
    if grid is None and own is not None:
        grid = max(kwh - own - public, 0.0)

    cost, price, unpriced, public_cost = (values[key] for key in ("cost", "price", "unpriced_kwh", "public_cost"))
    if cost is None and price is None and public_cost and not (all_public or unpriced and unpriced >= kwh):
        raise _Wrong("cost", "only_public_cost")
    if cost is None and price is None and all_public:
        cost = public_cost
    for column, amount in (("cost", cost), ("price", price)):
        if amount is not None and abs(amount) > MAX_COST:
            raise _Wrong(column, "too_high", value=(cells.get(column) or cells["public_cost"]).strip(), limit=MAX_COST)
    priced = kwh - min(unpriced or 0.0, kwh)
    if (cost is not None or price is not None or public_cost) and priced <= 1e-9 and kwh > 0.0:
        raise _Wrong("unpriced_kwh", "priced", value=cells["unpriced_kwh"].strip())
    if cost is None and price is None:
        unpriced = kwh  # not known, never free
    elif cost is None:
        cost = price * priced
    elif price is None:
        price = cost / priced if priced > 0.0 else 0.0
    else:
        decimals = [numbers[key][1] for key in ("kwh", "cost", "price")]
        if abs(price * priced - cost) > _price_tolerance(priced, price, *decimals):
            raise _Wrong("cost", "price_mismatch", cost=cells["cost"].strip(), price=cells["price"].strip())
    if public_cost is None:
        if public > 0.0 and not all_public and cost is not None:
            raise _Wrong("public_cost", "public_cost")
        public_cost = cost if public > 0.0 else 0.0
    elif cost is not None or public_cost:
        # the charging at home can have cost less than nothing in hours with a negative price, but not less than its energy can
        rest = (cost or 0.0) - public_cost
        slack = TOLERANCE_COST + (_price_tolerance(priced, price, numbers["kwh"][1], 3, numbers["price"][1]) if values["cost"] is None and numbers["price"] else 0.0)
        if public_cost > slack if public <= 0.0 else abs(rest) > slack if all_public else rest < LOWEST_PRICE * limits.price_scale * (kwh - public) - slack:
            raise _Wrong("public_cost", "public_cost_mismatch", value=cells["public_cost"].strip())

    percent = values["battery_percent"]
    if percent is not None and percent > MAX_BATTERIES * 100:
        raise _Wrong("battery_percent", "too_high", value=cells["battery_percent"].strip(), limit=MAX_BATTERIES * 100)
    if guest:
        percent = 0.0  # as the history stores a guest's charge
    odometer = values["odometer"]
    if odometer is not None and odometer < 1.0:
        raise _Wrong("odometer", "odometer_zero", value=cells["odometer"].strip())  # what other systems write for not known
    if odometer is not None and odometer > MAX_ODOMETER:
        raise _Wrong("odometer", "too_high", value=cells["odometer"].strip(), limit=MAX_ODOMETER)

    kinds += [kind for kind, amount in (("public_charging", public), ("solar", solar), ("powerwall", battery)) if (amount or 0.0) > 0.0]
    entry: dict[str, Any] = {
        "end": end,
        "emoji": emoji_sorting(" ".join(CHARGING_TYPES[kind]["emoji"] for kind in dict.fromkeys(kinds))),
        "percentage": percent,
        "kWh": kwh,
        "kWh_from_public": public,
        "kWh_from_grid": grid,
        "kWh_from_local_energy": own,
        "solar_kwh_of_local_energy": solar,
        "powerwall_kwh_of_local_energy": battery,
        "cost": cost,
        "public_cost": public_cost,
        "unit": price,
    }
    if unpriced is not None:
        entry["kWh_unpriced"] = min(unpriced, kwh)
    entry = {key: round(value, 1 if key == "percentage" else 3) if isinstance(value, float) else value for key, value in entry.items()}
    if odometer is not None:
        entry["odometer"] = int(odometer)
    if public > 0.0:
        entry["charging_type"] = ["public_charging"]
    if guest:
        entry["guest"] = True
    if offset:
        entry["utc_offset"] = offset
    return start, end, entry


def _header_columns(cells: list[str], known: Words) -> list[tuple[str | None, str, str]]:
    """(internal key or None, name without its unit, unit) of every column."""
    found = []
    for cell in cells:
        name = _clean(cell).strip("\ufeff\"")
        plain, unit = _split_unit(name)
        key = known.columns.get(_fold(name))
        found.append((key, name, "") if key else (known.columns.get(_fold(plain)), name, unit))
    return found


def parse_csv(content: bytes, known: Words, limits: Limits) -> Parsed:
    """Read a file. Every line is read, so all that is wrong is told at once (the first thing in each line)."""
    parsed = Parsed()
    best: tuple[int, str, list, list, Problem | None] | None = None
    for text in _decode(content):
        separator, lines, problem = _lines(text)
        columns = _header_columns(lines[0][1], known) if lines else []
        score = sum(1 for key, _name, _unit in columns if key)
        if best is None or score > best[0]:
            best = (score, separator, lines, columns, problem)
    _score, separator, lines, columns, problem = best
    if problem is not None:
        parsed.problems.append(problem)
        return parsed
    header_line = lines[0][0] if lines else 1
    keys = [key for key, _name, _unit in columns]
    for key, name, unit in columns:
        if key is None:
            if name:
                parsed.unused.append(name[:60])
        elif (expected := _unit_problem(key, unit, limits)) is not None:
            parsed.problems.append(Problem(header_line, name, "unit", {"expected": expected}))
    for key in COLUMNS:
        if keys.count(key) > 1:
            parsed.problems.append(Problem(header_line, key, "twice"))
        elif key in REQUIRED and key not in keys:
            parsed.problems.append(Problem(header_line, key, "missing"))
    if parsed.problems:
        return parsed  # the lines can't be read without their columns
    parsed.lines = len(lines) - 1
    if not 0 < parsed.lines <= MAX_ROWS:
        parsed.problems.append(Problem(header_line, "", "too_many" if parsed.lines else "no_rows", {"count": parsed.lines, "limit": MAX_ROWS}))
        return parsed

    decimal = "," if separator == ";" else "."
    order = _date_order(cell for _line, cells in lines[1:] for key, cell in zip(keys, cells) if key in ("start", "end"))
    for line, cells in lines[1:]:
        try:
            if len(cells) < len(keys) and any(key for key in keys[len(cells):]) or any(cell.strip() for cell in cells[len(keys):]):
                raise _Wrong("", "cells", count=len(cells), expected=len(keys))
            start, end, entry = _entry({key: cell for key, cell in zip(keys, cells) if key}, decimal, order, known, limits)
        except _Wrong as wrong:
            parsed.problems.append(Problem(line, wrong.column, wrong.text, wrong.values))
            continue
        if entry["kWh"] <= 0.0:
            parsed.empty += 1
            continue
        parsed.rows.append(Row(line, start, end, entry))
    return parsed
