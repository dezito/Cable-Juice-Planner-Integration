"""Export and import of a Cable Juice Planner instance (databases, settings and configuration).

A backup is one JSON file in <config>/cable_juice_planner_backups. It is written by the export_data
service/button and automatically when an entry is deleted, and it is restored by the
import_data service, the options flow or (for a new entry) the config flow.

The settings are stored as entity states (the strings the entities restore from), so the
entities validate an imported value exactly like their own last state.
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.json import save_json
from homeassistant.helpers.restore_state import StoredState, async_get as async_get_restore_data
from homeassistant.util import dt as dt_util
from homeassistant.util.json import load_json

from ..const import CONF_CAR_NAME, CONF_ENTITY_PREFIX, DB_NAMES, DOMAIN, HISTORY_DAYS_VERSION, default_options, object_prefix, upgrade_history_days, upgrade_options
from .storage import CJPStorage

_LOGGER = logging.getLogger(__name__)

BACKUP_DIR = f"{DOMAIN}_backups"
BACKUP_FORMAT = 1


def backup_options(backup: dict) -> dict:
    """The options of a backup in the current form. "options_version" is the entry minor version the options were written with;
    a backup without it was written before it existed (older than HISTORY_DAYS_VERSION)."""
    options = backup.get("options")
    if not isinstance(options, dict):
        return {}
    version = backup.get("options_version")
    version = version if type(version) is int else HISTORY_DAYS_VERSION - 1  # (type: True is an int for isinstance)
    return upgrade_options(upgrade_history_days(options, version))


# entities whose state is part of the backup (the settings, the rest is in the runtime database)
SETTINGS_PLATFORMS = ("number", "switch", "select", "time", "datetime")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json$")


def backup_dir(hass: HomeAssistant) -> str:
    return hass.config.path(BACKUP_DIR)


@callback
def async_get_stored_state(hass: HomeAssistant, entity_id: str) -> StoredState | None:
    """The state the restore state helper stored for entity_id, also when the entity is not loaded.

    Home Assistant 2026.11 indexes the stored states by entity registry id and replaced
    RestoreStateData.last_states with async_get_stored_state; older versions only have last_states.
    """
    data = async_get_restore_data(hass)
    if (get_stored_state := getattr(data, "async_get_stored_state", None)) is not None:
        return get_stored_state(entity_id)
    return data.last_states.get(entity_id)


def _collect_settings(hass: HomeAssistant, entry_id: str) -> dict[str, str]:
    """platform.key -> state of the entry's settings entities (last stored state when unloaded)."""
    ent_reg = er.async_get(hass)
    settings: dict[str, str] = {}
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry_id):
        key = f"{reg_entry.domain}.{reg_entry.unique_id.removeprefix(f'{entry_id}_')}"
        if reg_entry.domain not in SETTINGS_PLATFORMS or key == "select.car_charger":
            continue  # (the charger the car is on is where it is, not a setting)
        state = hass.states.get(reg_entry.entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            stored = async_get_stored_state(hass, reg_entry.entity_id)
            state = stored.state if stored else None
        if state is not None and state.state not in ("unknown", "unavailable"):
            settings[key] = state.state
    return settings


async def async_export(
    hass: HomeAssistant, entry: ConfigEntry, reason: str = "export", in_use: dict[str, Any] | None = None, current: dict[str, Any] | None = None
) -> str:
    """Write the backup of entry, returns the file name (in backup_dir). in_use: encoded databases of the engine, written when they are not
    stored (never saved, or the file became corrupt): a restore leaves a database alone that is not in the backup. current: encoded
    databases that are written instead of the stored ones."""
    if entry.state is ConfigEntryState.LOADED:
        storage = entry.runtime_data.storage
    else:
        storage = CJPStorage(hass, entry.entry_id)
    now = dt_util.now()
    prefix = entry.data.get(CONF_ENTITY_PREFIX, "")
    backup = {
        "integration": DOMAIN,
        "format": BACKUP_FORMAT,
        "created": now.isoformat(timespec="seconds"),
        "reason": reason,
        "title": entry.title,
        CONF_ENTITY_PREFIX: prefix,
        CONF_CAR_NAME: entry.data.get(CONF_CAR_NAME, ""),
        # in the form of HISTORY_DAYS_VERSION also for an entry not migrated yet (one that is not loaded, deleted, ...)
        "options": upgrade_history_days(entry.options, entry.minor_version),
        "options_version": max(entry.minor_version, HISTORY_DAYS_VERSION),  # (a newer minor version: a downgrade)
        "settings": _collect_settings(hass, entry.entry_id),
        "databases": await storage.async_load_raw(),
    }
    backup["databases"] = {**(in_use or {}), **backup["databases"], **(current or {})}
    suffix = "" if reason == "export" else f"_{reason}"
    name = f"{object_prefix(prefix)}_{now.strftime('%Y%m%d_%H%M%S')}{suffix}.json"
    folder = backup_dir(hass)

    def _write() -> None:
        os.makedirs(folder, exist_ok=True)
        save_json(os.path.join(folder, name), backup, atomic_writes=True)

    await hass.async_add_executor_job(_write)
    _LOGGER.info("Exported Cable Juice Planner %s to %s", entry.title, os.path.join(BACKUP_DIR, name))
    return name


def list_backups(folder: str) -> dict[str, str]:
    """File name -> label of the Cable Juice Planner backups, newest first (blocking)."""
    if not os.path.isdir(folder):
        return {}
    found = []
    for name in os.listdir(folder):
        if not _NAME_RE.match(name):
            continue
        try:
            backup = load_backup(folder, name)
        except HomeAssistantError as err:
            if err.translation_key == "backup_unsupported_format":
                _LOGGER.warning(
                    "Backup %s is not offered: this version of Cable Juice Planner can't read its format (%s)",
                    name, (err.translation_placeholders or {}).get("format"),
                )
            continue
        databases = ", ".join(sorted(backup.get("databases") or {})) or "-"
        label = f"{backup.get('title', name)} - {backup.get('created', '?')[:16].replace('T', ' ')} ({databases})"
        found.append((backup.get("created", ""), name, label))
    return {name: label for _created, name, label in sorted(found, reverse=True)}


def load_backup(folder: str, name: str) -> dict[str, Any]:
    """Read and check a backup file (blocking). A format this version can't read is refused, never guessed: a newer
    version may store the data in another way. A file without the field is read as format 1."""
    if not _NAME_RE.match(name):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="backup_invalid_name", translation_placeholders={"name": name})
    path = os.path.join(folder, name)
    if not os.path.isfile(path):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="backup_not_found", translation_placeholders={"path": os.path.join(BACKUP_DIR, name)})
    try:
        backup = load_json(path)
    except Exception as err:  # noqa: BLE001
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="backup_unreadable", translation_placeholders={"name": name, "error": str(err)}) from err
    if not isinstance(backup, dict) or backup.get("integration") != DOMAIN:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="backup_wrong_integration", translation_placeholders={"name": name})
    version = backup.get("format", 1)
    if type(version) is not int or not 1 <= version <= BACKUP_FORMAT:  # (type: True is an int for isinstance)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="backup_unsupported_format",
            translation_placeholders={"name": name, "format": str(version)},
        )
    return backup


async def async_load_backup(hass: HomeAssistant, name: str) -> dict[str, Any]:
    return await hass.async_add_executor_job(load_backup, backup_dir(hass), name)


def pending_restores(hass: HomeAssistant) -> dict[str, str]:
    """entry_id -> backup file, applied by the coordinator on the next setup."""
    return hass.data.setdefault(DOMAIN, {}).setdefault("pending_restore", {})


async def async_restore_databases(storage: CJPStorage, backup: dict[str, Any]) -> list[str]:
    """Write the databases of the backup into the stores, returns the restored names."""
    restored = []
    for name, raw in (backup.get("databases") or {}).items():
        if name in DB_NAMES and raw is not None:
            if name == "runtime" and isinstance(raw, dict):
                # what the charger delivered since the plug-in is of the car that is plugged in now, not of the backup's
                # (the kWh per charge limit: an old count would stop a car that has not charged)
                current = (await storage.async_load_raw()).get("runtime")
                # and what fewer charging blocks have cost is of the charge that is going on
                current = current if isinstance(current, dict) else {}
                raw = {**raw, "connection_kwh": current.get("connection_kwh"), **({"blocks_ledger": current.get("blocks_ledger")} if "blocks_ledger" in raw or "blocks_ledger" in current else {})}
            await storage.async_save(name, raw)
            restored.append(name)
    return sorted(restored)


async def async_import(
    hass: HomeAssistant,
    entry: ConfigEntry,
    name: str,
    restore_configuration: bool = False,
    *,
    entry_changes: Callable[[ConfigEntry, dict[str, Any]], dict[str, Any]] | None = None,
) -> None:
    """Replace the data of entry with the backup (the entry is reloaded).

    entry_changes (the repair of management/downgrade.py): gets the entry and the changes it will get (options, when the
    configuration is restored) and returns the changes to make (options, data, minor_version), while the entry is unloaded."""
    backup = await async_load_backup(hass, name)
    # the current data is kept as well, an import by mistake can be undone
    await async_export(hass, entry, "before_import")
    await hass.config_entries.async_unload(entry.entry_id)
    pending_restores(hass)[entry.entry_id] = name
    changes: dict[str, Any] = {}
    if restore_configuration and isinstance(backup.get("options"), dict):
        changes["options"] = upgrade_options({**upgrade_options(entry.options), "price_country": default_options()["price_country"], **backup_options(backup)})
    if entry_changes is not None:
        changes = entry_changes(entry, changes)
    if changes:
        # while unloaded, so the update listener does not schedule another reload
        hass.config_entries.async_update_entry(entry, **changes)
    await hass.config_entries.async_setup(entry.entry_id)
