"""The monthly report of a company car as a CSV file: the button, the action and Configure all come here.

The files are in the folder of the charging history's export (history_transfer.py), with its download link (administrators only) and its
lock: one export at a time, which an unload waits for. What is in the report is made in the engine's own thread (engine/history/company_car.py),
the file is written in the executor. Nothing is sent anywhere.
"""
from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..const import is_company_car, normalize_language
from ..engine.history.company_car import MONTH_RE, month_before, month_of
from ..utils.company_car_csv import notes, number, write_report
from ..utils.history_csv import dialect
from .downloads import LINK_VALID
from .history_transfer import HISTORY_DIR, _async_one_at_a_time, _async_read_job, _async_write, _check_ready, _download, _error, price_currency

if TYPE_CHECKING:
    from ..coordinator import CJPCoordinator

_LOGGER = logging.getLogger(__name__)

SHOWN_MONTHS = 13  # the months Configure offers


def last_month() -> str:
    return month_before(month_of(dt_util.now()))


def months_to_choose() -> list[str]:
    """This month and the ones before it, the newest first."""
    months = [month_of(dt_util.now())]
    while len(months) < SHOWN_MONTHS:
        months.append(month_before(months[-1]))
    return months


async def async_export_company_car(hass: HomeAssistant, coordinator: CJPCoordinator, month: str | None = None, rate: float | None = None) -> dict[str, Any]:
    """Write the report of a month (default: the one before this). rate: what a month that is over was reimbursed with, kept for it.
    {"file", "month", "rows" and the sums of the report}."""
    return await _async_one_at_a_time(hass, coordinator, lambda: _async_export(hass, coordinator, month or last_month(), rate))


async def _async_export(hass: HomeAssistant, coordinator: CJPCoordinator, month: str, rate: float | None) -> dict[str, Any]:
    _check_ready(coordinator)
    now = dt_util.now()
    if not MONTH_RE.fullmatch(month) or month > month_of(now):
        raise _error("company_car_month", month=month)
    if rate is not None and (not math.isfinite(rate) or rate <= 0.0 or month == month_of(now)):
        raise _error("company_car_rate")
    # off: nothing is written, also when the month has a rate from before. Only a rate given now makes the report, such as the last month's
    # after the car is handed back (docs/company-car.md)
    if rate is None and not is_company_car(coordinator.config):
        raise _error("company_car_off", title=coordinator.title)
    report = await _async_read_job(coordinator, "company_car_report", month, rate)
    if not report["lines"]:
        raise _error("company_car_empty", title=coordinator.title, month=month)
    language = normalize_language(coordinator.config.get("language"))
    currency = price_currency(hass, coordinator).label
    content = await hass.async_add_executor_job(
        write_report, report, coordinator.title, language, coordinator.t, dt_util.get_default_time_zone(), currency
    )
    name = await _async_write(hass, coordinator, content, f"company_car_{month}")
    _LOGGER.info("Exported the company car report of %s for %s to %s/%s", coordinator.title, month, HISTORY_DIR, name)
    sums = {key: report[key] for key in ("kwh", "kwh_without_price", "cost", "rate", "reimbursement", "difference", "left_out", "unfinished")}
    decimal = dialect(language)[1]
    return {
        "file": f"{HISTORY_DIR}/{name}", "month": month, "rows": len(report["lines"]), **sums,
        "text": _text(coordinator, report, decimal, currency),
    }


def _text(coordinator: CJPCoordinator, report: dict[str, Any], decimal: str, currency: str) -> str:
    """The sums and what must be known about them, as markdown."""

    def money(value: float | None) -> str:
        return "–" if value is None else f"{number(value, decimal, 2)} {currency}".rstrip()

    t = coordinator.t
    lines = [
        f"{t('ui.history_csv.columns.kwh')}: {number(report['kwh'], decimal, 2)} kWh", f"{t('ui.history_csv.columns.cost')}: {money(report['cost'])}",
        f"{t('ui.company_car.reimbursement')}: {money(report['reimbursement'])}", f"{t('ui.company_car.difference')}: {money(report['difference'])}",
        *notes(report, decimal, t),
    ]
    return "\n".join(f"- {line}" for line in lines)


def notify_company_car(hass: HomeAssistant, coordinator: CJPCoordinator, result: dict[str, Any], link: bool) -> None:
    """link: a person asked for the file, see notify_export()."""
    file = result["file"]
    if link:
        text = coordinator.t(
            "ui.company_car.exported", month=result["month"], sums=result["text"], download=_download(hass, file.removeprefix(f"{HISTORY_DIR}/")), file=file,
            hours=int(LINK_VALID.total_seconds() // 3600),
        )
    else:
        text = coordinator.t("ui.company_car.exported_file", month=result["month"], sums=result["text"], file=file)
    persistent_notification.async_create(hass, text, title=f"🚘{coordinator.title}", notification_id=f"{coordinator.object_prefix}_company_car_export")
