"""The migrations of a config entry to the version this one knows."""
from __future__ import annotations

import logging

from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from .management.automation_inputs import automations_using_entity
from .management.backup import async_export, async_get_stored_state
from .charger_unit import car_label
from .upgrade_notice import async_note_upgraded_car
from .const import CONF_ENTITY_PREFIX, CONF_NEEDS_CHARGER, DOMAIN, is_car_entry
from .const import (
    CHARGING_METHOD_WEEKLY,
    FILL_UP_REMOVED_ISSUE,
    FILL_UP_UNUSED_ISSUE,
    HISTORY_DAYS_VERSION,
    MIGRATED_CHARGING_METHOD,
    MIGRATED_LAST_FULL_CHARGE,
    normalize_prefix,
    object_prefix,
    strip_removed_options,
    upgrade_history_days,
    upgrade_options,
)
from .utils.helpers import float_or_none

_LOGGER = logging.getLogger(__name__)

REMOVED_ENTITIES = (("number", "solar_sell_fixed_price"), ("switch", "deactivate_script"), ("button", "restart_script"))


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Version 2: the stored prefix no longer contains the fixed cjp_ (cjp_tesla -> tesla)."""
    from .flow.entry import CJPConfigFlow  # (the version the entries are migrated to)

    upgrading = is_car_entry(entry) and (entry.version, entry.minor_version) < (CJPConfigFlow.VERSION, CJPConfigFlow.MINOR_VERSION)
    backup = await _async_backup_before_migration(hass, entry) if upgrading else None
    if entry.version == 1:
        data = dict(entry.data)
        if CONF_ENTITY_PREFIX in data:
            data[CONF_ENTITY_PREFIX] = normalize_prefix(data[CONF_ENTITY_PREFIX])
        hass.config_entries.async_update_entry(entry, data=data, version=2)
        _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2 (prefix %r)", entry.title, data.get(CONF_ENTITY_PREFIX))
    if entry.version == 2 and entry.minor_version < 2:
        _async_migrate_removed_entities(hass, entry)
    if entry.version == 2 and entry.minor_version < 3:
        _async_migrate_last_full_charge(hass, entry)
    if entry.version == 2 and entry.minor_version < 4:
        _async_migrate_removed_testing_mode(hass, entry)
    if entry.version == 2 and entry.minor_version < 5:
        _async_migrate_renamed_charger_power(hass, entry)
    if entry.version == 2 and entry.minor_version < 6:
        _async_migrate_removed_co2(hass, entry)
    if entry.version == 2 and entry.minor_version < 7:
        await _async_migrate_removed_fill_up(hass, entry)
    if entry.version == 2 and entry.minor_version < HISTORY_DAYS_VERSION:
        # 2.8: the old default of 15 days of consumption history becomes 56 (the forecast reads the same weekday)
        hass.config_entries.async_update_entry(
            entry, options=upgrade_history_days(entry.options, entry.minor_version), minor_version=HISTORY_DAYS_VERSION
        )
    if entry.version == 2 and entry.minor_version < 9:
        _async_migrate_charger_units(hass, entry)
    if upgrading:
        # once for the whole setup: what was done and what is new (upgrade_notice.py), never for a new car
        await async_note_upgraded_car(hass, entry.entry_id, car_label(entry), entry.options.get("language"), backup)
    return True


async def _async_backup_before_migration(hass: HomeAssistant, car: ConfigEntry) -> str | None:
    """Before a car is migrated, its settings and databases are exported (the same file as the export service, reason
    before_migration), so the old state can be restored with the import service. A failing backup must not stop the
    migration. The name of the file, None when none could be made."""
    try:
        return await async_export(hass, car, "before_migration")
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Could not back up %s before the migration: it goes on without", car.title, exc_info=True)
        return None


@callback
def _async_migrate_charger_units(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.9: chargers are entries of their own. A car is marked and gets its charger when it is set up."""
    data = dict(entry.data)
    if is_car_entry(entry):
        data[CONF_NEEDS_CHARGER] = True
    hass.config_entries.async_update_entry(entry, data=data, minor_version=9)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.9 (charger entries)", entry.title)


async def _async_migrate_removed_fill_up(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.7: the fill_up switch is gone, Optimal weekly charging is a charging method (select). A switch that was on
    gives the method weekly (kept in the entry until the select has applied it). A repair says what changed, for the automations
    and dashboards that used the switch: when it was on, and also when an automation in automations.yaml mentions it, on or off
    (the repair lists them). The stored state is read before the entity is removed."""
    data = dict(entry.data)
    ent_reg = er.async_get(hass)
    if entity_id := ent_reg.async_get_entity_id("switch", DOMAIN, f"{entry.entry_id}_fill_up"):
        stored = async_get_stored_state(hass, entity_id)
        state = hass.states.get(entity_id)
        was_on = (stored.state.state if stored else state.state if state else None) == "on"
        if was_on:
            data[MIGRATED_CHARGING_METHOD] = CHARGING_METHOD_WEEKLY
        # (also by the registry id: the device-based steps of the automation editor keep that instead of the entity id)
        used_by = await hass.async_add_executor_job(
            automations_using_entity, hass.config.path(AUTOMATION_CONFIG_PATH), entity_id, ent_reg.async_get(entity_id).id
        )
        if was_on or used_by:
            select_id = f"select.{object_prefix(entry.data.get(CONF_ENTITY_PREFIX))}_charging_method"
            ir.async_create_issue(
                hass,
                DOMAIN,
                f"{FILL_UP_REMOVED_ISSUE}_{entry.entry_id}",
                config_entry_id=entry.entry_id,
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=FILL_UP_REMOVED_ISSUE if was_on else FILL_UP_UNUSED_ISSUE,
                translation_placeholders={
                    "car": entry.title, "switch": entity_id, "select": select_id,
                    "automations": "\n" + "\n".join(f"- {name}" for name in used_by) if used_by else "-",
                },
            )
        ent_reg.async_remove(entity_id)
    hass.config_entries.async_update_entry(entry, data=data, minor_version=7)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.7 (fill_up switch removed, method %s)", entry.title, data.get(MIGRATED_CHARGING_METHOD))


@callback
def _async_migrate_removed_co2(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.6: CO2 is gone: the option co2_entity_id is dropped and so is the sensor co2_emitted (its stored value is not used)."""
    ent_reg = er.async_get(hass)
    if entity_id := ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_co2_emitted"):
        ent_reg.async_remove(entity_id)
    hass.config_entries.async_update_entry(entry, options=strip_removed_options(entry.options), minor_version=6)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.6 (CO2 removed)", entry.title)


@callback
def _async_migrate_renamed_charger_power(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.5: the option power_consumtion_entity_id (the charger's power sensor) is now charger_power_entity_id."""
    hass.config_entries.async_update_entry(entry, options=upgrade_options(entry.options), minor_version=5)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.5 (charger power option renamed)", entry.title)


@callback
def _async_migrate_removed_testing_mode(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.4: the testing mode option is gone, a stored value is dropped (it is no longer read)."""
    hass.config_entries.async_update_entry(entry, options=strip_removed_options(entry.options), minor_version=4)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.4 (testing mode removed)", entry.title)


@callback
def _async_migrate_last_full_charge(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.3: last_full_charge is a sensor set by the integration, no longer a datetime entity."""
    data = dict(entry.data)
    ent_reg = er.async_get(hass)
    if entity_id := ent_reg.async_get_entity_id("datetime", DOMAIN, f"{entry.entry_id}_last_full_charge"):
        stored = async_get_stored_state(hass, entity_id)
        if stored and stored.state.state not in ("unknown", "unavailable"):
            data[MIGRATED_LAST_FULL_CHARGE] = stored.state.state
        ent_reg.async_remove(entity_id)
    hass.config_entries.async_update_entry(entry, data=data, minor_version=3)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.3 (last full charge %s)", entry.title, data.get(MIGRATED_LAST_FULL_CHARGE))


@callback
def _async_migrate_removed_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.2: solar_sell_fixed_price moved from a number entity into the options,
    deactivate_script and restart_script are gone."""
    options = dict(entry.options)
    ent_reg = er.async_get(hass)
    for platform, key in REMOVED_ENTITIES:
        entity_id = ent_reg.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")
        if entity_id is None:
            continue
        if key == "solar_sell_fixed_price" and (stored := async_get_stored_state(hass, entity_id)):
            if (value := float_or_none(stored.state.state)) is not None:
                options[key] = value
        ent_reg.async_remove(entity_id)
    hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.2 (solar sell price %s)", entry.title, options.get("solar_sell_fixed_price"))
