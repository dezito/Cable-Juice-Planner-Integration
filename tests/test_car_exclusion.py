"""The one car that tells nothing of itself (no cable sensor, no location: a virtual car) is assumed when every other car of the
charger was seen to report that it is away from home after the plug-in: its location (a device tracker) changed to away, or its
last-update time changed. A state written again, or one back from unavailable, is no report (car_detection.py, charger_unit/
`_assume_by_exclusion`)."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner.charger_unit import active_car_id
from custom_components.cable_juice_planner.const import CONF_ACTIVE_CAR_AUTO, CONF_ACTIVE_CAR_METHOD, METHOD_EXCLUDED, METHOD_MANUAL

from .test_car_detection import CABLE, HOME, SELECT, STATUS, _later, _set, _setup, _unload
from .test_choose_notification import _sent
from .test_history_guess import _seed

@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path) -> None:
    """What a car writes (the dashboard, the backups) goes to a folder of its own, not to the one the other tests read."""
    hass.config.config_dir = str(tmp_path)


# car two is the virtual car: car one (the Tesla) has a cable sensor and a location
VIRTUAL = {"two": {"charge_cable_entity_id": "", "location_entity_id": ""}}


async def _away_car(hass: HomeAssistant, freezer, state: str = "not_home"):
    """The Tesla (one) is far from home and has reported that a while ago; the virtual car (two) is plugged in at the charger."""
    charger, cars = await _setup(hass, extra=VIRTUAL)
    await _set(hass, HOME["one"], state)
    await _later(hass, freezer, 1)
    return charger, cars


_counter = [0]


async def _report(hass: HomeAssistant, freezer, state: str = "not_home") -> None:
    """The Tesla reports after the plug-in: its location sensor writes the state with new attributes (a new position)."""
    await _later(hass, freezer, 1)
    _counter[0] += 1
    hass.states.async_set(HOME["one"], state, {"latitude": 50 + _counter[0] / 1000})
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_the_virtual_car_is_assumed_when_the_tesla_reports_that_it_is_away_after_the_plug_in(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _away_car(hass, freezer)
    unit = charger.runtime_data
    with patch.object(unit, "_notify") as asked, _sent(charger) as sent:
        await _set(hass, STATUS, "awaiting_start")
        assert active_car_id(hass, charger.entry_id) is None  # the report is from before the plug-in: it is waited for
        await _report(hass, freezer)
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
        assert asked.call_count == 0
    assert charger.data[CONF_ACTIVE_CAR_AUTO] is True and charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_EXCLUDED
    assert hass.states.get(SELECT).attributes["method"] == METHOD_EXCLUDED
    # said on the phone, silently, with how to change it
    [notification] = [call.args[0] for call in sent.await_args_list]
    assert notification["data"]["actions"] == [] and notification["data"]["alert_once"] is True
    assert "Cable Juice Planner (two)" in notification["message"] and "{" not in notification["message"]
    await _unload(hass, cars)


async def test_an_away_report_from_before_the_plug_in_is_no_evidence(hass: HomeAssistant, freezer) -> None:
    """The Tesla came home and was plugged in meanwhile: its "away" is old. The user is asked once the cars had time to report."""
    charger, cars = await _away_car(hass, freezer)
    with _sent(charger) as sent:
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 2)
        assert active_car_id(hass, charger.entry_id) is None and sent.await_count == 0  # still waiting for a report
        await _later(hass, freezer, 2)
    assert active_car_id(hass, charger.entry_id) is None
    assert [call.args[0]["data"]["actions"] != [] for call in sent.await_args_list] == [True]  # asked, with the buttons
    await _unload(hass, cars)


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
async def test_a_location_that_says_nothing_is_no_evidence(hass: HomeAssistant, freezer, state: str) -> None:
    charger, cars = await _away_car(hass, freezer, state)
    with _sent(charger) as sent:
        await _set(hass, STATUS, "awaiting_start")
        await _report(hass, freezer, state)
        assert active_car_id(hass, charger.entry_id) is None and sent.await_count == 0  # the Tesla may still report: as before
        await _later(hass, freezer, 16)
    assert active_car_id(hass, charger.entry_id) is None and sent.await_count == 1
    await _unload(hass, cars)


async def test_a_car_at_home_is_no_evidence_either(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _away_car(hass, freezer, "home")
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        await _report(hass, freezer, "home")
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_with_two_cars_that_tell_nothing_none_is_assumed(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, extra={"one": {"charge_cable_entity_id": "", "location_entity_id": ""}, **VIRTUAL})
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 20)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_a_car_with_a_cable_sensor_but_no_location_cannot_be_ruled_out(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, extra={"one": {"location_entity_id": ""}, **VIRTUAL})
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 20)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_a_car_with_a_location_that_is_not_away_keeps_the_user_asked(hass: HomeAssistant, freezer) -> None:
    """Both of the Tesla's sensors exist but its cable never reports: it is home, so the virtual car is not assumed."""
    charger, cars = await _setup(hass, extra=VIRTUAL)
    with _sent(charger) as sent:
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 20)
    assert active_car_id(hass, charger.entry_id) is None and sent.await_count == 1
    await _unload(hass, cars)


@pytest.mark.parametrize("case", ["finding off", "no automatic choice", "chosen by the user", "a guest is suspected"])
async def test_it_is_never_assumed_against_what_the_user_or_the_charger_says(hass: HomeAssistant, freezer, monkeypatch, case: str) -> None:
    charger, cars = await _away_car(hass, freezer)
    unit = charger.runtime_data
    with _sent(charger), monkeypatch.context() as patched:
        for part in ("detection", "guest", "questions", "unit"):
            patched.setattr(f"custom_components.cable_juice_planner.charger_unit.{part}.find_car_auto", lambda _charger: case != "finding off")
        if case == "no automatic choice":
            unit._no_auto = True
        await _set(hass, STATUS, "awaiting_start")
        if case == "a guest is suspected":
            unit._guest_suspected = True  # the trial charge drew power and nobody reported (a plug-in resets it)
        if case == "chosen by the user":
            await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": "Cable Juice Planner (one)"}, blocking=True)
            await hass.async_block_till_done(wait_background_tasks=True)
        await _report(hass, freezer)
    expected = cars[0].entry_id if case == "chosen by the user" else None
    assert active_car_id(hass, charger.entry_id) == expected
    await _unload(hass, cars)


async def test_nothing_is_assumed_after_a_restart_without_a_plug_in_seen(hass: HomeAssistant, freezer) -> None:
    """A plug-in the unit did not see (Home Assistant started with the charger plugged in) has no time to compare the reports with."""
    charger, cars = await _away_car(hass, freezer)
    unit = charger.runtime_data
    await _set(hass, STATUS, "awaiting_start")
    unit._detector.plugged_at = None
    assert not unit._detector.away_since_plug_in(cars[0].entry_id)
    await _unload(hass, cars)


async def test_a_question_that_is_open_is_closed_and_replaced_when_the_tesla_reports(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _away_car(hass, freezer)
    unit = charger.runtime_data
    with _sent(charger) as sent, patch.object(unit, "_clear_phone") as cleared:
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 4)  # nothing reported: the user is asked
        assert unit._question is not None and sent.await_count == 1
        await _report(hass, freezer)
        assert unit._question is None and active_car_id(hass, charger.entry_id) == cars[1].entry_id
        assert cleared.call_count == 0  # replaced by the message, not taken away first
    first, second = (call.args[0] for call in sent.await_args_list)
    assert first["data"]["actions"] and second["data"]["actions"] == [] and first["data"]["tag"] == second["data"]["tag"]
    await _unload(hass, cars)


async def test_the_assumption_is_dropped_when_the_tesla_turns_out_to_be_home(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _away_car(hass, freezer)
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        await _report(hass, freezer)
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
        await _set(hass, HOME["one"], "home")
        await _set(hass, CABLE["one"], "on")  # its own cable says it is plugged in here
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_an_assumption_from_the_cars_being_away_is_no_sample_for_the_guess_from_the_log(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _away_car(hass, freezer)
    unit = charger.runtime_data
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4], method=METHOD_EXCLUDED)
    _seed(charger, cars[0].entry_id, [5, 6], method=METHOD_MANUAL)
    unit.log.plug_ins.append({"at": "2999-01-01T00:00:00+00:00", "weekday": 0, "minute": 0, "car": None, "method": None, "decisions": []})
    import homeassistant.util.dt as dt_util

    samples = unit.log.same_weekday(dt_util.utcnow(), weeks=12, window_minutes=1440)
    assert {item["car"] for item in samples} == {cars[0].entry_id}
    await _unload(hass, cars)


async def test_a_state_that_is_only_written_again_is_no_report_of_the_car(hass: HomeAssistant, freezer) -> None:
    """A cloud integration rewrites what it has cached, a router's tracker rewrites "away" at every scan: that says nothing of the car."""
    charger, cars = await _away_car(hass, freezer)
    with _sent(charger) as sent:
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 1)
        hass.states.async_set(HOME["one"], "not_home")  # the same state and attributes again, after the plug-in
        await hass.async_block_till_done(wait_background_tasks=True)
        assert active_car_id(hass, charger.entry_id) is None
        await _later(hass, freezer, 4)
    assert active_car_id(hass, charger.entry_id) is None and sent.await_count == 1  # asked
    await _unload(hass, cars)


async def test_a_location_back_from_unavailable_is_no_report_of_the_car(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _away_car(hass, freezer, "unavailable")
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        await _report(hass, freezer, "not_home")  # came back as away: it was not seen to change from a state of the car
        assert active_car_id(hass, charger.entry_id) is None
        await _report(hass, freezer, "not_home")  # a real change from there on
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


async def test_the_last_update_time_of_the_car_changing_is_a_report_too(hass: HomeAssistant, freezer) -> None:
    updated = "sensor.car_one_last_update"
    hass.states.async_set(updated, "2026-01-01T10:00:00+00:00")
    charger, cars = await _setup(hass, extra={**VIRTUAL, "one": {"last_update_entity_id": updated}})
    await _set(hass, HOME["one"], "not_home")
    await _later(hass, freezer, 1)
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        assert active_car_id(hass, charger.entry_id) is None
        await _later(hass, freezer, 1)
        await _set(hass, updated, "2026-01-01T10:05:00+00:00")  # the car reported, and it is still away
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


async def test_a_cable_that_went_on_near_the_plug_in_blocks_it_wherever_the_car_says_it_is(hass: HomeAssistant, freezer) -> None:
    """The Tesla's integration writes the cable and an old "away" in one update: its own evidence is that it is plugged in here."""
    charger, cars = await _away_car(hass, freezer)
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        await _set(hass, CABLE["one"], "on")
        await _report(hass, freezer)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_a_persons_place_says_nothing_of_the_car(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set("person.one", "home")
    charger, cars = await _setup(hass, extra={**VIRTUAL, "one": {"location_entity_id": "person.one"}})
    with _sent(charger):
        await _set(hass, "person.one", "not_home")
        await _set(hass, STATUS, "awaiting_start")
        await _later(hass, freezer, 1)
        hass.states.async_set("person.one", "work", {"latitude": 50.1})
        await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


@pytest.mark.parametrize("case", ["held, nobody chosen", "the car is chosen there but not moved yet"])
async def test_nothing_is_assumed_while_something_is_plugged_in_on_another_charger_the_car_can_use(hass: HomeAssistant, freezer, case: str) -> None:
    from types import SimpleNamespace

    from custom_components.cable_juice_planner.charger_unit import ChargerUnit
    from custom_components.cable_juice_planner.const import CONF_ACTIVE_CAR

    charger, cars = await _away_car(hass, freezer)
    chosen_there = case != "held, nobody chosen"
    data = {CONF_ACTIVE_CAR: cars[1].entry_id} if chosen_there else {}
    other = SimpleNamespace(entry_id="another", data=data, runtime_data=ChargerUnit.__new__(ChargerUnit))
    other.runtime_data._plugged = True
    other.runtime_data._held = lambda: not chosen_there
    with _sent(charger), patch("custom_components.cable_juice_planner.charger_unit.unit.chargers_of", return_value=[other]):
        await _set(hass, STATUS, "awaiting_start")
        await _report(hass, freezer)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_a_car_that_is_surely_on_another_charger_does_not_drop_the_assumption_with_its_cable(hass: HomeAssistant, freezer) -> None:
    """The Tesla is on charger 1 (surely): its cable that goes on again later is where it is plugged in, not a word against the
    virtual car on this charger. Without that knowledge it does drop it (test above)."""
    charger, cars = await _setup(hass, extra=VIRTUAL)
    unit = charger.runtime_data
    with _sent(charger), _tesla_on_another_charger(unit, cars):
        await _later(hass, freezer, 40)
        await _set(hass, STATUS, "awaiting_start")
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
        await _set(hass, CABLE["one"], "on")
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


async def test_an_assumption_is_not_restored_after_a_short_unplug_but_ruled_out_again(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _away_car(hass, freezer)
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        await _report(hass, freezer)
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
        await _set(hass, STATUS, "disconnected")
        await _set(hass, STATUS, "awaiting_start")  # within two minutes
        assert active_car_id(hass, charger.entry_id) is None  # what the cars said then is not what they say now
        await _report(hass, freezer)
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


def _tesla_on_another_charger(unit, cars):
    """The Tesla is on another charger for this unit (what `_plugged_elsewhere` and `_on_another_charger` tell)."""
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(patch.object(unit, "_on_another_charger", side_effect=lambda car_id: car_id == cars[0].entry_id))
    stack.enter_context(patch.object(unit, "_plugged_elsewhere", side_effect=lambda car_id, found=False: car_id == cars[0].entry_id))
    return stack


async def test_a_car_that_is_plugged_in_on_another_charger_is_ruled_out_at_once(hass: HomeAssistant, freezer) -> None:
    """The Tesla is at home on charger 1 (plugged in there some time ago): the virtual car is the one on this charger, with nothing
    to wait for."""
    charger, cars = await _setup(hass, extra=VIRTUAL)
    unit = charger.runtime_data
    with _sent(charger) as sent, _tesla_on_another_charger(unit, cars):
        await _set(hass, CABLE["one"], "on")
        await _later(hass, freezer, 40)
        await _set(hass, STATUS, "awaiting_start")
        assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    assert charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_EXCLUDED
    assert [call.args[0]["data"]["actions"] for call in sent.await_args_list] == [[]]  # told, silently
    await _unload(hass, cars)


async def test_the_car_is_assumed_when_the_other_charger_gets_its_car_after_the_plug_in(hass: HomeAssistant, freezer) -> None:
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    from custom_components.cable_juice_planner.const import SIGNAL_CHARGER_LINKS

    charger, cars = await _setup(hass, extra=VIRTUAL)
    unit = charger.runtime_data
    with _sent(charger):
        await _set(hass, STATUS, "awaiting_start")
        assert active_car_id(hass, charger.entry_id) is None  # the Tesla is home: it may report its plug-in here still
        with _tesla_on_another_charger(unit, cars):
            async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)  # the other charger has chosen the Tesla now
            await hass.async_block_till_done(wait_background_tasks=True)
            assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _unload(hass, cars)


@pytest.mark.parametrize(
    ("method", "guest", "status", "expected"),
    [
        ("manual", False, "awaiting_start", True), ("plug_sensor", False, "awaiting_start", True), ("trial_charge", False, "awaiting_start", True),
        (None, False, "awaiting_start", True),  # the one car of its default charger: nothing is stored
        ("only_candidate", False, "awaiting_start", False), ("history", False, "awaiting_start", False),
        ("excluded", False, "awaiting_start", False), ("guest", True, "awaiting_start", False),
        ("manual", False, "disconnected", False), ("manual", False, "unavailable", False), ("manual", False, "unknown", False),
    ],
)
async def test_only_a_car_that_is_surely_on_another_charger_on_evidence_is_ruled_out(
    hass: HomeAssistant, method: str | None, guest: bool, status: str, expected: bool
) -> None:
    """What is assumed from the log, a further charger's only candidate, a guest's charge, and a charger whose status does not say
    that something is plugged in rule nothing out."""
    from .test_several_chargers import _give, _two_chargers
    from custom_components.cable_juice_planner.const import CONF_ACTIVE_CAR, CONF_GUEST

    car, mine, other = await _two_chargers(hass)
    await _give(hass, car, [mine, other])
    first = hass.config_entries.async_get_entry(mine)
    if method is not None:
        data = {**first.data, CONF_ACTIVE_CAR: car.entry_id, CONF_ACTIVE_CAR_METHOD: method}
        hass.config_entries.async_update_entry(first, data={**data, CONF_GUEST: True} if guest else data)
    hass.states.async_set(STATUS, status)
    await hass.async_block_till_done()
    second = hass.config_entries.async_get_entry(other).runtime_data
    assert second._on_another_charger(car.entry_id) is expected
    await _unload(hass, [car])


async def test_a_cable_report_near_both_plug_ins_cannot_tell_them_apart_so_the_user_is_asked(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass, extra=VIRTUAL)
    unit = charger.runtime_data
    with _sent(charger), _tesla_on_another_charger(unit, cars):
        await _set(hass, CABLE["one"], "on")
        await _later(hass, freezer, 3)
        await _set(hass, STATUS, "awaiting_start")
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)
