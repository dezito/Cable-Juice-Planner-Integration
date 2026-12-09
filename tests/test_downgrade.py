"""Going back from Cable Juice Planner 2.0 (charger entries) to this version.

2.0 stores a charger as a config entry of its own (data charger_unit) and links the cars to them (data of the car), but every
car keeps the settings of its charger in its own options. This version does not know chargers: it must leave their entries
alone, never run one as a car, never delete what is theirs, and let the cars work as before.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner.const import CONF_ENTITY_PREFIX, DOMAIN, is_car_entry, is_charger_entry
from custom_components.cable_juice_planner.const.config import build_config
from custom_components.cable_juice_planner.diagnostics import async_get_config_entry_diagnostics
from custom_components.cable_juice_planner.flow.entry import CJPConfigFlow
from custom_components.cable_juice_planner.management import backup
from custom_components.cable_juice_planner.management.backup import BACKUP_DIR, async_export
from custom_components.cable_juice_planner.management.downgrade import CHARGER_UNITS_MINOR, async_check_downgrade, async_restore_before_upgrade, downgrade_issue_id
from custom_components.cable_juice_planner.repairs import async_create_fix_flow
from custom_components.cable_juice_planner.utils.chargers import lower_priority_charger_power_entities, own_meter_chargers_ahead

from .conftest import MOCK_OPTIONS, async_unload_and_join, make_entry, make_site_entry, set_source_states

# Marks of the tests that only hold for the 1.x code on develop (it does not know chargers) and the ones that only hold from the
# version that makes them (2.0), where the repair has nothing to offer (it only comes for a version below CHARGER_UNITS_MINOR)
KNOWS_CHARGERS = CJPConfigFlow.MINOR_VERSION >= CHARGER_UNITS_MINOR
only_1x = pytest.mark.skipif(KNOWS_CHARGERS, reason="1.x behaviour: this version knows chargers")
only_2x = pytest.mark.skipif(not KNOWS_CHARGERS, reason="2.0 behaviour: this version does not know chargers")

CHARGER_DATA = {"charger_unit": True, "number": 1, "entities": {"status_entity_id": "sensor.charger_status"}}


def make_charger_entry(**options) -> MockConfigEntry:
    """What 2.0 stores for a charger: its sensors in the data, nothing in the options."""
    return MockConfigEntry(domain=DOMAIN, version=2, minor_version=9, title="Cable Juice Planner – Charger 1", data=dict(CHARGER_DATA), options=options)


def test_the_entries_are_told_apart() -> None:
    charger, site, car = make_charger_entry(), make_site_entry(), make_entry()
    assert [is_charger_entry(e) for e in (charger, site, car)] == [True, False, False]
    assert [is_car_entry(e) for e in (charger, site, car)] == [False, False, True]


@only_1x
async def test_a_charger_entry_is_not_set_up_and_says_why(hass: HomeAssistant, caplog) -> None:
    charger = make_charger_entry()
    charger.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(charger.entry_id)
    assert charger.state is ConfigEntryState.SETUP_ERROR
    assert charger.reason is not None and "newer version of Cable Juice Planner (2.0)" in charger.reason
    assert dict(charger.data) == CHARGER_DATA and charger.minor_version == 9  # never changed


async def test_deleting_a_charger_entry_deletes_nothing_of_its_own(hass: HomeAssistant, caplog) -> None:
    charger = make_charger_entry()
    charger.add_to_hass(hass)
    await hass.config_entries.async_setup(charger.entry_id)
    with (
        patch("custom_components.cable_juice_planner.async_export", AsyncMock()) as export,
        patch("custom_components.cable_juice_planner.management.storage.CJPStorage.async_remove", AsyncMock()) as remove,
        patch("custom_components.cable_juice_planner.async_remove_dashboard_file", AsyncMock()) as dashboard,
    ):
        await hass.config_entries.async_remove(charger.entry_id)
    export.assert_not_called()
    remove.assert_not_called()
    dashboard.assert_not_called()
    assert hass.config_entries.async_get_entry(charger.entry_id) is None


LIMITS = {"charger_limit_max_amp": 10, "charger_limit_phases": 1, "reread_at_plugin": True}  # what 2.0 writes to a car's options


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    return tmp_path / BACKUP_DIR


@only_1x
async def test_a_car_of_2_0_loads_and_keeps_its_links_and_options(hass: HomeAssistant, config_dir: Path) -> None:
    """The entry is at minor version 9, newer than this version knows: it loads, and nothing is rewritten or lowered, also
    not by an export and an import of its data (what 1.x does with a car: backup, restore, options pages)."""
    set_source_states(hass)
    charger, other = make_charger_entry(), make_charger_entry()
    charger.add_to_hass(hass)
    other.add_to_hass(hass)
    car = make_entry(options={**MOCK_OPTIONS, **LIMITS})
    car.add_to_hass(hass)
    links = {"chargers": [charger.entry_id, other.entry_id], "default_charger": charger.entry_id, "current_charger": other.entry_id, "needs_charger": False}
    hass.config_entries.async_update_entry(car, data={**car.data, **links}, minor_version=9)
    assert await hass.config_entries.async_setup(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert car.state is ConfigEntryState.LOADED and car.minor_version == 9
    # the limits of the charger are used by this version too: the car's own 16 A and 3 phases are never above them
    config = car.runtime_data.config["charger"]
    assert config["charging_max_amp"] == 10 and config["charging_phases"] == 1
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / next(iter(response["files"].values()))
    old_coordinator = car.runtime_data
    await backup.async_import(hass, car, path.name, restore_configuration=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.async_add_executor_job(old_coordinator._executor.shutdown, True)
    assert car.minor_version == 9 and {key: car.data[key] for key in links} == links
    assert {key: car.options[key] for key in LIMITS} == LIMITS
    await async_unload_and_join(hass, car)


@pytest.mark.parametrize(
    ("options", "amps", "phases"),
    [({}, 16, 3), ({"charger_limit_max_amp": 10}, 10, 3), ({"charger_limit_phases": 1}, 16, 1), ({"charger_limit_max_amp": 32, "charger_limit_phases": 3}, 16, 3),
     ({"charger_limit_max_amp": 0, "charger_limit_phases": None}, 16, 3), ({"charger_limit_max_amp": "x"}, 16, 3)],
)
def test_the_limits_of_the_charger_that_2_0_copied_into_the_car_are_kept(options, amps, phases) -> None:
    """A car on 16 A and 3 phases on a charger that allows less must not plan, publish or request more (the same code as 2.0)."""
    config = build_config({"charging_max_amp": 16, "charging_phases": 3, **options})
    assert (config["charger"]["charging_max_amp"], config["charger"]["charging_phases"]) == (amps, phases)


@only_1x
async def test_a_car_linked_to_a_charger_that_is_gone_and_a_site_of_2_0_load_untouched(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry()
    car.add_to_hass(hass)
    links = {"chargers": ["gone"], "default_charger": "gone", "current_charger": "gone"}
    hass.config_entries.async_update_entry(car, data={**car.data, **links}, minor_version=9)
    site = make_site_entry(circuits=[["device_a"], ["device_b"]])
    site.add_to_hass(hass)
    hass.config_entries.async_update_entry(site, minor_version=9)
    disabled = make_charger_entry()
    disabled.add_to_hass(hass)
    await hass.config_entries.async_set_disabled_by(disabled.entry_id, config_entries.ConfigEntryDisabler.USER)  # (sets the integration up)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [e.state for e in (car, site)] == [ConfigEntryState.LOADED, ConfigEntryState.LOADED]
    assert (car.minor_version, site.minor_version) == (9, 9)
    assert {key: car.data[key] for key in links} == links and site.options["circuits"] == [["device_a"], ["device_b"]]
    assert disabled.state is ConfigEntryState.NOT_LOADED and dict(disabled.data) == CHARGER_DATA
    await hass.config_entries.async_unload(site.entry_id)
    await async_unload_and_join(hass, car)


@only_1x
async def test_the_notice_of_2_0_about_charger_entries_is_removed(hass: HomeAssistant) -> None:
    """It is a persistent repair that has no text in this version."""
    ir.async_create_issue(hass, DOMAIN, "cjp_upgrade_charger_units", is_persistent=True, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key="charger_upgrade")
    from custom_components.cable_juice_planner import async_setup  # noqa: PLC0415

    assert await async_setup(hass, {})
    assert ir.async_get(hass).async_get_issue(DOMAIN, "cjp_upgrade_charger_units") is None


@only_1x
async def test_the_options_of_a_charger_entry_cannot_be_opened(hass: HomeAssistant) -> None:
    charger = make_charger_entry()
    charger.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(charger.entry_id)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "charger_needs_newer_version"


@only_1x
async def test_the_diagnostics_of_a_charger_entry_do_not_need_a_coordinator(hass: HomeAssistant) -> None:
    charger = make_charger_entry()
    charger.add_to_hass(hass)
    await hass.config_entries.async_setup(charger.entry_id)
    assert await async_get_config_entry_diagnostics(hass, charger) == {"charger_unit": True, "state": "setup_error"}


async def test_import_data_refuses_a_charger_entry(hass: HomeAssistant, loaded_entry) -> None:
    charger = make_charger_entry()
    charger.add_to_hass(hass)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "import_data", {"config_entry_id": charger.entry_id, "file": "x.json"}, blocking=True)
    assert err.value.translation_key == "not_an_instance"


async def test_a_charger_entry_does_not_take_a_prefix_or_change_the_cars_around_it(hass: HomeAssistant) -> None:
    """A new car may have the default prefix although a charger entry (which has none) exists, but not charger_<n>."""
    make_charger_entry().add_to_hass(hass)
    for prefix, error in (("charger_1", "invalid_prefix"), ("charger_12", "invalid_prefix")):
        assert (await _instance(hass, prefix))["errors"] == {CONF_ENTITY_PREFIX: error}
    result = await _instance(hass, "")
    assert not result.get("errors"), result  # the default prefix is free: the charger entry does not use it
    assert result["step_id"] == "charger"
    # charger_alpha is an ordinary name
    assert (await _instance(hass, "charger_alpha")).get("step_id") == "charger"


async def _instance(hass: HomeAssistant, prefix: str):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "instance"})
    return await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ENTITY_PREFIX: prefix, "language": "da"})


async def test_a_charger_entry_is_not_a_car_ahead_of_the_cars(hass: HomeAssistant) -> None:
    """The cars ahead of a car (priority, own meter) are cars only, whatever a charger entry has in its options."""
    options = {"site_priority": 1, "charger_in_house_meter": False, "charger_power_entity_id": "sensor.other_power", "charging_max_amp": 16}
    make_charger_entry(**options).add_to_hass(hass)
    car = make_entry(options={**options, "charger_power_entity_id": "sensor.car_power"})
    car.add_to_hass(hass)
    assert lower_priority_charger_power_entities(hass, None, "sensor.mine", 0.5, include_own_meter=True) == ["sensor.car_power"]
    assert list(own_meter_chargers_ahead(hass, None, "sensor.mine", 5)) == ["sensor.car_power"]


# ---------------------------------------------------------------------- #
# The repair that offers the backup from before the upgrade to 2.0
# ---------------------------------------------------------------------- #
async def _car_upgraded_by_2_0(hass: HomeAssistant, config_dir: Path, *, backup: bool = True, prefix: str | None = None):
    """A car that had 30 days of history, was backed up by 2.0, upgraded (20 days, links, minor 9) and now runs on this version."""
    set_source_states(hass)
    car = make_entry() if prefix is None else make_entry(prefix)
    car.add_to_hass(hass)
    hass.config_entries.async_update_entry(car, options={**car.options, "power_values_db_data_to_save": 30})
    assert await hass.config_entries.async_setup(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    name = await async_export(hass, car, "before_migration") if backup else None
    await async_unload_and_join(hass, car)
    charger = make_charger_entry()
    charger.add_to_hass(hass)
    links = {"chargers": [charger.entry_id], "default_charger": charger.entry_id, "needs_charger": False}
    hass.config_entries.async_update_entry(car, data={**car.data, **links}, options={**car.options, "power_values_db_data_to_save": 20, **LIMITS}, minor_version=9)
    assert await hass.config_entries.async_setup(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return car, charger, name


def _downgrade_issue(hass: HomeAssistant, car):
    return ir.async_get(hass).async_get_issue(DOMAIN, downgrade_issue_id(car.entry_id))


@only_1x
async def test_a_car_upgraded_by_2_0_with_its_backup_still_there_gets_the_repair(hass: HomeAssistant, config_dir: Path) -> None:
    car, _charger, name = await _car_upgraded_by_2_0(hass, config_dir)
    issue = _downgrade_issue(hass, car)
    assert issue is not None and issue.is_fixable and issue.translation_key == "downgraded_from_charger_units"
    assert issue.data == {"kind": "downgraded_from_charger_units", "entry_id": car.entry_id, "file": name}
    assert issue.translation_placeholders["file"] == name and issue.translation_placeholders["name"] == car.title
    await async_unload_and_join(hass, car)


@only_1x
async def test_no_repair_without_the_backup_or_for_a_car_this_version_knows(hass: HomeAssistant, config_dir: Path) -> None:
    car, _charger, _name = await _car_upgraded_by_2_0(hass, config_dir, backup=False)
    assert _downgrade_issue(hass, car) is None  # nothing to restore
    await async_unload_and_join(hass, car)

    other = make_entry("other")
    other.add_to_hass(hass)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert other.minor_version == 8 and _downgrade_issue(hass, other) is None
    await async_unload_and_join(hass, other)


@only_1x
async def test_the_repair_is_for_the_backup_of_its_own_car_and_the_newest_one(hass: HomeAssistant, config_dir: Path) -> None:
    other = make_entry("other")
    other.add_to_hass(hass)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    other_name = await async_export(hass, other, "before_migration")
    await async_unload_and_join(hass, other)
    car, _charger, name = await _car_upgraded_by_2_0(hass, config_dir)
    assert _downgrade_issue(hass, car).data["file"] == name != other_name
    await async_unload_and_join(hass, car)


@only_1x
async def test_the_repair_restores_the_state_before_the_upgrade_and_puts_the_entry_back(hass: HomeAssistant, config_dir: Path) -> None:
    car, charger, name = await _car_upgraded_by_2_0(hass, config_dir)
    issue = _downgrade_issue(hass, car)
    flow = await async_create_fix_flow(hass, issue.issue_id, issue.data)
    flow.hass, flow.handler, flow.context, flow.flow_id = hass, DOMAIN, {"issue_id": issue.issue_id}, "test"
    result = await flow.async_step_init()
    assert result["type"] is FlowResultType.FORM and result["description_placeholders"] == issue.translation_placeholders
    result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert car.options["power_values_db_data_to_save"] == 30  # from before the upgrade
    assert not set(LIMITS) & set(car.options)  # what 2.0 added is gone: the car is not limited by the charger of 2.0 any more
    assert car.runtime_data.config["charger"]["charging_max_amp"] == 16 and car.state is ConfigEntryState.LOADED
    assert car.minor_version == 8 and not {"chargers", "default_charger", "current_charger", "needs_charger"} & set(car.data)
    assert _downgrade_issue(hass, car) is None
    assert list(config_dir.glob("*_before_import.json"))  # what it was is kept, the import can be undone
    assert hass.config_entries.async_get_entry(charger.entry_id) is not None  # the charger entry is not deleted
    await async_unload_and_join(hass, car)


@only_1x
async def test_removing_the_car_removes_the_repair(hass: HomeAssistant, config_dir: Path) -> None:
    car, _charger, _name = await _car_upgraded_by_2_0(hass, config_dir)
    assert _downgrade_issue(hass, car) is not None
    await hass.config_entries.async_remove(car.entry_id)
    assert _downgrade_issue(hass, car) is None


@only_1x
async def test_a_restore_that_cannot_be_done_aborts_and_leaves_the_car_as_it_is(hass: HomeAssistant, config_dir: Path) -> None:
    car, _charger, name = await _car_upgraded_by_2_0(hass, config_dir)
    issue = _downgrade_issue(hass, car)
    (config_dir / name).unlink()  # the backup was deleted after the repair was raised
    flow = await async_create_fix_flow(hass, issue.issue_id, issue.data)
    flow.hass, flow.handler, flow.context, flow.flow_id = hass, DOMAIN, {"issue_id": issue.issue_id}, "test"
    result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "restore_failed" and name in result["description_placeholders"]["error"]
    assert car.minor_version == 9 and car.options["power_values_db_data_to_save"] == 20 and car.state is ConfigEntryState.LOADED
    await async_unload_and_join(hass, car)


async def test_a_car_that_is_not_set_up_is_not_restored(hass: HomeAssistant, config_dir: Path) -> None:
    from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415

    car, _charger, name = await _car_upgraded_by_2_0(hass, config_dir)
    await async_unload_and_join(hass, car)  # (a disabled entry is the same: its databases would wait in memory for a restart)
    with pytest.raises(HomeAssistantError) as err:
        await async_restore_before_upgrade(hass, car.entry_id, name, 8)
    assert err.value.translation_key == "restore_not_possible"
    assert car.minor_version == 9 and car.options["power_values_db_data_to_save"] == 20


@only_1x
async def test_the_newest_backup_of_the_car_is_the_one_offered(hass: HomeAssistant, config_dir: Path) -> None:
    car, _charger, first = await _car_upgraded_by_2_0(hass, config_dir)
    await asyncio.sleep(1.1)  # (the file name has the second)
    newer = await async_export(hass, car, "before_migration")
    assert newer != first
    await hass.config_entries.async_reload(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _downgrade_issue(hass, car).data["file"] == newer
    await async_unload_and_join(hass, car)


async def test_the_issue_is_kept_and_not_raised_for_2_0_itself(hass: HomeAssistant, config_dir: Path) -> None:
    """On a version that knows chargers (minor 9) there is nothing to offer; the entry here is at 9 and the version too."""
    car, _charger, _name = await _car_upgraded_by_2_0(hass, config_dir)
    await async_check_downgrade(hass, car, 9)
    assert _downgrade_issue(hass, car) is None
    await async_check_downgrade(hass, car, 8)
    assert _downgrade_issue(hass, car) is not None
    await async_unload_and_join(hass, car)


@only_2x
async def test_2_0_keeps_its_upgrade_notice_over_a_restart_and_offers_no_restore(hass: HomeAssistant, config_dir: Path) -> None:
    """The same code runs in 2.0: setting it up must not delete its own notice (async_setup does that for 1.x only), raise no
    repair for a car at its own version, and a restore from a stale repair is refused and leaves the car as it is."""
    from custom_components.cable_juice_planner.upgrade_notice import NOTICE_ID  # noqa: PLC0415

    ir.async_create_issue(hass, DOMAIN, NOTICE_ID, is_persistent=True, severity=ir.IssueSeverity.WARNING, translation_key="charger_upgrade", is_fixable=False)
    car, _charger, _name = await _car_upgraded_by_2_0(hass, config_dir)
    assert ir.async_get(hass).async_get_issue(DOMAIN, NOTICE_ID) is not None
    assert _downgrade_issue(hass, car) is None
    before = (dict(car.data), dict(car.options), car.minor_version)
    with pytest.raises(Exception):  # noqa: B017, PT011 - the refusal of a restore this version cannot make
        await async_restore_before_upgrade(hass, car.entry_id, "x.json", CJPConfigFlow.MINOR_VERSION)
    assert (dict(car.data), dict(car.options), car.minor_version) == before
    await async_unload_and_join(hass, car)
