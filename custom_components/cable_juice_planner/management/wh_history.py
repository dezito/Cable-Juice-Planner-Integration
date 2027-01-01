"""The repair "old charges are 1000 times too high": charges counted from a kWh meter in Wh before its unit was read.

Which charges, and what is corrected with them, is decided in engine/history/wh_repair.py. Here is what the user meets: the repair is
raised only while there are charges that are certainly wrong, its first page shows every one of them with what it becomes, and a Submit

1. looks again: when it is not exactly what was shown, nothing is changed and the new list is shown;
2. writes a backup of the entry and reads it back: without the charges and the economy in it as they are now, nothing is changed;
3. corrects and stores them (coordinator/wh_repair.py), all or nothing.

Importing that backup undoes it. An Ignore keeps the charges as they are.
"""
from __future__ import annotations

import datetime
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.json import json_bytes
from homeassistant.util.json import json_loads

from ..const import DOMAIN, normalize_language
from ..utils.history_csv import dialect
from .backup import BACKUP_DIR, async_export, backup_dir, load_backup
from .history_transfer import _async_job, _async_one_at_a_time, _async_read_job, _check_ready, price_currency

if TYPE_CHECKING:
    from ..coordinator import CJPCoordinator

_LOGGER = logging.getLogger(__name__)

WH_HISTORY_ISSUE = "history_counted_in_wh"


def wh_history_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{WH_HISTORY_ISSUE}"


def _error(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders)


@callback
def async_note_wh_history(hass: HomeAssistant, entry: ConfigEntry, found: dict[str, Any]) -> None:
    """Raise the repair while there are charges to correct, delete it when there are none. Raising it again keeps the user's Ignore."""
    if not found["count"]:
        async_remove_wh_history_issue(hass, entry.entry_id)
        return
    ir.async_create_issue(
        hass, DOMAIN, wh_history_issue_id(entry.entry_id), config_entry_id=entry.entry_id, is_fixable=True, is_persistent=False,
        severity=ir.IssueSeverity.WARNING, translation_key=WH_HISTORY_ISSUE, translation_placeholders={"name": entry.title},
        data={"kind": WH_HISTORY_ISSUE, "entry_id": entry.entry_id},
    )


@callback
def async_remove_wh_history_issue(hass: HomeAssistant, entry_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, wh_history_issue_id(entry_id))


def _ready_coordinator(hass: HomeAssistant, entry_id: str) -> CJPCoordinator:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        raise _error("history_not_ready", title=entry.title if entry is not None else entry_id)
    _check_ready(entry.runtime_data)
    return entry.runtime_data


async def async_preview(hass: HomeAssistant, entry_id: str) -> tuple[dict[str, Any] | None, str]:
    """(what a repair would change, None when there is nothing to change; the same as the text of the repair)."""
    coordinator = _ready_coordinator(hass, entry_id)
    preview = await _async_read_job(coordinator, "wh_history_preview")
    if not preview or not preview["changes"]:
        if preview:
            async_remove_wh_history_issue(hass, entry_id)
        return None, ""
    return preview, _preview_text(coordinator, preview)


async def async_repair(hass: HomeAssistant, entry_id: str, fingerprint: str) -> dict[str, Any] | None:
    """Back up and correct the charges of the preview with this fingerprint. None: it is not what is there now, nothing is changed."""
    coordinator = _ready_coordinator(hass, entry_id)
    return await _async_one_at_a_time(hass, coordinator, lambda: _async_repair(hass, coordinator, fingerprint))


async def _async_repair(hass: HomeAssistant, coordinator: CJPCoordinator, fingerprint: str) -> dict[str, Any] | None:
    _ready_coordinator(hass, coordinator.entry.entry_id)  # (again: it waited for its turn)
    preview = await _async_read_job(coordinator, "wh_history_preview")
    if not preview or not preview["changes"] or preview["fingerprint"] != fingerprint:
        return None
    try:
        now = await _async_read_job(coordinator, "wh_history_databases")
        name = await async_export(hass, coordinator.entry, "before_wh_repair", current=now["databases"])
        await hass.async_add_executor_job(_check_backup, backup_dir(hass), name, now["databases"])
    except Exception as err:  # noqa: BLE001 - without it nothing is changed, whatever the reason
        raise _error("wh_repair_backup_failed", error=str(err)) from err
    file = f"{BACKUP_DIR}/{name}"
    try:
        result = await _async_job(coordinator, coordinator.async_repair_wh_history(fingerprint, now["digest"], file))
    except HomeAssistantError:
        raise
    except Exception as err:  # noqa: BLE001
        raise _error("wh_repair_failed", error=str(err)) from err
    if not result["repaired"]:
        return None  # something was recorded in between
    result["backup"] = file
    _LOGGER.warning("Corrected %s charges of %s that were counted in Wh. The history as it was is in %s", result["repaired"], coordinator.title, result["backup"])
    persistent_notification.async_create(
        hass, _done_text(coordinator, result), title=f"🔧{coordinator.title}", notification_id=f"{coordinator.object_prefix}_wh_repair"
    )
    return result


def _check_backup(folder: str, name: str, current: dict[str, Any]) -> None:
    """Read the backup back: it must hold all of the charging history and the economy as the engine has them (blocking)."""
    stored = load_backup(folder, name).get("databases") or {}
    for database, encoded in current.items():
        if stored.get(database) != json_loads(json_bytes(encoded)):  # (as JSON has it: a number that is none is null there)
            raise ValueError(f"{name} does not hold the database {database} as it is now")


# the texts ------------------------------------------------------------------ #


class _Words:
    """Numbers and times as the user writes them."""

    def __init__(self, coordinator: CJPCoordinator) -> None:
        self.t = coordinator.t
        self.decimal = dialect(normalize_language(coordinator.config.get("language")))[1]
        self.currency = price_currency(coordinator.hass, coordinator).label

    def number(self, value: float, decimals: int) -> str:
        return f"{value:.{decimals}f}".replace(".", self.decimal)

    def kwh(self, value: float) -> str:
        return self.number(value, 0 if value >= 1000 else 1)

    def cost(self, value: float | None) -> str:
        return "–" if value is None else f"{self.number(value, 2)} {self.currency}".rstrip()

    def total(self, items: list[dict[str, Any]], key: str) -> float | None:
        known = [item[key] for item in items if item[key] is not None]
        return sum(known) if known else None

    @staticmethod
    def day(moment: datetime.datetime) -> str:
        return moment.strftime("%Y-%m-%d")

    @staticmethod
    def span(item: dict[str, Any]) -> str:
        return f"{item['start'].strftime('%Y-%m-%d %H:%M')}–{item['end'].strftime('%H:%M')}"

    def sums(self, items: list[dict[str, Any]]) -> dict[str, str]:
        return {
            "start": self.day(items[0]["start"]), "end": self.day(items[-1]["end"]),
            "kwh_before": self.kwh(sum(item["kwh_before"] for item in items)), "kwh_after": self.kwh(sum(item["kwh_after"] for item in items)),
            "cost_before": self.cost(self.total(items, "cost_before")), "cost_after": self.cost(self.total(items, "cost_after")),
        }


def _preview_text(coordinator: CJPCoordinator, preview: dict[str, Any]) -> str:
    words, changes, doubtful = _Words(coordinator), preview["changes"], preview["doubtful"]
    t = words.t
    lines = [
        t("ui.wh_repair.found", count=len(changes), **words.sums(changes)), "",
        f"<details><summary>{t('ui.wh_repair.list', count=len(changes))}</summary>", "",
        *(
            f"- {words.span(item)}: {words.kwh(item['kwh_before'])} → **{words.kwh(item['kwh_after'])} kWh**, "
            f"{words.cost(item['cost_before'])} → **{words.cost(item['cost_after'])}**"
            for item in reversed(changes)
        ),
        "", "</details>",
    ]
    if doubtful:
        lines += ["", t("ui.wh_repair.doubtful", count=len(doubtful)), ""]
        lines += [f"- {words.span(item)}: {words.kwh(item['kwh'])} kWh, {words.cost(item['cost'])}. {t('ui.wh_repair.' + item['reason'])}" for item in reversed(doubtful)]
    return "\n".join(lines)


def _done_text(coordinator: CJPCoordinator, result: dict[str, Any]) -> str:
    words = _Words(coordinator)
    t = words.t
    lines = [t("ui.wh_repair.done", count=result["repaired"], **words.sums(result["changes"]))]
    if result["what_if_dropped"]:
        lines.append(t("ui.wh_repair.what_if_dropped"))
    if result["left_out_windows"]:
        lines.append(t("ui.wh_repair.left_out", count=result["left_out_windows"]))
    if result["doubtful"]:
        lines.append(t("ui.wh_repair.doubtful_left", count=len(result["doubtful"])))
    lines.append(t("ui.wh_repair.backup", file=result["backup"]))
    return "\n\n".join(lines)
