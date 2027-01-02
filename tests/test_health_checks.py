"""Health checks: the repairs of a car or battery entry for what has gone wrong, removed only once it is fixed."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
import datetime
import json
import re
from pathlib import Path
from typing import Any

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.cable_juice_planner.const import DOMAIN, ISSUE_SITE_SHARE_UNKNOWN
from custom_components.cable_juice_planner.management import health_checks
from custom_components.cable_juice_planner.management.dependency_checks import remove_issues
from custom_components.cable_juice_planner.management.health_checks import (
    HEALTH_ISSUES,
    ISSUE_BATTERY_FRACTION,
    ISSUE_BLUEPRINT,
    ISSUE_CHARGER_OUTSIDE_METER,
    ISSUE_CIRCUIT_ZERO,
    ISSUE_CONSUMPTION_FROZEN,
    ISSUE_MISSING,
    ISSUE_NOT_FOLLOWING,
    ISSUE_POWER_UNIT,
    ISSUE_PRICE_SCALE,
    ISSUE_STATUS,
    ISSUE_UNITS,
    NOT_FOLLOWING_EVENTS,
    RECHECK_DELAY,
    STATUS_RECHECK_DELAY,
    STATUS_UNKNOWN_DAYS,
    HealthWatcher,
    async_remove_health_store,
    store_key,
)
from custom_components.cable_juice_planner.site import ISSUE_FUSE_EXCEEDED, ISSUE_GRID_POWER, ISSUE_PHASE_UNITS

from .conftest import async_setup, async_unload_and_join, make_entry, make_site_entry, set_source_states
from .health_helpers import (  # noqa: F401 - with the fixtures
    AUTOMATION_ID,
    KW_HISTORY,
    POWER,
    PRICE,
    SETTLE_ONE_HOUR,
    advance,
    ago,
    automations,
    blueprint_item,
    config_dir,
    create_issue,
    entry,
    issue,
    make,
    recorder,
    register_automation,
    rewind_history,
    seed,
    settle,
    start,
    storage,
    watcher_clock,
    watchers,
    write_automations,
)

STATUS = "sensor.test_charger_status"
DISABLED = er.RegistryEntryDisabler.USER


def placeholders_of(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


# ---------------------------------------------------------------------- #
# Entities that are disabled or missing
# ---------------------------------------------------------------------- #


async def test_a_disabled_or_missing_entity_is_a_repair_until_it_is_back(hass, entry, automations, watchers) -> None:
    registry = er.async_get(hass)
    registry.async_get_or_create("sensor", "test", "power", suggested_object_id="charger_power", disabled_by=DISABLED)
    hass.states.async_set("sensor.unavailable_one", "unavailable")  # only unavailable: not listed (the planner's notification covers it, see AGENTS.md)
    watcher = make(hass, entry, automations, watchers, entities=["sensor.charger_power", "sensor.gone", "sensor.unavailable_one", "sensor.watched"], watched=frozenset({"sensor.watched"}))
    await start(hass, watcher)

    found = issue(hass, entry, ISSUE_MISSING)
    assert found is not None and found.translation_key == ISSUE_MISSING and not found.is_fixable
    assert found.config_entry_id == entry.entry_id  # removed with the entry
    assert found.severity == ir.IssueSeverity.WARNING
    assert found.translation_placeholders["prefix"] == "bm"
    assert found.translation_placeholders["disabled"] == "- sensor.charger_power"
    assert found.translation_placeholders["missing"] == "- sensor.gone"

    watcher.stop()
    assert issue(hass, entry, ISSUE_MISSING), "stopping keeps the repair"

    # enabled again and found again: the next check after the registry change (a minute later) removes it
    registry.async_update_entity("sensor.charger_power", disabled_by=None)
    hass.states.async_set("sensor.charger_power", "0")
    hass.states.async_set("sensor.gone", "1")
    restarted = make(hass, entry, automations, watchers, entities=["sensor.charger_power", "sensor.gone"])
    await start(hass, restarted)
    assert issue(hass, entry, ISSUE_MISSING) is None


@pytest.mark.parametrize(
    ("platform", "entity_id", "unit"),
    [("forecast_solar", "sensor.energy_production_today", "kWh"), ("helios_forecast", "sensor.helios_forecast_power_now", "W")],
)
async def test_a_forecast_solar_or_helios_sensor_gets_only_the_missing_check(hass, entry, automations, watchers, platform, entity_id, unit) -> None:
    """The Solcast repair leaves these sensors to the health checks (Forecast.Solar's energy_production_today looks
    like a Solcast day sensor by its name), and their unit (W or kWh) is not judged: the forecast comes from the energy
    platform. Unavailable is no repair; a sensor that is gone is (entities_missing)."""
    from custom_components.cable_juice_planner.management.dependency_checks import DependencyWatcher
    from custom_components.cable_juice_planner.utils.solcast import solcast_endings_for_days

    registry = er.async_get(hass)
    assert registry.async_get_or_create("sensor", platform, f"x_{entity_id}", suggested_object_id=entity_id.split(".")[1]).entity_id == entity_id
    hass.states.async_set(entity_id, "1200", {"unit_of_measurement": unit})
    dependency = DependencyWatcher(hass, entry, "bm", [], entity_id, solcast_endings_for_days(7))
    assert dependency.watched_entities == frozenset()
    await start(hass, make(hass, entry, automations, watchers, entities=[entity_id], watched=dependency.watched_entities))
    for name in (ISSUE_MISSING, ISSUE_UNITS, ISSUE_POWER_UNIT):
        assert issue(hass, entry, name) is None, name
    hass.states.async_set(entity_id, "unavailable")
    await start(hass, make(hass, entry, automations, watchers, entities=[entity_id], watched=dependency.watched_entities))
    assert issue(hass, entry, ISSUE_MISSING) is None
    registry.async_remove(entity_id)
    hass.states.async_remove(entity_id)
    await start(hass, make(hass, entry, automations, watchers, entities=[entity_id], watched=dependency.watched_entities))
    assert issue(hass, entry, ISSUE_MISSING).translation_placeholders["missing"] == f"- {entity_id}"


async def test_the_entities_of_a_registry_change_are_checked_a_minute_later(hass, entry, automations, watchers) -> None:
    watcher = await start(hass, make(hass, entry, automations, watchers, entities=["sensor.later"]))
    assert issue(hass, entry, ISSUE_MISSING)
    # registered again (before any state exists: a state would make the registry pick another entity id)
    er.async_get(hass).async_get_or_create("sensor", "test", "later", suggested_object_id="later")
    await settle(hass)
    assert issue(hass, entry, ISSUE_MISSING), "not checked before the integration had time to reload"
    await advance(hass, seconds=RECHECK_DELAY + 1)
    assert issue(hass, entry, ISSUE_MISSING) is None
    watcher.stop()


async def test_nothing_is_judged_before_home_assistant_has_started(hass, entry, automations, watchers) -> None:
    """A repair from before a restart stays until the first check after the start; the watcher doesn't decide before it."""
    create_issue(hass, entry, ISSUE_MISSING)
    watcher = make(hass, entry, automations, watchers, entities=["sensor.present"])
    await watcher.async_load()  # not started
    hass.states.async_set("sensor.present", "1")
    await watcher.async_check()
    assert issue(hass, entry, ISSUE_MISSING), "a check before the start must not remove the repair"


@pytest.mark.parametrize("name", [ISSUE_UNITS, ISSUE_STATUS, ISSUE_NOT_FOLLOWING, ISSUE_POWER_UNIT, ISSUE_PRICE_SCALE])
async def test_an_ignored_repair_stays_ignored_while_the_problem_persists(hass, entry, automations, watchers, recorder, name) -> None:
    answer: dict[str, Any] = {"value": ([(PRICE, "øre/kWh")], True)}
    if name == ISSUE_UNITS:
        hass.states.async_set("sensor.battery", "50", {"unit_of_measurement": "kWh"})
        watcher = make(hass, entry, automations, watchers, battery_entities=["sensor.battery"])
    elif name == ISSUE_STATUS:
        hass.states.async_set(STATUS, "wobbly", timestamp=ago(minutes=11))
        watcher = make(hass, entry, automations, watchers, status_entity=STATUS)
    elif name == ISSUE_POWER_UNIT:
        recorder.numbers = {POWER: KW_HISTORY}
        hass.states.async_set(POWER, "0.8")
        watcher = make(hass, entry, automations, watchers, power_entities=[POWER])
    elif name == ISSUE_PRICE_SCALE:
        watcher = make(hass, entry, automations, watchers, price_problems=lambda: answer["value"])
    else:
        watcher = make(hass, entry, automations, watchers)
    await start(hass, watcher)
    if name == ISSUE_NOT_FOLLOWING:
        for _ in range(NOT_FOLLOWING_EVENTS):
            watcher.record_charger_problem("gave_up")
        await settle(hass)
    assert issue(hass, entry, name), "the problem is raised first"

    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{name}", True)
    # the problem changes (a higher highest value, another price): the repair is updated, the ignore stays
    if name == ISSUE_POWER_UNIT:
        recorder.numbers = {POWER: [*KW_HISTORY, 9.0]}
        rewind_history(watcher, POWER)
    elif name == ISSUE_PRICE_SCALE:
        answer["value"] = ([(PRICE, "ct/kWh")], True)
    await advance(hass, hours=1, seconds=1)  # the hourly check: the problem is still there
    if name == ISSUE_POWER_UNIT:
        assert "≤ 9" in issue(hass, entry, name).translation_placeholders["entities"], "the repair shows the new highest value"
    found = issue(hass, entry, name)
    assert found is not None and found.dismissed_version is not None


async def test_an_attribute_change_of_a_listed_automation_is_no_check(hass, entry, automations, watchers, monkeypatch) -> None:
    write_automations(automations, blueprint_item(AUTOMATION_ID))
    entity_id = register_automation(hass, state="on")
    calls: list[tuple] = []
    original = health_checks.automation.blueprint_automations

    def counted(*args):
        calls.append(args)
        return original(*args)

    monkeypatch.setattr(health_checks.automation, "blueprint_automations", counted)
    await start(hass, make(hass, entry, automations, watchers))
    checked = len(calls)
    hass.states.async_set(entity_id, "on", {"friendly_name": "Laden", "last_triggered": "2026-11-21T10:00:00+00:00"})
    await settle(hass)
    assert len(calls) == checked, "last_triggered every run is no reason to read automations.yaml"
    hass.states.async_set(entity_id, "off", {"friendly_name": "Laden"})
    await settle(hass)
    assert len(calls) == checked + 1 and issue(hass, entry, ISSUE_BLUEPRINT) is not None


async def test_an_ignored_repair_stays_ignored_while_it_persists(hass, entry, automations, watchers) -> None:
    watcher = await start(hass, make(hass, entry, automations, watchers, entities=["sensor.gone"]))
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{ISSUE_MISSING}", True)
    await advance(hass, **SETTLE_ONE_HOUR)
    found = issue(hass, entry, ISSUE_MISSING)
    assert found is not None and found.dismissed_version is not None
    watcher.stop()


# ---------------------------------------------------------------------- #
# The charger status
# ---------------------------------------------------------------------- #


async def test_a_known_status_is_no_repair(hass, entry, automations, watchers) -> None:
    hass.states.async_set(STATUS, "charging", timestamp=ago(days=1))
    await start(hass, make(hass, entry, automations, watchers, status_entity=STATUS))
    assert issue(hass, entry, ISSUE_STATUS) is None


async def test_an_unknown_status_held_for_ten_minutes_is_a_repair(hass, entry, automations, watchers) -> None:
    hass.states.async_set(STATUS, "wobbly", timestamp=ago(minutes=11))
    watcher = await start(hass, make(hass, entry, automations, watchers, status_entity=STATUS))
    found = issue(hass, entry, ISSUE_STATUS)
    assert found is not None
    assert found.translation_placeholders["values"].startswith("- wobbly (")
    assert found.translation_placeholders["minutes"] == "10"
    assert found.translation_placeholders["days"] == str(STATUS_UNKNOWN_DAYS)
    watcher.stop()


async def test_an_unknown_status_not_yet_held_long_enough_is_no_repair(hass, entry, automations, watchers) -> None:
    hass.states.async_set(STATUS, "wobbly", timestamp=ago(minutes=2))
    watcher = await start(hass, make(hass, entry, automations, watchers, status_entity=STATUS))
    assert issue(hass, entry, ISSUE_STATUS) is None
    await advance(hass, seconds=STATUS_RECHECK_DELAY + 1)
    assert issue(hass, entry, ISSUE_STATUS) is None
    watcher.stop()


async def test_a_change_to_an_unknown_status_is_judged_once_it_could_be_held(hass, entry, automations, watchers) -> None:
    hass.states.async_set(STATUS, "charging")
    watcher = await start(hass, make(hass, entry, automations, watchers, status_entity=STATUS))
    hass.states.async_set(STATUS, "wobbly", timestamp=ago(minutes=11))
    await settle(hass)
    assert issue(hass, entry, ISSUE_STATUS) is None, "judged after the delay, not at the change"
    await advance(hass, seconds=STATUS_RECHECK_DELAY + 1)
    assert issue(hass, entry, ISSUE_STATUS) is not None
    watcher.stop()


async def test_a_value_that_comes_and_goes_keeps_its_repair_for_seven_days(hass, entry, automations, watchers, storage) -> None:
    seed(storage, entry, {"blueprint_seen": False, "status_unknown": {"wobbly": dt_util.utcnow().isoformat()}, "charger_events": []})
    hass.states.async_set(STATUS, "charging")
    watcher = await start(hass, make(hass, entry, automations, watchers, status_entity=STATUS))
    assert issue(hass, entry, ISSUE_STATUS), "seen recently: the repair stays although the status is known now"
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_STATUS)
    watcher.stop()


async def test_a_value_not_seen_for_seven_days_takes_its_repair_away(hass, entry, automations, watchers, storage) -> None:
    old = dt_util.utcnow() - datetime.timedelta(days=STATUS_UNKNOWN_DAYS + 1)
    seed(storage, entry, {"blueprint_seen": False, "status_unknown": {"wobbly": old.isoformat()}, "charger_events": []})
    create_issue(hass, entry, ISSUE_STATUS)
    hass.states.async_set(STATUS, "charging")
    watcher = await start(hass, make(hass, entry, automations, watchers, status_entity=STATUS))
    assert issue(hass, entry, ISSUE_STATUS) is None
    watcher.stop()


async def test_an_unavailable_status_leaves_the_repair_as_it_is(hass, entry, automations, watchers) -> None:
    create_issue(hass, entry, ISSUE_STATUS)
    hass.states.async_set(STATUS, "unavailable")
    watcher = await start(hass, make(hass, entry, automations, watchers, status_entity=STATUS))
    assert issue(hass, entry, ISSUE_STATUS)
    watcher.stop()


async def test_without_a_status_entity_the_unknown_values_and_their_repair_are_dropped(hass, entry, automations, watchers, storage) -> None:
    """No status entity any more (the field was cleared): nothing is held, so the repair goes, and so do the values kept for it."""
    seed(storage, entry, {"blueprint_seen": False, "status_unknown": {"wobbly": dt_util.utcnow().isoformat()}, "charger_events": []})
    create_issue(hass, entry, ISSUE_STATUS)
    watcher = await start(hass, make(hass, entry, automations, watchers))  # status_entity ""
    assert issue(hass, entry, ISSUE_STATUS) is None
    await settle(hass)
    assert storage[store_key(entry.entry_id)]["data"]["status_unknown"] == {}
    watcher.stop()


async def test_a_stored_time_without_a_time_zone_is_dropped_and_the_checks_go_on(hass, entry, automations, watchers, storage, caplog) -> None:
    """A naive time can't be compared with the aware ones. It is dropped on load, and the checks that follow don't fail on it."""
    naive = dt_util.utcnow().replace(tzinfo=None).isoformat()
    seed(storage, entry, {"blueprint_seen": False, "status_unknown": {"wobbly": naive}, "charger_events": [{"at": naive, "kind": "gave_up"}] * 3})
    hass.states.async_set(STATUS, "charging")
    watcher = await start(hass, make(hass, entry, automations, watchers, status_entity=STATUS))
    assert issue(hass, entry, ISSUE_NOT_FOLLOWING) is None, "the naive events are not counted"
    assert issue(hass, entry, ISSUE_STATUS) is None, "the naive value is not kept"

    for _ in range(NOT_FOLLOWING_EVENTS):
        watcher.record_charger_problem("no_rule")
    await settle(hass)
    assert issue(hass, entry, ISSUE_NOT_FOLLOWING) is not None, "the events after the start count"
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_NOT_FOLLOWING) is not None
    assert "Health check" not in caplog.text, "no check failed on the stored times"
    watcher.stop()


# ---------------------------------------------------------------------- #
# The charger not following the plan
# ---------------------------------------------------------------------- #


async def test_events_of_the_charger_raise_the_repair_at_three(hass, entry, automations, watchers) -> None:
    watcher = await start(hass, make(hass, entry, automations, watchers))
    watcher.record_charger_problem("gave_up")
    watcher.record_charger_problem("gave_up")
    await settle(hass)
    assert issue(hass, entry, ISSUE_NOT_FOLLOWING) is None, "two events are not enough"

    watcher.record_charger_problem("no_rule")
    await settle(hass)
    found = issue(hass, entry, ISSUE_NOT_FOLLOWING)
    assert found is not None
    assert found.translation_placeholders["count"] == "3"
    assert found.translation_placeholders["limit"] == str(NOT_FOLLOWING_EVENTS)
    assert found.translation_placeholders["gave_up"] == "2"
    assert found.translation_placeholders["no_rule"] == "1"
    assert found.translation_placeholders["latest"].count("- ") == 3
    watcher.stop()


async def test_an_unknown_kind_is_not_an_event(hass, entry, automations, watchers) -> None:
    watcher = await start(hass, make(hass, entry, automations, watchers))
    for _ in range(NOT_FOLLOWING_EVENTS):
        watcher.record_charger_problem("something_else")
    await settle(hass)
    assert issue(hass, entry, ISSUE_NOT_FOLLOWING) is None
    watcher.stop()


async def test_nothing_is_judged_before_the_start_for_the_charger_events(hass, entry, automations, watchers, storage) -> None:
    """Old events are dropped, and the repair goes, only at a check after the start."""
    old = (dt_util.utcnow() - datetime.timedelta(days=8)).isoformat()
    seed(storage, entry, {"blueprint_seen": False, "status_unknown": {}, "charger_events": [{"at": old, "kind": "gave_up"}] * 3})
    create_issue(hass, entry, ISSUE_NOT_FOLLOWING)
    watcher = make(hass, entry, automations, watchers)
    await watcher.async_load()  # not started
    await watcher.async_check()
    assert issue(hass, entry, ISSUE_NOT_FOLLOWING), "the repair stays as it is before the start"


async def test_events_older_than_seven_days_do_not_count(hass, entry, automations, watchers, storage) -> None:
    old = (dt_util.utcnow() - datetime.timedelta(days=8)).isoformat()
    seed(storage, entry, {"blueprint_seen": False, "status_unknown": {}, "charger_events": [{"at": old, "kind": "gave_up"}] * 3})
    watcher = await start(hass, make(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_NOT_FOLLOWING) is None
    await settle(hass)
    assert storage[store_key(entry.entry_id)]["data"]["charger_events"] == [], "the old events are dropped from the store"
    watcher.stop()


async def test_the_repair_goes_when_its_events_have_aged_out(hass, entry, automations, watchers, storage) -> None:
    old = (dt_util.utcnow() - datetime.timedelta(days=8)).isoformat()
    seed(storage, entry, {"blueprint_seen": False, "status_unknown": {}, "charger_events": [{"at": old, "kind": "no_rule"}] * 3})
    create_issue(hass, entry, ISSUE_NOT_FOLLOWING)
    watcher = await start(hass, make(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_NOT_FOLLOWING) is None
    watcher.stop()


async def test_the_events_are_kept_over_a_restart(hass, entry, automations, watchers, storage) -> None:
    watcher = await start(hass, make(hass, entry, automations, watchers))
    for kind in ("gave_up", "no_rule", "gave_up"):
        watcher.record_charger_problem(kind)
    await settle(hass)
    assert [event["kind"] for event in storage[store_key(entry.entry_id)]["data"]["charger_events"]] == ["gave_up", "no_rule", "gave_up"]
    watcher.stop()

    restarted = await start(hass, make(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_NOT_FOLLOWING) is not None
    restarted.stop()


# ---------------------------------------------------------------------- #
# Removal and the entries
# ---------------------------------------------------------------------- #


async def test_a_health_store_that_cannot_be_deleted_does_not_stop_the_backup_of_the_removed_entry(
    hass, loaded_entry, monkeypatch, caplog
) -> None:
    """The store is deleted before the backup is written (async_remove_entry). An error there must not stop the backup."""
    import custom_components.cable_juice_planner as integration  # noqa: PLC0415

    class Unremovable(health_checks.watcher.Store):
        async def async_remove(self) -> None:
            raise OSError("the file is locked")

    monkeypatch.setattr(health_checks.watcher, "Store", Unremovable)
    exported: list[str] = []
    real_export = integration.async_export

    async def spy(hass_, entry_, reason):
        exported.append(reason)
        await real_export(hass_, entry_, reason)

    monkeypatch.setattr(integration, "async_export", spy)
    await hass.config_entries.async_remove(loaded_entry.entry_id)
    await settle(hass)
    assert exported == ["deleted"], "the backup of the removed entry is still written"
    assert "Could not delete the health state" in caplog.text


async def test_removing_the_entry_deletes_its_repairs_and_its_store(hass, entry, automations, watchers, storage) -> None:
    watcher = await start(hass, make(hass, entry, automations, watchers))
    for _ in range(NOT_FOLLOWING_EVENTS):
        watcher.record_charger_problem("gave_up")
    await settle(hass)
    for name in HEALTH_ISSUES:
        create_issue(hass, entry, name)
    assert store_key(entry.entry_id) in storage

    remove_issues(hass, entry.entry_id)
    await async_remove_health_store(hass, entry.entry_id)
    assert all(issue(hass, entry, name) is None for name in HEALTH_ISSUES)
    assert store_key(entry.entry_id) not in storage


async def test_a_car_entry_has_its_repairs_and_removing_it_removes_them_all(hass, loaded_entry, storage) -> None:
    watcher = loaded_entry.runtime_data.health_watcher
    assert watcher is not None
    for _ in range(NOT_FOLLOWING_EVENTS):
        watcher.record_charger_problem("no_rule")
    await settle(hass)
    assert issue(hass, loaded_entry, ISSUE_NOT_FOLLOWING) and store_key(loaded_entry.entry_id) in storage

    await hass.config_entries.async_remove(loaded_entry.entry_id)
    await settle(hass)
    assert issue(hass, loaded_entry, ISSUE_NOT_FOLLOWING) is None
    assert store_key(loaded_entry.entry_id) not in storage


async def test_an_ignored_repair_stays_ignored_over_a_reload_of_an_entry_without_dependencies(hass, entry, storage) -> None:
    """An entry with no Strømligning or Solcast sensors: its reload must not clear the repairs of the health checks (the
    dependency checks used to remove all of them when they had nothing to watch)."""
    # registered before the states (a state makes the registry pick another entity id)
    er.async_get(hass).async_get_or_create("sensor", "test", "kwh", suggested_object_id="charger_session_energy", disabled_by=DISABLED)
    set_source_states(hass)
    car = make_entry()
    await async_setup(hass, car)
    name = f"{car.entry_id}_{ISSUE_MISSING}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, name), "the disabled kWh meter is a repair"
    ir.async_ignore_issue(hass, DOMAIN, name, True)

    await async_unload_and_join(hass, car)
    assert await hass.config_entries.async_setup(car.entry_id)
    await settle(hass)
    found = ir.async_get(hass).async_get_issue(DOMAIN, name)
    assert found is not None and found.dismissed_version is not None
    await async_unload_and_join(hass, car)


async def test_the_site_entry_gets_no_health_watcher_and_a_car_entry_does(hass, monkeypatch) -> None:
    started: list[HealthWatcher] = []
    monkeypatch.setattr(HealthWatcher, "start", lambda self: started.append(self))
    set_source_states(hass)
    site = make_site_entry()
    site.add_to_hass(hass)
    assert await hass.config_entries.async_setup(site.entry_id)
    await settle(hass)
    assert started == [], "the shared grid connection entry has no health checks"
    await hass.config_entries.async_unload(site.entry_id)

    # the control: a car entry does start one, so the patch above sees what it is meant to see
    car = make_entry()
    await async_setup(hass, car)
    assert len(started) == 1
    await async_unload_and_join(hass, car)


# ---------------------------------------------------------------------- #
# The texts: the same keys and placeholders in every language
# ---------------------------------------------------------------------- #

EXPECTED_PLACEHOLDERS = {
    ISSUE_MISSING: {"prefix", "disabled", "missing"},
    ISSUE_UNITS: {"prefix", "entities", "power_units", "energy_units"},
    ISSUE_BLUEPRINT: {"prefix", "automations"},
    ISSUE_STATUS: {"prefix", "values", "minutes", "days"},
    ISSUE_NOT_FOLLOWING: {"prefix", "count", "limit", "days", "gave_up", "no_rule", "latest"},
    ISSUE_POWER_UNIT: {"prefix", "entities", "max", "days"},
    ISSUE_BATTERY_FRACTION: {"prefix", "entities", "days"},
    ISSUE_PRICE_SCALE: {"prefix", "entities"},
    ISSUE_CONSUMPTION_FROZEN: {"prefix", "entity", "value", "since"},
    ISSUE_CHARGER_OUTSIDE_METER: {"prefix", "entity", "hours", "days", "share"},
    # the shared grid connection's repairs (site/), not health checks
    ISSUE_PHASE_UNITS: {"entities"},
    ISSUE_FUSE_EXCEEDED: {"phases", "factor", "hours", "days"},
    ISSUE_GRID_POWER: {"entity", "entities", "total", "phases"},
    ISSUE_SITE_SHARE_UNKNOWN: {"prefix", "error"},
}


def test_every_repair_text_is_in_every_language_with_the_same_placeholders() -> None:
    folder = Path(__file__).resolve().parents[1] / "custom_components" / "cable_juice_planner"
    files = [folder / "strings.json", *sorted((folder / "translations").glob("*.json"))]
    assert {path.name for path in files} >= {"strings.json", "da.json", "de.json", "en.json", "en-GB.json", "pl.json", "uk.json"}
    for path in files:
        issues = json.loads(path.read_text(encoding="utf-8"))["issues"]
        for name, expected in EXPECTED_PLACEHOLDERS.items():
            text = issues[name]
            assert placeholders_of(text["title"]) | placeholders_of(text["description"]) == expected, (path.name, name)
            assert text["title"].strip() and text["description"].strip(), (path.name, name)
            # each text says the repair goes by itself (in the words of each language)
            said = (
                "disappears", "forsvinder", "verschwindet", "znika", "зникне",
                "verdwijnt", "försvinner", "forsvinner", "disparaît", "poistuu", "katoaa", "desaparece", "sparisce",
            )
            assert any(word in text["description"] for word in said), (path.name, name)


async def test_the_circuit_zero_repair_is_open_while_the_option_is_on_and_goes_when_it_is_off(hass, entry, automations, watchers) -> None:
    """close_circuit_on_stop sets the circuit to 0 A at every stop, which is only right while the charger is alone on its
    circuit. CJP cannot see a charger added later, so the repair stays while the option is on; off is the positive answer."""
    off = await start(hass, make(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_CIRCUIT_ZERO) is None
    off.stop()

    on = await start(hass, make(hass, entry, automations, watchers, close_circuit_on_stop=True))
    found = issue(hass, entry, ISSUE_CIRCUIT_ZERO)
    assert found is not None and found.is_fixable is False
    assert found.translation_key == ISSUE_CIRCUIT_ZERO and found.translation_placeholders == {"prefix": "bm"}
    await advance(hass, **SETTLE_ONE_HOUR)  # judged again every hour: it stays
    assert issue(hass, entry, ISSUE_CIRCUIT_ZERO) is not None
    on.stop()

    await start(hass, make(hass, entry, automations, watchers, close_circuit_on_stop=False))  # the option was turned off
    assert issue(hass, entry, ISSUE_CIRCUIT_ZERO) is None


@pytest.mark.parametrize("value", [None, "yes", 1])
async def test_only_an_explicit_true_raises_the_circuit_zero_repair(hass, entry, automations, watchers, value) -> None:
    await start(hass, make(hass, entry, automations, watchers, close_circuit_on_stop=value))
    assert issue(hass, entry, ISSUE_CIRCUIT_ZERO) is None
