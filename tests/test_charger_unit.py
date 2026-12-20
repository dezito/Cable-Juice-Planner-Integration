"""Charger entries (charger_unit.py): automatic conversion, links and that no other code takes them for a car."""
from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner.charger_unit import active_car_id, async_set_charger, car_entries, charger_entries
from custom_components.cable_juice_planner.const import (
    CHARGER_KEY_FIELDS,
    CONF_ACTIVE_CAR,
    CONF_CHARGERS,
    CONF_DEFAULT_CHARGER,
    CONF_NEEDS_CHARGER,
    DOMAIN,
    build_config,
)
from custom_components.cable_juice_planner.diagnostics import async_get_config_entry_diagnostics
from custom_components.cable_juice_planner.utils.chargers import lower_priority_charger_power_entities

from .conftest import (
    MOCK_OPTIONS,
    async_setup,
    async_unload_and_join,
    form_defaults,
    make_entry,
    make_site_entry,
    register_charger,
    set_source_states,
)
from .test_config_flow import _submit_defaults_until

CAR_SELECT = "select.cjp_charger_1_active_car"


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path) -> None:
    """A removed car is backed up in the config directory: never in the one the other tests share."""
    hass.config.config_dir = str(tmp_path)

def _device(hass: HomeAssistant, entry):
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device


async def _charger_page(hass: HomeAssistant, entry_id: str, page: str):
    result = await hass.config_entries.options.async_init(entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": page})


async def _car_charger_menu(hass: HomeAssistant, entry_id: str):
    result = await hass.config_entries.options.async_init(entry_id)
    assert "choose_charger" not in result["menu_options"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "menu_charger"})
    assert result["step_id"] == "choose_charger"
    return result


async def _finish(hass: HomeAssistant, result):
    while result["type"] is FlowResultType.FORM:
        result = await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


async def _unload(hass: HomeAssistant, *entries) -> None:
    for entry in entries:
        await async_unload_and_join(hass, entry)


async def test_cars_with_the_same_sensors_share_one_charger(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first, second = make_entry("one"), make_entry("two")
    await async_setup(hass, first)
    coordinator = first.runtime_data
    options = dict(first.options)
    await async_setup(hass, second)

    (charger,) = charger_entries(hass)
    for car in (first, second):
        assert car.data[CONF_CHARGERS] == [charger.entry_id]
        assert car.data[CONF_DEFAULT_CHARGER] == charger.entry_id
        assert CONF_NEEDS_CHARGER not in car.data
    # only the structure is new: the car keeps its options and writing the link did not reload it
    assert dict(first.options) == options and first.runtime_data is coordinator
    assert first.minor_version == 9
    assert charger.options == {} and charger.supports_options
    assert hass.states.get("sensor.cjp_charger_1_cars").state == "Cable Juice Planner (one), Cable Juice Planner (two)"
    assert hass.states.get("sensor.cjp_one_chargers").state == charger.title
    # a charger is not a car: nothing counts its sensors as another car's charger
    assert [entry.entry_id for entry in car_entries(hass)] == [first.entry_id, second.entry_id]
    assert lower_priority_charger_power_entities(hass, first.entry_id, None, 0) == [MOCK_OPTIONS["charger_power_entity_id"]]
    diagnostics = await async_get_config_entry_diagnostics(hass, charger)
    assert diagnostics["charger"] is True and diagnostics["cars"] == 2
    assert MOCK_OPTIONS["status_entity_id"] not in str(diagnostics)

    await _unload(hass, first, second)


async def _choose_car(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": CAR_SELECT, "option": option}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_charger_with_one_car_has_that_car(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)

    state = hass.states.get(CAR_SELECT)
    assert state.state == "Cable Juice Planner (one)" and state.attributes["options"] == [state.state]
    assert active_car_id(hass, charger.entry_id) == car.entry_id
    assert CONF_ACTIVE_CAR not in charger.data

    await _unload(hass, car)


async def test_a_second_car_on_a_charger_is_not_assumed_and_the_choice_is_kept(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first, second = make_entry("one"), make_entry("two")
    await async_setup(hass, first)
    await async_setup(hass, second)
    (charger,) = charger_entries(hass)
    unit = charger.runtime_data

    # which of the two is plugged in cannot be told
    assert hass.states.get(CAR_SELECT).state == "none"
    assert active_car_id(hass, charger.entry_id) is None

    await _choose_car(hass, "Cable Juice Planner (two)")
    assert active_car_id(hass, charger.entry_id) == second.entry_id
    assert hass.states.get(CAR_SELECT).state == "Cable Juice Planner (two)"
    # the choice is stored, without reloading the charger
    assert charger.data[CONF_ACTIVE_CAR] == second.entry_id and charger.runtime_data is unit

    assert await hass.config_entries.async_reload(charger.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) == second.entry_id

    await _choose_car(hass, "none")
    assert active_car_id(hass, charger.entry_id) is None and CONF_ACTIVE_CAR not in charger.data

    await _unload(hass, first, second)


async def test_a_car_that_left_a_charger_is_not_chosen_again_when_it_comes_back(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first, second = make_entry("one"), make_entry("two")
    await async_setup(hass, first)
    await async_setup(hass, second)
    (charger,) = charger_entries(hass)
    await _choose_car(hass, "Cable Juice Planner (two)")

    await hass.config_entries.async_set_disabled_by(second.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done(wait_background_tasks=True)
    # alone on the charger it is the other car, and the former choice is forgotten
    assert active_car_id(hass, charger.entry_id) == first.entry_id
    assert CONF_ACTIVE_CAR not in charger.data

    await hass.config_entries.async_set_disabled_by(second.entry_id, None)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, first, second)


def _publish(hass: HomeAssistant, car, action: str, amps: int, limit: float, **attributes) -> None:
    """What a car's own plan decided, published as after a job."""
    coordinator = car.runtime_data
    coordinator.data.update(charger_action=action, charger_phase_1_amps=amps, charging_watts=amps * 230)
    coordinator.attributes["charger_action"] = {
        "charger_enabled": True, "mode": "normal", "stop_request": 2, "updated": f"{car.title} time", "charging_limit": limit,
        "phase_1_amps": amps, "phase_2_amps": amps, "phase_3_amps": amps,
        "circuit_phase_1_amps": 16, "circuit_phase_2_amps": 16, "circuit_phase_3_amps": 16, **attributes,
    }
    for key in ("charger_action", "charger_phase_1_amps", "charging_watts"):
        async_dispatcher_send(hass, coordinator.signal, key)


def _action(hass: HomeAssistant, prefix: str):
    return hass.states.get(f"sensor.cjp_{prefix}_charger_action")


async def test_cars_on_one_charger_publish_the_active_cars_decision(hass: HomeAssistant) -> None:
    """Their automations act on the same charger: they must never work against each other."""
    set_source_states(hass)
    first, second = make_entry("one"), make_entry("two")
    await async_setup(hass, first)
    await async_setup(hass, second)
    _publish(hass, first, "charge", 6, 70, mode="error")
    _publish(hass, second, "charge", 16, 80)
    await hass.async_block_till_done()

    # no car chosen: both ask for stop, whatever their own plans say
    for prefix, limit in (("one", 70), ("two", 80)):
        state = _action(hass, prefix)
        assert state.state == "stop"
        assert [state.attributes[f"phase_{i}_amps"] for i in (1, 2, 3)] == [0, 0, 0]
        assert state.attributes["mode"] == "normal" and state.attributes["updated"] == f"{first.title} time"
        # the charge limit is the car's own
        assert state.attributes["charging_limit"] == limit
        assert hass.states.get(f"sensor.cjp_{prefix}_charger_phase_1_amps").state == "0"

    await _choose_car(hass, "Cable Juice Planner (two)")
    # (choosing makes both cars plan again: their decisions are set once more)
    _publish(hass, first, "charge", 6, 70, mode="error")
    _publish(hass, second, "charge", 16, 80)
    await hass.async_block_till_done()
    for prefix in ("one", "two"):
        state = _action(hass, prefix)
        assert state.state == "charge" and state.attributes["phase_1_amps"] == 16
        assert state.attributes["updated"] == f"{second.title} time" and state.attributes["stop_request"] == 2
        assert hass.states.get(f"sensor.cjp_{prefix}_charger_phase_1_amps").state == "16"
    assert _action(hass, "one").attributes["charging_limit"] == 70

    # the active car's new decision reaches the other car, the other car's own does not
    _publish(hass, second, "stop", 0, 80)
    _publish(hass, first, "charge", 10, 70)
    await hass.async_block_till_done()
    assert _action(hass, "one").state == "stop" and _action(hass, "one").attributes["phase_1_amps"] == 0
    assert _action(hass, "one").attributes["decision"] == _action(hass, "two").attributes["decision"].replace("limit 80 %", "limit 70 %, car not on the charger")

    await _unload(hass, first, second)


async def test_a_car_alone_on_its_charger_publishes_its_own_decision(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    _publish(hass, car, "charge", 6, 70, mode="error")
    await hass.async_block_till_done()

    state = _action(hass, "one")
    assert state.state == "charge" and state.attributes["mode"] == "error" and state.attributes["phase_1_amps"] == 6
    assert hass.states.get("sensor.cjp_one_charger_phase_1_amps").state == "6"

    await _unload(hass, car)


async def test_only_the_active_car_sees_the_plug_in_and_the_unplug_drops_the_choice(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first, second = make_entry("one"), make_entry("two")
    await async_setup(hass, first)
    await async_setup(hass, second)
    (charger,) = charger_entries(hass)
    await _choose_car(hass, "Cable Juice Planner (two)")
    assert first.runtime_data.charger_away() and not second.runtime_data.charger_away()

    hass.states.async_set(MOCK_OPTIONS["status_entity_id"], "awaiting_start")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert second.runtime_data.engine.charger_plugged is True
    assert first.runtime_data.engine.charger_plugged is not True
    status = MOCK_OPTIONS["status_entity_id"]
    snapshot = await first.runtime_data._async_snapshot()
    assert snapshot.charger_away and snapshot.states[status] == "disconnected"
    snapshot = await second.runtime_data._async_snapshot()
    assert not snapshot.charger_away and snapshot.states[status] == "awaiting_start"

    hass.states.async_set(status, "disconnected")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) is None
    assert hass.states.get(CAR_SELECT).state == "none"

    await _unload(hass, first, second)


async def test_load_balancing_counts_a_shared_charger_once(hass: HomeAssistant) -> None:
    set_source_states(hass)
    site, first, second = make_site_entry(), make_entry("one"), make_entry("two")
    await async_setup(hass, site)
    await async_setup(hass, first)
    await async_setup(hass, second)
    balancing = site.runtime_data

    # none chosen: one of them stands for the charger
    assert [car.prefix for car in balancing._counted_members()] == ["one"]
    await _choose_car(hass, "Cable Juice Planner (two)")
    assert [car.prefix for car in balancing._counted_members()] == ["two"]

    await _unload(hass, first, second, site)


async def test_with_no_car_chosen_the_stop_is_asked_again_and_the_user_is_asked_once(hass: HomeAssistant, freezer) -> None:
    set_source_states(hass)
    first, second = make_entry("one"), make_entry("two")
    await async_setup(hass, first)
    await async_setup(hass, second)
    (charger,) = charger_entries(hass)
    unit = charger.runtime_data
    status = MOCK_OPTIONS["status_entity_id"]
    issue_id = f"shared_charger_{charger.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert unit.stop_requests == 0 and _action(hass, "one").attributes["car_active"] is False

    with patch.object(unit, "_notify") as notify:
        # a charger such as Easee may start by itself at the plug-in
        hass.states.async_set(status, "awaiting_start")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert unit.stop_requests == 1 and notify.call_count == 1
        for prefix in ("one", "two"):
            state = _action(hass, prefix)
            assert state.state == "stop" and state.attributes["stop_request"] == 1
        hass.states.async_set(status, "charging")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert unit.stop_requests == 2 and notify.call_count == 1  # asked once for what is plugged in

        await _choose_car(hass, "Cable Juice Planner (two)")
        assert _action(hass, "two").attributes["car_active"] is True
        assert _action(hass, "one").attributes["car_active"] is False
        hass.states.async_set(status, "awaiting_start")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert unit.stop_requests == 2

        # (a cloud outage in between is no new plug-in)
        hass.states.async_set(status, "unavailable")
        hass.states.async_set(status, "awaiting_start")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert unit.stop_requests == 2

        # unplugged and plugged in again: asked again
        hass.states.async_set(status, "disconnected")
        await hass.async_block_till_done(wait_background_tasks=True)
        freezer.tick(datetime.timedelta(minutes=3))  # an unplug of less than two minutes is the same plug-in
        hass.states.async_set(status, "awaiting_start")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert unit.stop_requests == 3 and notify.call_count == 2

    await _unload(hass, first, second)


async def test_a_charger_with_one_car_asks_nothing_and_publishes_no_car_active(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)
    hass.states.async_set(MOCK_OPTIONS["status_entity_id"], "charging")
    await hass.async_block_till_done(wait_background_tasks=True)

    assert charger.runtime_data.stop_requests == 0
    assert "car_active" not in _action(hass, "one").attributes
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"shared_charger_{charger.entry_id}") is None

    await _unload(hass, car)


async def test_cars_set_up_at_the_same_time_get_one_charger(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first, second = make_entry("one"), make_entry("two")
    second.add_to_hass(hass)
    # setting up the first entry of the domain sets up every entry added so far, as at a start of Home Assistant
    await async_setup(hass, first)

    (charger,) = charger_entries(hass)
    assert first.data[CONF_CHARGERS] == second.data[CONF_CHARGERS] == [charger.entry_id]

    await _unload(hass, first, second)


async def test_a_partly_different_charger_is_its_own(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first = make_entry("one")
    second = make_entry("two", {**MOCK_OPTIONS, "charger_power_entity_id": "sensor.other_charger_power"})
    await async_setup(hass, first)
    await async_setup(hass, second)

    assert len(charger_entries(hass)) == 2
    assert first.data[CONF_CHARGERS] != second.data[CONF_CHARGERS]

    await _unload(hass, first, second)


async def test_incomplete_sensors_give_no_charger_until_they_are_set(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one", {**MOCK_OPTIONS, "lifetime_kwh_meter_entity_id": ""})
    await async_setup(hass, car)
    assert not charger_entries(hass) and car.data[CONF_NEEDS_CHARGER] is True

    hass.config_entries.async_update_entry(car, options=dict(MOCK_OPTIONS))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(charger_entries(hass)) == 1 and CONF_NEEDS_CHARGER not in car.data

    await _unload(hass, car)


async def test_changed_sensors_update_the_charger_only_this_car_uses(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)

    hass.config_entries.async_update_entry(car, options={**MOCK_OPTIONS, "charger_power_entity_id": "sensor.new_charger_power"})
    await hass.async_block_till_done(wait_background_tasks=True)

    assert [entry.entry_id for entry in charger_entries(hass)] == [charger.entry_id]
    assert charger_entries(hass)[0].data["entities"]["charger_power_entity_id"] == "sensor.new_charger_power"

    await _unload(hass, car)


async def test_a_removed_charger_does_not_come_back(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)

    await hass.config_entries.async_remove(charger.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert car.data[CONF_CHARGERS] == [] and car.data[CONF_DEFAULT_CHARGER] is None

    await hass.config_entries.async_reload(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not charger_entries(hass)

    await _unload(hass, car)


async def test_links_to_a_charger_deleted_in_an_older_version_are_removed_like_a_removal_here(hass: HomeAssistant) -> None:
    """2.0 -> 1.x (which does not tidy these links) -> 2.0: the car has no charger and none is made, as after a removal here."""
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)
    other = car.data[CONF_CHARGERS]
    assert other == [charger.entry_id]
    await _unload(hass, car)
    # the charger is deleted while the car is not set up by this version: its entry id is still in the car
    hass.config_entries.async_update_entry(car, data={**car.data, CONF_CHARGERS: ["gone", *other], CONF_DEFAULT_CHARGER: "gone", "current_charger": "gone"})
    await hass.config_entries.async_remove(charger.entry_id)
    hass.config_entries.async_update_entry(car, data={**car.data, CONF_CHARGERS: ["gone", charger.entry_id], CONF_DEFAULT_CHARGER: "gone", "current_charger": "gone"})
    await hass.config_entries.async_setup(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert car.data[CONF_CHARGERS] == [] and car.data[CONF_DEFAULT_CHARGER] is None and "current_charger" not in car.data
    assert not charger_entries(hass)
    await _unload(hass, car)


async def test_chargers_are_connected_via_the_grid_connection(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)
    assert _device(hass, charger).via_device_id is None

    # added after the charger
    site = make_site_entry()
    await async_setup(hass, site)
    assert _device(hass, charger).via_device_id == _device(hass, site).id
    assert hass.states.get("sensor.cjp_site_chargers").state == charger.title

    await _unload(hass, car)
    await hass.config_entries.async_unload(site.entry_id)
    await hass.async_block_till_done()


async def test_a_restart_writes_nothing_and_a_charger_is_not_a_car_for_the_services(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)
    data, modified = dict(car.data), (car.modified_at, charger.modified_at)

    await hass.config_entries.async_reload(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert dict(car.data) == data and (car.modified_at, charger.modified_at) == modified

    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(DOMAIN, "import_data", {"config_entry_id": charger.entry_id, "file": "any.json"}, blocking=True)
    assert error.value.translation_key == "not_an_instance"

    await _unload(hass, car)


async def test_disabled_cars_and_chargers(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)

    await hass.config_entries.async_set_disabled_by(charger.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done(wait_background_tasks=True)
    # a disabled charger stays the car's charger: no second one is made
    await hass.config_entries.async_reload(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [entry.entry_id for entry in charger_entries(hass)] == [charger.entry_id]
    assert car.data[CONF_CHARGERS] == [charger.entry_id]

    second = MockConfigEntry(
        domain=DOMAIN, version=2, title="off", data={"entity_prefix": "off"}, options=dict(MOCK_OPTIONS), disabled_by=ConfigEntryDisabler.USER
    )
    second.add_to_hass(hass)
    await hass.async_block_till_done()
    assert CONF_CHARGERS not in second.data  # a disabled car is converted when it is enabled and set up

    await _unload(hass, car)


async def test_editing_the_charger_copies_its_sensors_to_its_cars(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first, second = make_entry("one"), make_entry("two")
    other = make_entry("other", {**MOCK_OPTIONS, "charger_power_entity_id": "sensor.other_charger_power"})
    for entry in (first, second, other):
        await async_setup(hass, entry)
    charger = next(entry for entry in charger_entries(hass) if entry.entry_id == first.data[CONF_DEFAULT_CHARGER])
    coordinators = {entry.entry_id: entry.runtime_data for entry in (first, second, other)}

    result = await _charger_page(hass, charger.entry_id, "charger_unit")
    assert result["step_id"] == "charger_unit"
    assert "charger_limit_max_amp" not in {str(key) for key in result["data_schema"].schema}
    assert result["description_placeholders"]["cars"] == "Cable Juice Planner (one), Cable Juice Planner (two)"
    sensors = {field: value for field, value in charger.data["entities"].items() if value}

    # the sensors of another charger are refused, nothing changes
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**sensors, "charger_power_entity_id": "sensor.other_charger_power"}
    )
    assert result["errors"] == {"base": "charger_exists"}

    with patch.object(hass.config_entries, "async_schedule_reload", wraps=hass.config_entries.async_schedule_reload) as reload:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {**sensors, "charger_power_entity_id": "sensor.new_charger_power"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert charger.options == {} and charger.data["entities"]["charger_power_entity_id"] == "sensor.new_charger_power"
    for car in (first, second):
        assert car.options["charger_power_entity_id"] == "sensor.new_charger_power"
        assert car.data[CONF_CHARGERS] == [charger.entry_id]
        assert car.runtime_data is not coordinators[car.entry_id]  # reloaded with the new sensor
        assert [call.args[0] for call in reload.call_args_list].count(car.entry_id) == 1
    assert other.options["charger_power_entity_id"] == "sensor.other_charger_power"
    assert len(charger_entries(hass)) == 2

    await _unload(hass, first, second, other)


async def test_a_new_car_can_take_an_existing_charger(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first = make_entry("one")
    await async_setup(hass, first)
    (charger,) = charger_entries(hass)

    async def start(prefix: str):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        assert result["menu_options"] == ["instance", "new_charger", "site"]
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "instance"})
        return await hass.config_entries.flow.async_configure(result["flow_id"], {"entity_prefix": prefix, "language": "da"})

    result = await start("two")
    assert result["step_id"] == "choose_charger"
    assert "chosen_charger" not in form_defaults(result)  # never shared without the user choosing it
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"chosen_charger": charger.entry_id})
    assert result["step_id"] == "charger_specs"  # no sensor page
    result = await _submit_defaults_until(hass, result, "ev")
    assert result["step_id"] == "ev"
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    assert {field: flow._options[field] for field in CHARGER_KEY_FIELDS} == {field: charger.data["entities"][field] for field in CHARGER_KEY_FIELDS}
    hass.config_entries.flow.async_abort(result["flow_id"])
    await _unload(hass, first)


async def test_a_car_is_given_another_charger_in_its_options(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first = make_entry("one")
    second = make_entry("two", {**MOCK_OPTIONS, "charger_power_entity_id": "sensor.other_charger_power"})
    await async_setup(hass, first)
    await async_setup(hass, second)
    mine, other = first.data[CONF_DEFAULT_CHARGER], second.data[CONF_DEFAULT_CHARGER]

    async def choose(charger_id: str) -> None:
        result = await _car_charger_menu(hass, first.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"chosen_charger": charger_id})
        assert result["step_id"] == "charger_specs"  # no sensor page
        assert (await _finish(hass, result))["type"] is FlowResultType.CREATE_ENTRY

    await choose(other)
    assert first.options["charger_power_entity_id"] == "sensor.other_charger_power"
    assert first.data[CONF_CHARGERS] == [other] and first.data[CONF_DEFAULT_CHARGER] == other
    assert len(charger_entries(hass)) == 2  # the former charger stays, nothing new is made

    # also a car whose charger was removed (its sensors alone would not link it again)
    await hass.config_entries.async_remove(other)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert first.data[CONF_CHARGERS] == []
    await choose(mine)
    assert first.data[CONF_CHARGERS] == [mine] and first.data[CONF_DEFAULT_CHARGER] == mine

    await _unload(hass, first, second)


@pytest.mark.parametrize(
    ("car", "limit", "expected"),
    [(16.0, None, 16.0), (16.0, 10.0, 10.0), (10.0, 16.0, 10.0), (16.0, "", 16.0), (16.0, 0, 16.0), (16.0, "unknown", 16.0)],
)
def test_the_lowest_of_the_car_and_its_charger_counts(car, limit, expected) -> None:
    config = build_config({**MOCK_OPTIONS, "charging_max_amp": car, "charger_limit_max_amp": limit})
    assert config["charger"]["charging_max_amp"] == expected


def test_a_charger_without_limits_leaves_the_config_as_it_was() -> None:
    one_phase = {**MOCK_OPTIONS, "charging_phases": 1.0}
    assert build_config(one_phase)["charger"]["charging_phases"] == 1.0
    assert build_config({**one_phase, "charger_limit_phases": 3.0})["charger"]["charging_phases"] == 1.0
    assert build_config({**MOCK_OPTIONS, "charger_limit_phases": 1.0})["charger"]["charging_phases"] == 1.0


async def test_the_chargers_limits_are_copied_to_its_cars_and_removed_with_it(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)
    own = car.options.get("charging_max_amp")
    assert "charger_limit_max_amp" not in car.options  # nothing is written until the user sets a limit

    result = await _charger_page(hass, charger.entry_id, "charger_unit_specs")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), "charger_limit_max_amp": 10})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY and charger.options == {}
    assert car.options["charger_limit_max_amp"] == 10.0 and car.options.get("charging_max_amp") == own
    assert car.runtime_data.config["charger"]["charging_max_amp"] == 10.0

    await hass.config_entries.async_remove(charger.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "charger_limit_max_amp" not in car.options

    await _unload(hass, car)


async def test_a_limit_does_not_take_away_a_cars_optional_sensor(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first = make_entry("one")
    second = make_entry("two", {**MOCK_OPTIONS, "enabled_entity_id": "switch.charger_enabled"})
    hass.states.async_set("switch.charger_enabled", "on")
    await async_setup(hass, first)
    await async_setup(hass, second)
    (charger,) = charger_entries(hass)
    assert not charger.data["entities"]["enabled_entity_id"]  # taken from the first car

    async_set_charger(hass, charger, charger.data["entities"], {"charging_max_amp": 10.0})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert second.options["enabled_entity_id"] == "switch.charger_enabled"
    assert first.options["charger_limit_max_amp"] == second.options["charger_limit_max_amp"] == 10.0

    # an emptied limit is removed from the cars
    async_set_charger(hass, charger, charger.data["entities"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "charger_limit_max_amp" not in first.options and "charger_limit_max_amp" not in second.options

    await _unload(hass, first, second)


async def test_new_sensors_of_another_device_keep_the_chargers_place_in_its_circuit(hass: HomeAssistant) -> None:
    old = register_charger(hass, "sensor.charger_power", "Old charger")
    other = register_charger(hass, "sensor.other_charger_power", "Other charger")
    new = register_charger(hass, "sensor.new_charger_power", "New charger")
    set_source_states(hass)
    site = make_site_entry(circuits=[[old, other]])
    await async_setup(hass, site)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)

    async_set_charger(hass, charger, {**charger.data["entities"], "charger_power_entity_id": "sensor.new_charger_power"}, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert site.options["circuits"] == [[other, new]]

    await _unload(hass, car)
    await hass.config_entries.async_unload(site.entry_id)
    await hass.async_block_till_done()


async def test_choose_charger_of_a_car_without_one_of_its_sensors_and_of_a_removed_one(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first = make_entry("one")
    second = make_entry("two", {**MOCK_OPTIONS, "charger_power_entity_id": "sensor.other_charger_power"})
    await async_setup(hass, first)
    await async_setup(hass, second)
    mine, _ = first.data[CONF_DEFAULT_CHARGER], second.data[CONF_DEFAULT_CHARGER]
    await hass.config_entries.async_remove(mine)
    await hass.async_block_till_done(wait_background_tasks=True)

    result = await _car_charger_menu(hass, first.entry_id)
    # its charger is gone: Submit keeps what the car has, it never moves to another car's charger
    assert form_defaults(result)["chosen_charger"] == "keep"
    options = dict(first.options)
    kept = await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    assert kept["step_id"] == "charger"
    assert (await _finish(hass, kept))["type"] is FlowResultType.CREATE_ENTRY
    assert first.options["charger_power_entity_id"] == options["charger_power_entity_id"] and first.data[CONF_CHARGERS] == []
    result = await _car_charger_menu(hass, first.entry_id)

    third = make_entry("three", {**MOCK_OPTIONS, "charger_power_entity_id": "sensor.third_charger_power"})
    await async_setup(hass, third)
    gone = third.data[CONF_DEFAULT_CHARGER]
    result = await _car_charger_menu(hass, first.entry_id)
    await hass.config_entries.async_remove(gone)
    await hass.async_block_till_done(wait_background_tasks=True)
    # the removed one is no longer a choice: the form again or refused, never a silent "saved"
    try:
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"chosen_charger": gone})
        assert result["type"] is FlowResultType.FORM
    except InvalidData:
        pass

    await _unload(hass, first, second, third)


async def test_the_charger_page_changes_a_setting_for_all_its_cars_and_picks_none_for_them(hass: HomeAssistant) -> None:
    set_source_states(hass)
    first = make_entry("one", {**MOCK_OPTIONS, "close_circuit_on_stop": True, "power_voltage": 240.0})
    second = make_entry("two")
    await async_setup(hass, first)
    await async_setup(hass, second)
    (charger,) = charger_entries(hass)
    options = (dict(first.options), dict(second.options))

    # without a grid connection there is no load balancing page
    result = await hass.config_entries.options.async_init(charger.entry_id)
    assert result["menu_options"] == ["charger_unit", "charger_unit_specs"]
    # pressing Submit changes nothing: the switch and the voltage the cars disagree on stay as each car has them
    result = await _charger_page(hass, charger.entry_id, "charger_unit_specs")
    assert form_defaults(result)["close_circuit_on_stop"] == "keep"
    assert form_defaults(result).get("power_voltage") is None
    await _finish(hass, result)
    assert (dict(first.options), dict(second.options)) == options

    result = await _charger_page(hass, charger.entry_id, "charger_unit_specs")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**form_defaults(result), "charger_in_house_meter": False, "close_circuit_on_stop": "off", "power_voltage": 230}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    for car in (first, second):
        assert car.options["charger_in_house_meter"] is False
        assert car.options["close_circuit_on_stop"] is False
        assert car.options["power_voltage"] == 230.0
    assert charger.options == {}

    await _unload(hass, first, second)


async def test_the_circuit_is_chosen_on_the_chargers_load_balancing_page(hass: HomeAssistant) -> None:
    mine = register_charger(hass, "sensor.charger_power", "My charger")
    other = register_charger(hass, "sensor.other_charger_power", "Other charger")
    set_source_states(hass)
    site = make_site_entry()
    await async_setup(hass, site)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)

    result = await _charger_page(hass, charger.entry_id, "charger_unit_load_balancing")
    assert result["description_placeholders"]["circuit"] == "–"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form_defaults(result), "site_circuit": [other]})
    assert result["errors"] == {"site_circuit": "circuit_own_charger_missing"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**form_defaults(result), "site_circuit": [mine, other], "site_phase_order": "L2-L3-L1"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert site.options["circuits"] == [[mine, other]]
    assert car.options["site_phase_order"] == "L2-L3-L1" and "site_circuit" not in car.options

    # the linked car's own load balancing page only has its priority
    result = await _car_charger_menu(hass, car.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    assert [str(key) for key in result["data_schema"].schema] == ["charging_phases", "charging_max_amp", "charging_loss"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], form_defaults(result))
    assert result["step_id"] == "load_balancing"
    assert [str(key) for key in result["data_schema"].schema] == ["site_priority"]
    await _finish(hass, result)
    assert site.options["circuits"] == [[mine, other]]  # the car's page leaves the circuit alone

    await _unload(hass, car)
    await hass.config_entries.async_unload(site.entry_id)
    await hass.async_block_till_done()


async def test_a_new_charger_is_added_as_an_entry_of_its_own_and_then_chosen_by_a_car(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    (first,) = charger_entries(hass)
    # a car only chooses among chargers
    result = await _car_charger_menu(hass, car.entry_id)
    assert [option["value"] for option in result["data_schema"].schema["chosen_charger"].config["options"]] == [first.entry_id]
    hass.config_entries.options.async_abort(result["flow_id"])

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "new_charger"})
    sensors = {field: value for field, value in first.data["entities"].items() if value}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], sensors)
    assert result["errors"] == {"base": "charger_exists"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**sensors, "charger_power_entity_id": "sensor.new_charger_power"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    second = next(entry for entry in charger_entries(hass) if entry.entry_id != first.entry_id)
    assert second.data["number"] == 2 and second.options == {} and car.data[CONF_CHARGERS] == [first.entry_id]

    result = await _car_charger_menu(hass, car.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"chosen_charger": second.entry_id})
    await _finish(hass, result)
    assert car.data[CONF_CHARGERS] == [second.entry_id]
    assert car.options["charger_power_entity_id"] == "sensor.new_charger_power"
    assert len(charger_entries(hass)) == 2

    await _unload(hass, car)

async def test_a_moved_circuit_keeps_a_device_in_one_circuit_only(hass: HomeAssistant) -> None:
    old = register_charger(hass, "sensor.charger_power", "Old charger")
    other = register_charger(hass, "sensor.other_charger_power", "Other charger")
    new = register_charger(hass, "sensor.new_charger_power", "New charger")
    extra = register_charger(hass, "sensor.extra_charger_power", "Extra charger")
    set_source_states(hass)
    site = make_site_entry(circuits=[[old, other], [new, extra]])
    await async_setup(hass, site)
    car = make_entry("one")
    await async_setup(hass, car)
    (charger,) = charger_entries(hass)

    async_set_charger(hass, charger, {**charger.data["entities"], "charger_power_entity_id": "sensor.new_charger_power"}, {})
    await hass.async_block_till_done(wait_background_tasks=True)
    # the new device is in another circuit: nothing is changed, a wrong sensor must not break that one up
    assert site.options["circuits"] == [[old, other], [new, extra]]

    await _unload(hass, car)
    await hass.config_entries.async_unload(site.entry_id)
    await hass.async_block_till_done()


async def test_choosing_the_cars_own_charger_again_changes_nothing(hass: HomeAssistant) -> None:
    set_source_states(hass)
    hass.states.async_set("switch.charger_enabled", "on")
    first = make_entry("one")
    second = make_entry("two", {**MOCK_OPTIONS, "enabled_entity_id": "switch.charger_enabled"})
    await async_setup(hass, first)
    await async_setup(hass, second)
    options = dict(second.options)

    result = await _car_charger_menu(hass, second.entry_id)
    result = await _finish(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert second.options["enabled_entity_id"] == options["enabled_entity_id"] == "switch.charger_enabled"

    await _unload(hass, first, second)


async def test_a_charger_without_cars_never_gives_a_car_silent_defaults(hass: HomeAssistant) -> None:
    """Its settings are unknown: the full pages show what the car will get."""
    set_source_states(hass)
    old = make_entry("old", {**MOCK_OPTIONS, "charger_power_entity_id": "sensor.other_charger_power"})
    await async_setup(hass, old)
    empty = old.data[CONF_DEFAULT_CHARGER]
    await async_unload_and_join(hass, old)
    await hass.config_entries.async_remove(old.entry_id)
    car = make_entry("one", {**MOCK_OPTIONS, "power_voltage": 240.0})
    await async_setup(hass, car)

    result = await _car_charger_menu(hass, car.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"chosen_charger": empty})
    assert result["step_id"] == "charger_specs"
    assert {"power_voltage", "close_circuit_on_stop"} <= {str(key) for key in result["data_schema"].schema}
    assert form_defaults(result)["power_voltage"] == 240.0  # the car's own, in sight
    hass.config_entries.options.async_abort(result["flow_id"])

    await _unload(hass, car)
