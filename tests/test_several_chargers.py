"""A car that can use several chargers: its default one, and the one whose sensors it has now."""
from __future__ import annotations

import asyncio
import datetime
import sys

import pytest
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.cable_juice_planner.charger_unit import active_car_id, async_move_car, async_set_active_car, car_automation_issue_id, charger_entries, current_charger_id, links, sharing_cars
from custom_components.cable_juice_planner.const import (
    CONF_CHARGER_SETTINGS,
    CONF_CHARGERS,
    CONF_CURRENT_CHARGER,
    CONF_DEFAULT_CHARGER,
    CONF_NO_CAR,
    DOMAIN,
    SIGNAL_CHARGER_LINKS,
    default_options,
)

from .conftest import CHARGER_STATUS, MOCK_OPTIONS, async_setup, async_unload_and_join, form_defaults, make_entry, set_source_states
from .test_charger_unit import _car_charger_menu, _charger_page, _finish, _publish

OTHER_POWER, OTHER_STATUS, OTHER_KWH = "sensor.other_charger_power", "sensor.other_charger_status", "sensor.other_charger_energy"
OTHER = {"charger_power_entity_id": OTHER_POWER, "status_entity_id": OTHER_STATUS, "kwh_meter_entity_id": OTHER_KWH}


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)


@pytest.fixture(autouse=True)
def no_live_triggers(monkeypatch) -> None:
    """The cars' own triggers (every 5th minute, hour_end at minute 59) run on the real clock. The tests move cars and write
    their links step by step: a job that starts in the middle of a step makes the test fail only when it runs across such a minute."""
    monkeypatch.setattr("custom_components.cable_juice_planner.coordinator.events.async_track_time_change", lambda *args, **kwargs: (lambda: None))


def _other_states(hass: HomeAssistant, status: str, kwh: float = 500.0) -> None:
    hass.states.async_set(OTHER_STATUS, status)
    hass.states.async_set(OTHER_POWER, "0", {"unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set(OTHER_KWH, str(kwh), {"unit_of_measurement": "kWh", "device_class": "energy"})


async def _settle(hass: HomeAssistant) -> None:
    """A move books, writes and sets the car up again: each step starts the next one."""
    for _ in range(5):
        await hass.async_block_till_done(wait_background_tasks=True)


def _watch_the_car(monkeypatch, hass: HomeAssistant, car, names: dict[str, str]) -> list[str]:
    """Every write to the car's entry and every move of it, in order, for the message of an assertion.

    The two tests that choose a car's chargers failed on a slow machine only, with the car on the other charger: this shows
    which of the car's writers (the options flow, the move, the set-up after it) came last and with what."""
    trail: list[str] = []
    real_update, real_move = hass.config_entries.async_update_entry, links.async_move_car

    def update(entry, **changes):
        if entry is car:
            data, options = changes.get("data", entry.data), changes.get("options", entry.options)
            callers = "<".join(sys._getframe(depth).f_code.co_name for depth in range(1, 5))
            trail.append(
                f"write ({car.state.name}) chargers={[names.get(item, item) for item in data.get(CONF_CHARGERS) or []]} "
                f"default={names.get(data.get(CONF_DEFAULT_CHARGER))} current={names.get(data.get(CONF_CURRENT_CHARGER))} "
                f"power={options.get('charger_power_entity_id')} by {callers}"
            )
        return real_update(entry, **changes)

    async def move(hass_, car_id, charger_id):
        trail.append(f"move to {names.get(charger_id, charger_id)} starts")
        try:
            return await real_move(hass_, car_id, charger_id)
        finally:
            trail.append(f"move to {names.get(charger_id, charger_id)} ends")

    monkeypatch.setattr(hass.config_entries, "async_update_entry", update)
    monkeypatch.setattr(links, "async_move_car", move)
    return trail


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


async def test_a_move_that_waits_while_its_car_is_reloaded_ends_without_an_error(hass: HomeAssistant) -> None:
    """Its job waits for the one that runs, and the unload closes the worker meanwhile. The car's next start places it."""
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    former = car.runtime_data
    await former._job_lock.acquire()  # a job that runs
    move = hass.async_create_task(async_move_car(hass, car.entry_id, other))
    hass.loop.call_later(0.2, former._job_lock.release)
    assert await hass.config_entries.async_reload(car.entry_id)
    await move
    assert not former.leaving_charger and car.runtime_data is not former
    await hass.async_block_till_done(wait_background_tasks=True)
    assert current_charger_id(car) == mine and car.runtime_data.started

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


async def test_a_charger_without_a_car_follows_the_circuit_of_a_car_on_another_charger_it_cannot_use(hass: HomeAssistant, monkeypatch) -> None:
    """Its circuit values are those of a car elsewhere on the circuit: the master of the circuit must not keep the old ones."""
    from custom_components.cable_juice_planner.const import CONF_CIRCUITS
    from .conftest import make_site_entry

    others = set(OTHER.values())
    for part in ("links", "state"):
        monkeypatch.setattr(
            f"custom_components.cable_juice_planner.charger_unit.{part}.charger_devices",
            lambda _hass, ids: {"device_2"} if others & set(ids) else {"device_1"},
        )
    make_site_entry(**{CONF_CIRCUITS: [["device_1", "device_2"]]}).add_to_hass(hass)
    car, mine, other = await _two_chargers(hass)
    assert [entry.entry_id for entry in sharing_cars(hass, other)] == [] and car.data[CONF_CHARGERS] == [mine]
    _publish(hass, car, "charge", 16, 80, circuit_phase_1_amps=24)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.cjp_charger_2_charger_action").attributes["circuit_phase_1_amps"] == 24

    _publish(hass, car, "charge", 16, 80, circuit_phase_1_amps=10)
    await hass.async_block_till_done()
    state = hass.states.get("sensor.cjp_charger_2_charger_action")
    assert state.state == "stop" and state.attributes["circuit_phase_1_amps"] == 10 and "updated" not in state.attributes

    await async_unload_and_join(hass, car)


async def test_a_charger_without_a_car_shows_nothing_while_a_car_of_its_circuit_has_not_started(hass: HomeAssistant, monkeypatch) -> None:
    """At a start the circuit's sum is not known: 0 A would cut the charge of the car that is on the circuit."""
    from custom_components.cable_juice_planner.const import CONF_CIRCUITS
    from .conftest import make_site_entry

    others = set(OTHER.values())
    for part in ("links", "state"):
        monkeypatch.setattr(
            f"custom_components.cable_juice_planner.charger_unit.{part}.charger_devices",
            lambda _hass, ids: {"device_2"} if others & set(ids) else {"device_1"},
        )
    make_site_entry(**{CONF_CIRCUITS: [["device_1", "device_2"]]}).add_to_hass(hass)
    car, mine, other = await _two_chargers(hass)
    car.runtime_data.started = False
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.cjp_charger_2_charger_action").state == "unknown"

    # a car that can never start does not hold it back for ever: the blueprint's fail-safe would charge the charger then
    car.mock_state(hass, ConfigEntryState.SETUP_RETRY)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()
    state = hass.states.get("sensor.cjp_charger_2_charger_action")
    assert state.state == "stop" and state.attributes["circuit_phase_1_amps"] == 0 and "updated" not in state.attributes
    car.mock_state(hass, ConfigEntryState.LOADED)

    car.runtime_data.started = True
    _publish(hass, car, "charge", 16, 80, circuit_phase_1_amps=24)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.cjp_charger_2_charger_action").attributes["circuit_phase_1_amps"] == 24

    await async_unload_and_join(hass, car)


async def test_the_circuit_of_a_charger_without_a_car_is_not_left_open_where_it_is_shared_or_closed_on_stop(hass: HomeAssistant, monkeypatch) -> None:
    """The charger's maximum opens the circuit of a charger of its own only."""
    from custom_components.cable_juice_planner.charger_unit import _empty_charger_circuit
    from custom_components.cable_juice_planner.const import CONF_CHARGER_LIMITS, CONF_CIRCUITS
    from .conftest import make_site_entry

    car, _mine, other = await _two_chargers(hass)
    charger = hass.config_entries.async_get_entry(other)
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_LIMITS: {"charging_max_amp": 10}})
    assert _empty_charger_circuit(hass, other, []) == {f"circuit_phase_{phase}_amps": 10 for phase in (1, 2, 3)}  # a charger of its own

    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_SETTINGS: {"close_circuit_on_stop": True}})
    assert not any(value == 10 for value in _empty_charger_circuit(hass, other, []).values())  # closed on stop: not open

    hass.config_entries.async_update_entry(charger, data={key: value for key, value in charger.data.items() if key != CONF_CHARGER_SETTINGS})
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.state.charger_devices", lambda _hass, ids: set())
    site = make_site_entry(**{CONF_CIRCUITS: [["device_1", "device_2"]]})
    site.add_to_hass(hass)
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.state.circuit_of", lambda _circuits, _own: ["device_1", "device_2"])
    assert _empty_charger_circuit(hass, other, []) == {f"circuit_phase_{phase}_amps": 0 for phase in (1, 2, 3)}  # shared, no car on it: 0

    await async_unload_and_join(hass, car)


async def _choose(hass: HomeAssistant, car, default: str, others: list[str] | None = None) -> None:
    result = await _car_charger_menu(hass, car.entry_id)
    answer = {"chosen_charger": default} if others is None else {"chosen_charger": default, "other_chargers": others}
    result = await hass.config_entries.options.async_configure(result["flow_id"], answer)
    assert (await _finish(hass, result))["type"] is FlowResultType.CREATE_ENTRY
    await _settle(hass)


async def test_further_chargers_are_chosen_on_the_cars_charger_page(hass: HomeAssistant, monkeypatch) -> None:
    car, mine, other = await _two_chargers(hass)
    trail = _watch_the_car(monkeypatch, hass, car, {mine: "mine", other: "other"})
    options = dict(car.options)

    await _choose(hass, car, mine, [mine, other])  # the default one ticked too changes nothing
    assert car.data[CONF_CHARGERS] == [mine, other] and car.data[CONF_DEFAULT_CHARGER] == mine and current_charger_id(car) == mine, "\n".join(trail)
    assert car.options["charger_power_entity_id"] == options["charger_power_entity_id"], "\n".join(trail)

    # the page shows the choice again; submitting it as it is keeps it
    result = await _car_charger_menu(hass, car.entry_id)
    assert form_defaults(result) == {"chosen_charger": mine, "other_chargers": [other]}
    await _finish(hass, result)
    assert car.data[CONF_CHARGERS] == [mine, other], "\n".join(trail)

    # another default one, the former still usable: the car gets the new default's sensors
    await _choose(hass, car, other, [mine])
    assert car.data[CONF_CHARGERS] == [other, mine] and car.data[CONF_DEFAULT_CHARGER] == other, "\n".join(trail)
    assert CONF_CURRENT_CHARGER not in car.data and car.options["charger_power_entity_id"] == OTHER_POWER, "\n".join(trail)

    await _choose(hass, car, other, [])  # an emptied list stays empty
    assert car.data[CONF_CHARGERS] == [other], "\n".join(trail)

    await async_unload_and_join(hass, car)


async def test_a_car_away_on_another_charger_is_only_moved_when_that_charger_is_taken_from_it(hass: HomeAssistant, monkeypatch) -> None:
    car, mine, other = await _two_chargers(hass)
    _other_states(hass, "connected")
    await _give(hass, car, [mine, other], current=other, **OTHER)
    trail = _watch_the_car(monkeypatch, hass, car, {mine: "mine", other: "other"})

    await _choose(hass, car, mine, [other])
    assert current_charger_id(car) == other and car.options["charger_power_entity_id"] == OTHER_POWER, "\n".join(trail)

    await _choose(hass, car, mine, [])
    # the writes in the message: the move to the default charger and the options flow both write the car's links
    state = f"{dict(car.data)}\n" + "\n".join(trail)
    assert car.data[CONF_CHARGERS] == [mine] and CONF_CURRENT_CHARGER not in car.data, state
    assert car.options["charger_power_entity_id"] == MOCK_OPTIONS["charger_power_entity_id"], state

    await async_unload_and_join(hass, car)


async def test_a_move_that_is_done_at_once_is_not_overwritten_by_the_options_the_flow_returns(hass: HomeAssistant, monkeypatch) -> None:
    """Home Assistant saves the options a flow returns after the step, so a move the step starts must not run before that.

    The move starts as the step sets the car's chargers. One that finishes without waiting (the job it books with is done
    at once, as it was on a slow machine) writes the new charger's sensors; the flow's older options, with the former
    charger's, were then saved over them and the set-up after that linked the car to the former charger again."""
    car, mine, other = await _two_chargers(hass)
    _other_states(hass, "connected")
    await _give(hass, car, [mine, other], current=other, **OTHER)
    trail = _watch_the_car(monkeypatch, hass, car, {mine: "mine", other: "other"})

    coordinator = car.runtime_data
    real_job = coordinator.async_run_job

    booked: list[str] = []

    async def at_once(job, *args, **kwargs):
        if job != "recalculate":
            return await real_job(job, *args, **kwargs)
        booked.append(job)
        coordinator.engine.charger_was_away = True  # what booking the former charger's charging leaves

    monkeypatch.setattr(coordinator, "async_run_job", at_once)
    await _choose(hass, car, mine, [])

    assert booked, "the move did not book with the stubbed job: the test no longer covers a move that is done at once"
    state = f"{dict(car.data)}\n" + "\n".join(trail)
    assert car.data[CONF_CHARGERS] == [mine] and car.data[CONF_DEFAULT_CHARGER] == mine and current_charger_id(car) == mine, state
    assert car.options["charger_power_entity_id"] == MOCK_OPTIONS["charger_power_entity_id"], state

    await async_unload_and_join(hass, car)


async def test_a_car_moved_by_a_flow_that_also_changes_another_setting_ends_on_the_chosen_charger(hass: HomeAssistant, monkeypatch) -> None:
    """The flow's options then differ from the entry's: saving them sets the car up again while the move it started is
    still to run, so the move meets a car that is being set up again."""
    car, mine, other = await _two_chargers(hass)
    _other_states(hass, "connected")
    await _give(hass, car, [mine, other], current=other, **OTHER)
    trail = _watch_the_car(monkeypatch, hass, car, {mine: "mine", other: "other"})
    assert car.options["efficiency_on_cable_plug_in"] is True

    result = await _car_charger_menu(hass, car.entry_id)
    hass.config_entries.options._progress[result["flow_id"]]._options["efficiency_on_cable_plug_in"] = False
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"chosen_charger": mine, "other_chargers": []})
    assert (await _finish(hass, result))["type"] is FlowResultType.CREATE_ENTRY
    await _settle(hass)

    state = f"{dict(car.data)}\n" + "\n".join(trail)
    assert car.options["efficiency_on_cable_plug_in"] is False, state
    assert car.data[CONF_CHARGERS] == [mine] and CONF_CURRENT_CHARGER not in car.data, state
    assert car.options["charger_power_entity_id"] == MOCK_OPTIONS["charger_power_entity_id"], state
    await async_unload_and_join(hass, car)


async def test_the_options_flow_keeps_what_the_entry_got_while_it_was_open(hass: HomeAssistant) -> None:
    """The flow's copy of the car's options is older than the entry when it is saved: the charger's values the user did not
    change are the entry's, so a car that was moved or got new charger settings in the meantime is not put back."""
    car, mine, other = await _two_chargers(hass)
    voltage = car.options["power_voltage"]
    result = await _car_charger_menu(hass, car.entry_id)  # the copy: the car's charger settings as they are now
    car.runtime_data.ignore_next_update = True
    hass.config_entries.async_update_entry(car, options={**car.options, "power_voltage": voltage + 10})  # written while it is open

    result = await hass.config_entries.options.async_configure(result["flow_id"], {"chosen_charger": mine, "other_chargers": []})
    assert (await _finish(hass, result))["type"] is FlowResultType.CREATE_ENTRY
    await _settle(hass)

    assert car.options["power_voltage"] == voltage + 10
    assert car.data[CONF_CHARGERS] == [mine] and current_charger_id(car) == mine
    await async_unload_and_join(hass, car)


async def test_the_options_flow_saves_the_values_of_a_charger_chosen_while_the_entry_changed(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    voltage = car.options["power_voltage"]
    result = await _car_charger_menu(hass, car.entry_id)
    car.runtime_data.ignore_next_update = True
    hass.config_entries.async_update_entry(car, options={**car.options, "power_voltage": voltage + 10})  # of the former charger

    # the other charger is chosen: what it gives the car is saved, also what equals what the dialog started with
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"chosen_charger": other, "other_chargers": []})
    assert (await _finish(hass, result))["type"] is FlowResultType.CREATE_ENTRY
    await _settle(hass)

    assert car.options["power_voltage"] == voltage and car.options["charger_power_entity_id"] == OTHER_POWER
    assert car.data[CONF_DEFAULT_CHARGER] == other
    await async_unload_and_join(hass, car)


async def test_the_options_flow_keeps_the_users_values_and_drops_a_limit_the_entry_lost(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    flow_id = (await _car_charger_menu(hass, car.entry_id))["flow_id"]
    flow = hass.config_entries.options._progress[flow_id]
    live = {**car.options, "power_voltage": 400.0, "site_phase_order": "321", "close_circuit_on_stop": True}
    live.pop("charger_limit_max_amp", None)
    car.runtime_data.ignore_next_update = True
    hass.config_entries.async_update_entry(car, options=live)

    flow._started_with = {**flow._started_with, "charger_limit_max_amp": 16}
    started = flow._started_with
    assert started["site_phase_order"] not in ("231", "321") and started["close_circuit_on_stop"] is not True
    flow._options = {**flow._options, "power_voltage": 235.0, "site_phase_order": "231", "charger_limit_max_amp": 16}
    flow._keep_the_live_values()
    assert flow._options["power_voltage"] == 235.0 and flow._options["site_phase_order"] == "231"  # the user changed them: theirs
    assert flow._options["close_circuit_on_stop"] is True  # not changed: the entry's
    assert "charger_limit_max_amp" not in flow._options  # not in the entry any more, and not changed by the user

    flow._took_charger_values = True
    flow._options["power_voltage"] = flow._started_with["power_voltage"]
    flow._keep_the_live_values()
    assert flow._options["power_voltage"] == flow._started_with["power_voltage"]  # another charger was chosen: kept as chosen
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


async def test_what_was_charged_on_the_other_charger_is_booked_once(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    _other_states(hass, "connected", 700.0)
    await _settle(hass)
    assert current_charger_id(car) == other

    # a session is open on the other charger when the car is unplugged there
    data = {"Price": 2.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 50.0, "manual": True}
    await car.runtime_data.async_run_job("charging_history", data, "manual")
    assert car.runtime_data.engine.current_charging_session["start_charger_meter"] == 700.0
    hass.states.async_set(OTHER_KWH, "705.0", {"unit_of_measurement": "kWh", "device_class": "energy"})
    _other_states(hass, "disconnected", 705.0)
    await _settle(hass)
    await car.runtime_data.async_run_job("recalculate", include_forecast=True)

    assert current_charger_id(car) == mine
    history = car.runtime_data.engine.charging_history_db
    assert sum(entry.get("kWh", 0.0) for entry in history.values()) == pytest.approx(5.0, abs=0.05), history

    await async_unload_and_join(hass, car)


async def test_a_guest_on_the_other_charger_can_be_said_to_be_no_car(hass: HomeAssistant, freezer) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    _other_states(hass, "connected")
    await _settle(hass)
    charger = hass.config_entries.async_get_entry(other)
    assert current_charger_id(car) == other and "none" in hass.states.get("select.cjp_charger_2_active_car").attributes["options"]

    # the guest has charged 2 kWh before the user says so
    data = {"Price": 2.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 50.0, "manual": True}
    await car.runtime_data.async_run_job("charging_history", data, "manual")
    _other_states(hass, "charging", 502.0)
    await _settle(hass)
    persistent_notification.async_dismiss(hass, "cjp_charger_2_choose_car")
    async_set_active_car(hass, charger, None)
    await _settle(hass)
    assert current_charger_id(car) == mine and active_car_id(hass, other) is None and charger.data[CONF_NO_CAR] is True

    def _booked() -> float:
        return sum(entry.get("kWh", 0.0) for entry in car.runtime_data.engine.charging_history_db.values())

    assert _booked() == pytest.approx(2.0, abs=0.05)
    assert "cjp_charger_2_choose_car" not in persistent_notification._async_get_or_create_notifications(hass)  # answered
    _other_states(hass, "charging", 510.0)
    await _settle(hass)
    await car.runtime_data.async_run_job("recalculate", include_forecast=True)
    assert current_charger_id(car) == mine and _booked() == pytest.approx(2.0, abs=0.05)
    assert hass.states.get("sensor.cjp_charger_2_charger_action").state == "stop"

    _other_states(hass, "disconnected")  # the user's word held until here
    await _settle(hass)
    assert CONF_NO_CAR not in charger.data
    freezer.tick(datetime.timedelta(minutes=3))  # an unplug of less than two minutes is the same plug-in
    _other_states(hass, "connected")
    await _settle(hass)
    assert current_charger_id(car) == other

    await async_unload_and_join(hass, car)


async def test_an_unplug_that_was_not_seen_as_it_happened_ends_the_no_car_choice(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    charger = hass.config_entries.async_get_entry(other)
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_NO_CAR: True})  # as after a restart

    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await _settle(hass)
    assert CONF_NO_CAR not in charger.data

    await async_unload_and_join(hass, car)


async def test_a_dialog_opened_before_a_move_does_not_save_the_former_chargers_sensors(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    result = await _car_charger_menu(hass, car.entry_id)

    _other_states(hass, "connected")
    await _settle(hass)
    assert current_charger_id(car) == other
    await _finish(hass, result)
    await _settle(hass)

    assert current_charger_id(car) == other and car.data[CONF_DEFAULT_CHARGER] == mine
    assert {field: car.options[field] for field in OTHER} == OTHER

    await async_unload_and_join(hass, car)


async def test_a_charger_without_settings_of_its_own_gets_the_defaults_not_the_former_chargers(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other], power_voltage=240.0, close_circuit_on_stop=True)
    charger = hass.config_entries.async_get_entry(other)
    hass.config_entries.async_update_entry(charger, data={key: value for key, value in charger.data.items() if key != CONF_CHARGER_SETTINGS})

    _other_states(hass, "connected")
    await _settle(hass)

    assert current_charger_id(car) == other
    for key in ("power_voltage", "close_circuit_on_stop"):
        assert car.options[key] == default_options()[key]
    # and the former one keeps its own for the way back
    former = hass.config_entries.async_get_entry(mine).data[CONF_CHARGER_SETTINGS]
    assert former["power_voltage"] == 240.0 and former["close_circuit_on_stop"] is True

    _other_states(hass, "disconnected")
    await _settle(hass)
    assert current_charger_id(car) == mine and car.options["power_voltage"] == 240.0

    await async_unload_and_join(hass, car)


async def test_a_move_that_fails_leaves_the_car_on_its_charger(hass: HomeAssistant, monkeypatch) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    coordinator = car.runtime_data

    async def _fail(*_args, **_kwargs):
        raise RuntimeError("no job")

    with monkeypatch.context() as patch:
        patch.setattr(coordinator, "async_run_job", _fail)
        with pytest.raises(RuntimeError):
            await async_move_car(hass, car.entry_id, other)

    assert coordinator.leaving_charger is False and coordinator.charger_away() is False
    assert current_charger_id(car) == mine

    await async_unload_and_join(hass, car)


async def test_the_chargers_sensor_keeps_the_decision_while_its_car_is_set_up_again(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    _publish(hass, car, "charge", 16, 80)
    await hass.async_block_till_done()

    await async_unload_and_join(hass, car)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    await hass.async_block_till_done()

    state = hass.states.get("sensor.cjp_charger_1_charger_action")
    assert state.state == "charge" and state.attributes["updated"] == f"{car.title} time"

    await hass.config_entries.async_setup(car.entry_id)
    await _settle(hass)
    _publish(hass, car, "charge", 10, 80)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.cjp_charger_1_charger_action").attributes["phase_1_amps"] == 10

    await hass.config_entries.async_remove(car.entry_id)  # a removed car's decision is not kept
    await _settle(hass)
    assert hass.states.get("sensor.cjp_charger_1_charger_action").state != "charge"


async def test_two_automations_that_command_the_same_charger_open_a_repair(hass: HomeAssistant, tmp_path) -> None:
    set_source_states(hass)
    _other_states(hass, "disconnected")
    car = make_entry("one")
    resident = make_entry("two", {**MOCK_OPTIONS, **OTHER})
    await async_setup(hass, car)
    await async_setup(hass, resident)
    mine, other = car.data[CONF_DEFAULT_CHARGER], resident.data[CONF_DEFAULT_CHARGER]

    def _automation(number: int, sensor: str) -> str:
        return (
            f"- id: '{number}'\n  use_blueprint:\n    path: cable_juice_planner/charger_control.yaml\n    input:\n"
            f"      action_sensor: {sensor}\n      start_actions:\n        - action: switch.turn_on\n"
        )

    own = _automation(1, "sensor.cjp_two_charger_action")
    (tmp_path / "automations.yaml").write_text(own + _automation(2, "sensor.cjp_charger_2_charger_action"), encoding="utf-8")
    issue = (DOMAIN, car_automation_issue_id(resident.entry_id))
    await resident.runtime_data._async_check_charger_commands()
    assert issue not in ir.async_get(hass).issues  # no car with several chargers: as before

    await _give(hass, car, [mine, other])
    await _settle(hass)
    assert ir.async_get(hass).issues[issue].translation_key == "car_automation_duplicates_charger"
    assert ir.async_get(hass).issues[issue].translation_placeholders["sensors"] == "sensor.cjp_charger_2_charger_action"

    # the charger has no automation of its own yet: the car's is the only one that commands it
    (tmp_path / "automations.yaml").write_text(own, encoding="utf-8")
    await resident.runtime_data._async_check_charger_commands()
    assert issue not in ir.async_get(hass).issues

    await async_unload_and_join(hass, car)
    await async_unload_and_join(hass, resident)


async def test_a_stored_no_car_choice_is_not_replaced_by_a_found_car_after_a_restart(hass: HomeAssistant, monkeypatch) -> None:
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
    charger = hass.config_entries.async_get_entry(other)
    async_set_active_car(hass, charger, None)
    await _settle(hass)

    unit = charger.runtime_data
    unit._no_auto = False  # not kept over a restart; the choice on the entry is
    monkeypatch.setattr(unit._detector, "reported", lambda: [car.entry_id])
    monkeypatch.setattr(unit._detector, "is_home", lambda _car: True)
    unit._evaluate_cars()
    await _settle(hass)
    assert active_car_id(hass, other) is None and charger.data[CONF_NO_CAR] is True

    await async_unload_and_join(hass, car)
    await async_unload_and_join(hass, resident)


async def test_a_stored_no_car_choice_is_asked_again_after_a_restart_and_the_answer_ends_it(hass: HomeAssistant) -> None:
    """The plug may have changed while Home Assistant was down: stopped until the user says, but not without a question."""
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
    charger = hass.config_entries.async_get_entry(other)
    async_set_active_car(hass, charger, None)
    await _settle(hass)
    assert charger.data[CONF_NO_CAR] is True
    persistent_notification.async_dismiss(hass, "cjp_charger_2_choose_car")
    assert "cjp_charger_2_choose_car" not in persistent_notification._async_get_or_create_notifications(hass)

    assert await hass.config_entries.async_reload(other)  # the restart
    await _settle(hass)
    assert "cjp_charger_2_choose_car" in persistent_notification._async_get_or_create_notifications(hass)
    assert active_car_id(hass, other) is None and charger.data[CONF_NO_CAR] is True  # stopped, and not given to the only car

    async_set_active_car(hass, charger, car.entry_id)
    await _settle(hass)
    assert active_car_id(hass, other) == car.entry_id and not charger.data.get(CONF_NO_CAR)

    await async_unload_and_join(hass, car)
    await async_unload_and_join(hass, resident)


async def test_the_only_car_is_what_is_plugged_in_on_its_default_charger(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    hass.states.async_set(CHARGER_STATUS, "connected")
    await _settle(hass)

    assert "none" not in hass.states.get("select.cjp_charger_1_active_car").attributes["options"]
    async_set_active_car(hass, hass.config_entries.async_get_entry(mine), None)
    await _settle(hass)
    assert active_car_id(hass, mine) == car.entry_id and car.runtime_data.charger_away() is False

    await async_unload_and_join(hass, car)


async def test_a_move_that_fails_after_booking_leaves_the_car_on_its_charger(hass: HomeAssistant, monkeypatch) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    coordinator = car.runtime_data
    run_job = coordinator.async_run_job

    async def _fail_after(*args, **kwargs):
        await run_job(*args, **kwargs)
        raise RuntimeError("publishing failed")

    with monkeypatch.context() as patch:
        patch.setattr(coordinator, "async_run_job", _fail_after)
        with pytest.raises(RuntimeError):
            await async_move_car(hass, car.entry_id, other)

    assert coordinator.leaving_charger is False and current_charger_id(car) == mine
    await coordinator.async_run_job("recalculate", include_forecast=True)
    assert coordinator.engine.charger_was_away is False

    await async_unload_and_join(hass, car)


async def test_what_is_filled_in_on_a_charger_without_the_car_follows_the_car_there(hass: HomeAssistant) -> None:
    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    options = dict(car.options)

    result = await _charger_page(hass, other, "charger_unit_specs")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**form_defaults(result), "power_voltage": 240, "close_circuit_on_stop": "on"}
    )
    await _settle(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY and dict(car.options) == options  # not the car's charger now

    _other_states(hass, "connected")
    await _settle(hass)
    assert current_charger_id(car) == other
    assert car.options["power_voltage"] == 240.0 and car.options["close_circuit_on_stop"] is True

    await async_unload_and_join(hass, car)


async def test_each_charger_remembers_its_own_last_car_for_a_guest(hass: HomeAssistant) -> None:
    """A guest is charged as the car that was last on that charger, not as the car that was last anywhere."""
    from custom_components.cable_juice_planner.charger_unit import _store_active_car
    from custom_components.cable_juice_planner.const import CONF_LAST_CAR, METHOD_MANUAL

    car, mine, other = await _two_chargers(hass)
    third = make_entry("three")
    await async_setup(hass, third)
    await _give(hass, car, [mine, other])
    await _give(hass, third, [mine, other])
    first, second = hass.config_entries.async_get_entry(mine), hass.config_entries.async_get_entry(other)

    _store_active_car(hass, first, car.entry_id, method=METHOD_MANUAL)
    _store_active_car(hass, second, third.entry_id, method=METHOD_MANUAL)
    assert first.data[CONF_LAST_CAR] == car.entry_id and second.data[CONF_LAST_CAR] == third.entry_id

    # dropping the choice on the second charger keeps its last car and changes nothing on the first one
    _store_active_car(hass, second, None)
    assert second.data[CONF_LAST_CAR] == third.entry_id and first.data[CONF_LAST_CAR] == car.entry_id
    await async_unload_and_join(hass, third)
    await async_unload_and_join(hass, car)


async def _guest_on_first_charger(hass: HomeAssistant, with_second_car: bool):
    """Car one stands in for a guest on charger 1, its manual charging on; a second car (or none) could take the guest over."""
    from custom_components.cable_juice_planner.charger_unit import _store_active_car
    from custom_components.cable_juice_planner.const import METHOD_GUEST

    car, mine, other = await _two_chargers(hass)
    third = make_entry("three")
    if with_second_car:
        await async_setup(hass, third)
        await _give(hass, third, [mine, other])
    await _give(hass, car, [mine, other])
    first, second = hass.config_entries.async_get_entry(mine), hass.config_entries.async_get_entry(other)
    _store_active_car(hass, first, car.entry_id, method=METHOD_GUEST, guest=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.cjp_one_allow_manual_charging_now"}, blocking=True)
    await _settle(hass)
    return car, third, first, second


async def test_a_guests_stand_in_found_on_another_charger_hands_the_guest_to_another_car(hass: HomeAssistant) -> None:
    from unittest.mock import AsyncMock, patch

    from custom_components.cable_juice_planner.const import CONF_GUEST

    car, third, first, second = await _guest_on_first_charger(hass, with_second_car=True)
    assert first.data[CONF_GUEST] is True and active_car_id(hass, first.entry_id) == car.entry_id
    # the other car takes the guest over only when it has started: on a slow machine the start is still running after the setup
    for _ in range(20):
        if car.runtime_data.started and third.runtime_data.started:
            break
        await _settle(hass)
    assert car.runtime_data.started and third.runtime_data.started
    # The car's engine has seen the charger as its own again: a job after the guest took it over (until then it holds "away" from
    # the start, when no car was on the charger). With "away" still held nothing of the guest's charge is open to book, so the
    # mark is not kept (charger_guest); on a slow machine the first job may not have run yet, so one is run here.
    engine = car.runtime_data.engine
    for _ in range(20):
        if not engine.charger_was_away:
            break
        await car.runtime_data.async_run_job("recalculate", include_forecast=True)
        await _settle(hass)
    assert not engine.charger_was_away
    hass.states.async_set(CHARGER_STATUS, "awaiting_start")  # the guest is plugged in on charger 1
    # so the car is free to be found on charger 2 (a stand-in only), as long as another car can take the guest
    assert second.runtime_data._plugged_elsewhere(car.entry_id) is True  # not for a guess or a restore
    assert second.runtime_data._plugged_elsewhere(car.entry_id, found=True) is False
    await _settle(hass)  # the jobs the status change started are done
    with patch.object(first.runtime_data._coordinator(), "_async_notify", new=AsyncMock()) as sent:
        # No job of the car runs (in its worker thread, with the car away from the charger) while the mark is looked at: the job
        # that closes the guest's charge also clears the mark, and on a slow machine it can run before the assertion.
        async with car.runtime_data._job_lock:
            async_set_active_car(hass, second, car.entry_id)  # the car is home again and plugged in on charger 2
            # what the car still closes of the guest's charge is booked as the guest's, although it is no longer the stand-in
            diagnosis = (
                f"started car/third={car.runtime_data.started}/{third.runtime_data.started}, handed over={car.runtime_data.guest_handed_over}, "
                f"charger_was_away={car.runtime_data.engine.charger_was_away}, charger_away={car.runtime_data.charger_away()}, "
                f"active car on charger 1={active_car_id(hass, first.entry_id)} (car {car.entry_id}, third {third.entry_id}), "
                f"third plugged elsewhere={first.runtime_data._plugged_elsewhere(third.entry_id)}"
            )
            assert car.runtime_data.guest_handed_over is True and car.runtime_data.charger_guest() is True, diagnosis
        await _settle(hass)
    assert active_car_id(hass, second.entry_id) == car.entry_id and second.data.get(CONF_GUEST) is None
    # the guest goes on with the other car's manual switch, the car's own is off, and the user is told
    assert first.data[CONF_GUEST] is True and active_car_id(hass, first.entry_id) == third.entry_id
    assert third.runtime_data.settings.get("allow_manual_charging_now") is True
    assert not car.runtime_data.settings.get("allow_manual_charging_now")
    # moved to charger 2 and set up again: the mark is gone, the car is nobody's stand-in there
    assert car.runtime_data.guest_handed_over is False and car.runtime_data.charger_guest() is False
    # written to Home Assistant too: a reload or a restart restores the switches from there
    assert hass.states.get("switch.cjp_three_allow_manual_charging_now").state == "on"
    assert hass.states.get("switch.cjp_one_allow_manual_charging_now").state == "off"
    assert sent.await_count == 1 and "Cable Juice Planner (three)" in sent.await_args.args[0]["message"]
    await async_unload_and_join(hass, third)
    await async_unload_and_join(hass, car)


async def test_a_guest_ends_when_no_other_car_can_take_it_over(hass: HomeAssistant) -> None:
    from custom_components.cable_juice_planner.const import CONF_ACTIVE_CAR_METHOD, CONF_GUEST, METHOD_GUEST

    car, _third, first, second = await _guest_on_first_charger(hass, with_second_car=False)
    hass.states.async_set(CHARGER_STATUS, "awaiting_start")
    assert second.runtime_data._plugged_elsewhere(car.entry_id) is True  # nobody to take the guest: the car is taken to be there
    hass.states.async_set("sensor.other_charger_status", "awaiting_start")  # the car is plugged in on charger 2
    async_set_active_car(hass, second, car.entry_id)
    await _settle(hass)
    # the guest is over: charger 1 is back to its only car found as usual, nobody is substituted
    assert CONF_GUEST not in first.data and first.data.get(CONF_ACTIVE_CAR_METHOD) != METHOD_GUEST
    assert second.data.get("active_car") == car.entry_id  # the choice on charger 2 was kept
    await async_unload_and_join(hass, car)


async def test_a_guest_that_is_no_longer_plugged_in_is_not_handed_over(hass: HomeAssistant) -> None:
    from custom_components.cable_juice_planner.charger_unit import async_hand_over_guest

    car, third, first, second = await _guest_on_first_charger(hass, with_second_car=True)
    hass.states.async_set(CHARGER_STATUS, "disconnected")
    assert async_hand_over_guest(hass, first, car.entry_id, second) is None
    assert not third.runtime_data.settings.get("allow_manual_charging_now")
    await async_unload_and_join(hass, third)
    await async_unload_and_join(hass, car)


async def test_two_guests_whose_stand_ins_could_swap_do_not_recurse(hass: HomeAssistant) -> None:
    """Each charger holds a guest: asking whether a car is plugged in elsewhere does not ask the other charger back."""
    from custom_components.cable_juice_planner.charger_unit import _store_active_car
    from custom_components.cable_juice_planner.const import METHOD_GUEST

    car, third, first, second = await _guest_on_first_charger(hass, with_second_car=True)
    _store_active_car(hass, second, third.entry_id, method=METHOD_GUEST, guest=True)
    hass.states.async_set(CHARGER_STATUS, "awaiting_start")
    hass.states.async_set("sensor.other_charger_status", "awaiting_start")
    for unit_entry, car_entry in ((first, third), (second, car), (first, car), (second, third)):
        unit_entry.runtime_data._plugged_elsewhere(car_entry.entry_id, found=True)  # no RecursionError
    await async_unload_and_join(hass, third)
    await async_unload_and_join(hass, car)


def _guest_entry(hours_ago: float, kwh: float, cost: float, start_meter: float, ended: str = "") -> tuple:
    import datetime

    from homeassistant.util import dt as dt_util

    key = dt_util.now().replace(tzinfo=None, microsecond=0) - datetime.timedelta(hours=hours_ago)
    ended = (key + datetime.timedelta(minutes=20)).strftime("%H:%M")  # ends in the same day as it starts
    return key, {
        "ended": ended, "emoji": "👤", "percentage": 0.0, "kWh": kwh, "kWh_from_public": 0.0, "kWh_from_grid": kwh,
        "kWh_from_local_energy": 0.0, "solar_kwh_of_local_energy": 0.0, "powerwall_kwh_of_local_energy": 0.0, "cost": cost,
        "public_cost": 0.0, "unit": round(cost / kwh, 3), "start_charger_meter": start_meter, "end_charger_meter": start_meter + kwh,
        "charging_type": ["manual"], "guest": True,
    }


async def test_a_guest_handed_over_is_one_charge_on_the_car_that_ends_it(hass: HomeAssistant) -> None:
    from custom_components.cable_juice_planner.charger_unit import _store_active_car, async_move_guest_history
    from custom_components.cable_juice_planner.const import CONF_GUEST_MOVED

    car, third, first, second = await _guest_on_first_charger(hass, with_second_car=True)
    hass.states.async_set(CHARGER_STATUS, "awaiting_start")
    async_set_active_car(hass, second, car.entry_id)  # the car is found on charger 2: the guest goes to the car "three"
    await _settle(hass)
    assert [record["car"] for record in first.data[CONF_GUEST_MOVED]] == [car.entry_id]
    _as_if_hours_ago(hass, first, car, third)
    # what each car booked of the guest, with a charge of its own before it that must stay
    own_key, own = _guest_entry(30, 5.0, 10.0, 100.0, "09:00")
    own.pop("guest")
    first_key, first_entry = _guest_entry(3, 2.0, 4.0, 200.0, "13:00")
    last_key, last_entry = _guest_entry(1, 3.0, 9.0, 202.0, "15:00")
    car.runtime_data.engine.charging_history_db.update({own_key: own, first_key: first_entry})
    third.runtime_data.engine.charging_history_db[last_key] = last_entry
    _store_active_car(hass, first, None)  # the guest is unplugged
    assert first.data[CONF_GUEST_MOVED][0]["to"] == third.entry_id
    await async_move_guest_history(hass, first.entry_id)
    moved = third.runtime_data.engine.charging_history_db
    assert list(moved) == [first_key] and moved[first_key]["kWh"] == 5.0 and moved[first_key]["cost"] == 13.0
    assert moved[first_key]["unit"] == 2.6 and moved[first_key]["guest"] is True and moved[first_key]["percentage"] == 0.0
    assert moved[first_key]["start_charger_meter"] == 200.0 and moved[first_key]["end_charger_meter"] == 205.0
    assert moved[first_key]["ended"] == last_entry["ended"]
    left = car.runtime_data.engine.charging_history_db
    assert list(left) == [own_key] and not left[own_key].get("guest")  # its own charge stays, the guest's is gone
    assert CONF_GUEST_MOVED not in first.data
    # done once: the same call again changes nothing
    await async_move_guest_history(hass, first.entry_id)
    assert third.runtime_data.engine.charging_history_db[first_key]["kWh"] == 5.0
    await async_unload_and_join(hass, third)
    await async_unload_and_join(hass, car)


async def test_a_guest_charge_stays_when_the_last_car_booked_none(hass: HomeAssistant) -> None:
    from custom_components.cable_juice_planner.charger_unit import _store_active_car, async_move_guest_history
    from custom_components.cable_juice_planner.const import CONF_GUEST_MOVED

    car, third, first, second = await _guest_on_first_charger(hass, with_second_car=True)
    hass.states.async_set(CHARGER_STATUS, "awaiting_start")
    async_set_active_car(hass, second, car.entry_id)
    await _settle(hass)
    _as_if_hours_ago(hass, first, car, third)
    key, entry = _guest_entry(3, 2.0, 4.0, 200.0, "13:00")
    car.runtime_data.engine.charging_history_db[key] = entry
    _store_active_car(hass, first, None)
    await async_move_guest_history(hass, first.entry_id)
    assert list(car.runtime_data.engine.charging_history_db) == [key]  # nothing to fold it into: it stays where it is
    assert not third.runtime_data.engine.charging_history_db and CONF_GUEST_MOVED not in first.data
    await async_unload_and_join(hass, third)
    await async_unload_and_join(hass, car)


def _as_if_hours_ago(hass: HomeAssistant, charger, *cars) -> None:
    """The guest was plugged in 12 hours ago (the test's clock is only now) and the cars' open guest sessions are closed."""
    import datetime

    from homeassistant.util import dt as dt_util

    from custom_components.cable_juice_planner.const import CONF_GUEST_MOVED

    since = (dt_util.now().replace(tzinfo=None, microsecond=0) - datetime.timedelta(hours=12)).isoformat()
    records = [{**record, "since": since} for record in charger.data.get(CONF_GUEST_MOVED) or []]
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_GUEST_MOVED: records})
    for car in cars:
        engine = car.runtime_data.engine
        for key in [key for key, entry in engine.charging_history_db.items() if isinstance(entry, dict) and entry.get("ended") == ">"]:
            del engine.charging_history_db[key]
        engine.reset_current_charging_session()


async def _handed_over(hass: HomeAssistant):
    """Car one handed the guest to car three on charger 1; both are started, their histories empty."""
    car, third, first, second = await _guest_on_first_charger(hass, with_second_car=True)
    hass.states.async_set(CHARGER_STATUS, "awaiting_start")
    async_set_active_car(hass, second, car.entry_id)
    await _settle(hass)
    _as_if_hours_ago(hass, first, car, third)
    return car, third, first, second


async def test_all_guest_entries_of_the_last_car_are_folded_with_the_handed_over_ones(hass: HomeAssistant) -> None:
    from custom_components.cable_juice_planner.charger_unit import _store_active_car, async_move_guest_history

    car, third, first, _second = await _handed_over(hass)
    a_key, a_entry = _guest_entry(4, 2.0, 4.0, 200.0, "12:30")
    b1_key, b1 = _guest_entry(3, 1.0, 3.0, 202.0, "13:00")
    b2_key, b2 = _guest_entry(1, 2.0, 5.0, 203.0, "15:00")
    car.runtime_data.engine.charging_history_db[a_key] = a_entry
    third.runtime_data.engine.charging_history_db.update({b1_key: b1, b2_key: b2})
    _store_active_car(hass, first, None)
    await async_move_guest_history(hass, first.entry_id)
    moved = third.runtime_data.engine.charging_history_db
    assert list(moved) == [a_key] and moved[a_key]["kWh"] == 5.0 and moved[a_key]["cost"] == 12.0
    assert moved[a_key]["start_charger_meter"] == 200.0 and moved[a_key]["end_charger_meter"] == 205.0 and "charging_session" not in moved[a_key]
    assert not car.runtime_data.engine.charging_history_db
    await async_unload_and_join(hass, third)
    await async_unload_and_join(hass, car)


async def test_nothing_is_folded_across_an_entry_of_the_cars_own(hass: HomeAssistant) -> None:
    from custom_components.cable_juice_planner.charger_unit import _store_active_car, async_move_guest_history

    car, third, first, _second = await _handed_over(hass)
    a_key, a_entry = _guest_entry(4, 2.0, 4.0, 200.0, "12:30")
    own_key, own = _guest_entry(3, 1.0, 3.0, 202.0, "13:00")
    own.pop("guest")
    b_key, b_entry = _guest_entry(1, 2.0, 5.0, 203.0, "15:00")
    car.runtime_data.engine.charging_history_db[a_key] = a_entry
    third.runtime_data.engine.charging_history_db.update({own_key: own, b_key: b_entry})
    _store_active_car(hass, first, None)
    await async_move_guest_history(hass, first.entry_id)
    assert set(third.runtime_data.engine.charging_history_db) == {own_key, b_key}  # as they were: the chain is the car's own
    assert list(car.runtime_data.engine.charging_history_db) == [a_key]
    await async_unload_and_join(hass, third)
    await async_unload_and_join(hass, car)


async def test_a_car_with_an_open_session_is_tried_again(hass: HomeAssistant) -> None:
    from homeassistant.util import dt as dt_util

    from custom_components.cable_juice_planner.charger_unit import _store_active_car, async_move_guest_history
    from custom_components.cable_juice_planner.const import CONF_GUEST_MOVED

    car, third, first, _second = await _handed_over(hass)
    a_key, a_entry = _guest_entry(4, 2.0, 4.0, 200.0, "12:30")
    b_key, b_entry = _guest_entry(1, 3.0, 9.0, 202.0, "15:00")
    car.runtime_data.engine.charging_history_db[a_key] = a_entry
    third.runtime_data.engine.charging_history_db[b_key] = b_entry
    _store_active_car(hass, first, None)
    car.runtime_data.engine.current_charging_session.update({"start": dt_util.now().replace(tzinfo=None), "guest": True})  # still closing
    await async_move_guest_history(hass, first.entry_id)
    assert first.data[CONF_GUEST_MOVED][0]["car"] == car.entry_id and list(third.runtime_data.engine.charging_history_db) == [b_key]
    car.runtime_data.engine.current_charging_session.update({"start": None, "guest": False})
    await async_move_guest_history(hass, first.entry_id, 1)
    assert CONF_GUEST_MOVED not in first.data and third.runtime_data.engine.charging_history_db[a_key]["kWh"] == 5.0
    await async_unload_and_join(hass, third)
    await async_unload_and_join(hass, car)


async def test_a_job_that_waited_for_the_unload_ends_quietly(hass: HomeAssistant) -> None:
    """A job started by a signal (a car moved, a charger link changed) can still be waiting for the job lock or the snapshot when the
    car is unloaded and its worker is shut down: it ends with the unload, and is no error that is only reported when the task is
    collected (in some other test). A RuntimeError of a coordinator that is not unloaded is still raised."""
    set_source_states(hass)
    car = make_entry("one")
    await async_setup(hass, car)
    coordinator = car.runtime_data

    async def refused():
        raise RuntimeError("cannot schedule new futures after shutdown")

    with pytest.raises(RuntimeError):
        await coordinator._unless_unloaded(refused())
    coordinator._unloaded = True
    assert await coordinator._unless_unloaded(refused()) is None
    coordinator._unloaded = False
    # the real case: a job waits for the job lock, the coordinator is unloaded (its worker is shut down), the lock is let go
    await coordinator._job_lock.acquire()
    waiting = hass.async_create_task(coordinator._unless_unloaded(coordinator.async_run_job("recalculate")))
    for _ in range(5):  # it reaches the lock (not async_block_till_done: that would wait for it)
        await asyncio.sleep(0)
    assert not waiting.done()
    await coordinator.async_unload()
    assert coordinator._unloaded is True  # the unload sets it before anything is shut down
    coordinator._job_lock.release()
    assert await waiting is None
    await async_unload_and_join(hass, car)
