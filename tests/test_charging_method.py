"""The charging method (select): the one setting for how the plan charges, and the fill_up switch of the versions before it, which
is gone (a switch that was on becomes the method weekly, with a repair): the start, a backup, the PyScript helper, every method
with the work plan, and what the engine reads."""
from __future__ import annotations

import datetime
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import mock_restore_cache

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.const import (
    CHARGING_METHODS,
    DEFAULT_CHARGING_METHOD,
    DOMAIN,
    FILL_UP_REMOVED_ISSUE,
    FILL_UP_UNUSED_ISSUE,
    MIGRATED_CHARGING_METHOD,
)
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.management import backup
from custom_components.cable_juice_planner.management.backup import BACKUP_DIR

from .conftest import OBJECT_PREFIX, async_advance, async_setup, async_unload_and_join, make_entry, set_source_states
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, snapshot

SELECT = f"select.{OBJECT_PREFIX}_charging_method"
FILL_UP = f"switch.{OBJECT_PREFIX}_fill_up"
WORKPLAN = f"switch.{OBJECT_PREFIX}_workplan_charging"


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def _select(hass: HomeAssistant, method: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": method}, blocking=True)
    await _settle(hass)


async def _switch(hass: HomeAssistant, entity_id: str, on: bool) -> None:
    await hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True)
    await _settle(hass)


def _method(hass: HomeAssistant) -> str:
    return hass.states.get(SELECT).state


@pytest.fixture
async def started(hass: HomeAssistant, mock_entry):
    """The entry after a start with nothing restored, and a list of the jobs run from here on."""
    set_source_states(hass)
    await async_setup(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    coordinator.test_jobs = []
    run_job = coordinator.async_run_job

    async def counted(name, *args, **kwargs):
        coordinator.test_jobs.append(name)
        return await run_job(name, *args, **kwargs)

    coordinator.async_run_job = counted
    yield mock_entry
    if mock_entry.state.name == "LOADED":
        await async_unload_and_join(hass, mock_entry)


# --- the select -----------------------------------------------------------------------------------------------------------


async def test_the_default_method_is_the_foresighted_one_and_there_is_no_fill_up_switch(hass: HomeAssistant, started) -> None:
    assert _method(hass) == DEFAULT_CHARGING_METHOD == "fremsynet"
    assert hass.states.get(SELECT).attributes["options"] == ["fremsynet", "smart", "weekly", "always", "off"] == CHARGING_METHODS
    assert hass.states.get(FILL_UP) is None and er.async_get(hass).async_get(FILL_UP) is None
    assert "fill_up" not in started.runtime_data.settings


@pytest.mark.parametrize("method", CHARGING_METHODS)
async def test_the_method_is_the_one_selected_and_replans_once(hass: HomeAssistant, started, method: str) -> None:
    """The 5 second debounce of the settings: one recalculation, and no job of its own for a rule any more."""
    coordinator = started.runtime_data
    await _select(hass, "weekly" if method != "weekly" else "smart")
    await _select(hass, method)
    assert _method(hass) == method and coordinator.settings["charging_method"] == method
    await async_advance(hass, 6)
    await _settle(hass)
    assert coordinator.test_jobs.count("recalculate") == 1, coordinator.test_jobs
    assert "charging_rule_changed" not in coordinator.test_jobs


# --- the work plan --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method", CHARGING_METHODS)
async def test_every_method_can_be_used_with_the_work_plan(hass: HomeAssistant, started, method: str) -> None:
    """Weekly charging used to turn the work plan off (and the work plan weekly charging): no method excludes it now."""
    await _switch(hass, WORKPLAN, True)
    await _select(hass, method)
    assert hass.states.get(WORKPLAN).state == "on" and _method(hass) == method
    await _select(hass, "weekly" if method != "weekly" else "smart")
    await _switch(hass, WORKPLAN, False)
    await _switch(hass, WORKPLAN, True)
    assert hass.states.get(WORKPLAN).state == "on" and _method(hass) == ("weekly" if method != "weekly" else "smart")
    assert not [n for n in started.runtime_data.test_jobs if n == "charging_rule_changed"]


@pytest.mark.parametrize("method", CHARGING_METHODS)
def test_the_start_keeps_the_method_and_the_work_plan_together(method: str) -> None:
    _, _, result = _start(charging_method=method, workplan_charging=True)
    assert result.error is None, result.error
    assert "charging_method" not in result.settings and "workplan_charging" not in result.settings
    assert not [notice for notice in result.notifications if "conflict" in notice[2]]


# --- the start ----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method", CHARGING_METHODS)
async def test_the_stored_method_is_restored(hass: HomeAssistant, mock_entry, method: str) -> None:
    mock_restore_cache(hass, [State(SELECT, method)])
    set_source_states(hass)
    await async_setup(hass, mock_entry)
    assert _method(hass) == method
    await async_unload_and_join(hass, mock_entry)


async def _setup_from_version_6(hass: HomeAssistant, entry, *, fill_up: str | None, method: str | None = None) -> er.RegistryEntry | None:
    """An entry of the version with the fill_up switch (2.6): its stored state, and the method's if it had one."""
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, minor_version=6)
    ent_reg = er.async_get(hass)
    stored = []
    old = None
    if fill_up is not None:
        old = ent_reg.async_get_or_create("switch", DOMAIN, f"{entry.entry_id}_fill_up", suggested_object_id=f"{OBJECT_PREFIX}_fill_up")
        stored.append(State(old.entity_id, fill_up))
    if method is not None:
        stored.append(State(SELECT, method))
    mock_restore_cache(hass, stored)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    return old


def _issue(hass: HomeAssistant, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{FILL_UP_REMOVED_ISSUE}_{entry.entry_id}")


async def test_an_update_with_fill_up_on_chooses_weekly_removes_the_switch_and_says_so(hass: HomeAssistant, mock_entry) -> None:
    old = await _setup_from_version_6(hass, mock_entry, fill_up="on")
    assert _method(hass) == "weekly"
    assert mock_entry.minor_version == 9
    assert er.async_get(hass).async_get(old.entity_id) is None and hass.states.get(FILL_UP) is None
    issue = _issue(hass, mock_entry)
    assert issue is not None and issue.translation_key == FILL_UP_REMOVED_ISSUE and issue.is_persistent and not issue.is_fixable
    assert issue.translation_placeholders["switch"] == FILL_UP and issue.translation_placeholders["select"] == SELECT
    assert issue.config_entry_id == mock_entry.entry_id  # removed with the entry
    assert MIGRATED_CHARGING_METHOD not in mock_entry.data, "the start value is gone once the select has applied it"
    assert hass.states.get(f"sensor.{OBJECT_PREFIX}_current_charging_rule").state[0] != "⛔"
    await async_unload_and_join(hass, mock_entry)


async def test_the_switch_that_was_on_beats_the_selects_own_state_at_the_update(hass: HomeAssistant, mock_entry) -> None:
    await _setup_from_version_6(hass, mock_entry, fill_up="on", method="smart")
    assert _method(hass) == "weekly"
    await async_unload_and_join(hass, mock_entry)


async def test_the_method_chosen_after_the_update_is_kept_at_the_next_start(hass: HomeAssistant, mock_entry) -> None:
    """The weekly of the update is a start value: it does not come back when the user has chosen another method."""
    await _setup_from_version_6(hass, mock_entry, fill_up="on")
    await _select(hass, "smart")
    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    await _settle(hass)
    mock_restore_cache(hass, [State(SELECT, "smart")])
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await _settle(hass)
    assert _method(hass) == "smart"
    await async_unload_and_join(hass, mock_entry)


async def test_the_repair_goes_with_the_entry_and_names_the_entrys_own_select(hass: HomeAssistant, mock_entry, config_dir: Path) -> None:
    """A renamed switch does not rename the select the repair points at, and removing the car removes its repair.
    (config_dir: removing an entry writes a backup, which must not be left in the folder the other tests use)"""
    entry = mock_entry
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, minor_version=6)
    ent_reg = er.async_get(hass)
    old = ent_reg.async_get_or_create("switch", DOMAIN, f"{entry.entry_id}_fill_up", suggested_object_id="holiday")
    mock_restore_cache(hass, [State(old.entity_id, "on")])
    set_source_states(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    issue = _issue(hass, entry)
    assert issue.translation_placeholders["switch"] == "switch.holiday" and issue.translation_placeholders["select"] == SELECT
    assert await hass.config_entries.async_remove(entry.entry_id) is not None
    await _settle(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"{FILL_UP_REMOVED_ISSUE}_{entry.entry_id}") is None


async def test_the_update_does_not_reload_the_entry_and_the_method_is_stored(hass: HomeAssistant, mock_entry, hass_storage) -> None:
    """The start value is dropped from the entry without a reload, and the select's state is written then (not 15 minutes later)."""
    reloads = []
    original = hass.config_entries.async_schedule_reload
    hass.config_entries.async_schedule_reload = lambda entry_id: reloads.append(entry_id) or original(entry_id)
    await _setup_from_version_6(hass, mock_entry, fill_up="on")
    assert not reloads
    # what is written to disk (the states read at the start are not updated by a dump)
    written = {item["state"]["entity_id"]: item["state"]["state"] for item in hass_storage["core.restore_state"]["data"]}
    assert written.get(SELECT) == "weekly"
    await async_unload_and_join(hass, mock_entry)


AUTOMATIONS = """
- id: "1"
  alias: Holiday charging
  trigger:
    - platform: time
      at: "08:00:00"
  action:
    - service: switch.turn_on
      target:
        entity_id: switch.cjp_test_fill_up
- id: "2"
  alias: Other car
  trigger:
    - platform: time
      at: "09:00:00"
  condition:
    - condition: template
      value_template: "{{ is_state('switch.cjp_test_fill_up', 'off') }}"
  action:
    - service: switch.turn_on
      target:
        entity_id: switch.cjp_test_fill_up_other
- id: "3"
  alias: Nothing to do with it
  trigger:
    - platform: time
      at: "10:00:00"
  action:
    - service: light.turn_on
"""


def test_the_automations_that_mention_a_switch_are_found(tmp_path: Path) -> None:
    from custom_components.cable_juice_planner.management.automation_inputs import automations_using_entity

    path = tmp_path / "automations.yaml"
    path.write_text(AUTOMATIONS, encoding="utf-8")
    assert automations_using_entity(str(path), FILL_UP) == ["Holiday charging", "Other car"], "a template counts, another entity does not"
    assert automations_using_entity(str(path), "switch.cjp_other_fill_up") == []
    assert automations_using_entity(str(tmp_path / "missing.yaml"), FILL_UP) == []
    path.write_text("not: [a list", encoding="utf-8")
    assert automations_using_entity(str(path), FILL_UP) == []
    path.write_text(f"- alias: Template\n  conditions:\n    - condition: template\n      value_template: '{{{{ states.{FILL_UP}.state }}}}'\n", encoding="utf-8")
    assert automations_using_entity(str(path), FILL_UP) == ["Template"]
    # a device-based step keeps the entity's registry id
    path.write_text("- alias: Device step\n  actions:\n    - device_id: abc\n      entity_id: 0123456789abcdef\n      domain: switch\n      type: turn_on\n", encoding="utf-8")
    assert automations_using_entity(str(path), FILL_UP, "0123456789abcdef") == ["Device step"]
    assert automations_using_entity(str(path), FILL_UP) == []
    # a file that cannot be loaded (!secret without the secret) is searched as text and named by its file
    path.write_text(f"- alias: Secret\n  actions:\n    - action: notify.me\n      data:\n        message: !secret nothing\n    - action: switch.turn_on\n      target:\n        entity_id: {FILL_UP}\n", encoding="utf-8")
    assert automations_using_entity(str(path), FILL_UP) == ["automations.yaml"]
    assert automations_using_entity(str(path), "switch.cjp_other_fill_up") == []


@pytest.mark.parametrize("state", ["off", "on"])
async def test_an_automation_that_uses_the_switch_gives_a_repair_also_when_it_was_off(hass: HomeAssistant, mock_entry, config_dir: Path, state: str) -> None:
    (config_dir.parent / "automations.yaml").write_text(AUTOMATIONS, encoding="utf-8")
    await _setup_from_version_6(hass, mock_entry, fill_up=state)
    issue = _issue(hass, mock_entry)
    assert issue is not None and issue.is_persistent and not issue.is_fixable
    assert issue.translation_key == (FILL_UP_REMOVED_ISSUE if state == "on" else FILL_UP_UNUSED_ISSUE)
    assert "- Holiday charging" in issue.translation_placeholders["automations"] and "Nothing to do" not in issue.translation_placeholders["automations"]
    assert _method(hass) == ("weekly" if state == "on" else "fremsynet"), "the method follows the switch, not the automation"
    await async_unload_and_join(hass, mock_entry)


async def test_the_repair_of_a_switch_that_was_on_says_so_when_no_automation_uses_it(hass: HomeAssistant, mock_entry, config_dir: Path) -> None:
    await _setup_from_version_6(hass, mock_entry, fill_up="on")
    issue = _issue(hass, mock_entry)
    assert issue.translation_key == FILL_UP_REMOVED_ISSUE and issue.translation_placeholders["automations"] == "-"
    await async_unload_and_join(hass, mock_entry)


async def test_an_update_with_fill_up_off_removes_the_switch_without_a_repair(hass: HomeAssistant, mock_entry, config_dir: Path) -> None:
    old = await _setup_from_version_6(hass, mock_entry, fill_up="off")
    assert _method(hass) == "fremsynet" and mock_entry.minor_version == 9
    assert er.async_get(hass).async_get(old.entity_id) is None
    assert _issue(hass, mock_entry) is None
    await async_unload_and_join(hass, mock_entry)


async def test_an_update_without_a_fill_up_switch_leaves_nothing_behind(hass: HomeAssistant, mock_entry, config_dir: Path) -> None:
    await _setup_from_version_6(hass, mock_entry, fill_up=None)
    assert _method(hass) == "fremsynet" and _issue(hass, mock_entry) is None and mock_entry.minor_version == 9
    await async_unload_and_join(hass, mock_entry)


async def _setup_with_helper(hass: HomeAssistant, entry, state: str) -> None:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "legacy_prefix": "ev"})
    hass.states.async_set("input_boolean.ev_fill_up", state)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)


async def test_the_pyscript_helper_with_fill_up_on_starts_on_weekly(hass: HomeAssistant, mock_entry) -> None:
    """The import of a PyScript installation: input_boolean.<prefix>_fill_up is the switch's value, the method has none."""
    await _setup_with_helper(hass, mock_entry, "on")
    assert _method(hass) == "weekly"
    await async_unload_and_join(hass, mock_entry)


async def test_the_pyscript_helper_with_fill_up_off_starts_on_the_default_method(hass: HomeAssistant, mock_entry) -> None:
    await _setup_with_helper(hass, mock_entry, "off")
    assert _method(hass) == "fremsynet"
    await async_unload_and_join(hass, mock_entry)


# --- a backup ----------------------------------------------------------------------------------------------------------------


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    return tmp_path / BACKUP_DIR


async def _import_edited_backup(hass: HomeAssistant, config_dir: Path, entry, edit) -> None:
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    path = config_dir.parent / next(iter(response["files"].values()))
    data = json.loads(path.read_text(encoding="utf-8"))
    edit(data["settings"])
    path.write_text(json.dumps(data), encoding="utf-8")
    old = entry.runtime_data
    await backup.async_import(hass, entry, path.name)
    await _settle(hass)
    await hass.async_add_executor_job(old._executor.shutdown, True)


async def test_a_backup_holds_the_method_and_no_fill_up_switch(hass: HomeAssistant, config_dir: Path, started) -> None:
    await _select(hass, "smart")
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    data = json.loads((config_dir.parent / next(iter(response["files"].values()))).read_text(encoding="utf-8"))
    assert data["settings"]["select.charging_method"] == "smart"
    assert "switch.fill_up" not in data["settings"]


async def test_a_backup_of_a_version_with_fill_up_on_restores_weekly_over_the_methods_own_state(
    hass: HomeAssistant, config_dir: Path, started
) -> None:
    await _select(hass, "smart")  # the entity's own last state, which an older backup does not know of

    def old_backup(settings: dict) -> None:
        settings.pop("select.charging_method")
        settings["switch.fill_up"] = "on"

    await _import_edited_backup(hass, config_dir, started, old_backup)
    assert _method(hass) == "weekly"
    assert hass.states.get(FILL_UP) is None


async def test_a_backup_of_a_version_with_fill_up_off_restores_the_default_method(
    hass: HomeAssistant, config_dir: Path, started
) -> None:
    await _select(hass, "smart")

    def old_backup(settings: dict) -> None:
        settings.pop("select.charging_method")
        settings["switch.fill_up"] = "off"

    await _import_edited_backup(hass, config_dir, started, old_backup)
    assert _method(hass) == "fremsynet"


async def test_a_backup_with_the_method_restores_it(hass: HomeAssistant, config_dir: Path, started) -> None:
    await _select(hass, "smart")

    def backup_of_weekly(settings: dict) -> None:
        settings["select.charging_method"] = "weekly"
        settings["switch.fill_up"] = "off"  # (a leftover of an older backup: the method decides)

    await _import_edited_backup(hass, config_dir, started, backup_of_weekly)
    assert _method(hass) == "weekly"


# --- what the engine reads ----------------------------------------------------------------------------------------------------


def _engine(**settings):
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings=settings, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


@pytest.mark.parametrize(
    ("method", "weekly", "no_rule"),
    [("fremsynet", None, True), ("smart", None, False), ("weekly", True, False), ("not a method", None, True)],
)
def test_the_engine_reads_the_method(method: str, weekly, no_rule: bool) -> None:
    engine, snap = _engine(charging_method=method, typical_daily_distance=0.0)  # (the default method charges for a distance above 0)
    result = engine.run_job(snap, lambda: (engine.fill_up_charging_enabled(), engine.no_charging_modes_active(), engine.charging_method()))
    assert result.error is None, result.error
    assert result.value[:2] == (weekly, no_rule)
    assert result.value[2] in CHARGING_METHODS


def test_a_change_of_method_replans() -> None:
    """Fremsynet and Smart are both no weekly charging: the plan is made again because the method itself is in the hash."""
    engine, snap = _engine(charging_method="fremsynet")

    def hashes(method: str) -> str:
        engine._snap.settings["charging_method"] = method
        return engine.make_hashable_snapshot(engine.get_hash_dict()["SETTINGS"])

    result = engine.run_job(snap, lambda: [hashes(method) for method in CHARGING_METHODS])
    assert result.error is None, result.error
    assert len(set(result.value)) == len(CHARGING_METHODS), "every method must change the hash of the settings"


def _start(**settings):
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(now, settings=settings, **PLUGGED_IN)
    return engine, snap, engine.run_job(snap, engine.startup, {})


# --- the Read more of the dashboard section -------------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
def test_the_read_more_of_the_charging_method_covers_what_is_below_it(language: str) -> None:
    """The section shows the method select and the typical daily distance: its text names every method and that distance, in
    the words the entities have, and says what AI means (price forecasts and statistics, not a language model)."""
    from custom_components.cable_juice_planner.utils.formatting import load_texts

    base = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner"
    entity = json.loads((base / "translations" / f"{language}.json").read_text(encoding="utf-8"))["entity"]
    texts = load_texts(language, "DKK")
    help_text = texts["entity_help.charging_method"]
    section = texts["dashboard.section_charging_method"]
    assert section == entity["select"]["charging_method"]["name"], "the section is named like the select"
    for method in CHARGING_METHODS:
        assert f"**{entity['select']['charging_method']['state'][method]}**" in help_text, (language, method)
    assert entity["number"]["typical_daily_distance"]["name"].lower() in help_text.lower(), language
    assert "AI" in help_text and "07:00" in help_text
    assert "section_fill_up" not in " ".join(texts) and "dashboard.section_fill_up" not in texts
    # the placeholders the help fills in are settings (the distance unit is filled in when the texts are loaded): nothing else in braces
    import re

    assert set(re.findall(r"\{(\w+)\}", help_text)) == {"max_recommended_charge_limit_battery_level", "typical_daily_distance", "min_daily_battery_level"}


# --- the removed switch: two cars, a failed setup, a disabled switch --------------------------------------------------------


def _version_6(hass: HomeAssistant, prefix: str, *, disabled: bool = False):
    """A second or any other car of the version with the fill_up switch, added but not set up."""
    entry = make_entry(prefix)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, minor_version=6)
    old = er.async_get(hass).async_get_or_create(
        "switch", DOMAIN, f"{entry.entry_id}_fill_up", suggested_object_id=f"cjp_{prefix}_fill_up",
        disabled_by=er.RegistryEntryDisabler.USER if disabled else None,
    )
    return entry, old


async def test_each_car_gets_the_method_and_the_repair_of_its_own_switch(hass: HomeAssistant, config_dir: Path) -> None:
    first, first_switch = _version_6(hass, "first")
    second, second_switch = _version_6(hass, "second")
    mock_restore_cache(hass, [State(first_switch.entity_id, "on"), State(second_switch.entity_id, "off")])
    set_source_states(hass)
    assert await hass.config_entries.async_setup(first.entry_id)  # (sets up every entry of the integration)
    await _settle(hass)
    assert hass.states.get("select.cjp_first_charging_method").state == "weekly"
    assert hass.states.get("select.cjp_second_charging_method").state == "fremsynet"
    assert _issue(hass, first).translation_placeholders["car"] == first.title and _issue(hass, second) is None
    assert er.async_get(hass).async_get(first_switch.entity_id) is None and er.async_get(hass).async_get(second_switch.entity_id) is None
    for entry in (first, second):
        await async_unload_and_join(hass, entry)


async def test_the_method_of_the_switch_is_kept_when_the_setup_after_the_update_fails(hass: HomeAssistant, mock_entry) -> None:
    """The switch is gone after the migration: its weekly waits in the entry until a setup has applied it."""
    with patch("custom_components.cable_juice_planner.coordinator.CJPCoordinator.async_setup", side_effect=RuntimeError("no start")):
        mock_entry.add_to_hass(hass)
        hass.config_entries.async_update_entry(mock_entry, minor_version=6)
        old = er.async_get(hass).async_get_or_create("switch", DOMAIN, f"{mock_entry.entry_id}_fill_up", suggested_object_id=f"{OBJECT_PREFIX}_fill_up")
        mock_restore_cache(hass, [State(old.entity_id, "on")])
        set_source_states(hass)
        assert not await hass.config_entries.async_setup(mock_entry.entry_id)
        await _settle(hass)
    assert mock_entry.minor_version == 9 and mock_entry.data[MIGRATED_CHARGING_METHOD] == "weekly"
    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await _settle(hass)
    assert _method(hass) == "weekly" and MIGRATED_CHARGING_METHOD not in mock_entry.data
    await async_unload_and_join(hass, mock_entry)


async def test_a_disabled_switch_without_a_stored_state_is_removed_and_changes_nothing(hass: HomeAssistant, config_dir: Path) -> None:
    entry, old = _version_6(hass, "first", disabled=True)
    mock_restore_cache(hass, [])
    set_source_states(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    assert hass.states.get("select.cjp_first_charging_method").state == "fremsynet"
    assert er.async_get(hass).async_get(old.entity_id) is None and _issue(hass, entry) is None
    await async_unload_and_join(hass, entry)
