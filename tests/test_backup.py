"""Export / import of the Cable Juice Planner data (management/backup.py)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from homeassistant import config_entries
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.auth.models import User
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers.restore_state import StoredState
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, mock_restore_cache

from custom_components.cable_juice_planner.management import backup
from custom_components.cable_juice_planner.management.backup import BACKUP_DIR, async_get_stored_state
from custom_components.cable_juice_planner.const import CONF_ENTITY_PREFIX, DB_NAMES, DOMAIN

from .conftest import OBJECT_PREFIX, async_unload_and_join, form_defaults, make_entry

SWITCH = f"switch.{OBJECT_PREFIX}_workplan_charging"
TIME = f"time.{OBJECT_PREFIX}_workday_departure_monday"


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    """The backups are written to <config>/cable_juice_planner_backups, keep them out of the shared test config."""
    hass.config.config_dir = str(tmp_path)
    return tmp_path / BACKUP_DIR


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_charger_the_car_is_on_is_no_setting_of_the_backup(hass: HomeAssistant) -> None:
    """select.car_charger is where the car is plugged in now (runtime state): never written, so a restore does not look for it."""
    from homeassistant.helpers import entity_registry as er

    entry = make_entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for unique_id, entity_id in ((f"{entry.entry_id}_car_charger", "select.cjp_x_charger"), (f"{entry.entry_id}_charging_method", "select.cjp_x_method")):
        registry.async_get_or_create("select", DOMAIN, unique_id, suggested_object_id=entity_id.split(".")[1], config_entry=entry)
        hass.states.async_set(entity_id, "Charger 1")
    settings = backup._collect_settings(hass, entry.entry_id)
    assert "select.car_charger" not in settings and settings.get("select.charging_method") == "Charger 1"


async def test_stored_state_of_an_unloaded_entity(hass: HomeAssistant) -> None:
    mock_restore_cache(hass, [State(SWITCH, "on")])
    assert async_get_stored_state(hass, SWITCH).state.state == "on"
    assert async_get_stored_state(hass, TIME) is None


@pytest.mark.parametrize("api", ["async_get_stored_state", "last_states"])
async def test_stored_state_supports_both_restore_state_apis(hass: HomeAssistant, monkeypatch, api: str) -> None:
    """HA 2026.11 replaced RestoreStateData.last_states with async_get_stored_state."""
    stored = StoredState(State(SWITCH, "on"), None, dt_util.utcnow())
    states = {SWITCH: stored}
    data = SimpleNamespace(async_get_stored_state=states.get) if api == "async_get_stored_state" else SimpleNamespace(last_states=states)
    monkeypatch.setattr(backup, "async_get_restore_data", lambda hass: data)
    assert async_get_stored_state(hass, SWITCH) is stored
    assert async_get_stored_state(hass, TIME) is None


async def test_export_and_import_service(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    entry_id = loaded_entry.entry_id
    await hass.services.async_call("switch", "turn_on", {"entity_id": SWITCH}, blocking=True)
    await hass.services.async_call("time", "set_value", {"entity_id": TIME, "time": "06:15:00"}, blocking=True)
    await _settle(hass)

    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    file = response["files"][OBJECT_PREFIX]
    backup = json.loads((config_dir.parent / file).read_text(encoding="utf-8"))
    assert backup["integration"] == DOMAIN
    assert backup["settings"]["switch.workplan_charging"] == "on"
    assert backup["settings"]["time.workday_departure_monday"] == "06:15:00"
    assert {"charging_history", "power_values", "kwh_avg_prices", "drive_efficiency", "runtime"} <= set(backup["databases"])
    assert set(backup["databases"]) <= set(DB_NAMES)

    # change the data, then import the backup again
    await hass.services.async_call("switch", "turn_off", {"entity_id": SWITCH}, blocking=True)
    await hass.services.async_call("time", "set_value", {"entity_id": TIME, "time": "07:30:00"}, blocking=True)
    await _settle(hass)
    old_coordinator = loaded_entry.runtime_data
    await hass.services.async_call(
        DOMAIN, "import_data", {"config_entry_id": entry_id, "file": file}, blocking=True
    )
    await _settle(hass)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert loaded_entry.runtime_data is not old_coordinator
    assert hass.states.get(SWITCH).state == "on"
    assert hass.states.get(TIME).state == "06:15:00"
    # the engine changes the databases right after the start (the open charging session ends), so
    # the restored list is checked in the notification
    notification = persistent_notification._async_get_or_create_notifications(hass)[f"{OBJECT_PREFIX}_backup"]
    assert ", ".join(sorted(backup["databases"])) in notification["message"]
    # the replaced data was exported first
    assert any(name.endswith("_before_import.json") for name in (p.name for p in config_dir.iterdir()))


async def test_the_config_folder_of_a_test_is_its_own(hass: HomeAssistant, tmp_path: Path, loaded_entry) -> None:
    """A backup in a shared folder would show as a restore step in the setup of every other test."""
    name = await backup.async_export(hass, loaded_entry)
    assert (tmp_path / BACKUP_DIR / name).is_file()


async def test_import_rejects_unknown_file(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "import_data", {"config_entry_id": loaded_entry.entry_id, "file": "../secrets.json"}, blocking=True
        )
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_import_requires_admin(
    hass: HomeAssistant, config_dir: Path, loaded_entry, hass_read_only_user: User
) -> None:
    """import_data replaces the databases and options, so only administrators may call it."""
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    file = next(iter(response["files"].values()))
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "import_data",
            {"config_entry_id": loaded_entry.entry_id, "file": file},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    assert loaded_entry.state is ConfigEntryState.LOADED
    assert not any(name.endswith("_before_import.json") for name in (p.name for p in config_dir.iterdir()))


async def test_deleted_entry_is_restored_by_the_config_flow(
    hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage
) -> None:
    entry_id = loaded_entry.entry_id
    await hass.services.async_call("time", "set_value", {"entity_id": TIME, "time": "06:15:00"}, blocking=True)
    await _settle(hass)
    databases = {name: hass_storage[f"{DOMAIN}.{entry_id}.{name}"]["data"] for name in ("charging_history", "drive_efficiency")}
    coordinator = loaded_entry.runtime_data
    await hass.config_entries.async_remove(entry_id)
    await _settle(hass)
    await hass.async_add_executor_job(coordinator._executor.shutdown, True)

    backups = [p.name for p in config_dir.iterdir()]
    assert len(backups) == 1 and backups[0].endswith("_deleted.json")
    assert f"{DOMAIN}.{entry_id}.power_values" not in hass_storage

    hass.config.country = "DE"  # the backup shows its own country (Denmark), not the one of Home Assistant
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "instance"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ENTITY_PREFIX: "restored", "language": "da"})
    assert result["step_id"] == "restore_backup"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"backup": backups[0]})
    # the pages are prefilled with the configuration of the backup
    assert result["step_id"] == "charger"
    while result["type"] is FlowResultType.FORM:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], form_defaults(result))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await _settle(hass)

    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert "restore_backup" not in entry.data  # only restored once
    assert entry.options["price_country"] == "DK"  # the backup keeps its own country: the country page shows it, not the country of Home Assistant
    assert hass.states.get("time.cjp_restored_workday_departure_monday").state == "06:15:00"
    for name, data in databases.items():
        assert hass_storage[f"{DOMAIN}.{entry.entry_id}.{name}"]["data"] == data
    await async_unload_and_join(hass, entry)


async def test_options_flow_export_and_import(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    exported = hass.states.get(TIME).state
    result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    assert "backup" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "backup"})
    assert result["step_id"] == "backup"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"backup": "export"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "backup_exported"
    name = result["description_placeholders"]["file"].split("/")[-1]

    await hass.services.async_call("time", "set_value", {"entity_id": TIME, "time": "05:05:00"}, blocking=True)
    await _settle(hass)
    old_coordinator = loaded_entry.runtime_data
    result = await hass.config_entries.options.async_init(loaded_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "backup"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"backup": name})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "backup_imported"
    await _settle(hass)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)
    assert hass.states.get(TIME).state == exported != "05:05:00"


async def test_restoring_an_old_backup_does_not_bring_back_the_removed_testing_mode(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    """The configuration of a backup from before the removal may hold testing_mode; it is not restored."""
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / next(iter(response["files"].values()))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data["options"], dict)
    data["options"]["testing_mode"] = True
    path.write_text(json.dumps(data), encoding="utf-8")

    old_coordinator = loaded_entry.runtime_data
    await backup.async_import(hass, loaded_entry, path.name, restore_configuration=True)
    await _settle(hass)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)
    assert loaded_entry.state is ConfigEntryState.LOADED
    assert "testing_mode" not in loaded_entry.options


async def test_restoring_an_old_backup_renames_the_charger_power_option(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    """A backup from before the rename holds power_consumtion_entity_id: it is restored as charger_power_entity_id."""
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / next(iter(response["files"].values()))
    data = json.loads(path.read_text(encoding="utf-8"))
    charger = data["options"].pop("charger_power_entity_id")
    data["options"]["power_consumtion_entity_id"] = "sensor.restored_charger"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert charger

    old_coordinator = loaded_entry.runtime_data
    await backup.async_import(hass, loaded_entry, path.name, restore_configuration=True)
    await _settle(hass)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)
    assert loaded_entry.state is ConfigEntryState.LOADED
    assert "power_consumtion_entity_id" not in loaded_entry.options
    assert loaded_entry.options["charger_power_entity_id"] == "sensor.restored_charger"


async def test_restoring_an_old_backup_without_a_country_puts_the_entry_in_denmark(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    """A backup from before the country existed is in Denmark: the country the entry has now is not kept for it."""
    first = loaded_entry.runtime_data
    hass.config_entries.async_update_entry(loaded_entry, options={**loaded_entry.options, "price_country": "DE"})
    await _settle(hass)
    await hass.async_add_executor_job(first._executor.shutdown, True)
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / next(iter(response["files"].values()))
    data = json.loads(path.read_text(encoding="utf-8"))
    data["options"].pop("price_country", None)
    path.write_text(json.dumps(data), encoding="utf-8")

    old_coordinator = loaded_entry.runtime_data
    await backup.async_import(hass, loaded_entry, path.name, restore_configuration=True)
    await _settle(hass)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)
    assert loaded_entry.options["price_country"] == "DK"


@pytest.mark.parametrize(("version", "expected"), [(None, 56), (7, 56), (8, 15), (9, 15), ("8", 56), (True, 56)], ids=["missing", "old", "released", "current", "text", "bool"])
async def test_restoring_a_backup_upgrades_the_old_default_consumption_history(hass: HomeAssistant, config_dir: Path, loaded_entry, version, expected) -> None:
    """A backup written before 2.8 (no or no valid "options_version") with 15 days gets 56; from 2.8 its 15 is the user's."""
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / next(iter(response["files"].values()))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["options_version"] == 9  # (the entry has been migrated to the charger entries, 2.9)
    data["options"]["power_values_db_data_to_save"] = 15
    if version is None:
        data.pop("options_version")
    else:
        data["options_version"] = version
    path.write_text(json.dumps(data), encoding="utf-8")

    old_coordinator = loaded_entry.runtime_data
    await backup.async_import(hass, loaded_entry, path.name, restore_configuration=True)
    await _settle(hass)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)
    assert loaded_entry.options["power_values_db_data_to_save"] == expected


async def test_the_backup_of_an_entry_not_migrated_yet_holds_its_options_in_the_new_form(hass: HomeAssistant, config_dir: Path) -> None:
    """An entry of minor version 7 that was never loaded (disabled, then deleted) is exported with 56 days, as version 8."""
    entry = make_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={**entry.options, "power_values_db_data_to_save": 15}, minor_version=7)
    name = await backup.async_export(hass, entry, "deleted")
    data = json.loads((config_dir / name).read_text(encoding="utf-8"))
    assert data["options_version"] == 8
    assert data["options"]["power_values_db_data_to_save"] == 56
    assert entry.options["power_values_db_data_to_save"] == 15  # the entry itself is not changed


def test_backup_options_of_a_backup_without_options() -> None:
    assert backup.backup_options({"options_version": 8}) == {}
    assert backup.backup_options({"options": [1]}) == {}
    assert backup.backup_options({"options": {"power_values_db_data_to_save": 20}}) == {"power_values_db_data_to_save": 20}


def _write_backup(folder: Path, name: str, **fields) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    content = {"integration": DOMAIN, "title": name, "created": "2026-11-01T10:00:00+01:00", "options": {}, "databases": {}, **fields}
    (folder / name).write_text(json.dumps(content), encoding="utf-8")


@pytest.mark.parametrize("value", [2, 0, "1", True, None, 1.5], ids=["newer", "zero", "text", "bool", "null", "fraction"])
async def test_import_refuses_a_format_it_can_not_read(hass: HomeAssistant, config_dir: Path, loaded_entry, value) -> None:
    """A newer version may store the data in another way: nothing is replaced and nothing is exported first."""
    _write_backup(config_dir, "newer.json", format=value, databases={"charging_history": {}})
    coordinator = loaded_entry.runtime_data
    with pytest.raises(ServiceValidationError) as raised:
        await hass.services.async_call(
            DOMAIN, "import_data", {"config_entry_id": loaded_entry.entry_id, "file": "newer.json"}, blocking=True
        )
    assert raised.value.translation_key == "backup_unsupported_format"
    assert loaded_entry.state is ConfigEntryState.LOADED and loaded_entry.runtime_data is coordinator
    assert [path.name for path in config_dir.iterdir()] == ["newer.json"]


def test_only_backups_with_a_readable_format_are_offered(tmp_path: Path, caplog) -> None:
    _write_backup(tmp_path, "current.json", format=backup.BACKUP_FORMAT)
    _write_backup(tmp_path, "without.json")  # a file without the field is read as the first format
    _write_backup(tmp_path, "newer.json", format=backup.BACKUP_FORMAT + 1)
    assert set(backup.list_backups(str(tmp_path))) == {"current.json", "without.json"}
    assert "newer.json" in caplog.text  # why it is not in the list


async def test_an_entry_from_a_newer_version_is_not_loaded(hass: HomeAssistant) -> None:
    """A downgrade over a new major version: its options may mean something else, so it is not read as this version's."""
    entry = make_entry()
    entry = MockConfigEntry(domain=entry.domain, version=3, title=entry.title, data=dict(entry.data), options=dict(entry.options))
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR and entry.version == 3
