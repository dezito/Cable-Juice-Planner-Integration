"""The charging history as a CSV file: the export the user opens in a spreadsheet, and the import of charges from before
Cable Juice Planner (or from its own export).

The files are in <config>/cable_juice_planner_history. The format is in utils/history_csv.py, what an imported charge is part of in
engine/history/imported.py, how an import is stored, or taken back, in coordinator/history_import.py, and what the user can write in
docs/history-csv.md. The history is copied and changed only in the engine's own thread; reading, parsing and writing files is done in
the executor.

An import says what it would do (``dry_run``), and it is all or nothing: a line that is wrong, a backup that can't be written, a file
that is not the one that was checked, or charges that can't be stored, and nothing is added.

One export or import of an instance runs at a time (history_lock()): the unload and the removal of the entry wait for it,
with a time limit for a job that hangs.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..const import DOCS_URL, DOMAIN, LANGUAGES, currency_symbol, normalize_language, price_scale
from ..prices.currency import KRONE_CODES, currency_of_unit, price_currency_of
from ..utils.history_csv import COLUMNS, Currency, Limits, Parsed, Problem, Words, dialect, parse_csv, words, write_csv
from .backup import BACKUP_DIR, async_export
from .downloads import LINK_VALID, FileDownloadView, signed_link

if TYPE_CHECKING:
    from ..coordinator import CJPCoordinator

_LOGGER = logging.getLogger(__name__)

HISTORY_DIR = f"{DOMAIN}_history"
VIEW_URL = f"/api/{DOMAIN}/history"
HISTORY_DOCS_URL = f"{DOCS_URL}history-csv.md"
KEEP_FILES = 5  # exports per instance
MAX_FILE_BYTES = 5 * 1024 * 1024
SHOWN_PROBLEMS = 10
_LOCKS = f"{DOMAIN}_history_locks"
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.csv$", re.ASCII)
_REPORT_RE = re.compile(r".*_company_car_\d{4}-\d{2}_\d{8}_\d{6}\.csv", re.ASCII)  # (company_car.py) no charges an import can read


class HistoryDownloadView(FileDownloadView):
    """Download of an exported history (logged in as an administrator, or the signed link of the notification)."""

    url = VIEW_URL + "/{name}"
    name = f"api:{DOMAIN}:history"
    admin_only = True
    folder = HISTORY_DIR
    pattern = _NAME_RE
    content_type = "text/csv; charset=utf-8"


def history_dir(hass: HomeAssistant) -> str:
    return hass.config.path(HISTORY_DIR)


def history_lock(hass: HomeAssistant, entry_id: str) -> asyncio.Lock:
    """One export or import of an entry at a time. The unload and the removal of the entry wait for it, but not for a job that hangs
    (coordinator.async_close_history())."""
    return hass.data.setdefault(_LOCKS, {}).setdefault(entry_id, asyncio.Lock())


def forget_history_lock(hass: HomeAssistant, entry_id: str) -> None:
    hass.data.get(_LOCKS, {}).pop(entry_id, None)


def _error(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders)


def _check_ready(coordinator: CJPCoordinator) -> None:
    """The databases are loaded by the start: before that the history looks empty, and what is imported would be lost."""
    if coordinator.history_closed:
        raise _error("history_reloading", title=coordinator.title)
    if coordinator.engine is None or not coordinator.started:
        raise _error("history_not_ready", title=coordinator.title)


async def _async_one_at_a_time[T](hass: HomeAssistant, coordinator: CJPCoordinator, work: Callable[[], Awaitable[T]]) -> T:
    """Run an export or import under the lock, in a task of its own: it is finished, or taken back, also when its caller is cancelled.
    The unload cancels the task when it has waited long enough (coordinator.async_close_history())."""

    async def run() -> T:
        async with history_lock(hass, coordinator.entry.entry_id):
            return await work()

    task = hass.async_create_task(run(), f"{coordinator.object_prefix}_history_csv")
    coordinator.history_tasks.add(task)
    task.add_done_callback(coordinator.history_tasks.discard)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as err:
        caller = asyncio.current_task()
        if not (coordinator.history_closed and task.cancelled()) or (caller is not None and caller.cancelling()):
            raise
        raise _error("history_reloading", title=coordinator.title) from err


async def _async_job[T](coordinator: CJPCoordinator, job: Awaitable[T]) -> T:
    """The result of a job in the worker thread. An unload that did not wait closes the thread under the job, which is told as what it
    is, not as the RuntimeError or the cancelled future it gives."""
    try:
        return await job
    except (RuntimeError, asyncio.CancelledError) as err:
        task = asyncio.current_task()
        if not coordinator.history_closed or (isinstance(err, asyncio.CancelledError) and task is not None and task.cancelling()):
            raise
        raise _error("history_reloading", title=coordinator.title) from err


async def _async_read_job(coordinator: CJPCoordinator, name: str, *args: Any) -> Any:
    """The answer of a job that only reads the history."""
    result = await _async_job(coordinator, coordinator.async_run_job(name, *args))
    if result.error is not None:
        raise _error("action_failed", error=str(result.error)) from result.error
    return result.value


def price_currency(hass: HomeAssistant, coordinator: CJPCoordinator) -> Currency:
    """The currency the price sensors say, never Home Assistant's own setting (it is EUR by default). When they do not say one it is not
    known: an export names none, and an import takes any currency but no subunit (øre, cents)."""
    options, get_state = coordinator.entry.options, hass.states.get
    code = price_currency_of(options, get_state, hass.config.currency)
    # a sensor that only says "kr" does not say which krone: it follows the last argument, so every krone it can be is accepted
    codes = {price_currency_of(options, get_state, krone) for krone in KRONE_CODES} | {code}
    label = currency_symbol(code) or ""

    def accepts(given: str) -> bool:
        named = currency_of_unit(f"{given}/kWh") if "/" not in given else None
        return named is not None and (code is None or named in codes or given.casefold().rstrip(".") == label.casefold())

    return Currency(label, accepts)


# ---------------------------------------------------------------------- #
# Export
# ---------------------------------------------------------------------- #


def _write(folder: str, prefix: str, now: datetime.datetime, content: bytes, kind: str = "history") -> str:
    """Write the file whole or not at all, and remove the instance's oldest exports of its kind ("history", or the report of a month:
    company_car.py). The file's name (blocking)."""
    os.makedirs(folder, exist_ok=True)
    # a second later while there is a file with that time: another export is never written over
    while os.path.exists(path := os.path.join(folder, name := f"{prefix}_{kind}_{now.strftime('%Y%m%d_%H%M%S')}.csv")):
        now += datetime.timedelta(seconds=1)
    try:
        with open(f"{path}.tmp", "wb") as file:
            file.write(content)
        os.replace(f"{path}.tmp", path)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(f"{path}.tmp")
        raise
    try:
        # only the names an export gives: never a file the user put here for an import. The one just written is kept whatever its
        # time is (the clock is set back in the autumn)
        old = sorted(file for file in os.listdir(folder) if file != name and re.fullmatch(rf"{re.escape(f'{prefix}_{kind}')}_\d{{8}}_\d{{6}}\.csv", file))
        for file in old[:max(len(old) - KEEP_FILES + 1, 0)]:
            os.remove(os.path.join(folder, file))
    except OSError as err:  # the new file is there: the old ones go at the next export
        _LOGGER.warning("Could not remove the old exports in %s: %s", HISTORY_DIR, err)
    return name


async def async_export_history(hass: HomeAssistant, coordinator: CJPCoordinator) -> tuple[str, int]:
    """Write the charging history as CSV. The file's name (in history_dir) and its number of charges."""
    return await _async_one_at_a_time(hass, coordinator, lambda: _async_export(hass, coordinator))


async def _async_export(hass: HomeAssistant, coordinator: CJPCoordinator) -> tuple[str, int]:
    _check_ready(coordinator)
    history = await _async_read_job(coordinator, "history_rows")
    language = normalize_language(coordinator.config.get("language"))
    content, rows = await hass.async_add_executor_job(
        write_csv, history, language, coordinator.t, dt_util.get_default_time_zone(), price_currency(hass, coordinator).label
    )
    if not rows:
        raise _error("history_empty", title=coordinator.title)
    name = await _async_write(hass, coordinator, content, "history")
    _LOGGER.info("Exported %s charges of %s to %s/%s", rows, coordinator.title, HISTORY_DIR, name)
    return name, rows


async def _async_write(hass: HomeAssistant, coordinator: CJPCoordinator, content: bytes, kind: str) -> str:
    try:
        return await hass.async_add_executor_job(
            _write, history_dir(hass), coordinator.object_prefix, dt_util.now().replace(tzinfo=None), content, kind
        )
    except OSError as err:
        raise _error("history_write_failed", folder=HISTORY_DIR, error=str(err.strerror or err)) from err


def _download(hass: HomeAssistant, name: str) -> str:
    """The link to a file as markdown, its name without the http integration."""
    url = signed_link(hass, VIEW_URL, name)
    return f'<a href="{url}" target="_blank" download="{name}">⬇️ {name}</a>' if url else f"`{HISTORY_DIR}/{name}`"


def notify_export(hass: HomeAssistant, coordinator: CJPCoordinator, name: str, rows: int, link: bool) -> None:
    """link: a person asked for the file. An automation gets only its name: no link that opens the history lies in a notification
    that nobody waits for."""
    file = f"{HISTORY_DIR}/{name}"
    if link:
        text = coordinator.t("ui.history_csv.exported", download=_download(hass, name), file=file, rows=rows, hours=int(LINK_VALID.total_seconds() // 3600))
    else:
        text = coordinator.t("ui.history_csv.exported_file", file=file, rows=rows)
    persistent_notification.async_create(
        hass, text, title=f"📄{coordinator.title}", notification_id=f"{coordinator.object_prefix}_history_export"
    )


# ---------------------------------------------------------------------- #
# Import
# ---------------------------------------------------------------------- #


@lru_cache(maxsize=1)
def _known_words() -> Words:
    """The names of the columns and the charging types in every language (blocking the first time)."""
    folder = Path(__file__).parent.parent / "texts"
    return words(json.loads((folder / f"{language}.json").read_text(encoding="utf-8")) for language in LANGUAGES)


def list_history_files(folder: str) -> list[str]:
    """The CSV files an import can read, the newest first (blocking). Not the reports of a company car, which are in the folder too."""
    if not os.path.isdir(folder):
        return []
    files = [(os.path.getmtime(path), name) for name in os.listdir(folder) if _NAME_RE.fullmatch(name) and not _REPORT_RE.fullmatch(name) and os.path.isfile(path := os.path.join(folder, name))]
    return [name for _changed, name in sorted(files, reverse=True)]


def _read(folder: str, name: str, limits: Limits, checked_hash: str | None) -> tuple[Parsed, str]:
    """Read and check a file: (what it holds, the SHA-256 of its content) (blocking). checked_hash: the one of the check that was
    confirmed; a file with another content is not the file that was seen, and raises."""
    if not _NAME_RE.fullmatch(name):
        raise _error("history_invalid_name", name=name)
    path = os.path.join(folder, name)
    if not os.path.isfile(path):
        raise _error("history_not_found", path=f"{HISTORY_DIR}/{name}")
    try:
        with open(path, "rb") as file:
            content = file.read(MAX_FILE_BYTES + 1)
        if len(content) > MAX_FILE_BYTES:
            raise _error("history_too_large", name=name, limit=str(MAX_FILE_BYTES // 1024 // 1024))
        file_hash = hashlib.sha256(content).hexdigest()
        if checked_hash is not None and checked_hash.lower() != file_hash:
            raise _error("history_file_changed", name=name)
        return parse_csv(content, _known_words(), limits), file_hash
    except HomeAssistantError:
        raise
    except Exception as err:  # noqa: BLE001 - a broken file, whatever is wrong with it, is told to the user
        raise _error("history_unreadable", name=name, error=str(err)) from err


def _plain(value: Any) -> str:
    """A text of the file as it can be shown in a message."""
    text = re.sub(r"[\s`|<>\[\]]+", " ", str(value)).strip()
    return text if len(text) <= 40 else f"{text[:40]}…"


def _problem_text(t: Callable[..., str], problem: Problem) -> str:
    column = t(f"ui.history_csv.columns.{problem.column}") if problem.column in COLUMNS else _plain(problem.column)
    values = {key: _plain(value) for key, value in problem.values.items()}
    return t("ui.history_csv.line", line=problem.line, text=t(f"ui.history_csv.problems.{problem.text}", column=column, **values))


def _problem_lines(t: Callable[..., str], problems: list[Problem]) -> list[str]:
    lines = [_problem_text(t, problem) for problem in problems[:SHOWN_PROBLEMS]]
    if len(problems) > SHOWN_PROBLEMS:
        lines.append(t("ui.history_csv.more_problems", count=len(problems) - SHOWN_PROBLEMS))
    return lines


def _totals_lines(t: Callable[..., str], result: dict[str, Any], decimal: str, currency: str) -> list[str]:
    """The period and the sums of the charges, as the user writes numbers: a file in Wh, in øre or with the month first is seen here."""
    totals = result["totals"]
    if totals is None:
        return []

    def number(value: float, decimals: int) -> str:
        return f"{value:.{decimals}f}".replace(".", decimal)

    cost = "–"
    if totals["cost"] is not None:
        cost = f"{number(totals['cost'], 2)} {currency}".rstrip()
        if totals["kwh_without_price"]:
            cost += " + ?"
        if totals["price"] is not None:
            cost += f" ({number(totals['price'], 2)} {f'{currency}/' if currency else '/'}kWh)"
    lines = [
        t("ui.history_csv.totals.period", start=totals["from"], end=totals["to"]),
        t("ui.history_csv.totals.sums", kwh=number(totals["kwh"], 1), cost=cost),
    ]
    if result["dry_run"]:
        lines.append(t("ui.history_csv.totals.check"))
    return lines


def _report(t: Callable[..., str], result: dict[str, Any], decimal: str, currency: str) -> str:
    """The result of a check or an import as a markdown list in the user's language."""
    if result["wrong"]:
        first = t("ui.history_csv.result_wrong", count=result["wrong"], file=result["file"])
    elif result["dry_run"]:
        first = t("ui.history_csv.result_check", count=result["can_be_added"], file=result["file"])
    else:
        first = t("ui.history_csv.result_added", count=result["added"], file=result["file"])
    lines = result["problems"][:] or _totals_lines(t, result, decimal, currency)
    lines += [t(f"ui.history_csv.skipped.{reason}", count=count) for reason, count in result["skipped"].items()]
    lines += [t(f"ui.history_csv.unknown.{name}", count=count) for name, count in result["unknown"].items()]
    if result["unused_columns"]:
        lines.append(t("ui.history_csv.unused_columns", columns=", ".join(_plain(name) for name in result["unused_columns"])))
    if result["backup"]:
        lines.append(t("ui.history_csv.backup", file=result["backup"]))
    return "\n".join([f"**{first}**", "", *(f"- {line}" for line in lines)]).strip()


async def async_import_history(
    hass: HomeAssistant, coordinator: CJPCoordinator, name: str, dry_run: bool = True, file_hash: str | None = None,
) -> dict[str, Any]:
    """Check a file, or (dry_run False) add its charges to the history. What happened, for the user and as a service response.

    file_hash: the "file_hash" of the dry run that was looked at; without dry_run a file with another content raises."""
    return await _async_one_at_a_time(hass, coordinator, lambda: _async_import(hass, coordinator, name, dry_run, file_hash))


async def _async_import(hass: HomeAssistant, coordinator: CJPCoordinator, name: str, dry_run: bool, file_hash: str | None) -> dict[str, Any]:
    _check_ready(coordinator)
    t = coordinator.t
    currency = price_currency(hass, coordinator)
    battery = coordinator.config["ev_car"].get("battery_size")
    limits = Limits(
        now=dt_util.now().replace(tzinfo=None), tz=dt_util.get_default_time_zone(), battery_kwh=float(battery) if battery else None,
        distance_unit=t("ui.common.distance_type"), currency=currency, price_scale=price_scale(coordinator.config),
    )
    parsed, content_hash = await hass.async_add_executor_job(_read, history_dir(hass), name, limits, None if dry_run else file_hash)
    placed = await _async_read_job(coordinator, "import_history_rows", parsed.rows, True)
    problems = sorted([*parsed.problems, *placed["problems"]], key=lambda problem: problem.line)
    skipped = {**placed["skipped"], **({"nothing": parsed.empty} if parsed.empty else {})}
    backup = None
    added = 0
    if not dry_run:
        if problems:
            raise _error("history_rows_wrong", file=name, problems="\n".join(f"- {line}" for line in _problem_lines(t, problems)))
        if placed["added"]:
            # the history as it was is kept: an import by mistake can be undone. The import adds to the analysis database
            in_use = {"analysis": await _async_read_job(coordinator, "stored_analysis")}
            try:
                backup = f"{BACKUP_DIR}/{await async_export(hass, coordinator.entry, 'before_history_import', in_use)}"
            except Exception as err:  # noqa: BLE001 - without it nothing is imported, whatever the reason
                raise _error("history_backup_failed", error=str(err)) from err
            # (nothing is awaited after this but what follows a failure: an unload can't cut off the answer of charges that were added)
            try:
                placed = await _async_job(coordinator, coordinator.async_import_history_rows(parsed.rows))
            except HomeAssistantError:
                raise
            except Exception as err:  # noqa: BLE001
                raise _error("history_import_failed", error=str(err)) from err
            if placed["problems"]:  # something was recorded in between
                raise _error("history_rows_wrong", file=name, problems="\n".join(f"- {line}" for line in _problem_lines(t, placed["problems"])))
            skipped = {**placed["skipped"], **({"nothing": parsed.empty} if parsed.empty else {})}
            added = placed["added"]
    result = {
        "dry_run": dry_run,
        "file": f"{HISTORY_DIR}/{name}",
        "file_hash": content_hash,
        "rows": parsed.lines,
        "can_be_added": 0 if problems else placed["added"],
        "added": added,
        "skipped": skipped,
        "wrong": len(problems),
        "problems": _problem_lines(t, problems),
        "totals": None if problems else placed["totals"],
        "unknown": placed["unknown"],
        "unused_columns": parsed.unused,
        "backup": backup,
    }
    result["text"] = _report(t, result, dialect(normalize_language(coordinator.config.get("language")))[1], currency.label)
    return result


def notify_import(hass: HomeAssistant, coordinator: CJPCoordinator, result: dict[str, Any]) -> None:
    persistent_notification.async_create(
        hass, result["text"], title=f"📄{coordinator.title}", notification_id=f"{coordinator.object_prefix}_history_import"
    )
