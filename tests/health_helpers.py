"""What the health check tests share (test_health_*.py): the watcher, its clock and store, the repairs, the automations, a fake recorder."""
from __future__ import annotations

import datetime
import time
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.management import health_checks
from custom_components.cable_juice_planner.management.health_checks import HealthWatcher, store_key

ACTION = "sensor.cjp_bm_charger_action"
AUTOMATION_ID = "1700000000001"
SETTLE_ONE_HOUR = {"hours": 1, "seconds": 1}


@pytest.fixture(autouse=True)
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    """Removing an entry exports a backup into the config folder: keep it out of the shared test config."""
    hass.config.config_dir = str(tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def storage(hass_storage: dict[str, Any]) -> dict[str, Any]:
    return hass_storage


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    result = MockConfigEntry(domain=DOMAIN, title="Cable Juice Planner (bm)")
    result.add_to_hass(hass)
    return result


@pytest.fixture
def automations(config_dir: Path) -> Path:
    return config_dir / "automations.yaml"


@pytest.fixture
def watchers():
    """The watchers of a test are stopped at its end (their timers and listeners)."""
    created: list[HealthWatcher] = []
    yield created
    for watcher in created:
        watcher.stop()


def make(hass: HomeAssistant, entry: MockConfigEntry, path: Path, watchers: list[HealthWatcher], **options: Any) -> HealthWatcher:
    values: dict[str, Any] = {
        "entities": [],
        "watched": frozenset(),
        "charger_power_entities": [],
        "power_entities": [],
        "battery_entities": [],
        "energy_entities": [],
        "status_entity": "",
        "action_sensor": ACTION,
        "automations_path": str(path),
        **options,
    }
    watcher = HealthWatcher(hass, entry, "bm", **values)
    watchers.append(watcher)
    return watcher


async def settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def start(hass: HomeAssistant, watcher: HealthWatcher) -> HealthWatcher:
    await watcher.async_load()
    watcher.start()  # Home Assistant runs in the tests: the first check comes at once
    await settle(hass)
    return watcher


# how far the watcher's clock (health_checks._utcnow) is ahead of real time: advance() moves it on with the time it advances
WATCHER_SHIFT = [datetime.timedelta(0)]


@pytest.fixture(autouse=True)
def watcher_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The watcher's clock is real time plus WATCHER_SHIFT, so a test gets past the startup grace with advance(), without waiting."""
    WATCHER_SHIFT[0] = datetime.timedelta(0)
    for module in (health_checks.watcher, health_checks.consumption):  # where it is read
        monkeypatch.setattr(module, "_utcnow", lambda: dt_util.utcnow() + WATCHER_SHIFT[0])


async def advance(hass: HomeAssistant, **delta: float) -> None:
    WATCHER_SHIFT[0] += datetime.timedelta(**delta)
    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(**delta))
    await settle(hass)


def ago(**delta: float) -> float:
    """An epoch timestamp for states that changed some time ago (async_set's timestamp)."""
    return time.time() - datetime.timedelta(**delta).total_seconds()


def issue(hass: HomeAssistant, entry: MockConfigEntry, name: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{entry.entry_id}_{name}")


def create_issue(hass: HomeAssistant, entry: MockConfigEntry, name: str, **placeholders: str) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{entry.entry_id}_{name}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=name,
        translation_placeholders={"prefix": "bm", **placeholders},
    )


def seed(storage: dict[str, Any], entry: MockConfigEntry, data: dict[str, Any]) -> None:
    """The state a restart finds in the store (the mocked Store reads hass_storage)."""
    key = store_key(entry.entry_id)
    storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": data}


def write_automations(path: Path, *items: str) -> None:
    path.write_text("".join(items) if items else "[]\n", encoding="utf-8")


def blueprint_item(automation_id: str, sensor: str = ACTION, blueprint: str = "cable_juice_planner/charger_control.yaml") -> str:
    return (
        f"- id: '{automation_id}'\n  alias: Laden\n  use_blueprint:\n    path: {blueprint}\n"
        f"    input:\n      action_sensor: {sensor}\n"
    )


def register_automation(hass: HomeAssistant, automation_id: str = AUTOMATION_ID, state: str = "on", name: str = "Laden") -> str:
    entity_id = er.async_get(hass).async_get_or_create("automation", "automation", automation_id, suggested_object_id="laden").entity_id
    hass.states.async_set(entity_id, state, {"friendly_name": name})
    return entity_id


POWER = "sensor.house_power"
PRICE = "sensor.price_kwh"
# ten or more numbers, fractions in kW range: a power without a unit that looks like kW
KW_HISTORY = [0.5, 1.2, 3.4, 0.8, 2.2, 4.2, 1.1, 0.3, 2.5, 3.3]


class FakeRecorder:
    """value_checks.async_recorded_numbers: the numbers per entity, counted per call (None: no recorder)."""

    def __init__(self) -> None:
        self.numbers: dict[str, list[float]] | None = {}
        self.calls: list[list[str]] = []

    async def __call__(self, hass: HomeAssistant, entity_ids: list[str], days: int) -> dict[str, list[float]] | None:
        self.calls.append(list(entity_ids))
        if self.numbers is None:
            return None
        return {entity_id: self.numbers.get(entity_id, []) for entity_id in entity_ids}


@pytest.fixture
def recorder(monkeypatch) -> FakeRecorder:
    fake = FakeRecorder()
    monkeypatch.setattr(health_checks.units, "async_recorded_numbers", fake)
    return fake


def rewind_history(watcher: HealthWatcher, entity_id: str) -> None:
    """The history of the sensor was read a full VALUE_RECHECK ago (the next check reads it again)."""
    watcher._scale_read[entity_id] = dt_util.utcnow() - health_checks.units.VALUE_RECHECK - datetime.timedelta(minutes=1)
