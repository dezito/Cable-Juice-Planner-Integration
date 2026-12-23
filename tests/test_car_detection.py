"""Finding the plugged-in car on a charger several cars use (car_detection.py): only on a plug-in seen from the car."""
from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.cable_juice_planner.charger_unit import active_car_id, charger_entries
from custom_components.cable_juice_planner.const import CONF_ACTIVE_CAR, CONF_ACTIVE_CAR_AUTO, SIGNAL_CHARGER_LINKS

from .conftest import MOCK_OPTIONS, async_setup, async_unload_and_join, make_entry, set_source_states

STATUS = MOCK_OPTIONS["status_entity_id"]
CABLE = {"one": "binary_sensor.cable_one", "two": "binary_sensor.cable_two"}
HOME = {"one": "device_tracker.car_one", "two": "device_tracker.car_two"}
SELECT = "select.cjp_charger_1_active_car"


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)


async def _set(hass: HomeAssistant, entity_id: str, state: str) -> None:
    hass.states.async_set(entity_id, state)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _later(hass: HomeAssistant, freezer, minutes: float) -> None:
    freezer.tick(datetime.timedelta(minutes=minutes))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)


async def _setup(hass: HomeAssistant, status: str = "disconnected", cable_two: str = "off", sensors=("one", "two"), extra: dict | None = None):
    """Two cars on one charger, each with its own cable sensor and location (a car not in `sensors` has no cable sensor)."""
    set_source_states(hass, charger_status=status)
    hass.states.async_set(CABLE["one"], "off")
    hass.states.async_set(CABLE["two"], cable_two)
    cars = []
    for prefix in ("one", "two"):
        hass.states.async_set(HOME[prefix], "home")
        options = {**MOCK_OPTIONS, "charge_cable_entity_id": CABLE[prefix] if prefix in sensors else "", "location_entity_id": HOME[prefix], **(extra or {}).get(prefix, {})}
        cars.append(make_entry(prefix, options))
        await async_setup(hass, cars[-1])
    (charger,) = charger_entries(hass)
    return charger, cars


async def _unload(hass: HomeAssistant, cars) -> None:
    for car in cars:
        await async_unload_and_join(hass, car)


@pytest.mark.parametrize("car_first", [False, True], ids=["the charger reports first", "the car reports first"])
async def test_the_only_car_that_reports_a_plug_in_is_chosen_without_asking(hass: HomeAssistant, freezer, car_first: bool) -> None:
    charger, cars = await _setup(hass)
    with patch.object(charger.runtime_data, "_notify") as notify:
        events = [(CABLE["two"], "on"), (STATUS, "awaiting_start")]
        for entity_id, state in events if car_first else reversed(events):
            await _set(hass, entity_id, state)
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
        assert charger.data[CONF_ACTIVE_CAR_AUTO] is True
        assert hass.states.get(SELECT).state == "Cable Juice Planner (two)"
        await _later(hass, freezer, 6)
        assert notify.call_count == 0

    # unplugged: forgotten, as a choice of the user's
    await _set(hass, STATUS, "disconnected")
    assert CONF_ACTIVE_CAR not in charger.data and CONF_ACTIVE_CAR_AUTO not in charger.data

    await _unload(hass, cars)


async def test_charging_is_stopped_at_once_and_the_user_is_asked_when_no_car_reports(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    with patch.object(unit, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        assert unit.stop_requests == 1 and notify.call_count == 0
        # how often the cars report is not known: the user is asked after 15 minutes
        await _later(hass, freezer, 14)
        assert notify.call_count == 0
        await _later(hass, freezer, 2)
        assert notify.call_count == 1
        # a car that reports late, within the window, is still found
        await _set(hass, CABLE["one"], "on")
        assert active_car_id(hass, charger.entry_id) == cars[0].entry_id

    await _unload(hass, cars)


async def test_no_question_is_sent_for_a_plug_in_that_ended_before_it(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    with patch.object(charger.runtime_data, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        await _set(hass, STATUS, "disconnected")
        await _later(hass, freezer, 6)
        assert notify.call_count == 0

    await _unload(hass, cars)


@pytest.mark.parametrize("case", ["away from home", "cable unavailable in between", "plugged since before the unplug", "too late"])
async def test_what_is_no_plug_in_of_the_car_chooses_nothing(hass: HomeAssistant, freezer, case: str) -> None:
    charger, cars = await _setup(hass, status="awaiting_start" if case == "plugged since before the unplug" else "disconnected")
    if case == "plugged since before the unplug":
        await _set(hass, CABLE["two"], "on")
        await _set(hass, STATUS, "disconnected")
    if case == "away from home":
        await _set(hass, HOME["two"], "not_home")
    if case == "cable unavailable in between":
        await _set(hass, CABLE["two"], "on")  # plugged in somewhere, long before
        await _later(hass, freezer, 60)
        await _set(hass, CABLE["two"], "unavailable")

    await _set(hass, STATUS, "awaiting_start")
    if case == "too late":
        await _later(hass, freezer, 26)  # more than the 15 minutes the user is not asked and the 10 after them
    if case != "plugged since before the unplug":
        await _set(hass, CABLE["two"], "on")

    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


async def test_without_a_plug_in_seen_nothing_is_chosen(hass: HomeAssistant) -> None:
    """As after a restart with something plugged in."""
    charger, cars = await _setup(hass, status="awaiting_start")
    await _set(hass, CABLE["two"], "on")
    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


async def test_a_car_without_a_cable_sensor_is_never_found_by_ruling_out_the_others(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass, sensors=("one",))
    await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


async def test_a_second_car_reporting_drops_the_found_car_and_chooses_neither(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    with patch.object(unit, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        await _set(hass, CABLE["one"], "on")
        assert active_car_id(hass, charger.entry_id) == cars[0].entry_id
        await _set(hass, CABLE["two"], "on")
        assert active_car_id(hass, charger.entry_id) is None
        assert notify.call_count == 1  # at once: waiting can no longer help
        # one of the two leaving does not make the other certain
        await _set(hass, CABLE["one"], "off")
        await _set(hass, HOME["two"], "not_home")
        await _set(hass, HOME["two"], "home")
        assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


async def test_two_cars_reporting_before_the_charger_choose_neither_also_when_one_leaves(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, CABLE["one"], "on")
    await _set(hass, CABLE["two"], "on")
    await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) is None

    await _set(hass, CABLE["one"], "off")
    await _set(hass, HOME["two"], "not_home")
    await _set(hass, HOME["two"], "home")
    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


@pytest.mark.parametrize("location", ["", "unavailable"], ids=["has none", "unavailable"])
async def test_a_car_whose_location_cannot_be_told_is_not_found_but_keeps_the_other_from_being_found(hass: HomeAssistant, location: str) -> None:
    charger, cars = await _setup(hass)
    if location:
        await _set(hass, HOME["two"], location)
    else:
        hass.config_entries.async_update_entry(cars[1], options={**cars[1].options, "location_entity_id": ""})
        await hass.async_block_till_done(wait_background_tasks=True)
    await _set(hass, CABLE["two"], "on")
    await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) is None
    await _set(hass, CABLE["one"], "on")
    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


@pytest.mark.parametrize(("minutes", "found"), [(1, True), (6, False)], ids=["a short gap", "a long gap"])
async def test_a_cable_back_from_unavailable_is_a_plug_in_only_after_a_short_gap(hass: HomeAssistant, freezer, minutes: int, found: bool) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "unavailable")
    await _set(hass, CABLE["two"], "unknown")  # still nothing: the gap counts from its start
    await _later(hass, freezer, minutes)
    await _set(hass, CABLE["two"], "on")
    assert active_car_id(hass, charger.entry_id) == (cars[1].entry_id if found else None)

    await _unload(hass, cars)


async def test_a_cable_that_was_in_before_a_short_gap_is_no_plug_in(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, CABLE["two"], "on")  # plugged in somewhere, long before
    await _later(hass, freezer, 60)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "unavailable")
    await _set(hass, CABLE["two"], "on")
    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


async def test_a_car_that_has_just_come_home_with_an_old_position_is_waited_for_and_found(hass: HomeAssistant, freezer) -> None:
    """The virtual car is on another charger. The other one still says where it was when it is plugged in, and its integration
    reloads before it says home and plugged in: the user is not asked."""
    charger, cars = await _setup(hass, extra={"two": {"charge_cable_entity_id": "", "location_entity_id": ""}})
    unit = charger.runtime_data
    await _set(hass, HOME["one"], "Workshop")
    await _later(hass, freezer, 4)
    with patch.object(unit, "_notify") as notify, patch.object(
        unit, "_plugged_elsewhere", side_effect=lambda car_id, found=False: car_id == cars[1].entry_id
    ):
        await _set(hass, STATUS, "awaiting_start")
        assert unit.stop_requests == 1 and notify.call_count == 0 and unit.finds_car(cars[0].entry_id)
        await _later(hass, freezer, 2)
        for entity_id in (CABLE["one"], HOME["one"]):
            await _set(hass, entity_id, "unavailable")
        await _set(hass, CABLE["one"], "on")
        await _set(hass, HOME["one"], "home")
        assert active_car_id(hass, charger.entry_id) == cars[0].entry_id
        await _later(hass, freezer, 5)
        assert notify.call_count == 0

    await _unload(hass, cars)


async def test_a_car_whose_cable_reports_before_the_charger_and_its_position_after_is_not_asked_about(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    for prefix in ("one", "two"):
        await _set(hass, HOME[prefix], "not_home")
    with patch.object(charger.runtime_data, "_notify") as notify:
        await _set(hass, CABLE["one"], "on")
        await _set(hass, STATUS, "awaiting_start")
        assert notify.call_count == 0
        await _later(hass, freezer, 1)
        await _set(hass, HOME["one"], "home")
        assert active_car_id(hass, charger.entry_id) == cars[0].entry_id and notify.call_count == 0

    await _unload(hass, cars)


async def test_a_car_that_says_home_during_the_wait_gets_the_time_of_a_car_at_home(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    for prefix in ("one", "two"):
        await _set(hass, HOME[prefix], "not_home")
    with patch.object(charger.runtime_data, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 1)
        await _set(hass, HOME["one"], "home")
        await _later(hass, freezer, 3)
        assert notify.call_count == 0  # its pace is not known: 15 minutes from the plug-in
        await _later(hass, freezer, 12)
        assert notify.call_count == 1

    await _unload(hass, cars)


async def test_two_cars_that_come_back_plugged_in_after_a_short_gap_choose_neither(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    for prefix in ("one", "two"):
        await _set(hass, CABLE[prefix], "unavailable")
    for prefix in ("one", "two"):
        await _set(hass, CABLE[prefix], "on")
    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


async def test_a_found_car_whose_cable_is_out_after_a_short_gap_is_dropped(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["one"], "on")
    await _set(hass, CABLE["one"], "unavailable")
    await _set(hass, CABLE["one"], "off")
    assert active_car_id(hass, charger.entry_id) == cars[0].entry_id
    await _later(hass, freezer, 3)
    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


@pytest.mark.parametrize("cable", ["off", "on"])
async def test_the_user_is_asked_when_no_car_comes_home(hass: HomeAssistant, freezer, cable: str) -> None:
    """After 3 minutes; at once when the cars that are away say that they are plugged in there."""
    charger, cars = await _setup(hass)
    for prefix in ("one", "two"):
        await _set(hass, CABLE[prefix], cable)
        await _set(hass, HOME[prefix], "not_home")
    await _later(hass, freezer, 40)
    with patch.object(charger.runtime_data, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        assert notify.call_count == (cable == "on")
        await _later(hass, freezer, 4)
        assert notify.call_count == 1

    await _unload(hass, cars)


async def test_a_car_is_chosen_only_while_the_charger_surely_shows_a_plug_in(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, STATUS, "unavailable")
    await _set(hass, CABLE["two"], "on")
    assert active_car_id(hass, charger.entry_id) is None

    await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    assert cars[1].runtime_data.engine.charger_plugged is True

    await _unload(hass, cars)


async def test_a_found_car_dropped_while_the_charger_says_nothing_is_asked_about_when_it_does(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    with patch.object(unit, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        await _set(hass, CABLE["one"], "on")
        await _set(hass, STATUS, "unavailable")
        await _set(hass, CABLE["one"], "off")
        await _later(hass, freezer, 3)
        assert active_car_id(hass, charger.entry_id) is None and notify.call_count == 0

        await _set(hass, STATUS, "awaiting_start")
        # (the first request was at the plug-in, before the car was found)
        assert unit.stop_requests == 2 and notify.call_count == 1

    await _unload(hass, cars)


async def test_a_car_still_starting_is_chosen_only_once_it_has_started(hass: HomeAssistant) -> None:
    """Chosen before, it would have no decision to publish: the charger's cars would all go unknown (fail-safe)."""
    charger, cars = await _setup(hass)
    cars[1].runtime_data.started = False
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    assert active_car_id(hass, charger.entry_id) is None
    assert hass.states.get("sensor.cjp_two_charger_action").state == "stop"

    cars[1].runtime_data.started = True
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)  # as the car does when it has started
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id

    await _unload(hass, cars)


async def test_an_unplug_the_chosen_car_cannot_see_while_starting_forgets_it(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    cars[1].runtime_data.started = False  # e.g. reloading

    await _set(hass, STATUS, "disconnected")
    assert CONF_ACTIVE_CAR not in charger.data

    cars[1].runtime_data.started = True
    await _unload(hass, cars)


async def test_unloading_the_charger_leaves_no_timer_or_listener(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    unit = charger.runtime_data
    with patch.object(unit, "_notify") as notify:
        await _set(hass, STATUS, "awaiting_start")
        assert await hass.config_entries.async_unload(charger.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        await _set(hass, CABLE["one"], "on")
        await _later(hass, freezer, 6)
        assert notify.call_count == 0 and CONF_ACTIVE_CAR not in charger.data

    await _unload(hass, cars)


async def test_a_found_car_that_shows_its_cable_out_while_the_charger_is_plugged_in_is_dropped(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["one"], "on")

    await _set(hass, CABLE["one"], "off")
    assert active_car_id(hass, charger.entry_id) == cars[0].entry_id  # the charger may just be slow to report an unplug
    await _later(hass, freezer, 3)
    assert active_car_id(hass, charger.entry_id) is None

    await _unload(hass, cars)


@pytest.mark.parametrize("option", ["Cable Juice Planner (one)", "none"])
async def test_the_users_choice_stands_until_the_unplug(hass: HomeAssistant, freezer, option: str) -> None:
    charger, cars = await _setup(hass)
    await _set(hass, STATUS, "awaiting_start")
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": option}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)

    await _set(hass, CABLE["two"], "on")
    assert hass.states.get(SELECT).state == option
    assert CONF_ACTIVE_CAR_AUTO not in charger.data

    # and the next plug-in is found again
    await _set(hass, CABLE["two"], "off")
    await _set(hass, STATUS, "disconnected")
    await _later(hass, freezer, 3)  # an unplug of less than two minutes is the same plug-in
    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id

    await _unload(hass, cars)


async def test_a_cable_sensor_chosen_later_is_followed(hass: HomeAssistant) -> None:
    charger, cars = await _setup(hass, sensors=("one",))
    hass.config_entries.async_update_entry(cars[1], options={**cars[1].options, "charge_cable_entity_id": CABLE["two"]})
    await hass.async_block_till_done(wait_background_tasks=True)

    await _set(hass, STATUS, "awaiting_start")
    await _set(hass, CABLE["two"], "on")
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id

    await _unload(hass, cars)
