"""The health checks of the house consumption: a sensor that is frozen, and a charger outside its meter."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
import asyncio
import dataclasses
import datetime
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.management import health_checks
from custom_components.cable_juice_planner.management.health_checks import (
    FROZEN_AFTER,
    ISSUE_CHARGER_OUTSIDE_METER,
    ISSUE_CONSUMPTION_FROZEN,
    RECHECK_DELAY,
    HealthWatcher,
    async_remove_health_store,
    store_key,
)

from .health_helpers import (  # noqa: F401 - with the fixtures
    SETTLE_ONE_HOUR,
    advance,
    ago,
    automations,
    config_dir,
    create_issue,
    entry,
    issue,
    make,
    seed,
    settle,
    start,
    storage,
    watcher_clock,
    watchers,
)

# ---------------------------------------------------------------------- #
# The house consumption sensor that shows the same value (consumption_frozen)
# ---------------------------------------------------------------------- #

HOUSE = "sensor.house_consumption"
HOUSE_OTHER = "sensor.house_consumption_other"


def set_house(hass: HomeAssistant, value: str = "523", *, timestamp: float | None = None) -> None:
    hass.states.async_set(HOUSE, value, {"unit_of_measurement": "W"}, timestamp=timestamp)


def frozen_store(storage: dict[str, Any], entry: MockConfigEntry) -> Any:
    return storage[store_key(entry.entry_id)]["data"]["consumption_frozen"]


async def test_a_house_consumption_frozen_for_six_hours_is_a_repair(hass, entry, automations, watchers, storage) -> None:
    set_house(hass, timestamp=ago(hours=6, minutes=1))
    await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))

    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found is not None and not found.is_fixable and found.severity == ir.IssueSeverity.WARNING
    assert found.translation_placeholders["prefix"] == "bm"
    assert found.translation_placeholders["entity"] == HOUSE
    assert found.translation_placeholders["value"] == "523 W"
    assert found.translation_placeholders["since"] == health_checks._local(hass.states.get(HOUSE).last_changed)
    assert frozen_store(storage, entry)["entity"] == HOUSE
    assert frozen_store(storage, entry)["value"] == "523"


async def test_a_house_consumption_frozen_for_five_hours_is_no_repair(hass, entry, automations, watchers) -> None:
    set_house(hass, timestamp=ago(hours=5))
    await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None


@pytest.mark.parametrize("state", ["unavailable", "unknown", "not a number", "nan", "inf"])
async def test_an_unavailable_or_text_house_sensor_is_not_judged(hass, entry, automations, watchers, state) -> None:
    set_house(hass, state, timestamp=ago(hours=7))
    await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None


async def test_an_unavailable_house_sensor_keeps_the_repair(hass, entry, automations, watchers) -> None:
    set_house(hass, timestamp=ago(hours=7))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)

    set_house(hass, "unavailable")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN), "unavailable is no answer: the repair stays"
    watcher.stop()


async def test_a_frozen_house_sensor_stays_a_repair_over_a_restart_until_the_value_changes(hass, entry, automations, watchers, storage) -> None:
    set_house(hass, timestamp=ago(hours=7))
    first = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    first.stop()

    # a restart: the sensor reports the same value (numerically; the text differs) and its last_changed is fresh
    hass.states.async_remove(HOUSE)
    hass.states.async_set(HOUSE, "523.0", {"unit_of_measurement": "W"})
    assert dt_util.utcnow() - hass.states.get(HOUSE).last_changed < FROZEN_AFTER
    restarted = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN), "the stored value keeps the repair"
    assert frozen_store(storage, entry)["value"] == "523", "the stored value is kept, not replaced by a fresh text"
    restarted.stop()


async def test_a_house_sensor_whose_value_changes_loses_the_repair(hass, entry, automations, watchers, storage) -> None:
    set_house(hass, timestamp=ago(hours=7))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)

    set_house(hass, "530")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None
    assert frozen_store(storage, entry) is None
    watcher.stop()


async def test_a_house_sensor_no_longer_configured_loses_the_repair(hass, entry, automations, watchers) -> None:
    set_house(hass, timestamp=ago(hours=7))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    watcher.stop()

    await start(hass, make(hass, entry, automations, watchers))  # the entry's options no longer name a house sensor
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is not None, "during the grace nothing is deleted"
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None


async def test_another_house_sensor_that_changes_loses_the_repair_of_the_old_one(hass, entry, automations, watchers) -> None:
    set_house(hass, timestamp=ago(hours=7))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    watcher.stop()

    hass.states.async_set(HOUSE_OTHER, "10", {"unit_of_measurement": "W"})  # a new sensor, fresh
    await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE_OTHER))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is not None, "during the grace nothing is deleted"
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None


async def test_an_ignored_frozen_house_sensor_stays_ignored(hass, entry, automations, watchers) -> None:
    set_house(hass, timestamp=ago(hours=7))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}", True)
    await advance(hass, **SETTLE_ONE_HOUR)
    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found is not None and found.dismissed_version is not None
    watcher.stop()


async def test_the_frozen_house_sensor_is_not_judged_before_home_assistant_has_started(hass, entry, automations, watchers) -> None:
    set_house(hass, timestamp=ago(hours=7))
    watcher = make(hass, entry, automations, watchers, consumption_entity=HOUSE)
    await watcher.async_load()  # not started
    await watcher.async_check()
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None


async def test_the_since_of_the_repair_is_the_sensor_last_changed_when_that_is_older(hass, entry, automations, watchers, storage) -> None:
    seeded = (dt_util.utcnow() - datetime.timedelta(hours=7)).isoformat()
    seed(storage, entry, {"consumption_frozen": {"entity": HOUSE, "value": "523", "since": seeded}})
    set_house(hass, timestamp=ago(hours=8))  # the sensor has been at this value for longer than the store knows
    await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))

    last_changed = hass.states.get(HOUSE).last_changed
    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found.translation_placeholders["since"] == health_checks._local(last_changed)
    assert frozen_store(storage, entry)["since"] == seeded, "during the grace the stored time is not replaced"
    await advance(hass, **SETTLE_ONE_HOUR)
    assert dt_util.parse_datetime(frozen_store(storage, entry)["since"]) == last_changed


@pytest.mark.parametrize("stored", [None, {"entity": HOUSE}, {"entity": HOUSE, "value": "abc"}])
async def test_a_repair_without_a_readable_stored_value_stays_until_the_value_changes(hass, entry, automations, watchers, storage, stored) -> None:
    """The store was lost or is unreadable while the repair was open. During the grace no baseline is taken; the value at the first
    check after the grace is the baseline."""
    create_issue(hass, entry, ISSUE_CONSUMPTION_FROZEN, entity=HOUSE)
    if stored is not None:
        seed(storage, entry, {"consumption_frozen": stored})
    set_house(hass, timestamp=ago(hours=1))  # not frozen as far as the state tells: the repair must not go for that
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN), "during the grace the open repair is kept"
    assert (stored_consumption(storage, entry) or {}).get("value") != "523", "no baseline during the grace"

    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN), "after the grace the value is the baseline, and the repair is kept"
    assert stored_consumption(storage, entry)["value"] == "523"

    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN), "the same value: kept"

    set_house(hass, "530")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None
    watcher.stop()


@pytest.mark.parametrize("since", ["2026-01-01T00:00:00", "not a time"])
async def test_a_stored_since_without_a_time_zone_or_unreadable_is_the_sensors_last_changed(hass, entry, automations, watchers, storage, since) -> None:
    seed(storage, entry, {"consumption_frozen": {"entity": HOUSE, "value": "523", "since": since}})
    set_house(hass, timestamp=ago(hours=7))
    await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))

    last_changed = hass.states.get(HOUSE).last_changed
    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found is not None and found.translation_placeholders["since"] == health_checks._local(last_changed)
    assert frozen_store(storage, entry)["since"] in (None, since), "during the grace the stored time is not replaced"
    await advance(hass, **SETTLE_ONE_HOUR)
    assert dt_util.parse_datetime(frozen_store(storage, entry)["since"]) == last_changed


async def test_an_ignored_frozen_house_sensor_keeps_the_ignore_over_a_restart_with_the_same_value(hass, entry, automations, watchers) -> None:
    set_house(hass, timestamp=ago(hours=7))
    first = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}", True)
    first.stop()

    restarted = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))  # the same value, not changed
    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found is not None and found.dismissed_version is not None, "the same value: the Ignore is kept"
    restarted.stop()


async def test_a_house_sensor_that_goes_away_and_back_between_two_checks_loses_the_repair(hass, entry, automations, watchers, storage) -> None:
    set_house(hass, timestamp=ago(hours=7))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    await advance(hass, **SETTLE_ONE_HOUR)  # the grace is over: the changes below are counted

    set_house(hass, "530")
    set_house(hass, "523")  # the stored value again, but the sensor changed since the last check: it is not frozen since the start
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None
    assert frozen_store(storage, entry) is None
    watcher.stop()


async def test_a_house_sensor_unavailable_and_back_between_two_checks_keeps_the_ignored_repair(hass, entry, automations, watchers) -> None:
    set_house(hass, timestamp=ago(hours=7))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}", True)

    set_house(hass, "unavailable")
    set_house(hass, "523")  # unavailable is no answer, and the same value is back: the repair and its Ignore stay
    await advance(hass, **SETTLE_ONE_HOUR)
    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found is not None and found.dismissed_version is not None
    watcher.stop()


async def test_a_repair_without_a_store_is_removed_when_the_house_sensor_is_another_one(hass, entry, automations, watchers) -> None:
    """The store was lost while the repair named HOUSE; the house sensor is now HOUSE_OTHER, fresh: a positive answer after the grace."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_CONSUMPTION_FROZEN,
        translation_placeholders={"prefix": "bm", "entity": HOUSE, "value": "523 W", "since": "2026-01-01 00:00"},
    )
    hass.states.async_set(HOUSE_OTHER, "10", {"unit_of_measurement": "W"})
    await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE_OTHER))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is not None, "during the grace nothing is deleted"
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None


def stored_consumption(storage: dict[str, Any], entry: MockConfigEntry) -> Any:
    return storage.get(store_key(entry.entry_id), {}).get("data", {}).get("consumption_frozen")


def reload_like_restart(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The issue registry after a restart: a non-persistent repair is loaded inactive, without its placeholders and details
    (the non-persistent branch of issue_registry's _async_load)."""
    registry = ir.async_get(hass)
    key = (DOMAIN, f"{entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}")
    registry.issues[key] = dataclasses.replace(
        registry.issues[key],
        active=False,
        breaks_in_ha_version=None,
        data=None,
        is_fixable=None,
        issue_domain=None,
        learn_more_url=None,
        severity=None,
        translation_key=None,
        translation_placeholders=None,
    )


async def test_a_restored_repair_and_its_ignore_survive_a_zero_then_the_value_at_startup(hass, entry, automations, watchers, storage) -> None:
    """A template sensor can show 0 and then its value while Home Assistant starts. Before the first judged check those changes
    count for nothing: the restored repair and its Ignore stay."""
    seed(storage, entry, {"consumption_frozen": {"entity": HOUSE, "value": "523", "since": (dt_util.utcnow() - datetime.timedelta(hours=7)).isoformat()}})
    create_issue(hass, entry, ISSUE_CONSUMPTION_FROZEN, entity=HOUSE, value="523 W", since="2026-01-01 00:00")
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}", True)
    hass.set_state(CoreState.starting)
    watcher = make(hass, entry, automations, watchers, consumption_entity=HOUSE)
    await watcher.async_load()
    watcher.start()  # the first check waits for the start of Home Assistant
    hass.states.async_set(HOUSE, "0", {"unit_of_measurement": "W"})
    hass.states.async_set(HOUSE, "523", {"unit_of_measurement": "W"})
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await settle(hass)

    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found is not None and found.dismissed_version is not None, "the restored repair and its Ignore are kept"
    assert stored_consumption(storage, entry)["value"] == "523"
    watcher.stop()


def restored_frozen_repair(hass: HomeAssistant, entry: MockConfigEntry, storage: dict[str, Any]) -> None:
    """The state a restart finds: the stored frozen value (523, since seven hours) and its open repair, which the user ignored."""
    seed(storage, entry, {"consumption_frozen": {"entity": HOUSE, "value": "523", "since": (dt_util.utcnow() - datetime.timedelta(hours=7)).isoformat()}})
    create_issue(hass, entry, ISSUE_CONSUMPTION_FROZEN, entity=HOUSE, value="523 W", since="2026-01-01 00:00")
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}", True)


def kept_with_ignore(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    return found is not None and found.dismissed_version is not None


async def test_during_the_grace_a_restored_repair_keeps_its_ignore_through_zero_and_a_new_value(
    hass, entry, automations, watchers, storage
) -> None:
    """The repair restored after a restart (loaded inactive, without its placeholders) and its Ignore. The house sensor reads 0, then
    another value, during the grace. A check a minute later (a registry change of the sensor) reads 0: nothing is deleted, the repair
    is shown again from the stored value with its Ignore, and the stored value and time are not replaced."""
    registry = er.async_get(hass)
    registry.async_get_or_create("sensor", "test", "house", suggested_object_id="house_consumption")
    restored_frozen_repair(hass, entry, storage)
    reload_like_restart(hass, entry)
    before = dict(frozen_store(storage, entry))
    set_house(hass, "0")
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert kept_with_ignore(hass, entry), "the first check reads 0: during the grace nothing is deleted"
    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found.active and found.translation_placeholders["entity"] == HOUSE, "shown again from the stored value"

    set_house(hass, "530")
    set_house(hass, "0")
    registry.async_update_entity(HOUSE, name="House")  # the watcher checks a minute after a registry change of the sensor
    await advance(hass, seconds=RECHECK_DELAY + 1)
    assert kept_with_ignore(hass, entry), "the check a minute later reads 0: still during the grace, kept"
    assert dict(frozen_store(storage, entry)) == before, "the stored value and time are not replaced"
    watcher.stop()


async def test_after_the_grace_a_check_that_reads_another_number_deletes_the_repair(hass, entry, automations, watchers, storage) -> None:
    set_house(hass, "523", timestamp=ago(hours=7))
    restored_frozen_repair(hass, entry, storage)
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert kept_with_ignore(hass, entry)
    watcher.stop()

    set_house(hass, "530")  # changed while no watcher listens: only a check can find it
    restarted = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    await advance(hass, **SETTLE_ONE_HOUR)  # the grace ends at this check, which reads 530 instead of the stored 523
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None
    assert stored_consumption(storage, entry) is None
    restarted.stop()


async def test_after_the_grace_a_change_away_and_back_is_decided_by_the_next_check(hass, entry, automations, watchers, storage) -> None:
    set_house(hass, "523", timestamp=ago(hours=7))
    restored_frozen_repair(hass, entry, storage)
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    await advance(hass, **SETTLE_ONE_HOUR)  # the grace is over at this check: the same value, kept
    assert kept_with_ignore(hass, entry)

    set_house(hass, "530")
    set_house(hass, "523")  # back to the stored value: only the change the listener counted can remove the repair
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is not None, "no check has run yet"
    await advance(hass, **SETTLE_ONE_HOUR)  # the next check decides
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None
    assert stored_consumption(storage, entry) is None
    watcher.stop()


async def test_during_the_grace_a_change_away_and_back_keeps_the_repair(hass, entry, automations, watchers, storage) -> None:
    seed(storage, entry, {"consumption_frozen": {"entity": HOUSE, "value": "412", "since": (dt_util.utcnow() - datetime.timedelta(hours=7)).isoformat()}})
    create_issue(hass, entry, ISSUE_CONSUMPTION_FROZEN, entity=HOUSE, value="412 W", since="2026-01-01 00:00")
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}", True)
    set_house(hass, "412", timestamp=ago(hours=7))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert kept_with_ignore(hass, entry)

    set_house(hass, "0")
    set_house(hass, "412")  # 412, 0, 412: the listener counts nothing during the grace
    await advance(hass, **SETTLE_ONE_HOUR)  # the first check after the grace reads 412 again: moved would delete the repair here
    assert kept_with_ignore(hass, entry)
    assert frozen_store(storage, entry)["value"] == "412"
    watcher.stop()


async def test_a_lost_store_with_an_open_repair_takes_its_baseline_only_after_the_grace(hass, entry, automations, watchers, storage) -> None:
    create_issue(hass, entry, ISSUE_CONSUMPTION_FROZEN, entity=HOUSE, value="523 W", since="2026-01-01 00:00")
    set_house(hass, "0", timestamp=ago(hours=7))  # a transient 0 at the start
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is not None, "during the grace the open repair is kept"
    assert stored_consumption(storage, entry) is None, "no baseline during the grace"

    set_house(hass, "523")  # the real value, from now on
    last_changed = hass.states.get(HOUSE).last_changed
    await advance(hass, **SETTLE_ONE_HOUR)  # the first check after the grace: the value now is the baseline
    assert stored_consumption(storage, entry)["value"] == "523"
    assert dt_util.parse_datetime(stored_consumption(storage, entry)["since"]) == last_changed
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is not None

    set_house(hass, "530")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None
    watcher.stop()


@pytest.mark.parametrize("state", ["unavailable", "not a number"])
async def test_after_the_grace_an_unavailable_or_text_house_sensor_keeps_the_repair(hass, entry, automations, watchers, storage, state) -> None:
    set_house(hass, "523", timestamp=ago(hours=7))
    restored_frozen_repair(hass, entry, storage)
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    await advance(hass, **SETTLE_ONE_HOUR)  # the grace is over at this check: the same value, kept

    set_house(hass, state)
    await advance(hass, **SETTLE_ONE_HOUR)
    assert kept_with_ignore(hass, entry), "no number is no answer: the repair and its Ignore stay"
    assert frozen_store(storage, entry)["value"] == "523"
    watcher.stop()


async def test_after_the_first_judged_check_of_a_start_a_real_change_clears_the_repair(hass, entry, automations, watchers, storage) -> None:
    """The first check after a start (CoreState.starting) reads the stored value and judges it. A later real change is a change."""
    restored_frozen_repair(hass, entry, storage)
    set_house(hass, "523")
    hass.set_state(CoreState.starting)
    watcher = make(hass, entry, automations, watchers, consumption_entity=HOUSE)
    await watcher.async_load()
    watcher.start()
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await settle(hass)
    assert kept_with_ignore(hass, entry), "the first check reads the stored value: kept with its Ignore"

    set_house(hass, "530")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) is None
    assert stored_consumption(storage, entry) is None
    watcher.stop()


@pytest.mark.parametrize("state", ["unavailable", "not a number"])
async def test_a_restored_repair_without_placeholders_or_store_is_unchanged_while_the_house_sensor_is_unclear(
    hass, entry, automations, watchers, storage, state
) -> None:
    """After a restart the repair has no placeholders and the store may be lost. An unavailable or text sensor is no answer: the
    repair stays exactly as it was, and no house value is stored."""
    create_issue(hass, entry, ISSUE_CONSUMPTION_FROZEN, entity=HOUSE, value="523 W", since="2026-01-01 00:00")
    reload_like_restart(hass, entry)
    before = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert before is not None and before.translation_placeholders is None
    set_house(hass, state, timestamp=ago(hours=7))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CONSUMPTION_FROZEN) == before
    assert stored_consumption(storage, entry) is None
    watcher.stop()


async def test_a_restart_that_loses_the_placeholders_judges_by_the_six_hours(hass, entry, automations, watchers, storage) -> None:
    """After a restart the repair is loaded inactive without its placeholders, and the store may be lost. During the grace nothing is
    raised or removed. After the grace the repair is raised once the value has been the same for six hours, and its Ignore is kept."""
    create_issue(hass, entry, ISSUE_CONSUMPTION_FROZEN, entity=HOUSE, value="523 W", since="2026-01-01 00:00")
    ir.async_ignore_issue(hass, DOMAIN, f"{entry.entry_id}_{ISSUE_CONSUMPTION_FROZEN}", True)
    reload_like_restart(hass, entry)
    set_house(hass, timestamp=ago(hours=1))
    watcher = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))

    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found is not None and found.active is False and found.translation_placeholders is None, "an unclear answer: left as restart loaded it"
    assert stored_consumption(storage, entry) is None, "no baseline before the six hours"
    watcher.stop()

    hass.states.async_remove(HOUSE)
    set_house(hass, timestamp=ago(hours=6, minutes=1))
    restarted = await start(hass, make(hass, entry, automations, watchers, consumption_entity=HOUSE))
    await advance(hass, **SETTLE_ONE_HOUR)  # the grace is over at this check: frozen for six hours, so raised
    found = issue(hass, entry, ISSUE_CONSUMPTION_FROZEN)
    assert found.active and found.translation_placeholders["entity"] == HOUSE, "frozen for six hours: raised"
    assert found.dismissed_version is not None, "the Ignore is kept"
    assert stored_consumption(storage, entry)["value"] == "523"
    restarted.stop()


async def test_a_save_in_progress_is_written_before_the_store_is_removed(hass, entry, automations, watchers, storage) -> None:
    """The entry is unloaded while a save of the watcher is being written: the removal waits for that write, so the store is
    deleted after it and the write can't bring the file back. The write is held by an Event, so the two orders are real: a
    removal that does not wait would delete first and leave the key behind."""
    key = store_key(entry.entry_id)
    started, release = asyncio.Event(), asyncio.Event()
    events: list[str] = []
    write, remove = Store._async_write_data, Store.async_remove

    async def held_write(store, data) -> None:
        if store.key == key:
            started.set()
            await release.wait()
        await write(store, data)
        if store.key == key:
            events.append("written")

    async def recorded_remove(store) -> None:
        if store.key == key:
            events.append("removed")
        await remove(store)

    watcher = await start(hass, make(hass, entry, automations, watchers))  # the first checks save unheld
    # patch.object, not monkeypatch: the hass_storage mock must be restored before its fixture is torn down
    with patch.object(Store, "_async_write_data", held_write), patch.object(Store, "async_remove", recorded_remove):
        watcher.record_charger_problem("gave_up")  # a save starts in the background and is held while it writes
        await asyncio.wait_for(started.wait(), timeout=10)
        watcher.stop()  # the unload: no save starts after it
        removal = asyncio.ensure_future(async_remove_health_store(hass, entry.entry_id))
        _, still_running = await asyncio.wait({removal}, timeout=0.2)  # a real wait: the removal must not finish while the write is held
        assert still_running == {removal}, "the removal waits for the write in progress"
        assert events == []
        release.set()
        await asyncio.wait_for(removal, timeout=10)
    assert events == ["written", "removed"]
    assert key not in storage


# ---------------------------------------------------------------------- #
# The house consumption that does not include the charger (engine/energy/meter_check.py)
# ---------------------------------------------------------------------- #

OUTSIDE = {"verdict": True, "hours": 4, "judged": 6, "days": 7, "share": 50}
INSIDE = {"verdict": False, "hours": 0, "judged": 6, "days": 7, "share": 50}
UNCLEAR = {"verdict": None, "hours": 1, "judged": 2, "days": 7, "share": 50}
OWN_CHARGER = "sensor.own_charger_power"


def make_meter(hass, entry, automations, watchers, **options) -> HealthWatcher:
    """A watcher with a house sensor and a charger power sensor, so the charger can be subtracted."""
    return make(hass, entry, automations, watchers, **{"consumption_entity": HOUSE, "charger_power_entities": [OWN_CHARGER], **options})


async def test_a_charger_outside_the_house_consumption_is_a_repair_until_the_hours_show_it_inside(hass, entry, automations, watchers) -> None:
    watcher = await start(hass, make_meter(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER) is None  # no verdict yet: nothing

    watcher.record_charger_meter(OUTSIDE)
    found = issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER)
    assert found is not None
    assert found.translation_placeholders == {"prefix": "bm", "hours": "4", "days": "7", "share": "50", "entity": HOUSE}

    # a verdict that can't tell, and the hourly check without a new verdict, keep it as it is (an Ignore too)
    ir.async_get(hass).async_ignore(DOMAIN, f"{entry.entry_id}_{ISSUE_CHARGER_OUTSIDE_METER}", True)
    watcher.record_charger_meter(UNCLEAR)
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER).dismissed_version is not None

    watcher.record_charger_meter(INSIDE)  # the positive answer
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER) is None


async def test_a_verdict_before_home_assistant_has_started_is_judged_at_the_first_check(hass, entry, automations, watchers) -> None:
    watcher = make_meter(hass, entry, automations, watchers)
    await watcher.async_load()
    watcher.record_charger_meter(OUTSIDE)  # the engine's first job may come before the watcher's first check
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER) is None
    watcher.start()
    await settle(hass)
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER) is not None


async def test_a_charger_set_to_its_own_meter_removes_the_repair_and_never_raises_it(hass, entry, automations, watchers) -> None:
    create_issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER, entity=HOUSE, hours="4", days="7", share="50")
    watcher = await start(hass, make_meter(hass, entry, automations, watchers, charger_in_house_meter=False))
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER) is None  # the user acted: a positive answer

    watcher.record_charger_meter(OUTSIDE)
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER) is None


@pytest.mark.parametrize(
    "options",
    [{"consumption_entity": ""}, {"charger_power_entities": [""]}],
    ids=["no house sensor", "no charger power sensor"],
)
async def test_without_a_house_or_charger_sensor_the_repair_goes(hass, entry, automations, watchers, options) -> None:
    """Nothing is subtracted then, so there is nothing to repair: a positive answer, and it is never raised."""
    create_issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER, entity=HOUSE, hours="4", days="7", share="50")
    watcher = await start(hass, make_meter(hass, entry, automations, watchers, **options))
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER) is None
    watcher.record_charger_meter(OUTSIDE)
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER) is None


async def test_another_house_sensor_keeps_the_repair_and_its_ignore_and_the_next_verdict_names_the_new_one(hass, entry, automations, watchers) -> None:
    """The stored hours are not reset with the sensor, so deleting would only raise it again at once and lose the Ignore."""
    create_issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER, entity="sensor.old_house", hours="4", days="7", share="50")
    ir.async_get(hass).async_ignore(DOMAIN, f"{entry.entry_id}_{ISSUE_CHARGER_OUTSIDE_METER}", True)
    watcher = await start(hass, make_meter(hass, entry, automations, watchers))
    assert issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER) is not None
    watcher.record_charger_meter(OUTSIDE)
    found = issue(hass, entry, ISSUE_CHARGER_OUTSIDE_METER)
    assert found.translation_placeholders["entity"] == HOUSE
    assert found.dismissed_version is not None
