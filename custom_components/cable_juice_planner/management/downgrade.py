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

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from ..const import CONF_ENTITY_PREFIX, DOMAIN, is_car_entry, object_prefix
from .backup import _NAME_RE, async_import, backup_dir, load_backup

_LOGGER = logging.getLogger(__name__)

DOWNGRADE_ISSUE = "downgraded_from_charger_units"
UPGRADE_BACKUP_REASON = "before_migration"
# the data keys of a 2.0 car that link it to its charger entries: they are not known here, and a car that is put back is linked again
CAR_LINK_KEYS = ("chargers", "default_charger", "current_charger", "needs_charger")


def downgrade_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{DOWNGRADE_ISSUE}"


def newest_upgrade_backup(folder: str, prefix: str) -> tuple[str, str] | None:
    """(created, file name) of the newest backup that 2.0 made of the car with this entity prefix before it upgraded it. Blocking."""
    if not os.path.isdir(folder):
        return None
    start, best = f"{object_prefix(prefix)}_", None
    for name in os.listdir(folder):
        if not name.startswith(start) or not name.endswith(f"_{UPGRADE_BACKUP_REASON}.json") or not _NAME_RE.match(name):
            continue
        try:
            backup = load_backup(folder, name)
        except HomeAssistantError:
            continue
        created = str(backup.get("created") or "")
        if backup.get("reason") == UPGRADE_BACKUP_REASON and (backup.get(CONF_ENTITY_PREFIX) or "") == prefix and (best is None or created > best[0]):
            best = (created, name)
    return best


async def async_check_downgrade(hass: HomeAssistant, entry: ConfigEntry, known_minor_version: int) -> None:
    """Raise the repair for a car that is newer than this version knows (known_minor_version) while the backup from before its
    upgrade is there; delete it otherwise. Re-creating an open issue keeps the user's Ignore. Never stops the setup."""
    issue_id = downgrade_issue_id(entry.entry_id)
    found = None
    if is_car_entry(entry) and entry.minor_version > known_minor_version:
        try:
            found = await hass.async_add_executor_job(newest_upgrade_backup, backup_dir(hass), entry.data.get(CONF_ENTITY_PREFIX) or "")
        except OSError as err:
            _LOGGER.debug("Could not look for the backup from before the upgrade of %s: %s", entry.title, err)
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
    """The repair's fix: import the backup from before the upgrade (settings and databases), forget the links to the charger
    entries and put the entry back to the version this one knows. The import saves the current state first (before_import)."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or not is_car_entry(entry):
        return
    await async_import(hass, entry, name, restore_configuration=True)
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is not None:
        hass.config_entries.async_update_entry(
            entry, data={key: value for key, value in entry.data.items() if key not in CAR_LINK_KEYS}, minor_version=known_minor_version
        )
    async_remove_downgrade_issue(hass, entry_id)
