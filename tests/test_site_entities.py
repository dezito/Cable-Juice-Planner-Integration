"""The site's own entities: the current left and the house current per phase (unchanged), and the status, the load of the busiest
phase, the cars behind the fuse, what they are given and island operation. The same keys as BattMind's main fuse, but not always the same meaning."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.cable_juice_planner.const import (
    DOMAIN,
    SIGNAL_SITE_UPDATE,
    SITE_GRID_SENSORS,
    SITE_INFO_SENSORS,
    SITE_ISLANDED_KEY,
    SITE_SENSORS,
    SITE_STATUSES,
)
from custom_components.cable_juice_planner.site import STALE_CHECK_SECONDS, _device_by_identifier

from .conftest import async_advance, async_setup, make_site_entry, set_source_states
from .test_battmind_site import _battmind
from .site_helpers import _setup_two_cars, _unload

COMPONENT = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner"
LANGUAGES = ("da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it")
PHASES = {f"phase_l{i}_entity_id": f"sensor.meter_l{i}" for i in (1, 2, 3)}
GRID = "binary_sensor.grid_available"


def _meter(hass: HomeAssistant, *amps: float, unit: str = "A") -> None:
    for i, value in enumerate(amps, start=1):
        hass.states.async_set(f"sensor.meter_l{i}", str(value), {"unit_of_measurement": unit})


def value(hass: HomeAssistant, key: str, domain: str = "sensor") -> str:
    state = hass.states.get(f"{domain}.cjp_{key}")
    assert state is not None, key
    return state.state


async def _site(hass: HomeAssistant, **options):
    set_source_states(hass)
    entry = make_site_entry(**options)
    await async_setup(hass, entry)
    return entry


async def test_the_new_entities_are_there_and_the_old_ones_keep_their_ids(hass: HomeAssistant) -> None:
    _meter(hass, 10.0, 12.0, 8.0)
    entry = await _site(hass, **PHASES)
    registry = er.async_get(hass)
    for key in (*SITE_SENSORS, *SITE_GRID_SENSORS, *SITE_INFO_SENSORS):
        item = registry.async_get(f"sensor.cjp_{key}")
        assert item is not None and item.unique_id == f"{entry.entry_id}_{key}", key
    island = registry.async_get(f"binary_sensor.cjp_{SITE_ISLANDED_KEY}")
    assert island is not None and island.unique_id == f"{entry.entry_id}_{SITE_ISLANDED_KEY}"
    devices = {registry.async_get(f"sensor.cjp_{key}").device_id for key in (*SITE_SENSORS, *SITE_GRID_SENSORS, *SITE_INFO_SENSORS)} | {island.device_id}
    assert len(devices) == 1  # one device for all of them
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_status_and_the_load_follow_the_phase_sensors(hass: HomeAssistant) -> None:
    _meter(hass, 10.0, 12.0, 8.0)
    entry = await _site(hass, **PHASES)
    assert value(hass, "site_status") == "active" and float(value(hass, "site_load")) == 48.0  # 12 A of 25 A
    assert hass.states.get("sensor.cjp_site_status").attributes["fuse"] == [25.0, 25.0, 25.0]
    assert value(hass, "site_members") == "0" and value(hass, "site_allocated") == "0"
    _meter(hass, 30.0, 12.0, 8.0)
    await hass.async_block_till_done()
    assert value(hass, "site_status") == "overloaded" and float(value(hass, "site_load")) == 120.0
    _meter(hass, 25.0, 12.0, 8.0)
    await hass.async_block_till_done()
    assert value(hass, "site_status") == "active"  # at the fuse is not over it
    await hass.config_entries.async_unload(entry.entry_id)


async def test_without_a_fresh_measurement_the_load_is_unavailable_and_the_status_says_so(hass: HomeAssistant) -> None:
    _meter(hass, 10.0, 12.0, 8.0)
    entry = await _site(hass, **PHASES)
    # a unit that is no current
    _meter(hass, 10.0, 12.0, 8.0, unit="kWh")
    await hass.async_block_till_done()
    assert value(hass, "site_status") == "no_measurement" and value(hass, "site_load") == "unavailable"
    _meter(hass, 10.0, 12.0, 8.0)
    await hass.async_block_till_done()
    assert value(hass, "site_status") == "active"
    # a meter that went silent sends no event: the timed check finds it
    with patch("custom_components.cable_juice_planner.site.measurements.STALE_SECONDS", -1):
        await async_advance(hass, STALE_CHECK_SECONDS + 1)
        await hass.async_block_till_done()
    assert value(hass, "site_status") == "no_measurement" and value(hass, "site_load") == "unavailable"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_one_phase_without_a_number_is_enough_for_no_measurement(hass: HomeAssistant) -> None:
    _meter(hass, 10.0, 12.0, 8.0)
    entry = await _site(hass, **PHASES)
    hass.states.async_set("sensor.meter_l2", "unavailable", {"unit_of_measurement": "A"})
    await hass.async_block_till_done()
    assert value(hass, "site_status") == "no_measurement" and value(hass, "site_load") == "unavailable"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_power_sensor_gives_the_load_as_a_current(hass: HomeAssistant) -> None:
    for i, watt in enumerate((2300.0, 2760.0, 1840.0), start=1):  # 10, 12 and 8 A at 230 V
        hass.states.async_set(f"sensor.meter_l{i}", str(watt), {"unit_of_measurement": "W"})
    entry = await _site(hass, **PHASES)
    assert value(hass, "site_status") == "active" and float(value(hass, "site_load")) == 48.0
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_timer_is_gone_when_the_site_is_unloaded(hass: HomeAssistant) -> None:
    _meter(hass, 10.0, 12.0, 8.0)
    entry = await _site(hass, **PHASES)
    running = hass.data[DOMAIN]["site"]
    assert running._tick_unsub is not None
    await hass.config_entries.async_unload(entry.entry_id)
    assert running._tick_unsub is None


async def test_the_grid_current_is_what_the_meter_shows_with_the_cars_in_it(hass: HomeAssistant) -> None:
    _meter(hass, 10.0, 12.0, 8.0)
    entry = await _site(hass, **PHASES)
    assert [float(value(hass, f"site_grid_l{i}")) for i in (1, 2, 3)] == [10.0, 12.0, 8.0]
    _meter(hass, 30.0, 12.0, 8.0)  # over the 25 A fuse: shown as it is, the status says overloaded
    await hass.async_block_till_done()
    assert float(value(hass, "site_grid_l1")) == 30.0 and value(hass, "site_status") == "overloaded"
    hass.states.async_set("sensor.meter_l2", "unavailable", {"unit_of_measurement": "A"})
    await hass.async_block_till_done()  # one phase without a number: none of the three is shown, never 0
    assert all(value(hass, f"site_grid_l{i}") == "unavailable" for i in (1, 2, 3))
    await hass.config_entries.async_unload(entry.entry_id)


async def test_there_is_no_grid_current_without_phase_sensors(hass: HomeAssistant) -> None:
    entry = await _site(hass)
    assert all(value(hass, f"site_grid_l{i}") == "unavailable" for i in (1, 2, 3))
    await hass.config_entries.async_unload(entry.entry_id)


async def test_there_is_no_grid_current_while_islanded(hass: HomeAssistant) -> None:
    _meter(hass, 10.0, 12.0, 8.0)
    hass.states.async_set(GRID, "on")
    entry = await _site(hass, grid_available_entity_id=GRID, offgrid_limit=10.0, **PHASES)
    assert float(value(hass, "site_grid_l2")) == 12.0
    hass.states.async_set(GRID, "off")  # the phase sensors are on the grid side: they say nothing of the house now
    await hass.async_block_till_done()
    assert all(value(hass, f"site_grid_l{i}") == "unavailable" for i in (1, 2, 3))
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_house_current_is_the_meter_less_the_cars_and_none_without_a_measurement(hass: HomeAssistant) -> None:
    """BattMind's main fuse reads it for its own site_house (the meter less the cars, less its batteries)."""
    _meter(hass, 10.0, 12.0, 8.0)
    entry = await _site(hass, **PHASES)
    running = hass.data[DOMAIN]["site"]
    assert running.house_current() == [10.0, 12.0, 8.0]  # no car behind the fuse: all of it is the house
    _meter(hass, 10.0, 12.0, 8.0, unit="kWh")  # an energy meter is no current: never the forecast or the last number
    await hass.async_block_till_done()
    assert running.house_current() is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_power_given_to_battminds_batteries_comes_from_its_main_fuse(hass: HomeAssistant) -> None:
    key = "site_batteries_allocated"
    battmind = _battmind(hass)
    battmind.runtime_data = SimpleNamespace(values=SimpleNamespace(allocated=4000))
    entry = await _site(hass)
    assert value(hass, key) == "4000"
    battmind.runtime_data = SimpleNamespace(values=SimpleNamespace(allocated=None))  # a battery has no limit yet
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert value(hass, key) == "unavailable"
    battmind.runtime_data = None  # BattMind's main fuse has not loaded
    async_dispatcher_send(hass, SIGNAL_SITE_UPDATE)
    await hass.async_block_till_done()
    assert value(hass, key) == "unavailable"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_power_given_to_batteries_is_unavailable_without_battmind(hass: HomeAssistant) -> None:
    entry = await _site(hass)
    assert value(hass, "site_batteries_allocated") == "unavailable"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_without_phase_sensors_there_is_no_load(hass: HomeAssistant) -> None:
    entry = await _site(hass)
    assert value(hass, "site_status") == "no_sensors" and value(hass, "site_load") == "unavailable"
    assert float(value(hass, "site_available_l1")) == 24.0  # what the six current sensors show is unchanged
    await hass.config_entries.async_unload(entry.entry_id)


async def test_island_operation_is_shown_by_the_status_and_the_binary_sensor(hass: HomeAssistant) -> None:
    _meter(hass, 10.0, 12.0, 8.0)
    hass.states.async_set(GRID, "on")
    entry = await _site(hass, grid_available_entity_id=GRID, offgrid_limit=10.0, **PHASES)
    assert value(hass, "site_islanded", "binary_sensor") == "off" and value(hass, "site_status") == "active"
    hass.states.async_set(GRID, "off")
    await hass.async_block_till_done()
    assert value(hass, "site_islanded", "binary_sensor") == "on" and value(hass, "site_status") == "islanded"
    attributes = hass.states.get("binary_sensor.cjp_site_islanded").attributes
    assert attributes["island_limit"] == 10.0 and attributes["island_binds"] is True
    assert value(hass, "site_load") == "unavailable"  # the phase sensors are on the grid side: nothing is read from them now
    hass.states.async_set(GRID, "unavailable")  # an outage often takes the inverter's integration too: the last explicit state stays
    await hass.async_block_till_done()
    assert value(hass, "site_status") == "islanded"
    hass.states.async_set(GRID, "on")
    await hass.async_block_till_done()
    assert value(hass, "site_islanded", "binary_sensor") == "off" and value(hass, "site_status") == "active"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_no_island_without_a_grid_sensor_or_a_limit(hass: HomeAssistant) -> None:
    hass.states.async_set(GRID, "off")
    entry = await _site(hass, grid_available_entity_id=GRID, offgrid_limit=0.0)  # a limit of 0 is none: off means nothing
    assert value(hass, "site_islanded", "binary_sensor") == "off" and value(hass, "site_status") == "no_sensors"
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("charges_at_max")
async def test_the_cars_behind_the_fuse_and_what_they_are_given(hass: HomeAssistant) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)  # 16 A and 8 A on every phase
    running = hass.data[DOMAIN]["site"]
    assert value(hass, "site_members") == "2"
    assert hass.states.get("sensor.cjp_site_members").attributes["cars"] == [running.members[entry_id].prefix for entry_id in running.order()]
    assert value(hass, "site_allocated") == str(round((16 + 8) * 3 * 230))
    await _unload(hass, car_a, car_b, site)


async def test_the_device_is_connected_via_battminds_main_fuse_while_the_site_uses_it(hass: HomeAssistant) -> None:
    battmind = _battmind(hass)
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(config_entry_id=battmind.entry_id, identifiers={("battmind", battmind.entry_id)}, name="BattMind – main fuse")
    entry = await _site(hass)
    own = _device_by_identifier(registry, (DOMAIN, entry.entry_id), entry.entry_id)
    assert own.via_device_id == device.id
    # BattMind stops protecting: the site's own values again, and no link
    hass.config_entries.async_update_entry(battmind, options={**battmind.options, "fuse_protection": False})
    await hass.async_block_till_done(wait_background_tasks=True)
    own = _device_by_identifier(registry, (DOMAIN, entry.entry_id), entry.entry_id)
    assert own.via_device_id is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_device_has_no_link_when_battminds_device_does_not_exist(hass: HomeAssistant) -> None:
    _battmind(hass)  # an older BattMind without a device for its main fuse
    entry = await _site(hass)
    assert _device_by_identifier(dr.async_get(hass), (DOMAIN, entry.entry_id), entry.entry_id).via_device_id is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_failed_link_never_stops_the_site(hass: HomeAssistant, caplog: pytest.LogCaptureFixture) -> None:
    battmind = _battmind(hass)
    dr.async_get(hass).async_get_or_create(config_entry_id=battmind.entry_id, identifiers={("battmind", battmind.entry_id)}, name="BattMind – main fuse")
    with patch.object(dr.DeviceRegistry, "async_update_device", side_effect=HomeAssistantError("no")) as update:
        entry = await _site(hass)
    assert update.called and "Could not link the site's device" in caplog.text  # tried, failed and went on
    assert value(hass, "site_status") == "no_measurement"  # BattMind's phase sensors have no number here: the entities are there all the same
    await hass.config_entries.async_unload(entry.entry_id)


def test_the_older_device_lookup_is_used_when_there_is_no_lookup_per_entry() -> None:
    class Old:
        def async_get_device(self, identifiers):
            return ("found", identifiers)

    assert _device_by_identifier(Old(), ("a", "b"), "entry") == ("found", {("a", "b")})


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", ["strings.json", *(f"translations/{language}.json" for language in LANGUAGES)])
def test_every_new_entity_has_a_name_and_every_status_a_text(name: str) -> None:
    entity = _load_json(COMPONENT / name)["entity"]
    for key in (*SITE_GRID_SENSORS, *SITE_INFO_SENSORS):
        assert entity["sensor"][key]["name"].strip(), (name, key)
    assert set(entity["sensor"]["site_status"]["state"]) == set(SITE_STATUSES), name
    assert all(text.strip() for text in entity["sensor"]["site_status"]["state"].values()), name
    assert entity["binary_sensor"][SITE_ISLANDED_KEY]["name"].strip(), name


def test_every_new_entity_has_an_icon() -> None:
    icons = _load_json(COMPONENT / "icons.json")["entity"]
    assert all(icons["sensor"][key]["default"].startswith("mdi:") for key in (*SITE_GRID_SENSORS, *SITE_INFO_SENSORS))
    assert icons["binary_sensor"][SITE_ISLANDED_KEY]["default"].startswith("mdi:")


async def test_reading_the_house_current_moves_nothing_in_the_site(hass: HomeAssistant) -> None:
    """BattMind reads it every few seconds: the site's own fallback state must stay where its own calculation puts it."""
    _meter(hass, 10.0, 12.0, 8.0)
    entry = await _site(hass, **PHASES)
    running = hass.data[DOMAIN]["site"]
    running._last_house, running._house_measured = [1.0, 2.0, 3.0], False  # what only the site's own calculation may change
    assert running.house_current() == [10.0, 12.0, 8.0]
    assert running._last_house == [1.0, 2.0, 3.0] and running._house_measured is False
    await hass.config_entries.async_unload(entry.entry_id)


async def test_there_is_no_house_current_while_islanded(hass: HomeAssistant) -> None:
    _meter(hass, 10.0, 12.0, 8.0)
    hass.states.async_set(GRID, "on")
    entry = await _site(hass, grid_available_entity_id=GRID, offgrid_limit=10.0, **PHASES)
    running = hass.data[DOMAIN]["site"]
    assert running.house_current() == [10.0, 12.0, 8.0]
    hass.states.async_set(GRID, "off")
    await hass.async_block_till_done()
    assert running.house_current() is None  # the phase sensors are on the grid side
    await hass.config_entries.async_unload(entry.entry_id)
