"""A car that can use several chargers: its default one, and the one whose sensors it has now."""
from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.cable_juice_planner.charger_unit import active_car_id, async_move_car, async_set_active_car, car_automation_issue_id, charger_entries, current_charger_id, sharing_cars
from custom_components.cable_juice_planner.const import CONF_CHARGERS, CONF_CURRENT_CHARGER, CONF_DEFAULT_CHARGER, DOMAIN

from .conftest import CHARGER_STATUS, MOCK_OPTIONS, async_setup, async_unload_and_join, form_defaults, make_entry, set_source_states
from .test_charger_unit import _car_charger_menu, _finish, _publish

OTHER_POWER, OTHER_STATUS, OTHER_KWH = "sensor.other_charger_power", "sensor.other_charger_status", "sensor.other_charger_energy"
OTHER = {"charger_power_entity_id": OTHER_POWER, "status_entity_id": OTHER_STATUS, "kwh_meter_entity_id": OTHER_KWH}


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)


def _other_states(hass: HomeAssistant, status: str, kwh: float = 500.0) -> None:
    hass.states.async_set(OTHER_STATUS, status)
    hass.states.async_set(OTHER_POWER, "0", {"unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set(OTHER_KWH, str(kwh), {"unit_of_measurement": "kWh", "device_class": "energy"})


async def _settle(hass: HomeAssistant) -> None:
    """A move books, writes and sets the car up again: each step starts the next one."""
    for _ in range(5):
        await hass.async_block_till_done(wait_background_tasks=True)


async def _two_chargers(hass: HomeAssistant):
    """A car on charger 1, and charger 2 without a car on it (the car that made it is removed)."""
    set_source_states(hass)
    _other_states(hass, "disconnected")
    car = make_entry("one")
    maker = make_entry("two", {**MOCK_OPTIONS, **OTHER})
    await async_setup(hass, car)
    await async_setup(hass, maker)
    mine, other = car.data[CONF_DEFAULT_CHARGER], maker.data[CONF_DEFAULT_CHARGER]
    await hass.config_entries.async_remove(maker.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return car, mine, other


async def _give(hass: HomeAssistant, car, chargers: list[str], current: str | None = None, **options) -> None:
    """Link the chargers to the car, and set it up again as a changed entry is."""
    data = {**car.data, CONF_CHARGERS: chargers}
    if current:
        data[CONF_CURRENT_CHARGER] = current
    hass.config_entries.async_update_entry(car, data=data, options={**car.options, **options})
    await hass.config_entries.async_reload(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_car_moved_to_its_other_charger_keeps_both_links_when_it_is_set_up_again(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    _other_states(hass, "connected")  # plugged in there: else it goes back to its default one
    await _give(hass, car, [mine, other], current=other, **OTHER)
    await hass.config_entries.async_reload(car.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert car.data[CONF_CHARGERS] == [mine, other]
    assert car.data[CONF_DEFAULT_CHARGER] == mine and current_charger_id(car) == other
    assert car.options["charger_power_entity_id"] == OTHER_POWER and len(charger_entries(hass)) == 2
    assert [entry.entry_id for entry in sharing_cars(hass, other)] == [car.entry_id] and sharing_cars(hass, mine) == []
    assert car.runtime_data.charger_action_sensor == "sensor.cjp_charger_2_charger_action"
    assert car.runtime_data.charger_action_sensors == ["sensor.cjp_charger_1_charger_action", "sensor.cjp_charger_2_charger_action"]

    await async_unload_and_join(hass, car)


async def test_a_charger_without_a_car_on_it_says_stop(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    _publish(hass, car, "charge", 16, 80)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.cjp_charger_1_charger_action").state == "charge"
    state = hass.states.get("sensor.cjp_charger_2_charger_action")
    # never unknown (the blueprint's fail-safe would charge), and no circuit of 0 A on a circuit other chargers are on
    assert state.state == "stop" and state.attributes["phase_1_amps"] == 0 and state.attributes["circuit_phase_1_amps"] == 16
    assert state.attributes["car_active"] is False and "updated" not in state.attributes

    await async_unload_and_join(hass, car)


async def _choose(hass: HomeAssistant, car, default: str, others: list[str] | None = None) -> None:
    result = await _car_charger_menu(hass, car.entry_id)
    answer = {"chosen_charger": default} if others is None else {"chosen_charger": default, "other_chargers": others}
    result = await hass.config_entries.options.async_configure(result["flow_id"], answer)
    assert (await _finish(hass, result))["type"] is FlowResultType.CREATE_ENTRY
    await _settle(hass)


async def test_further_chargers_are_chosen_on_the_cars_charger_page(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    options = dict(car.options)

    await _choose(hass, car, mine, [mine, other])  # the default one ticked too changes nothing
    assert car.data[CONF_CHARGERS] == [mine, other] and car.data[CONF_DEFAULT_CHARGER] == mine and current_charger_id(car) == mine
    assert car.options["charger_power_entity_id"] == options["charger_power_entity_id"]

    # the page shows the choice again; submitting it as it is keeps it
    result = await _car_charger_menu(hass, car.entry_id)
    assert form_defaults(result) == {"chosen_charger": mine, "other_chargers": [other]}
    await _finish(hass, result)
    assert car.data[CONF_CHARGERS] == [mine, other]

    # another default one, the former still usable: the car gets the new default's sensors
    await _choose(hass, car, other, [mine])
    assert car.data[CONF_CHARGERS] == [other, mine] and car.data[CONF_DEFAULT_CHARGER] == other
    assert CONF_CURRENT_CHARGER not in car.data and car.options["charger_power_entity_id"] == OTHER_POWER

    await _choose(hass, car, other, [])  # an emptied list stays empty
    assert car.data[CONF_CHARGERS] == [other]

    await async_unload_and_join(hass, car)


async def test_a_car_away_on_another_charger_is_only_moved_when_that_charger_is_taken_from_it(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    _other_states(hass, "connected")
    await _give(hass, car, [mine, other], current=other, **OTHER)

    await _choose(hass, car, mine, [other])
    assert current_charger_id(car) == other and car.options["charger_power_entity_id"] == OTHER_POWER

    await _choose(hass, car, mine, [])
    assert car.data[CONF_CHARGERS] == [mine] and CONF_CURRENT_CHARGER not in car.data
    assert car.options["charger_power_entity_id"] == MOCK_OPTIONS["charger_power_entity_id"]

    await async_unload_and_join(hass, car)


async def test_a_car_with_only_one_charger_to_choose_gets_the_page_as_before(hass: HomeAssistant) -> None:
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    result = await _car_charger_menu(hass, car.entry_id)
    assert [str(key) for key in result["data_schema"].schema] == ["chosen_charger"]

    await async_unload_and_join(hass, car)


async def test_removing_the_charger_a_car_is_on_brings_it_back_to_its_default_one(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other], current=other, **OTHER)

    await hass.config_entries.async_remove(other)
    await _settle(hass)

    assert car.data[CONF_CHARGERS] == [mine] and car.data[CONF_DEFAULT_CHARGER] == mine and CONF_CURRENT_CHARGER not in car.data
    assert car.options["charger_power_entity_id"] == MOCK_OPTIONS["charger_power_entity_id"]

    await async_unload_and_join(hass, car)


async def test_a_moved_car_counts_the_new_chargers_meter_and_goes_back_when_it_is_unplugged(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    car.runtime_data.async_set_setting("calculate_charging_loss", False)
    _other_states(hass, "connected", 700.0)
    await hass.async_block_till_done()

    await async_move_car(hass, car.entry_id, other)
    await _settle(hass)

    assert current_charger_id(car) == other and car.data[CONF_DEFAULT_CHARGER] == mine
    assert {field: car.options[field] for field in OTHER} == OTHER
    engine = car.runtime_data.engine
    # taken up on the new charger: counted from its meter now, and not as a replaced meter
    assert engine.charger_was_away is False and engine.charger_meter_changed_at_start is False
    assert engine.charger_plugged is True  # what was plugged in there is processed as a plug-in
    assert engine.charger_meter_source["entity_id"] == OTHER_KWH and engine.charger_meter_source["baseline"] == 700.0

    _other_states(hass, "disconnected", 705.0)
    await _settle(hass)

    assert current_charger_id(car) == mine and CONF_CURRENT_CHARGER not in car.data
    assert car.options["kwh_meter_entity_id"] == MOCK_OPTIONS["kwh_meter_entity_id"]
    engine = car.runtime_data.engine
    assert engine.charger_meter_source["entity_id"] == MOCK_OPTIONS["kwh_meter_entity_id"] and engine.charger_meter_changed_at_start is False
    assert engine.charger_plugged is not True

    await async_unload_and_join(hass, car)


async def test_a_plug_in_on_the_other_charger_moves_the_only_car_that_can_use_it(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])

    _other_states(hass, "connected")
    await _settle(hass)

    assert current_charger_id(car) == other and active_car_id(hass, other) == car.entry_id
    assert car.runtime_data.engine.charger_plugged is True
    # the charger it left says stop: nobody is on it
    assert hass.states.get("sensor.cjp_charger_1_charger_action").state == "stop"

    _other_states(hass, "disconnected")
    await _settle(hass)
    assert current_charger_id(car) == mine

    await async_unload_and_join(hass, car)


async def test_a_car_plugged_in_on_one_charger_is_not_taken_to_be_on_the_other_too(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    hass.states.async_set(CHARGER_STATUS, "charging")
    await _settle(hass)

    _other_states(hass, "connected")
    await _settle(hass)

    assert current_charger_id(car) == mine and active_car_id(hass, other) is None
    state = hass.states.get("sensor.cjp_charger_2_charger_action")
    assert state.state == "stop" and state.attributes["phase_1_amps"] == 0 and state.attributes["stop_request"] > 0

    # the user says it is this car after all: moved, and no longer on the former one
    async_set_active_car(hass, hass.config_entries.async_get_entry(other), car.entry_id)
    await _settle(hass)
    assert current_charger_id(car) == other and active_car_id(hass, other) == car.entry_id

    await async_unload_and_join(hass, car)


async def test_a_charger_another_car_uses_too_waits_for_the_choice(hass: HomeAssistant) -> None:
    set_source_states(hass)
    _other_states(hass, "disconnected")
    car = make_entry("one")
    resident = make_entry("two", {**MOCK_OPTIONS, **OTHER})
    await async_setup(hass, car)
    await async_setup(hass, resident)
    mine, other = car.data[CONF_DEFAULT_CHARGER], resident.data[CONF_DEFAULT_CHARGER]
    await _give(hass, car, [mine, other])

    _other_states(hass, "connected")
    await _settle(hass)
    # two cars can be on it: neither is assumed, also not the one whose sensors are the charger's
    assert active_car_id(hass, other) is None and current_charger_id(car) == mine
    assert resident.runtime_data.charger_away() is True and car.runtime_data.charger_away() is False

    async_set_active_car(hass, hass.config_entries.async_get_entry(other), car.entry_id)
    await _settle(hass)
    assert current_charger_id(car) == other and active_car_id(hass, other) == car.entry_id
    assert car.runtime_data.charger_away() is False and resident.runtime_data.charger_away() is True

    _other_states(hass, "disconnected")
    await _settle(hass)
    assert current_charger_id(car) == mine and active_car_id(hass, other) is None

    await async_unload_and_join(hass, car)
    await async_unload_and_join(hass, resident)


async def test_the_chargers_sensors_never_say_nothing_while_a_moved_car_starts(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    seen: list[str] = []

    @callback
    def _record(event) -> None:
        if (new := event.data.get("new_state")) is not None:
            seen.append(new.state)

    unsub = async_track_state_change_event(
        hass, ["sensor.cjp_charger_1_charger_action", "sensor.cjp_charger_2_charger_action"], _record
    )
    _other_states(hass, "connected")
    await _settle(hass)
    _other_states(hass, "disconnected")
    await _settle(hass)
    unsub()

    assert current_charger_id(car) == mine and seen and set(seen) <= {"charge", "stop"}

    await async_unload_and_join(hass, car)

async def test_charger_steps_in_the_automation_of_a_car_with_several_chargers_open_a_repair(hass: HomeAssistant, tmp_path) -> None:
    car, mine, other = await _two_chargers(hass)
    automation = (
        "- id: '1'\n  use_blueprint:\n    path: cable_juice_planner/charger_control.yaml\n    input:\n"
        "      action_sensor: sensor.cjp_one_charger_action\n      start_actions:\n        - action: switch.turn_on\n"
    )
    (tmp_path / "automations.yaml").write_text(automation, encoding="utf-8")
    issue = (DOMAIN, car_automation_issue_id(car.entry_id))

    await _give(hass, car, [mine])
    assert issue not in ir.async_get(hass).issues  # one charger: as before
    await _give(hass, car, [mine, other])
    await _settle(hass)
    assert issue in ir.async_get(hass).issues
    assert ir.async_get(hass).issues[issue].translation_placeholders["sensors"] == (
        "sensor.cjp_charger_1_charger_action, sensor.cjp_charger_2_charger_action"
    )

    # the car's own steps only: nothing to repair
    (tmp_path / "automations.yaml").write_text(automation.replace("start_actions", "car_start_actions"), encoding="utf-8")
    await car.runtime_data._async_check_charger_commands()
    assert issue not in ir.async_get(hass).issues

    await async_unload_and_join(hass, car)

async def test_the_charging_loss_is_not_measured_on_another_charger_than_the_default_one(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    _other_states(hass, "connected")
    await _give(hass, car, [mine, other], current=other, **OTHER)

    car.runtime_data.async_set_setting("calculate_charging_loss", True)
    await _settle(hass)

    assert car.runtime_data.settings["calculate_charging_loss"] is False
    assert car.runtime_data.engine.charging_loss_charger_begin_kwh == 0.0

    await async_unload_and_join(hass, car)