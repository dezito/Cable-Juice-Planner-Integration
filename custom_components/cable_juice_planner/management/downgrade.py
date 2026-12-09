"""The repair for a car that Cable Juice Planner 2.0 upgraded (charger entries) and that now runs on this version.

The car works as it is: it has the settings of its charger in its own options (see docs/faq-troubleshooting.md). 2.0 saved the
settings and the databases of the car before it upgraded it (a file ending in _before_migration.json in the backup folder). While
that file is there the repair offers to restore it: the car then has what it had before 2.0 and its entry is put back to the version
this one knows, so a later update to 2.0 upgrades it again (it finds its charger entry by the sensors). Nothing is restored without
the user's answer: everything 2.0 recorded since the upgrade is lost by it (the current state is saved first, as for every import).
"""
from __future__ import annotations

import logging
import os
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from ..const import CHARGER_LIMIT_KEYS, CONF_ENTITY_PREFIX, DOMAIN, is_car_entry, normalize_prefix, object_prefix
from .backup import _NAME_RE, async_import, backup_dir, load_backup

_LOGGER = logging.getLogger(__name__)

DOWNGRADE_ISSUE = "downgraded_from_charger_units"
UPGRADE_BACKUP_REASON = "before_migration"
# the config entry minor version in which 2.0 made chargers entries of their own: an entry at or above it was upgraded by 2.0 (or newer)
CHARGER_UNITS_MINOR = 9
# the data keys of a 2.0 car that link it to its charger entries: they are not known here, and a car that is put back is linked again
CAR_LINK_KEYS = ("chargers", "default_charger", "current_charger", "needs_charger")
# the options 2.0 added to a car: the copy of its charger's limits (which the engine applies, so they must go with the restore) and a switch
CHARGER_UNITS_OPTION_KEYS = (*CHARGER_LIMIT_KEYS.values(), "reread_at_plugin")


def downgrade_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{DOWNGRADE_ISSUE}"


def newest_upgrade_backup(folder: str, prefix: str) -> tuple[str, str] | None:
    """(created, file name) of the newest backup that 2.0 made of the car with this entity prefix before it upgraded it. The
    names hold the time, so they are read newest first and the first that fits is the one. The repair names the file and its
    time, so a backup of an earlier car with the same prefix is seen before it is restored. Blocking."""
    if not os.path.isdir(folder):
        return None
    start, wanted = f"{object_prefix(prefix)}_", normalize_prefix(prefix)
    for name in sorted(os.listdir(folder), reverse=True):
        if not name.startswith(start) or not name.endswith(f"_{UPGRADE_BACKUP_REASON}.json") or not _NAME_RE.match(name):
            continue
        try:
            backup = load_backup(folder, name)
        except HomeAssistantError:
            continue
        created = str(backup.get("created") or "")
        if backup.get("reason") == UPGRADE_BACKUP_REASON and normalize_prefix(backup.get(CONF_ENTITY_PREFIX) or "") == wanted:
            return created, name
    return None


async def async_check_downgrade(hass: HomeAssistant, entry: ConfigEntry, known_minor_version: int) -> None:
    """Raise the repair for a car that 2.0 upgraded and that runs on a version that does not know chargers (known_minor_version
    below CHARGER_UNITS_MINOR) while the backup from before its upgrade is there; delete it otherwise. Re-creating an open
    issue keeps the user's Ignore, so an issue is also left as it is when the folder cannot be read. Never stops the setup."""
    issue_id = downgrade_issue_id(entry.entry_id)
    found = None
    if is_car_entry(entry) and known_minor_version < CHARGER_UNITS_MINOR <= entry.minor_version:
        try:
            found = await hass.async_add_executor_job(newest_upgrade_backup, backup_dir(hass), entry.data.get(CONF_ENTITY_PREFIX) or "")
        except OSError as err:
            _LOGGER.debug("Could not look for the backup from before the upgrade of %s: %s", entry.title, err)
            return
    if found is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    created, name = found
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        config_entry_id=entry.entry_id,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=DOWNGRADE_ISSUE,
        translation_placeholders={"name": entry.title, "file": name, "created": created[:16].replace("T", " ") or "?"},
        data={"kind": DOWNGRADE_ISSUE, "entry_id": entry.entry_id, "file": name},
    )


def async_remove_downgrade_issue(hass: HomeAssistant, entry_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, downgrade_issue_id(entry_id))


async def async_restore_before_upgrade(hass: HomeAssistant, entry_id: str, name: str, known_minor_version: int) -> None:
    """The repair's fix: import the backup from before the upgrade (settings and databases) in place of what the car has now, take
    away what 2.0 added to the options, forget the links to the charger entries and put the entry back to the version this one
    knows. The import saves the current state first (before_import). Raises HomeAssistantError when it cannot be done: the
    entry is then not touched (the backup is read first). Only for an entry that is set up: a disabled one would get
    its options and not its databases (they wait in memory for the next start)."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or not is_car_entry(entry) or entry.state is not ConfigEntryState.LOADED or not known_minor_version < CHARGER_UNITS_MINOR <= entry.minor_version:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="restore_not_possible")

    def _changes(entry: ConfigEntry, changes: dict[str, Any]) -> dict[str, Any]:
        options = changes.get("options", dict(entry.options))
        return {
            "options": {key: value for key, value in options.items() if key not in CHARGER_UNITS_OPTION_KEYS},
            "data": {key: value for key, value in entry.data.items() if key not in CAR_LINK_KEYS},
            "minor_version": known_minor_version,
        }

    await async_import(hass, entry, name, restore_configuration=True, entry_changes=_changes)
    async_remove_downgrade_issue(hass, entry_id)
