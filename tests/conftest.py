"""Shared fixtures: a simulated charger, car and price sensor plus loaded Cable Juice Planner entries."""
from __future__ import annotations

import datetime
from unittest.mock import AsyncMock
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest

from homeassistant.data_entry_flow import section
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.cable_juice_planner.const import CONF_ENTITY_PREFIX, CONF_SITE, DOMAIN, SITE_DEFAULTS, default_options
from custom_components.cable_juice_planner.coordinator import lifecycle

# helper modules with asserts: without this a failed assert in them tells no values
pytest.register_assert_rewrite("tests.dashboard_helpers", "tests.engine_helpers", "tests.site_sensor_lag")

PREFIX = "test"
# the real startup waits, for the test that is about them (the other tests don't wait, see no_startup_waits)
MISSING_ENTITY_RETRY_SECONDS = lifecycle.MISSING_ENTITY_RETRY_SECONDS
OBJECT_PREFIX = f"cjp_{PREFIX}"

# charger
CHARGER_STATUS = "sensor.charger_status"
CHARGER_POWER = "sensor.charger_power"
CHARGER_KWH = "sensor.charger_session_energy"
CHARGER_LIFETIME_KWH = "sensor.charger_lifetime_energy"
# car
EV_LEVEL = "sensor.ev_battery_level"
EV_RANGE = "sensor.ev_range"
EV_ODOMETER = "sensor.ev_odometer"
EV_PORT = "binary_sensor.ev_charge_port"
EV_LIMIT = "number.ev_charge_limit"
EV_LOCATION = "device_tracker.ev_location"
# home
CONSUMPTION = "sensor.house_consumption"
PRICE = "sensor.energi_data_service"

CHARGER_OPTIONS: dict[str, Any] = {
    "status_entity_id": CHARGER_STATUS,
    "charger_power_entity_id": CHARGER_POWER,
    "kwh_meter_entity_id": CHARGER_KWH,
    "lifetime_kwh_meter_entity_id": CHARGER_LIFETIME_KWH,
    "power_voltage": 230.0,
    "charging_phases": 3.0,
    "charging_max_amp": 16.0,
    "charging_loss": -0.05,
}
EV_OPTIONS: dict[str, Any] = {
    "usable_battery_level_entity_id": EV_LEVEL,
    "estimated_battery_range_entity_id": EV_RANGE,
    "odometer_entity_id": EV_ODOMETER,
    "charge_port_door_entity_id": EV_PORT,
    "charging_limit_entity_id": EV_LIMIT,
    "location_entity_id": EV_LOCATION,
    "battery_size": 75.0,
}

# Options as the config flow stores them (charger + car, energidataservice, no solar)
MOCK_OPTIONS: dict[str, Any] = {
    **default_options(),
    "language": "da",
    **CHARGER_OPTIONS,
    **EV_OPTIONS,
    "power_consumption_entity_id": CONSUMPTION,
    "energidataservice_buy_entity_id": PRICE,
    "dashboard": False,
}
# Charger only: the battery level is entered in number.cjp_<prefix>_battery_level
MOCK_OPTIONS_NO_EV: dict[str, Any] = {**MOCK_OPTIONS, **{key: "" for key in EV_OPTIONS if key.endswith("_entity_id")}}


def price_rows(day: datetime.date, base: float) -> list[dict[str, Any]]:
    """24 hourly Energi Data Service rows: cheap at night, expensive at 17-20."""
    tz = dt_util.get_default_time_zone()
    rows = []
    for hour in range(24):
        price = base + (1.5 if 17 <= hour <= 20 else 0.6 if 7 <= hour <= 16 else 0.0) + hour / 100
        start = datetime.datetime.combine(day, datetime.time(hour), tzinfo=tz)
        rows.append({"hour": start.isoformat(), "price": round(price, 3)})
    return rows


def set_price_state(hass: HomeAssistant, entity_id: str = PRICE) -> None:
    today = dt_util.now().date()
    tomorrow = today + datetime.timedelta(days=1)
    hass.states.async_set(
        entity_id,
        "1.2",
        {
            "unit_of_measurement": "kr/kWh",
            "raw_today": price_rows(today, 1.0),
            "raw_tomorrow": price_rows(tomorrow, 0.8),
            "tomorrow_valid": True,
            "forecast": [
                *price_rows(tomorrow + datetime.timedelta(days=1), 0.9),
                *price_rows(tomorrow + datetime.timedelta(days=2), 1.1),
            ],
        },
    )


def set_source_states(
    hass: HomeAssistant,
    *,
    charger_status: str = "disconnected",
    ev_level: float = 40,
    port: str = "off",
    ev: bool = True,
) -> None:
    """Create the entities a real installation gets from the charger/car/price integrations."""
    hass.states.async_set(CHARGER_STATUS, charger_status)
    hass.states.async_set(CHARGER_POWER, "0", {"unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set(CHARGER_KWH, "0.0", {"unit_of_measurement": "kWh", "device_class": "energy"})
    hass.states.async_set(CHARGER_LIFETIME_KWH, "1234.5", {"unit_of_measurement": "kWh", "device_class": "energy"})
    hass.states.async_set(CONSUMPTION, "650", {"unit_of_measurement": "W", "device_class": "power"})
    if ev:
        hass.states.async_set(EV_LEVEL, str(ev_level), {"unit_of_measurement": "%", "device_class": "battery"})
        hass.states.async_set(EV_RANGE, str(ev_level * 4.5), {"unit_of_measurement": "km", "device_class": "distance"})
        hass.states.async_set(EV_ODOMETER, "25000", {"unit_of_measurement": "km", "device_class": "distance"})
        hass.states.async_set(EV_PORT, port)
        hass.states.async_set(EV_LIMIT, "80", {"unit_of_measurement": "%", "min": 50, "max": 100})
        hass.states.async_set(EV_LOCATION, "home")
    set_price_state(hass)


def form_defaults(result) -> dict[str, Any]:
    """The values a user submits by just pressing the button (defaults + suggested values)."""
    return _schema_defaults(result["data_schema"])


def _schema_defaults(schema) -> dict[str, Any]:
    values = {}
    for key, field in schema.schema.items():
        if isinstance(field, section):
            values[str(key)] = _schema_defaults(field.schema)
        elif (suggested := (key.description or {}).get("suggested_value")) not in (None, ""):
            values[str(key)] = suggested
        elif callable(key.default):
            values[str(key)] = key.default()
    return values


def providers_input(*names: str) -> dict[str, Any]:
    """What the price provider page sends for these providers: each one in its section."""
    from custom_components.cable_juice_planner.prices import provider_sections

    return {part: {"providers": picked} for part, picked in provider_sections(list(names)).items()}


async def async_advance(hass: HomeAssistant, seconds: float) -> None:
    """Run the timers due within <seconds> (debounce, retry sleeps) without freezing the clock.

    The freezer fixture would turn datetime.now() into a FakeDatetime subclass, which the
    planner's strict type checks (in_between, ported unchanged from PyScript) reject.
    """
    async_fire_time_changed(hass, dt_util.utcnow() + datetime.timedelta(seconds=seconds))
    await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def no_trial_charge(request, monkeypatch) -> None:
    """The trial charge (charger_unit/) delays the question by minutes: only its own tests have it."""
    if request.module.__name__.endswith("test_trial_charge"):
        return
    from custom_components.cable_juice_planner.charger_unit import ChargerUnit

    monkeypatch.setattr(ChargerUnit, "_start_trial", lambda self: False)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow custom_components/cable_juice_planner to be loaded in every test."""
    yield


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """An empty config folder of its own for every test. The shared one is used by all tests, also those running at the same time, and
    a backup left there (removing a car writes one) gives every new setup a restore step it does not expect. Not the plugin's
    hass_tmp_config_dir: it copies what earlier runs left in tests/testing_config, such as an old blueprint."""
    return str(tmp_path)


@pytest.fixture(autouse=True)
def no_migration_backup(request, monkeypatch) -> None:
    """Test entries start at the first minor version, so nearly every test migrates one: its backup before the migration would
    pile up in the shared test config folder and show in the restore step of the config flow. Only a test that asks for
    the fixture real_migration_backup writes it (to its own folder)."""
    if "real_migration_backup" not in request.fixturenames:
        monkeypatch.setattr("custom_components.cable_juice_planner.migration._async_backup_before_migration", AsyncMock(return_value=None))
    # nor the notice about the upgrade: it is a persistent notification of its own (a test that wants it asks for real_upgrade_notice)
    if "real_upgrade_notice" not in request.fixturenames:
        monkeypatch.setattr("custom_components.cable_juice_planner.migration.async_note_upgraded_car", AsyncMock())


@pytest.fixture
def real_upgrade_notice():
    """The notice after an upgrade is made (see no_migration_backup)."""


@pytest.fixture
def real_migration_backup(hass, tmp_path):
    """The backup before a migration is written, to a folder of the test."""
    hass.config.config_dir = str(tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def no_startup_waits(monkeypatch) -> None:
    """A test that leaves a configured entity missing or unavailable would wait 2 real minutes at the start. The same code
    runs, without the waiting."""
    monkeypatch.setattr(lifecycle, "MISSING_ENTITY_RETRY_SECONDS", 0)
    monkeypatch.setattr(lifecycle, "UNAVAILABLE_ENTITY_CHECK_SECONDS", 0)


def make_entry(prefix: str = PREFIX, options: dict[str, Any] | None = None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title=f"Cable Juice Planner ({prefix})",
        data={CONF_ENTITY_PREFIX: prefix, "legacy_prefix": None, "initial_settings": {}},
        options=dict(options or MOCK_OPTIONS),
    )


def make_site_entry(**options: Any) -> MockConfigEntry:
    return MockConfigEntry(domain=DOMAIN, version=2, title="site", data={CONF_SITE: True}, options={**SITE_DEFAULTS, **options})


def register_charger(hass: HomeAssistant, entity_id: str, name: str) -> str:
    """A charger device (like an Easee charger) owning the entity; returns the device id.

    Register before the entity gets a state, else the registry picks another entity id.
    """
    source = MockConfigEntry(domain="easee", title=name)
    source.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=source.entry_id, identifiers={("easee", name)}, name=name)
    domain, object_id = entity_id.split(".")
    entry = er.async_get(hass).async_get_or_create(domain, "easee", object_id, suggested_object_id=object_id, config_entry=source, device_id=device.id)
    assert entry.entity_id == entity_id
    return device.id


@pytest.fixture
def charges_at_max(monkeypatch) -> None:
    """For tests that need a plan that charges at max current whatever the prices and the hour: manual charging is on in
    every engine, also after an unplug (with every charging rule off nothing is charged)."""
    from custom_components.cable_juice_planner.engine import CJPEngine  # noqa: PLC0415

    monkeypatch.setattr(CJPEngine, "manual_charging_enabled", lambda self: True)


@pytest.fixture
def mock_entry() -> MockConfigEntry:
    return make_entry()


async def async_setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def async_unload_and_join(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Unload and wait for the worker thread (the HA test harness fails on lingering threads)."""
    coordinator = entry.runtime_data
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    for name in ("_executor", "_what_if_executor"):
        if hasattr(coordinator, name):
            await hass.async_add_executor_job(getattr(coordinator, name).shutdown, True)


@pytest.fixture
async def loaded_entry(hass: HomeAssistant, mock_entry: MockConfigEntry) -> AsyncGenerator[MockConfigEntry]:
    """Cable Juice Planner set up against the simulated charger and car, startup finished."""
    set_source_states(hass)
    await async_setup(hass, mock_entry)
    yield mock_entry
    # a test that ends on a saved options flow leaves the reload of the update listener running (NOT_LOADED or
    # SETUP_IN_PROGRESS): wait for it, or the state check below skips the unload and the reloaded entry's timers linger
    await hass.async_block_till_done(wait_background_tasks=True)
    if mock_entry.state is ConfigEntryState.LOADED:
        await async_unload_and_join(hass, mock_entry)
