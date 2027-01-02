"""The migration of stored entries: the options, the backup before it and the notice after it."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import mock_restore_cache

from custom_components.cable_juice_planner.const import DOMAIN, SITE_DEFAULTS

from .conftest import OBJECT_PREFIX, async_unload_and_join, make_site_entry, set_source_states


async def test_migration_moves_solar_sell_price_to_options(hass: HomeAssistant, mock_entry) -> None:
    """2.1 -> 2.2: the number value becomes an option, the removed entities leave the registry."""
    ent_reg = er.async_get(hass)
    mock_entry.add_to_hass(hass)
    removed = {}
    for platform, key in (("number", "solar_sell_fixed_price"), ("switch", "deactivate_script"), ("button", "restart_script")):
        removed[key] = ent_reg.async_get_or_create(platform, DOMAIN, f"{mock_entry.entry_id}_{key}", suggested_object_id=f"{OBJECT_PREFIX}_{key}").entity_id
    mock_restore_cache(hass, [State(removed["solar_sell_fixed_price"], "0.85")])
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9  # and on through the later migrations
    assert mock_entry.options["solar_sell_fixed_price"] == 0.85
    assert mock_entry.runtime_data.config["solar"]["production_price"] == 0.85
    assert all(ent_reg.async_get(entity_id) is None for entity_id in removed.values())
    await async_unload_and_join(hass, mock_entry)


async def test_migration_moves_last_full_charge_to_the_sensor(hass: HomeAssistant, mock_entry) -> None:
    """2.2 -> 2.3: the datetime entity becomes a sensor the user cannot change, its value is kept."""
    ent_reg = er.async_get(hass)
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, minor_version=2)
    old = ent_reg.async_get_or_create("datetime", DOMAIN, f"{mock_entry.entry_id}_last_full_charge", suggested_object_id=f"{OBJECT_PREFIX}_last_full_charge").entity_id
    mock_restore_cache(hass, [State(old, "2026-10-14T08:00:00+00:00")])
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert ent_reg.async_get(old) is None
    sensor = hass.states.get(f"sensor.{OBJECT_PREFIX}_last_full_charge")
    assert sensor is not None and dt_util.parse_datetime(sensor.state) == dt_util.parse_datetime("2026-10-14T08:00:00+00:00")
    await async_unload_and_join(hass, mock_entry)


async def test_migration_drops_the_removed_testing_mode(hass: HomeAssistant, mock_entry) -> None:
    """2.3 -> 2.4: a stored testing_mode is removed from the options, the other options stay."""
    mock_entry.add_to_hass(hass)
    options = {**mock_entry.options, "testing_mode": True}
    hass.config_entries.async_update_entry(mock_entry, options=options, minor_version=3)
    assert mock_entry.options["testing_mode"] is True
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert "testing_mode" not in mock_entry.options
    assert mock_entry.options["battery_size"] == options["battery_size"]
    await async_unload_and_join(hass, mock_entry)


def _migration_backups(config_dir) -> list:
    folder = config_dir / "cable_juice_planner_backups"
    return sorted(folder.glob("*_before_migration.json")) if folder.is_dir() else []


async def test_a_car_is_backed_up_before_it_is_migrated(hass: HomeAssistant, mock_entry, real_migration_backup) -> None:
    """The backup holds the options as they were before the migration (also what the migration removes)."""
    import json

    mock_entry.add_to_hass(hass)
    options = {**mock_entry.options, "testing_mode": True}
    hass.config_entries.async_update_entry(mock_entry, options=options, minor_version=3)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9 and "testing_mode" not in mock_entry.options
    [path] = _migration_backups(real_migration_backup)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["reason"] == "before_migration" and saved["integration"] == DOMAIN
    assert saved["options"]["testing_mode"] is True and saved["options"]["battery_size"] == options["battery_size"]
    await async_unload_and_join(hass, mock_entry)


async def test_no_backup_is_made_when_nothing_is_migrated(hass: HomeAssistant, mock_entry, real_migration_backup) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, minor_version=9)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _migration_backups(real_migration_backup) == []
    await async_unload_and_join(hass, mock_entry)


async def test_the_grid_connection_is_not_backed_up_before_its_migration(hass: HomeAssistant, real_migration_backup) -> None:
    set_source_states(hass)
    site = make_site_entry(testing_mode=True)
    site.add_to_hass(hass)
    hass.config_entries.async_update_entry(site, minor_version=3)
    assert await hass.config_entries.async_setup(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert site.minor_version == 9 and _migration_backups(real_migration_backup) == []
    await hass.config_entries.async_unload(site.entry_id)


async def test_a_failing_backup_does_not_stop_the_migration(hass: HomeAssistant, mock_entry, real_migration_backup, caplog) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, minor_version=3)
    set_source_states(hass)
    with patch("custom_components.cable_juice_planner.migration.async_export", AsyncMock(side_effect=OSError("disk full"))):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.state is ConfigEntryState.LOADED and mock_entry.minor_version == 9
    assert "Could not back up" in caplog.text
    await async_unload_and_join(hass, mock_entry)


def _upgrade_notice(hass: HomeAssistant):
    """The repair that says what the upgrade did: it is persistent (it stays over a restart until it is ignored)."""
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "cjp_upgrade_charger_units")
    if issue is not None:
        assert issue.is_persistent and not issue.is_fixable and issue.translation_key == "charger_upgrade"
        assert issue.translation_placeholders["ai_upgrade_url"].endswith("/docs/ai-upgrade.md")
    return issue


async def test_an_upgraded_car_gets_a_notice_with_its_backup_and_its_charger(hass: HomeAssistant, mock_entry, real_migration_backup, real_upgrade_notice) -> None:
    from custom_components.cable_juice_planner.charger_unit import charger_entries

    hass.config.language = "en"
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "language": "en"})
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    notice = _upgrade_notice(hass)
    [path] = _migration_backups(real_migration_backup)
    [charger] = charger_entries(hass)
    assert notice is not None
    cars = notice.translation_placeholders["cars"]
    assert path.name in cars and charger.title in cars
    # the same said in the notifications (the bell), with the cars and a pointer to the repair
    from homeassistant.components.persistent_notification import _async_get_or_create_notifications  # noqa: PLC0415

    notification = _async_get_or_create_notifications(hass)["cjp_upgrade_charger_units"]
    assert notification["title"] == "Cable Juice Planner: your setup was converted to charger entries"
    assert path.name in notification["message"] and charger.title in notification["message"] and "Repairs" in notification["message"]
    await async_unload_and_join(hass, mock_entry)


@pytest.mark.parametrize("minor", [2, 7, 8], ids=["from_2.2", "from_2.7", "from_2.8_the_released_1x"])
async def test_a_car_of_every_released_minor_version_ends_on_2_9_with_backup_notice_and_charger(
    hass: HomeAssistant, mock_entry, real_migration_backup, real_upgrade_notice, minor
) -> None:
    """2.8 is what version 1.3.2 stores (the history migration is released): it only runs the charger step. Older entries run both."""
    import json  # noqa: PLC0415

    from custom_components.cable_juice_planner.charger_unit import charger_entries  # noqa: PLC0415
    from custom_components.cable_juice_planner.const import CONF_NEEDS_CHARGER  # noqa: PLC0415

    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "power_values_db_data_to_save": 15}, minor_version=minor)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    # the history is 56 days only for an entry that had not been through that step (2.8 keeps the user's 15)
    assert mock_entry.options["power_values_db_data_to_save"] == (15 if minor == 8 else 56)
    assert CONF_NEEDS_CHARGER not in mock_entry.data  # the mark is removed when the car has its charger
    [charger] = charger_entries(hass)
    [path] = _migration_backups(real_migration_backup)
    backup = json.loads(path.read_text(encoding="utf-8"))
    assert backup["options_version"] == 8  # a backup is never older than the history step
    assert backup["options"]["power_values_db_data_to_save"] == (15 if minor == 8 else 56)
    notice = _upgrade_notice(hass)
    assert notice is not None and path.name in notice.translation_placeholders["cars"] and charger.title in notice.translation_placeholders["cars"]
    await async_unload_and_join(hass, mock_entry)


async def test_the_upgrade_notice_is_in_the_language_of_the_car(hass: HomeAssistant, mock_entry, real_upgrade_notice) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "language": "da"})
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    notice = _upgrade_notice(hass)
    assert notice is not None
    assert "ingen (den kunne ikke laves" in notice.translation_placeholders["cars"]  # the backup is mocked away here: none was made
    await async_unload_and_join(hass, mock_entry)


async def test_a_new_car_gets_no_upgrade_notice(hass: HomeAssistant, mock_entry, real_upgrade_notice) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, minor_version=9)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _upgrade_notice(hass) is None
    await async_unload_and_join(hass, mock_entry)


async def test_the_grid_connection_gets_no_upgrade_notice(hass: HomeAssistant, real_upgrade_notice) -> None:
    set_source_states(hass)
    site = make_site_entry()
    site.add_to_hass(hass)
    hass.config_entries.async_update_entry(site, minor_version=3)
    assert await hass.config_entries.async_setup(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _upgrade_notice(hass) is None
    await hass.config_entries.async_unload(site.entry_id)


async def test_two_upgraded_cars_share_one_notice(hass: HomeAssistant, real_upgrade_notice) -> None:
    from custom_components.cable_juice_planner.upgrade_notice import async_note_linked_car, async_note_upgraded_car

    await async_note_upgraded_car(hass, "one", "Car one", "en", "one_backup.json")
    await async_note_upgraded_car(hass, "two", "Car two", "en", None)
    await async_note_linked_car(hass, "one", "Charger 1")
    await async_note_linked_car(hass, "unknown", "Charger 9")  # a car that was not upgraded changes nothing
    message = _upgrade_notice(hass).translation_placeholders["cars"]
    assert "**Car one** – charger: Charger 1; backup: `one_backup.json`" in message
    assert "**Car two** – charger: not linked yet" in message and "backup: none" in message
    assert "Charger 9" not in message


async def test_migration_renames_the_charger_power_option(hass: HomeAssistant, mock_entry) -> None:
    """2.4 -> 2.5: power_consumtion_entity_id (the charger's power sensor) is stored as charger_power_entity_id."""
    mock_entry.add_to_hass(hass)
    options = {key: value for key, value in mock_entry.options.items() if key != "charger_power_entity_id"}
    options["power_consumtion_entity_id"] = "sensor.charger_power"
    hass.config_entries.async_update_entry(mock_entry, options=options, minor_version=4)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert "power_consumtion_entity_id" not in mock_entry.options
    assert mock_entry.options["charger_power_entity_id"] == "sensor.charger_power"
    assert mock_entry.options["power_consumption_entity_id"] == options["power_consumption_entity_id"]  # the house sensor stays
    assert mock_entry.runtime_data.config["charger"]["entity_ids"]["charger_power_entity_id"] == "sensor.charger_power"
    await async_unload_and_join(hass, mock_entry)


async def test_migration_removes_the_co2_option_and_the_co2_sensor(hass: HomeAssistant, mock_entry) -> None:
    """2.5 -> 2.6: CO2 is gone from Cable Juice Planner: the option co2_entity_id and the sensor co2_emitted are removed."""
    ent_reg = er.async_get(hass)
    mock_entry.add_to_hass(hass)
    options = {**mock_entry.options, "co2_entity_id": "sensor.energi_data_service_co2"}
    hass.config_entries.async_update_entry(mock_entry, options=options, minor_version=5)
    old = ent_reg.async_get_or_create("sensor", DOMAIN, f"{mock_entry.entry_id}_co2_emitted", suggested_object_id=f"{OBJECT_PREFIX}_co2_emitted").entity_id
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert "co2_entity_id" not in mock_entry.options and mock_entry.options["battery_size"] == options["battery_size"]
    assert ent_reg.async_get(old) is None and hass.states.get(old) is None
    assert hass.states.get(f"sensor.{OBJECT_PREFIX}_co2_emitted") is None
    await async_unload_and_join(hass, mock_entry)


@pytest.mark.parametrize(("stored", "expected"), [(15, 56), (15.0, 56), (20, 20), (56, 56)])
async def test_migration_gives_the_old_default_consumption_history_8_weeks(hass: HomeAssistant, mock_entry, stored, expected) -> None:
    """2.7 -> 2.8: the old default of 15 days becomes 56 (the forecast reads the same weekday), another length stays."""
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "power_values_db_data_to_save": stored}, minor_version=7)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.minor_version == 9
    assert mock_entry.options["power_values_db_data_to_save"] == expected
    assert mock_entry.runtime_data.config["database"]["power_values_db_data_to_save"] == expected
    await async_unload_and_join(hass, mock_entry)


async def test_a_consumption_history_of_15_days_set_after_the_upgrade_is_kept(hass: HomeAssistant, mock_entry) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_entry, options={**mock_entry.options, "power_values_db_data_to_save": 15}, minor_version=8)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert mock_entry.options["power_values_db_data_to_save"] == 15
    await async_unload_and_join(hass, mock_entry)


def test_upgrade_history_days_only_changes_the_old_default_before_the_version() -> None:
    from custom_components.cable_juice_planner.const import HISTORY_DAYS_VERSION, upgrade_history_days

    assert upgrade_history_days({"power_values_db_data_to_save": 15}, HISTORY_DAYS_VERSION - 1) == {"power_values_db_data_to_save": 56}
    assert upgrade_history_days({"power_values_db_data_to_save": 15}, HISTORY_DAYS_VERSION) == {"power_values_db_data_to_save": 15}
    assert upgrade_history_days({"battery_size": 60}, 0) == {"battery_size": 60}


def test_a_backup_with_the_co2_option_is_restored_without_it() -> None:
    from custom_components.cable_juice_planner.const import upgrade_options

    assert upgrade_options({"co2_entity_id": "sensor.x", "battery_size": 60}) == {"battery_size": 60}


async def test_migration_keeps_the_new_charger_power_option_when_both_are_stored(hass: HomeAssistant, mock_entry) -> None:
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_entry, options={**mock_entry.options, "charger_power_entity_id": "sensor.charger_power", "power_consumtion_entity_id": "sensor.stale"}, minor_version=4
    )
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "power_consumtion_entity_id" not in mock_entry.options
    assert mock_entry.options["charger_power_entity_id"] == "sensor.charger_power"
    await async_unload_and_join(hass, mock_entry)


async def test_migration_of_the_site_entry_drops_the_removed_testing_mode(hass: HomeAssistant) -> None:
    """The shared grid connection entry (no car) goes through the same 2.3 -> 2.4 step safely."""
    set_source_states(hass)
    site = make_site_entry(testing_mode=True)
    site.add_to_hass(hass)
    hass.config_entries.async_update_entry(site, minor_version=3)
    assert await hass.config_entries.async_setup(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert site.minor_version == 9
    assert "testing_mode" not in site.options
    assert site.options["fuse_l1"] == SITE_DEFAULTS["fuse_l1"]
    await hass.config_entries.async_unload(site.entry_id)
