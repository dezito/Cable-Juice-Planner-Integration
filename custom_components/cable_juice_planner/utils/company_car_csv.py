"""The monthly report of a company car as CSV (engine/history/company_car.py makes the numbers, docs/company-car.md describes the file).

Pure functions (no Home Assistant). Written like the export of the charging history (history_csv.py): the same separator, decimal sign and
times, an empty cell for what is not known (never 0), and no text a spreadsheet takes for a formula. First one line per charge and the line
with the totals; after an empty line the car, the month and how the numbers were made.
"""
from __future__ import annotations

import csv
import datetime
import io
from collections.abc import Callable
from typing import Any

from .history_csv import TIME_FORMAT, both_offsets, dialect, local_offsets, safe_text


def number(value: float | None, decimal: str, decimals: int = 3) -> str:
    """"" when it is not known."""
    if value is None:
        return ""
    text = f"{value:.{decimals}f}"
    if float(text) == 0.0:
        text = text.removeprefix("-")
    return text.replace(".", decimal)


def rate_text(rate: float | None, decimal: str) -> str:
    """A rate as it was entered, with at least two decimals."""
    if rate is None:
        return ""
    whole, _, rest = f"{rate:.5f}".rstrip("0").partition(".")
    return f"{whole}{decimal}{rest.ljust(2, '0')}"


def notes(report: dict[str, Any], decimal: str, t: Callable[..., str]) -> list[str]:
    """What the reader must know about this month; the fixed explanations are in write_report()."""
    found = []
    if report["rate"] is None:
        found.append(t("ui.company_car.notes.no_rate"))
    if report["kwh_without_price"] > 0.0:
        found.append(t("ui.company_car.notes.unpriced", kwh=number(report["kwh_without_price"], decimal)))
    if report["left_out"]:
        found.append(t("ui.company_car.notes.left_out", count=report["left_out"]))
    if report["several"]:
        found.append(t("ui.company_car.notes.several"))
    if report["unfinished"]:
        found.append(t("ui.company_car.notes.unfinished"))
    return found


def write_report(report: dict[str, Any], car: str, language: str, t: Callable[..., str], tz: datetime.tzinfo | None, currency: str) -> bytes:
    """report: company_car_report() of the engine. currency: "" when the price sensors do not say one, and then none is written."""
    separator, decimal = dialect(language)
    per_kwh = f"{currency}/kWh" if currency else ""

    def name(key: str, unit: str = "") -> str:
        return safe_text(t(key) + (f" ({unit})" if unit else ""))

    def line(first: list[str], amounts: dict[str, Any]) -> list[str]:
        return [
            *first, number(amounts["kwh"], decimal), number(amounts["unpriced"], decimal), number(amounts["cost"], decimal), rate_text(report["rate"], decimal),
            number(amounts["reimbursement"], decimal), number(amounts["difference"], decimal),
        ]

    columns = "ui.history_csv.columns"
    rows = [[
        name(f"{columns}.start"), name(f"{columns}.utc_offset"), name(f"{columns}.end"), name(f"{columns}.kwh", "kWh"), name(f"{columns}.unpriced_kwh", "kWh"),
        name(f"{columns}.cost", currency), name("ui.company_car.rate", per_kwh), name("ui.company_car.reimbursement", currency), name("ui.company_car.difference", currency),
    ]]
    for charge in report["lines"]:
        end = charge["end"]
        rows.append(line([
            charge["start"].strftime(TIME_FORMAT), both_offsets(local_offsets(charge["start"], tz)) or "", "" if end is None else end.strftime(TIME_FORMAT),
        ], charge))
    rows += [
        line([name("ui.common.total"), "", ""], {**report, "unpriced": report["kwh_without_price"]}),
        [],
        [name("ui.company_car.car"), safe_text(car)],
        [name("ui.charging_history_combine_and_set.month"), report["month"]],
        *([safe_text(text)] for text in (*notes(report, decimal, t), *(t(f"ui.company_car.notes.{key}") for key in ("energy", "month", "difference")))),
    ]
    buffer = io.StringIO(newline="")
    csv.writer(buffer, delimiter=separator, lineterminator="\r\n").writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")
