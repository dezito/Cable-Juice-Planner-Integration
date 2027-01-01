"""The charger's device (flow/charger_device.py): which devices are offered, which of their entities are suggested, and that only
what the user sends is saved."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import homeassistant.components
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner.charger_unit import charger_entries
from custom_components.cable_juice_planner.const import CONF_CHARGER_ENTITIES, CONF_ENTITY_PREFIX, DOMAIN, FLOW_STEPS
from custom_components.cable_juice_planner.flow import charger_device, entry as entry_flow
from custom_components.cable_juice_planner.flow.charger_device import (
    CABLE, CHARGERS, ENABLED, KWH, LIFETIME, POWER, STATUS, charger_device_choices,
)

from .conftest import form_defaults, make_site_entry

FOLDER = Path(__file__).resolve().parents[1] / "custom_components" / "cable_juice_planner"
STATES = ["disconnected", "awaiting_start", "charging", "completed"]


class Device:
    """A device of an integration, with its entities as they are registered."""

    def __init__(self, hass: HomeAssistant, platform: str, name: str = "Garage") -> None:
        self.hass, self.platform, self.name = hass, platform, name
        self.source = MockConfigEntry(domain=platform, title=name)
        self.source.add_to_hass(hass)
        self.device = dr.async_get(hass).async_get_or_create(config_entry_id=self.source.entry_id, identifiers={(platform, name)}, name=name)

    def add(self, unique_id: str, domain: str = "sensor", *, device_class=None, unit=None, states=None, platform=None, **entry) -> str:
        return er.async_get(self.hass).async_get_or_create(
            domain, platform or self.platform, unique_id, config_entry=self.source, device_id=self.device.id, original_device_class=device_class,
            unit_of_measurement=unit, capabilities={"options": states} if states else None, **entry,
        ).entity_id

    def found(self, **kwargs) -> dict[str, str] | None:
        suggestion = charger_device_choices(self.hass, **kwargs).get(self.device.id)
        return None if suggestion is None else suggestion.found


def _easee(hass: HomeAssistant, name: str = "EH123456", **changes) -> tuple[Device, dict[str, str]]:
    """An Easee charger with the entities of its integration that are easy to mix up."""
    device = Device(hass, "easee", name)
    add = lambda key, *args, **kwargs: device.add(f"{name}_{key}", *args, **{**kwargs, **changes.get(key, {})})  # noqa: E731
    found = {
        STATUS: add("status", translation_key="easee_status"),
        POWER: add("power", device_class="power", unit="kW", translation_key="power"),
        LIFETIME: add("lifetime_energy", device_class="energy", unit="kWh", translation_key="lifetime_energy"),
        ENABLED: add("is_enabled", "switch", translation_key="is_enabled"),
    }
    add("session_energy", device_class="energy", unit="kWh", translation_key="session_energy")
    add("smart_charging", "switch", translation_key="smart_charging")
    add("cable_locked", "binary_sensor", device_class="lock", translation_key="cable_locked")
    add("dynamic_charger_limit", device_class="current", unit="A", translation_key="dynamic_charger_limit")
    return device, found


def _riemann(hass: HomeAssistant, source: str, unique_id: str = "helper", **entry) -> str:
    helper = MockConfigEntry(domain="integration", title="kWh", options={"source": source, "method": "left"})
    helper.add_to_hass(hass)
    return er.async_get(hass).async_get_or_create(
        "sensor", "integration", unique_id, config_entry=helper, original_device_class="energy", unit_of_measurement="kWh", **entry
    ).entity_id


# --------------------------------------------------------------------------- #
# The table
# --------------------------------------------------------------------------- #

CUSTOM = {"easee", "goecharger_api2", "goecharger_mqtt", "ocpp", "zaptec"}  # not in Home Assistant: their ids are written out below
BUILT_IN = [platform for platform in CHARGERS if platform not in CUSTOM]


def _constants(platform: str) -> dict[str, str]:
    path = Path(homeassistant.components.__file__).parent / platform / "const.py"
    return {
        node.targets[0].id: node.value.value for node in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant)
    }


@pytest.mark.parametrize("platform", BUILT_IN)
def test_the_table_is_what_the_installed_home_assistant_registers(platform: str) -> None:
    constants = _constants(platform)
    described: dict[str, dict] = {}
    for file in ("sensor.py", "binary_sensor.py"):
        path = Path(homeassistant.components.__file__).parent / platform / file
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")) if path.exists() else ast.Module([], [])):
            if isinstance(node, ast.Call) and (words := {word.arg: word.value for word in node.keywords}) and "key" in words:
                text = {
                    name: value.value if isinstance(value, ast.Constant) else constants.get(value.id) if isinstance(value, ast.Name)
                    else value.attr.lower() if isinstance(value, ast.Attribute) else None
                    for name, value in words.items()
                }
                described[text["key"]] = text
    kinds = {POWER: "power", LIFETIME: "energy", CABLE: "plug"}
    for option, key in CHARGERS[platform].keys.items():
        entity = described[key.unique_id]
        assert entity.get("translation_key") == key.translation_key
        assert option not in kinds or entity["device_class"] == kinds[option]


# --------------------------------------------------------------------------- #
# What is suggested
# --------------------------------------------------------------------------- #


def test_an_easee_charger(hass: HomeAssistant) -> None:
    device, found = _easee(hass)
    assert device.found() == found, "no kWh meter: the charger's own is too slow"
    helper = _riemann(hass, found[POWER])
    assert device.found() == {**found, KWH: helper}


def test_the_riemann_helper_of_another_sensor_or_one_of_two_is_not_suggested(hass: HomeAssistant) -> None:
    device, found = _easee(hass)
    _riemann(hass, "sensor.house_power", "house")
    assert KWH not in device.found()
    registry_id = er.async_get(hass).async_get(found[POWER]).id
    first = _riemann(hass, registry_id, "first")
    assert device.found()[KWH] == first, "the source can be stored as a registry id"
    _riemann(hass, found[POWER], "second")
    assert KWH not in device.found()


def test_the_lifetime_meter_of_a_local_charger_is_the_kwh_meter(hass: HomeAssistant) -> None:
    device = Device(hass, "peblar")
    status = device.add("x_cp_state", translation_key="cp_state")
    power = device.add("x_power_total", device_class="power", unit="W")
    device.add("x_power_phase_1", device_class="power", unit="W", translation_key="power_phase_1")
    device.add("x_energy_session", device_class="energy", unit="kWh", translation_key="energy_session")
    total = device.add("x_energy_total", device_class="energy", unit="kWh", translation_key="energy_total")
    assert device.found() == {STATUS: status, POWER: power, LIFETIME: total, KWH: total}
    assert device.found()[KWH] != (helper := _riemann(hass, power)) and device.found()[KWH] == helper, "a helper the user made is preferred"


def test_a_zaptec_charger(hass: HomeAssistant) -> None:
    """The unique id is <charger id>_<key> (zaptec/entity.py and sensor.py)."""
    device = Device(hass, "zaptec")
    device.add("abc_charger_operation_mode", "switch", translation_key="charger_operation_mode")
    device.add("abc_total_charge_power_session", device_class="energy", unit="kWh", translation_key="total_charge_power_session")
    device.add("abc_completed_session.Energy", device_class="energy", unit="kWh", translation_key="completed_session_energy")
    assert device.found() is None
    found = {
        STATUS: device.add("abc_charger_operation_mode", translation_key="charger_operation_mode"),
        POWER: device.add("abc_total_charge_power", device_class="power", unit="W", translation_key="total_charge_power"),
        LIFETIME: device.add("abc_signed_meter_value_kwh", device_class="energy", unit="kWh", translation_key="signed_meter_value"),
    }
    assert device.found() == found


@pytest.mark.parametrize(("platform", "unique_id", "car"), [
    ("goecharger_api2", "goecharger_api2.goe_123456_{key}", "car_value"),  # goecharger_api2/__init__.py
    ("goecharger_mqtt", "123456-sensor-{key}", "car"),  # goecharger_mqtt/entity.py
])
def test_a_go_e_charger(hass: HomeAssistant, platform: str, unique_id: str, car: str) -> None:
    """The total power is number 11 of the list nrg, next to that of every phase and the neutral."""
    device = Device(hass, platform)
    mqtt = platform == "goecharger_mqtt"
    add = lambda key, translation_key, **kwargs: device.add(unique_id.format(key=key), translation_key=translation_key, **kwargs)  # noqa: E731
    for number in (1, 7, 8, 9, 10):
        add(f"nrg-{number}" if mqtt else f"nrg_{number}", f"nrg_{number}", device_class="power", unit="W")
    add("wh-0" if mqtt else "wh", "wh", device_class="energy", unit="kWh")
    if not mqtt:
        add("car", "car", disabled_by=er.RegistryEntryDisabler.INTEGRATION)  # the number of the state
    assert device.found() is None
    found = {
        STATUS: add("car-car" if mqtt else car, car),
        POWER: add("nrg-11" if mqtt else "nrg_11", "nrg_11", device_class="power", unit="W"),
        LIFETIME: add("eto-0" if mqtt else "eto", "eto", device_class="energy", unit="kWh"),
    }
    assert device.found() == found


@pytest.mark.parametrize("connector", ["", "conn1."])
def test_an_ocpp_charger(hass: HomeAssistant, connector: str) -> None:
    """The unique id is made by sensor_unique_id (ocpp/const.py), with underscores for the dots of the measurand. Each of several
    connectors is a device of its own."""
    device = Device(hass, "ocpp")
    add = lambda key, **kwargs: device.add(f"ocpp.cp.{connector}{key}.sensor", **kwargs)  # noqa: E731
    add("status")  # of the whole charger
    add("error_code_connector")
    add("power_offered", device_class="power", unit="kW")
    add("power_active_export", device_class="power", unit="kW")
    add("energy_session", device_class="energy", unit="kWh")
    assert device.found() is None
    found = {
        STATUS: add("status_connector"),
        POWER: add("power_active_import", device_class="power", unit="kW"),
        LIFETIME: add("energy_active_import_register", device_class="energy", unit="kWh"),
    }
    assert device.found() == found


def test_an_unknown_integration_is_recognised_by_the_states_of_its_status(hass: HomeAssistant) -> None:
    device = Device(hass, "some_charger")
    device.add("mode", states=["eco", "fast"])
    status = device.add("state", states=["Disconnected", "Connected", "Charging", "Error"])
    power = device.add("p", device_class="power", unit="W")
    device.add("limit", "number", device_class="power", unit="W")
    meter = device.add("e", device_class="energy", unit="kWh")
    device.add("enable", "switch")
    plug = device.add("plug", "binary_sensor", device_class="plug")
    found = device.found()
    assert found == {STATUS: status, POWER: power, CABLE: plug}, "the meter may be a session's, and a switch may do anything"
    assert meter not in found.values()
    device.add("p2", device_class="power", unit="W", disabled_by=er.RegistryEntryDisabler.USER)
    assert device.found() == {STATUS: status, CABLE: plug}, "two power sensors, one of them disabled: which one is the charger's?"


@pytest.mark.parametrize("states", [None, ["charging", "idle"], ["off", "on"], ["charging", "off"], ["disconnected", "connected"]])
def test_a_device_without_a_chargers_status_is_not_offered(hass: HomeAssistant, states) -> None:
    device = Device(hass, "some_meter")
    device.add("state", states=states)
    device.add("p", device_class="power", unit="W")
    assert device.found() is None


def test_a_car_or_home_battery_is_no_charger(hass: HomeAssistant) -> None:
    device = Device(hass, "some_car")
    device.add("charging", states=STATES)
    device.add("charger_power", device_class="power", unit="kW")
    assert device.found()
    device.add("battery", device_class="battery", unit="%")
    assert device.found() is None


def test_the_meters_of_the_house_are_never_suggested(hass: HomeAssistant) -> None:
    equalizer = Device(hass, "easee", "QP123456")
    equalizer.add("QP123456_import_power", device_class="power", unit="kW", translation_key="import_power")
    equalizer.add("QP123456_import_energy", device_class="energy", unit="kWh", translation_key="import_energy")
    assert equalizer.found() is None
    meter = Device(hass, "dsmr")
    meter.add("x_status", states=STATES)
    assert meter.found() is None
    # the one power sensor of the device is what Cable Juice Planner measures the house with
    device = Device(hass, "some_charger")
    status = device.add("state", states=STATES)
    power = device.add("grid", device_class="power", unit="W")
    assert device.found() == {STATUS: status, POWER: power}
    MockConfigEntry(domain=DOMAIN, options={"power_consumption_entity_id": power}).add_to_hass(hass)
    assert device.found() == {STATUS: status}


@pytest.mark.parametrize("key", ["power_consumption_entity_id", "phase_l1_entity_id", "production_entity_id", "powerwall_watt_flow_entity_id"])
@pytest.mark.parametrize("saved", [True, False], ids=["in an entry", "in the first setup"])
def test_no_riemann_helper_of_a_sensor_of_the_house(hass: HomeAssistant, key: str, saved: bool) -> None:
    device, found = _easee(hass)
    helper = _riemann(hass, found[POWER])
    assert device.found()[KWH] == helper
    options = {key: found[POWER]}
    if saved:
        MockConfigEntry(domain=DOMAIN, options=options).add_to_hass(hass)
    suggestion = charger_device_choices(hass, options={} if saved else options)[device.device.id]
    assert suggestion.found == {key: entity_id for key, entity_id in found.items() if key != POWER}


@pytest.mark.parametrize("off", [{"disabled_by": er.RegistryEntryDisabler.USER}, {"hidden_by": er.RegistryEntryHider.USER}], ids=["disabled", "hidden"])
def test_no_riemann_helper_of_a_power_sensor_that_is_off(hass: HomeAssistant, off: dict) -> None:
    device, found = _easee(hass, power=off)
    _riemann(hass, found[POWER])
    suggestion = charger_device_choices(hass)[device.device.id]
    assert KWH not in suggestion.found and POWER not in suggestion.found and suggestion.disabled == (found[POWER],)


def test_wrong_units_and_device_classes_are_left_out(hass: HomeAssistant) -> None:
    device, found = _easee(hass, power={"unit": "A"}, lifetime_energy={"device_class": "power"}, is_enabled={"translation_key": "smart_charging"})
    assert device.found() == {STATUS: found[STATUS]}


def test_disabled_entities_are_named_and_not_suggested(hass: HomeAssistant) -> None:
    """One that was never enabled has no unit in the registry."""
    device, found = _easee(
        hass, power={"disabled_by": er.RegistryEntryDisabler.INTEGRATION, "unit": None}, lifetime_energy={"hidden_by": er.RegistryEntryHider.USER}
    )
    suggestion = charger_device_choices(hass)[device.device.id]
    assert suggestion.found == {STATUS: found[STATUS], ENABLED: found[ENABLED]}
    assert suggestion.disabled == tuple(sorted((found[POWER], found[LIFETIME])))
    dr.async_get(hass).async_update_device(device.device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    assert device.found() is None


def test_an_error_gives_no_device(hass: HomeAssistant, monkeypatch) -> None:
    _easee(hass)
    monkeypatch.setattr(charger_device, "_find", lambda *args: 1 / 0)
    assert charger_device_choices(hass) == {}


# --------------------------------------------------------------------------- #
# The pages
# --------------------------------------------------------------------------- #


async def _first_car(hass: HomeAssistant):
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "instance"})
    return await flow.async_configure(result["flow_id"], {CONF_ENTITY_PREFIX: "flow", "language": "en"})


def _options(result) -> list[dict]:
    return next(iter(result["data_schema"].schema.values())).config["options"]


async def test_the_first_cars_charger_is_filled_in_from_its_device(hass: HomeAssistant) -> None:
    device, found = _easee(hass, session_energy={}, lifetime_energy={"disabled_by": er.RegistryEntryDisabler.USER})
    helper = _riemann(hass, found[POWER])
    result = await _first_car(hass)
    assert result["step_id"] == "charger_device"
    assert _options(result) == [{"value": device.device.id, "label": "EH123456 (Easee)"}] and form_defaults(result) == {}
    flow = hass.config_entries.flow
    result = await flow.async_configure(result["flow_id"], {"charger_device": device.device.id})
    assert result["step_id"] == "charger_suggested"
    assert form_defaults(result) == {STATUS: found[STATUS], POWER: found[POWER], KWH: helper, ENABLED: found[ENABLED]}
    assert result["description_placeholders"] == {"device": "EH123456 (Easee)", "replaced": "–", "kept": "–", "disabled": f"`{found[LIFETIME]}`"}
    # what the user changes is what counts
    sent = {**form_defaults(result), LIFETIME: "sensor.other_kwh"}
    sent.pop(ENABLED)
    result = await flow.async_configure(result["flow_id"], sent)
    assert result["step_id"] == "charger_specs", "the charger's page is not asked again"
    options = flow._progress[result["flow_id"]]._options
    assert {key: options[key] for key in FLOW_STEPS["charger"]} == {
        STATUS: found[STATUS], POWER: found[POWER], KWH: helper, LIFETIME: "sensor.other_kwh", ENABLED: "", CABLE: "",
    }


async def test_without_a_choice_the_page_is_the_one_of_before(hass: HomeAssistant) -> None:
    _easee(hass)
    result = await _first_car(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "charger" and form_defaults(result) == {}


async def test_without_a_recognised_charger_the_flow_is_as_before(hass: HomeAssistant) -> None:
    Device(hass, "some_meter").add("p", device_class="power", unit="W")
    assert (await _first_car(hass))["step_id"] == "charger"


async def test_two_chargers_with_the_same_name_are_told_apart(hass: HomeAssistant) -> None:
    devices = [Device(hass, "wallbox", name) for name in ("A", "B")]
    status = [device.add(f"status_description-{number}", translation_key="status_description") for number, device in enumerate(devices)]
    for device in devices:
        dr.async_get(hass).async_update_device(device.device.id, name_by_user="Carport")
    assert [option["label"] for option in _options(await _first_car(hass))] == [f"Carport (Wallbox): {entity_id}" for entity_id in status]


async def test_a_new_charger_is_filled_in_too_without_the_devices_in_use(hass: HomeAssistant, loaded_entry) -> None:
    """The entry's own charger has its sensors on one device, and the new charger is another."""
    used, _ = _easee(hass, "EH000001")
    charger = charger_entries(hass)[0]
    entities = {**charger.data[CONF_CHARGER_ENTITIES], ENABLED: er.async_get(hass).async_get_entity_id("switch", "easee", "EH000001_is_enabled")}
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_ENTITIES: entities})
    flow = hass.config_entries.flow

    async def _new_charger():
        result = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        return await flow.async_configure(result["flow_id"], {"next_step_id": "new_charger"})

    assert (await _new_charger())["step_id"] == "new_charger", "the one device is in use"
    new, found = _easee(hass, "EH000002")
    result = await _new_charger()
    assert result["step_id"] == "charger_device" and [option["value"] for option in _options(result)] == [new.device.id] != [used.device.id]
    skipped = await flow.async_configure(result["flow_id"], {})
    assert skipped["step_id"] == "new_charger" and form_defaults(skipped) == {}
    result = await flow.async_configure((await _new_charger())["flow_id"], {"charger_device": new.device.id})
    assert result["step_id"] == "charger_suggested"
    result = await flow.async_configure(result["flow_id"], {**form_defaults(result), KWH: found[LIFETIME]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CHARGER_ENTITIES] == {**found, KWH: found[LIFETIME], CABLE: ""}


async def test_a_chargers_saved_sensors_are_only_replaced_in_sight(hass: HomeAssistant, loaded_entry) -> None:
    charger = charger_entries(hass)[0]
    before = dict(charger.data[CONF_CHARGER_ENTITIES])
    options = hass.config_entries.options
    menu = await options.async_init(charger.entry_id)
    assert "charger_unit_device" not in menu["menu_options"], "no device to fill in from"
    device, found = _easee(hass)
    menu = await options.async_init(charger.entry_id)
    assert menu["menu_options"][:2] == ["charger_unit", "charger_unit_device"]
    result = await options.async_configure(menu["flow_id"], {"next_step_id": "charger_unit_device"})
    assert result["step_id"] == "charger_device"
    result = await options.async_configure(result["flow_id"], {"charger_device": device.device.id})
    shown, texts = form_defaults(result), result["description_placeholders"]
    assert shown[STATUS] == found[STATUS] and shown[KWH] == before[KWH]
    assert f"`{before[STATUS]}` → `{found[STATUS]}`" in texts["replaced"] and f"`{before[KWH]}`" in texts["kept"]
    assert charger.data[CONF_CHARGER_ENTITIES] == before, "nothing is saved before the page is sent"
    result = await options.async_configure(result["flow_id"], shown)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert {key: value for key, value in charger.data[CONF_CHARGER_ENTITIES].items() if value} == shown


async def test_a_template_helper_as_the_status_is_kept(hass: HomeAssistant, loaded_entry) -> None:
    """docs/chargers.md has the user make one that translates a state: the raw status would undo it."""
    charger = charger_entries(hass)[0]
    helper = er.async_get(hass).async_get_or_create("sensor", "template", "translated", suggested_object_id="translated_status").entity_id
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_ENTITIES: {**charger.data[CONF_CHARGER_ENTITIES], STATUS: helper}})
    device, found = _easee(hass)
    options = hass.config_entries.options
    result = await options.async_configure((await options.async_init(charger.entry_id))["flow_id"], {"next_step_id": "charger_unit_device"})
    result = await options.async_configure(result["flow_id"], {"charger_device": device.device.id})
    shown, texts = form_defaults(result), result["description_placeholders"]
    assert shown[STATUS] == helper and shown[POWER] == found[POWER]
    assert f"`{helper}`" in texts["kept"] and helper not in texts["replaced"]


async def test_the_first_setup_knows_the_solar_and_battery_of_the_energy_dashboard(hass: HomeAssistant, monkeypatch) -> None:
    _device, found = _easee(hass)
    _riemann(hass, found[POWER])

    async def _suggestions(*_args, **_kwargs):
        return {"solar_power": found[POWER]}

    monkeypatch.setattr(entry_flow, "async_energy_suggestions", _suggestions)
    result = await _first_car(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"charger_device": _options(result)[0]["value"]})
    assert POWER not in form_defaults(result) and KWH not in form_defaults(result)


async def test_the_site_has_no_such_page(hass: HomeAssistant) -> None:
    _easee(hass)
    site = make_site_entry()
    site.add_to_hass(hass)
    assert (await hass.config_entries.options.async_init(site.entry_id))["step_id"] in ("site", "site_suggested")


@pytest.mark.parametrize("path", [FOLDER / "strings.json", *sorted((FOLDER / "translations").glob("*.json"))], ids=lambda path: path.stem)
def test_the_filled_in_page_has_the_fields_of_the_chargers_page(path: Path) -> None:
    texts = json.loads(path.read_text(encoding="utf-8"))
    for flow in ("config", "options"):
        charger, suggested = (texts[flow]["step"][step] for step in ("charger", "charger_suggested"))
        assert suggested["data"] == charger["data"] and suggested["data_description"] == charger["data_description"]
        assert list(suggested["data"]) == FLOW_STEPS["charger"]
        assert ("{replaced}" in suggested["description"]) is ("{kept}" in suggested["description"]) is (flow == "options")
        assert "{device}" in suggested["description"] and "{disabled}" in suggested["description"]
