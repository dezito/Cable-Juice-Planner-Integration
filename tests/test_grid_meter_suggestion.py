"""The suggested phase sensors of the shared grid connection (flow/grid_meter.py): only a complete set of the house's one utility
meter, never a doubtful one, and only what the user sends is saved."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import homeassistant.components
from homeassistant.components.energy.data import async_get_manager
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner.const import CONF_SITE, DOMAIN, SITE_DEFAULTS
from custom_components.cable_juice_planner.flow import grid_meter
from custom_components.cable_juice_planner.flow.grid_meter import CURRENT, GRID_METERS, PHASE_SENSOR_KEYS, POWER, async_suggest_phase_sensors

from .conftest import form_defaults, make_site_entry, set_source_states

UNITS = {CURRENT: "A", POWER: "W"}
FOLDER = Path(__file__).resolve().parents[1] / "custom_components" / "cable_juice_planner"


def _device(hass: HomeAssistant, platform: str, name: str = "Meter", **device) -> tuple[MockConfigEntry, dr.DeviceEntry]:
    source = MockConfigEntry(domain=platform, title=name)
    source.add_to_hass(hass)
    hass.config.components.add("energy")  # part of default_config
    if platform == "homewizard":
        device.setdefault("model_id", "HWE-P1")
    return source, dr.async_get(hass).async_get_or_create(
        config_entry_id=source.entry_id, identifiers={(platform, name)}, name=name, **device
    )


def _sensor(hass: HomeAssistant, source, device, unique_id: str, *, state="5.0", unit="A", device_class=CURRENT, **entry) -> str:
    entity = er.async_get(hass).async_get_or_create(
        "sensor", source.domain, unique_id, config_entry=source, device_id=device.id if device else None,
        original_device_class=device_class, unit_of_measurement=unit, **entry,
    )
    if state is not None:
        hass.states.async_set(entity.entity_id, state, {"unit_of_measurement": unit, "device_class": device_class})
    return entity.entity_id


def _set(hass: HomeAssistant, source, device, kind: str = CURRENT, *, prefix: str = "main", phases=(1, 2, 3), changes=None, **common) -> list[str]:
    """The phase sensors as the integration registers them. changes: {phase: what differs for it}."""
    ending, translation_key = GRID_METERS[source.domain].sensors[kind]
    return [
        _sensor(hass, source, device, f"{prefix}{ending.format(n=n)}", **{
            "device_class": kind, "unit": UNITS[kind], "translation_key": translation_key.format(n=n), **common, **(changes or {}).get(n, {}),
        })
        for n in phases
    ]


def _meter(hass: HomeAssistant, platform: str = "dsmr", kind: str = CURRENT, name: str = "Meter", **options) -> list[str]:
    source, device = _device(hass, platform, name)
    return _set(hass, source, device, kind, prefix=name, **options)


async def _suggested(hass: HomeAssistant) -> list[str] | None:
    suggestion = await async_suggest_phase_sensors(hass)
    return None if suggestion is None else [suggestion.sensors[key] for key in PHASE_SENSOR_KEYS]


# --------------------------------------------------------------------------- #
# The table
# --------------------------------------------------------------------------- #

# the description's key in the unique id: what the integration puts before it
KEY_PREFIX = {"p1_monitor": "_phases_", "tibber": "_rt_"}
UNIQUE_ID_SOURCE = {
    "bitvis": 'f"{mac_address}_{description.key}"',
    "dsmr": 'f"{device_serial}_{entity_description.key}"',
    "earn_e_p1": 'f"{coordinator.identifier}_{description.key}"',
    "homewizard": 'f"{coordinator.config_entry.unique_id}_{description.key}"',
    "p1_monitor": '_{service}_{description.key}"',
    "tibber": 'f"{self._tibber_home.home_id}_rt_{description.key}"',
}


@pytest.mark.parametrize("platform", GRID_METERS)
def test_the_table_is_what_the_installed_home_assistant_registers(platform: str) -> None:
    source = (Path(homeassistant.components.__file__).parent / platform / "sensor.py").read_text(encoding="utf-8")
    described = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            words = {word.arg: word.value for word in node.keywords}
            if isinstance(words.get("key"), ast.Constant) and "translation_key" in words and "device_class" in words:
                described[words["key"].value] = (ast.literal_eval(words["translation_key"]), words["device_class"].attr.lower())
    for kind, (ending, translation_key) in GRID_METERS[platform].sensors.items():
        prefix = KEY_PREFIX.get(platform, "_")
        assert ending.startswith(prefix)
        for n in (1, 2, 3):
            assert described[ending.removeprefix(prefix).format(n=n)] == (translation_key.format(n=n), kind)
    assert UNIQUE_ID_SOURCE[platform] in source


def test_homewizards_p1_meter_is_told_apart_by_the_model_id_it_registers() -> None:
    folder = Path(homeassistant.components.__file__).parent / "homewizard"
    assert "model_id=coordinator.data.device.product_type" in (folder / "entity.py").read_text(encoding="utf-8")
    assert '"HWE-P1"' in (folder / "config_flow.py").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# A clear set
# --------------------------------------------------------------------------- #


# "Meter" is a part of some labels and is not said twice
SHOWN_NAME = {
    "bitvis": "Meter (Bitvis Power Hub)",
    "dsmr": "DSMR Smart Meter",
    "earn_e_p1": "EARN-E P1 Meter",
    "homewizard": "Meter (HomeWizard)",
    "p1_monitor": "Meter (P1 Monitor)",
    "tibber": "Meter (Tibber)",
}


@pytest.mark.parametrize(("platform", "kind"), [(platform, kind) for platform, meter in GRID_METERS.items() for kind in meter.sensors])
async def test_the_phases_of_the_one_utility_meter_are_suggested(hass: HomeAssistant, platform: str, kind: str) -> None:
    sensors = _meter(hass, platform, kind)
    assert await _suggested(hass) == sensors
    assert (await async_suggest_phase_sensors(hass)).device == SHOWN_NAME[platform]


async def test_the_current_is_preferred_to_the_power_and_the_power_is_used_without_it(hass: HomeAssistant) -> None:
    source, device = _device(hass, "homewizard")
    power = _set(hass, source, device, POWER)
    # HomeWizard's current sensors are disabled until the user enables them
    current = _set(hass, source, device, CURRENT, disabled_by=er.RegistryEntryDisabler.INTEGRATION, state=None)
    assert await _suggested(hass) == power
    for entity_id in current:
        er.async_get(hass).async_update_entity(entity_id, disabled_by=None)
        hass.states.async_set(entity_id, "-3", {"unit_of_measurement": "A"})
    assert await _suggested(hass) == current


async def test_the_device_is_named_as_the_user_named_it_without_markdown(hass: HomeAssistant) -> None:
    source, device = _device(hass, "tibber")
    sensors = _set(hass, source, device)
    dr.async_get(hass).async_update_device(device.id, name_by_user="Main [x](y) *meter*\n")
    assert (await async_suggest_phase_sensors(hass)).placeholders == {
        "device": "Main x(y) meter (Tibber)", "l1": sensors[0], "l2": sensors[1], "l3": sensors[2],
    }


# --------------------------------------------------------------------------- #
# Any doubt gives none
# --------------------------------------------------------------------------- #


async def test_nothing_in_the_registries_gives_no_suggestion(hass: HomeAssistant) -> None:
    assert await _suggested(hass) is None


@pytest.mark.parametrize("phases", [(1,), (1, 2), (2, 3)])
async def test_an_incomplete_set_gives_none_also_the_one_phase_house(hass: HomeAssistant, phases) -> None:
    _meter(hass, phases=phases)
    assert await _suggested(hass) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"state": "unavailable"},
        {"state": "unknown"},
        {"state": "nan"},
        {"state": None},
        {"disabled_by": er.RegistryEntryDisabler.USER},
        {"hidden_by": er.RegistryEntryHider.USER},
        {"unit": "mA"},  # not the same unit as the others
        {"device_class": "voltage"},
        {"translation_key": "something_else"},
    ],
    ids=str,
)
async def test_one_sensor_that_can_not_be_used_takes_the_whole_set_away(hass: HomeAssistant, changes) -> None:
    _meter(hass, changes={2: changes})
    assert await _suggested(hass) is None


@pytest.mark.parametrize(("unit", "kind"), [("kWh", CURRENT), ("V", CURRENT), (None, CURRENT), ("A", POWER), ("var", POWER), ("kWh", POWER)])
async def test_a_unit_that_is_not_the_kinds_gives_none(hass: HomeAssistant, unit, kind) -> None:
    _meter(hass, kind=kind, unit=unit)
    assert await _suggested(hass) is None


async def test_the_phases_of_two_devices_are_never_one_set(hass: HomeAssistant) -> None:
    source, device = _device(hass, "dsmr")
    sensors = _set(hass, source, device)
    assert await _suggested(hass) == sensors
    other = dr.async_get(hass).async_get_or_create(config_entry_id=source.entry_id, identifiers={("dsmr", "other")}, name="Other")
    er.async_get(hass).async_update_entity(sensors[2], device_id=other.id)  # the same unique id but for its end, on another device
    assert await _suggested(hass) is None


async def test_the_phases_of_two_meters_on_one_device_are_never_one_set(hass: HomeAssistant) -> None:
    source, device = _device(hass, "dsmr")
    _set(hass, source, device, prefix="a", phases=(1, 2))
    _set(hass, source, device, prefix="b", phases=(3,))
    assert await _suggested(hass) is None


@pytest.mark.parametrize("phases", [(1,), (2,), (3,), (1, 2, 3)], ids=str)
@pytest.mark.parametrize("zero", ["0", "0.0", "-0"])
async def test_a_phase_that_shows_0_gives_none(hass: HomeAssistant, phases, zero: str) -> None:
    """Some meters in a grid without neutral report a constant 0 for the conductor they don't measure."""
    sensors = _meter(hass, changes={n: {"state": zero} for n in phases})
    assert await _suggested(hass) is None
    for entity_id in sensors:
        hass.states.async_set(entity_id, "0.1", {"unit_of_measurement": "A"})
    assert await _suggested(hass) == sensors


async def test_a_phase_that_shows_0_in_the_other_kind_gives_none(hass: HomeAssistant) -> None:
    source, device = _device(hass, "p1_monitor")
    _set(hass, source, device, CURRENT)
    power = _set(hass, source, device, POWER, changes={2: {"state": "0"}})
    assert await _suggested(hass) is None  # the current is chosen, but the power says that L2 may not be measured
    hass.states.async_set(power[1], "12", {"unit_of_measurement": "W"})
    assert await _suggested(hass) is not None


async def test_current_of_0_is_not_replaced_by_the_power(hass: HomeAssistant) -> None:
    source, device = _device(hass, "homewizard")
    _set(hass, source, device, CURRENT, changes={2: {"state": "0"}})
    _set(hass, source, device, POWER)
    assert await _suggested(hass) is None


@pytest.mark.parametrize("second", [{}, {"state": "unavailable"}, {"disabled_by": er.RegistryEntryDisabler.USER, "state": None}], ids=str)
async def test_two_meters_give_none_whatever_state_the_second_is_in(hass: HomeAssistant, second) -> None:
    _meter(hass, "dsmr")
    _meter(hass, "homewizard", POWER, name="Second", **second)
    assert await _suggested(hass) is None


async def test_a_disabled_device_gives_none(hass: HomeAssistant) -> None:
    source, device = _device(hass, "dsmr")
    _set(hass, source, device)
    dr.async_get(hass).async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    assert await _suggested(hass) is None


async def test_a_sensor_without_a_device_gives_none(hass: HomeAssistant) -> None:
    source, _device_entry = _device(hass, "dsmr")
    _set(hass, source, None)
    assert await _suggested(hass) is None


@pytest.mark.parametrize("model_id", ["HWE-KWH3", "SDM630-wifi", "HWE-SKT", "HWE-BAT", None])
async def test_homewizards_other_meters_are_no_grid_meter_and_do_not_hide_it(hass: HomeAssistant, model_id) -> None:
    source, device = _device(hass, "homewizard", "Circuit", model_id=model_id)
    _set(hass, source, device, prefix="circuit")
    assert await _suggested(hass) is None
    main = _meter(hass, "homewizard", name="Main")
    assert await _suggested(hass) == main


@pytest.mark.parametrize(
    "platform",
    [
        "easee", "zaptec", "peblar", "lektrico",  # chargers
        "fronius", "sma", "solaredge_modbus", "huawei_solar", "homevolt",  # inverters and batteries
        "shelly", "iskra", "tuya", "zha", "mqtt", "esphome",  # plugs, clamps and sub-meters, or it can't be told
        "edl21", "youless", "dsmr_reader",
        "template", "battmind", DOMAIN,
    ],
)
async def test_the_same_sensors_of_any_other_integration_are_never_suggested(hass: HomeAssistant, platform: str) -> None:
    source, device = _device(hass, platform, "Main meter")
    for n in (1, 2, 3):
        _sensor(hass, source, device, f"main_current_l{n}", translation_key=f"current_l{n}", original_name=f"Grid current L{n}")
    assert await _suggested(hass) is None


async def test_export_power_is_never_suggested(hass: HomeAssistant) -> None:
    source, device = _device(hass, "dsmr")
    for n in (1, 2, 3):
        key = f"instantaneous_active_power_l{n}_negative"
        _sensor(hass, source, device, f"main_{key}", unit="kW", device_class=POWER, translation_key=key)
    assert await _suggested(hass) is None


@pytest.mark.parametrize("name", ["Varmepumpe", "Heat-pump meter", "Wallbox", "Bimåler", "Тепловий насос"])
async def test_a_name_the_user_gave_for_a_single_load_takes_the_suggestion_away(hass: HomeAssistant, name: str) -> None:
    source, device = _device(hass, "dsmr")
    sensors = _set(hass, source, device)
    er.async_get(hass).async_update_entity(sensors[1], name=name)
    assert await _suggested(hass) is None
    er.async_get(hass).async_update_entity(sensors[1], name="Main L2")
    assert await _suggested(hass) == sensors
    dr.async_get(hass).async_update_device(device.id, name_by_user=name)
    assert await _suggested(hass) is None


@pytest.mark.parametrize("load", ["varmepumpe", "waermepumpe", "warmepumpe", "bimaaler", "wallbox", "heat_pump", "solcelleanlaeg", "garage"])
async def test_an_entity_id_of_a_single_load_takes_the_suggestion_away(hass: HomeAssistant, load: str) -> None:
    sensors = _meter(hass)
    for name, expected in (("main", True), (load, False)):
        new = f"sensor.{name}_l2"
        old = next(entry.entity_id for entry in er.async_get(hass).entities.values() if entry.unique_id.endswith("_l2"))
        er.async_get(hass).async_update_entity(old, new_entity_id=new)
        hass.states.async_set(new, "5", {"unit_of_measurement": "A"})
        assert await _suggested(hass) == ([sensors[0], new, sensors[2]] if expected else None)


async def test_a_config_entry_title_of_a_single_load_takes_the_suggestion_away(hass: HomeAssistant) -> None:
    source, device = _device(hass, "homewizard")
    sensors = _set(hass, source, device, POWER)
    assert await _suggested(hass) == sensors
    hass.config_entries.async_update_entry(source, title="Wärmepumpe")
    assert await _suggested(hass) is None


@pytest.mark.parametrize("state", [{}, {"disabled_by": er.RegistryEntryDisabler.INTEGRATION, "state": None}, {"state": "unavailable"}], ids=str)
async def test_the_name_of_a_sensor_that_is_not_suggested_counts_too(hass: HomeAssistant, state) -> None:
    source, device = _device(hass, "homewizard")
    current = _set(hass, source, device, CURRENT)
    power = _set(hass, source, device, POWER, **state)
    assert await _suggested(hass) == current
    er.async_get(hass).async_update_entity(power[2], name="Varmepumpe L3")
    assert await _suggested(hass) is None


LANGUAGES = sorted(path.stem for path in (FOLDER / "translations").glob("*.json"))


@pytest.mark.parametrize("platform", GRID_METERS)
def test_the_default_names_of_the_integrations_hold_no_word_of_a_single_load(platform: str) -> None:
    names = {GRID_METERS[platform].label, "Electricity Meter", "P1 meter", "SmartMeter", "Phases", "Power Hub", "Tibber Pulse", "/dev/ttyUSB0"}
    keys = {key.format(n=n) for _ending, key in GRID_METERS[platform].sensors.values() for n in (1, 2, 3)}
    folder = Path(homeassistant.components.__file__).parent / platform / "translations"
    read = set()
    for language in LANGUAGES:
        if not (path := folder / f"{language}.json").exists():
            continue
        texts = json.loads(path.read_text(encoding="utf-8"))
        names |= {texts["title"]} if "title" in texts else set()
        names |= {device["name"] for device in texts.get("device", {}).values() if "name" in device}
        for key, sensor in texts.get("entity", {}).get("sensor", {}).items():
            if key in keys and "name" in sensor:
                read.add(key)
                names.add(sensor["name"])
    assert read == keys  # the names were found
    hits = [(name, word) for name in names for word in grid_meter._OTHER_LOAD_WORDS if word in grid_meter._plain(name)]
    assert not hits
    assert all(grid_meter._OTHER_LOAD_WORDS)  # an empty word would be in every name


async def test_a_tibber_account_with_another_home_gives_none(hass: HomeAssistant) -> None:
    source, device = _device(hass, "tibber")
    sensors = _set(hass, source, device, prefix="home-1")
    _sensor(hass, source, device, "home-1", unit="DKK/kWh", device_class="monetary", translation_key="electricity_price")
    assert await _suggested(hass) == sensors
    _sensor(hass, source, device, "home-2", unit="DKK/kWh", device_class="monetary", translation_key="electricity_price", state=None)
    assert await _suggested(hass) is None


async def test_a_failure_in_the_search_gives_none(hass: HomeAssistant, monkeypatch) -> None:
    _meter(hass)
    assert await _suggested(hass) is not None
    monkeypatch.setattr(grid_meter.er, "async_get", lambda hass: 1 / 0)
    assert await _suggested(hass) is None


# --------------------------------------------------------------------------- #
# The Energy dashboard
# --------------------------------------------------------------------------- #


async def _dashboard(hass: HomeAssistant, sources) -> None:
    hass.config.components.add("energy")
    (await async_get_manager(hass)).data = sources if sources is None else {"energy_sources": sources, "device_consumption": []}


async def _meter_and_statistics(hass: HomeAssistant) -> tuple[list[str], dict[str, str]]:
    """The phases of the meter found, and what the dashboard can take the consumption from."""
    source, device = _device(hass, "p1_monitor")
    sensors = _set(hass, source, device)
    energy = {"unit": "kWh", "device_class": "energy"}
    # as the integration has it: the total on another device of the same config entry
    smart_meter = dr.async_get(hass).async_get_or_create(config_entry_id=source.entry_id, identifiers={("p1_monitor", "smart")}, name="SmartMeter")
    other, other_device = _device(hass, "mqtt", "Main meter")
    helper, _helper_device = _device(hass, "utility_meter", "Consumption")
    yaml = er.async_get(hass).async_get_or_create("sensor", "template", "yaml", original_device_class="energy", unit_of_measurement="kWh")
    return sensors, {
        "same": _sensor(hass, source, smart_meter, "main_low", **energy),
        "same high": _sensor(hass, source, smart_meter, "main_high", **energy),
        "same power": _sensor(hass, source, smart_meter, "main_power", unit="W", device_class="power"),
        "other": _sensor(hass, other, other_device, "main_import", **energy),
        "other power": _sensor(hass, other, other_device, "main_power", unit="W", device_class="power"),
        "helper": _sensor(hass, helper, None, "consumption", **energy),
        "yaml": yaml.entity_id,
        "gone": "sensor.gone",
        "external": "tibber:energy_consumption_home",
    }


def _grid(energy=None, **more) -> dict:
    return {"type": "grid", "stat_energy_from": energy, "stat_energy_to": None, **more}


@pytest.mark.parametrize(
    ("sources", "suggested"),
    [
        ([("same",)], True),
        ([("same",), ("same high",)], True),
        ([("other",)], False),
        ([("same",), ("other",)], False),
        ([("helper",)], False),
        ([("yaml",)], False),
        ([("gone",)], False),
        ([("external",)], False),
        # the energy decides, the power is read only without it
        ([("same", {"stat_rate": "yaml"})], True),
        ([(None, {"stat_rate": "same power"})], True),
        ([(None, {"stat_rate": "other power"})], False),
        ([(None, {"stat_rate": "gone", "power_config": {"stat_rate_inverted": "same power"}})], True),
        ([(None, {"stat_rate": "gone", "power_config": {"stat_rate_from": "other power", "stat_rate_to": "same power"}})], False),
        # the older format: one per tariff
        ([(None, {"flow_from": ["same", "same high"]})], True),
        ([(None, {"flow_from": ["same", "other"]})], False),
        # no grid consumption: as without a dashboard, but another meter for the export is a doubt
        ([(None,)], True),
        ([(None, {"stat_energy_to": "same"})], True),
        ([(None, {"stat_energy_to": "other"})], False),
        ([("same", {"stat_energy_to": "other"})], True),
        ([], True),
    ],
    ids=str,
)
async def test_the_dashboards_grid_consumption_from_another_meter_is_a_doubt(hass: HomeAssistant, sources, suggested: bool) -> None:
    sensors, statistics = await _meter_and_statistics(hass)

    def named(value):
        if isinstance(value, dict):
            return {key: named(item) for key, item in value.items()}
        return [{"stat_energy_from": statistics[item]} for item in value] if isinstance(value, list) else statistics[value]

    await _dashboard(hass, [_grid(statistics.get(energy), **(named(more[0]) if more else {})) for energy, *more in sources])
    assert await _suggested(hass) == (sensors if suggested else None)


async def test_only_the_grid_of_the_dashboard_counts(hass: HomeAssistant) -> None:
    sensors, statistics = await _meter_and_statistics(hass)
    await _dashboard(hass, [{"type": kind, "stat_energy_from": statistics["other"]} for kind in ("solar", "gas", "water")])
    assert await _suggested(hass) == sensors


@pytest.mark.parametrize(
    ("grid", "home", "suggested"),
    [(None, "other", False), (None, "same", True), (None, "yaml", False), ("same", "other", True)],
)
async def test_the_whole_home_meter_of_the_dashboard_counts_without_a_grid(hass: HomeAssistant, grid, home, suggested: bool) -> None:
    sensors, statistics = await _meter_and_statistics(hass)
    await _dashboard(hass, [*([_grid(statistics[grid])] if grid else []), {"type": "home", "stat_energy_to": statistics[home]}])
    assert await _suggested(hass) == (sensors if suggested else None)


@pytest.mark.parametrize(
    ("source", "suggested"),
    [
        ({"type": "meter", "stat_energy_from": "same"}, True),
        ({"type": "meter", "stat_energy_from": "other"}, False),
        ({"type": "meter", "stat_rate": "gone", "rate_config": {"stat_rate_inverted": "same power"}}, True),
        ({"type": "meter", "rate_config": {"stat_rate": "other power"}}, False),
        ({"type": "home", "stat_energy_to": "other"}, False),
        ({"resource": "gas", "type": "meter", "stat_energy_from": "other"}, True),
        ({"type": "new", "stat_energy_from": "other"}, False),  # an unknown type can be the grid
    ],
    ids=str,
)
async def test_the_dashboard_in_the_format_from_home_assistant_2027_1(hass: HomeAssistant, source, suggested: bool) -> None:
    sensors, statistics = await _meter_and_statistics(hass)

    def named(value):
        return {key: named(item) for key, item in value.items()} if isinstance(value, dict) else statistics.get(value, value)

    hass.config.components.add("energy")
    data = {"sources": [{"resource": "electricity", **named(source)}], "devices": [], "fixed_costs": []}
    (await async_get_manager(hass)).data = data
    assert await _suggested(hass) == (sensors if suggested else None)


async def test_a_dashboard_in_an_unknown_format_is_a_doubt(hass: HomeAssistant) -> None:
    _meter(hass)
    await _dashboard(hass, [])
    assert await _suggested(hass) is not None
    (await async_get_manager(hass)).data = {"other": []}
    assert await _suggested(hass) is None


async def test_energy_that_is_not_loaded_is_a_doubt(hass: HomeAssistant) -> None:
    sensors = _meter(hass)
    assert await _suggested(hass) == sensors
    hass.config.components.remove("energy")
    assert await _suggested(hass) is None


async def test_a_dashboard_nobody_set_up_changes_nothing(hass: HomeAssistant) -> None:
    sensors = _meter(hass)
    assert await _suggested(hass) == sensors
    await _dashboard(hass, None)
    assert await _suggested(hass) == sensors


@pytest.mark.parametrize("broken", [["text"], [{"no": "type"}], [{"type": "grid", "flow_from": [{}]}], 5, "error"], ids=str)
async def test_a_dashboard_that_can_not_be_read_gives_none_and_the_page_opens(hass: HomeAssistant, monkeypatch, broken) -> None:
    _meter(hass)
    await _dashboard(hass, [])
    assert await _suggested(hass) is not None
    if broken == "error":

        async def fail(hass):
            raise RuntimeError

        monkeypatch.setattr("homeassistant.components.energy.data.async_get_manager", fail)
    else:
        await _dashboard(hass, broken)
    assert await _suggested(hass) is None
    result = await _site_page(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "site"


# --------------------------------------------------------------------------- #
# BattMind's main fuse
# --------------------------------------------------------------------------- #


def _battmind(hass: HomeAssistant, sensors: list[str], protects: bool) -> None:
    options = {"fuse_protection": protects, "fuse_l1": 35.0, "fuse_l2": 35.0, "fuse_l3": 35.0, "margin": 2.0, "voltage": 230.0}
    MockConfigEntry(domain="battmind", data={"site": True}, options={**options, **dict(zip(PHASE_SENSOR_KEYS, sensors))}).add_to_hass(hass)


async def test_battminds_main_fuse_keeps_its_priority(hass: HomeAssistant) -> None:
    _meter(hass)
    _battmind(hass, ["sensor.main_l1", "sensor.main_l2", "sensor.main_l3"], protects=True)
    result = await _site_page(hass)
    assert result["step_id"] == "site_battmind" and set(form_defaults(result)) == {"urgent_trip_hours"}
    entry = make_site_entry()
    entry.add_to_hass(hass)
    assert (await hass.config_entries.options.async_init(entry.entry_id))["step_id"] == "site_battmind"


async def test_battminds_other_choice_for_the_same_fuse_is_a_doubt_also_while_it_does_not_protect(hass: HomeAssistant) -> None:
    sensors = _meter(hass)
    _battmind(hass, [sensors[0], "sensor.main_l2", ""], protects=False)
    assert await _suggested(hass) is None


async def test_battminds_same_choice_is_no_doubt(hass: HomeAssistant) -> None:
    sensors = _meter(hass)
    _battmind(hass, sensors, protects=False)
    assert await _suggested(hass) == sensors


@pytest.mark.parametrize("order", [(1, 0, 2), (0, 2, 1), (1, 2, 0)], ids=str)
async def test_battminds_same_sensors_on_other_phases_are_a_doubt(hass: HomeAssistant, order) -> None:
    sensors = _meter(hass)
    _battmind(hass, [sensors[n] for n in order], protects=False)
    assert await _suggested(hass) is None


async def test_battminds_partly_filled_same_choice_is_no_doubt(hass: HomeAssistant) -> None:
    sensors = _meter(hass)
    _battmind(hass, [sensors[0], "", sensors[2]], protects=False)
    assert await _suggested(hass) == sensors


# --------------------------------------------------------------------------- #
# The pages
# --------------------------------------------------------------------------- #


async def _site_page(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "site"})


def _phases(values) -> list[str]:
    return [values.get(key, "") for key in PHASE_SENSOR_KEYS]


@pytest.mark.parametrize("changed", ["unchanged", "changed", "cleared"])
async def test_a_new_site_is_filled_in_and_saves_what_the_user_sends(hass: HomeAssistant, changed: str) -> None:
    set_source_states(hass)
    sensors = _meter(hass, "p1_monitor")
    result = await _site_page(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "site_suggested"
    assert _phases(form_defaults(result)) == sensors
    assert result["description_placeholders"]["device"] == "Meter (P1 Monitor)" and result["description_placeholders"]["l3"] == sensors[2]
    assert not [entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get(CONF_SITE)]  # nothing is saved yet
    values = form_defaults(result)
    if changed == "changed":
        values["phase_l2_entity_id"] = "sensor.own_l2"
    elif changed == "cleared":
        values = {key: value for key, value in values.items() if key not in PHASE_SENSOR_KEYS}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    await hass.async_block_till_done(wait_background_tasks=True)
    expected = {"unchanged": sensors, "changed": [sensors[0], "sensor.own_l2", sensors[2]], "cleared": ["", "", ""]}[changed]
    assert _phases(entry.options) == expected
    assert set(entry.options) == set(SITE_DEFAULTS)  # the site's keys are the same
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_new_site_opens_as_before_without_a_suggestion_or_when_the_search_fails(hass: HomeAssistant, monkeypatch) -> None:
    result = await _site_page(hass)
    assert result["step_id"] == "site" and _phases(form_defaults(result)) == ["", "", ""]
    hass.config_entries.flow.async_abort(result["flow_id"])
    _meter(hass)

    def fail(*args):
        raise RuntimeError

    monkeypatch.setattr(grid_meter, "_async_find", fail)
    result = await _site_page(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "site" and _phases(form_defaults(result)) == ["", "", ""]


def _sites(hass: HomeAssistant) -> list:
    return [entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get(CONF_SITE)]


async def test_a_site_added_elsewhere_while_the_page_is_open_is_not_added_twice(hass: HomeAssistant) -> None:
    _meter(hass)
    result = await _site_page(hass)
    assert result["step_id"] == "site_suggested"
    entry = make_site_entry()
    entry.add_to_hass(hass)
    before = dict(entry.options)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form_defaults(result))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "site_exists"
    assert _sites(hass) == [entry] and dict(entry.options) == before


async def test_battmind_that_begins_to_protect_while_the_page_is_open_takes_over(hass: HomeAssistant) -> None:
    sensors = _meter(hass)
    result = await _site_page(hass)
    assert result["step_id"] == "site_suggested"
    _battmind(hass, sensors, protects=True)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form_defaults(result))
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "site_battmind" and not result["errors"]
    assert not _sites(hass)  # the suggested sensors are not saved


@pytest.mark.parametrize("saved", [("sensor.a", "sensor.b", "sensor.c"), ("sensor.a", "", ""), ("", "sensor.b", "sensor.c")], ids=str)
async def test_saved_sensors_are_never_mixed_with_a_suggestion(hass: HomeAssistant, saved) -> None:
    _meter(hass)
    entry = make_site_entry(**dict(zip(PHASE_SENSOR_KEYS, saved)))
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "site" and _phases(form_defaults(result)) == list(saved)
    result = await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    assert result["type"] is FlowResultType.CREATE_ENTRY and _phases(entry.options) == list(saved)


async def test_cleared_sensors_stay_cleared_and_the_page_only_names_the_ones_found(hass: HomeAssistant) -> None:
    sensors = _meter(hass)
    entry = make_site_entry(fuse_l1=35.0)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "site_suggested" and _phases(form_defaults(result)) == ["", "", ""]
    assert [result["description_placeholders"][key] for key in ("l1", "l2", "l3")] == sensors
    result = await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    assert result["type"] is FlowResultType.CREATE_ENTRY and _phases(entry.options) == ["", "", ""] and entry.options["fuse_l1"] == 35.0
    # the user picks them
    result = await hass.config_entries.options.async_init(entry.entry_id)
    values = {**form_defaults(result), **dict(zip(PHASE_SENSOR_KEYS, sensors))}
    result = await hass.config_entries.options.async_configure(result["flow_id"], values)
    assert result["type"] is FlowResultType.CREATE_ENTRY and _phases(entry.options) == sensors


@pytest.mark.parametrize("path", [FOLDER / "strings.json", *sorted((FOLDER / "translations").glob("*.json"))], ids=lambda path: path.name)
def test_the_page_has_the_fields_of_the_sites_page_and_names_the_sensors_and_the_device(path: Path) -> None:
    texts = json.loads(path.read_text(encoding="utf-8"))
    for flow in ("config", "options"):
        site, suggested = (texts[flow]["step"][step] for step in ("site", "site_suggested"))
        assert {**suggested, "description": ""} == {**site, "description": ""}
        assert suggested["description"].startswith(site["description"])
        assert all(f"{{{name}}}" in suggested["description"] for name in ("device", "l1", "l2", "l3"))
        *_rest, check, kinds = suggested["description"].split("\n\n")
        assert check.startswith("**") and " 0" in check  # try each phase, and never a sensor that stays at 0
        assert "(A)" in kinds and "(W, kW)" in kinds  # the current is the safer choice
    assert texts["config"]["step"]["site_suggested"]["description"] != texts["options"]["step"]["site_suggested"]["description"]
