"""No answer to the question for an hour: the car that is almost always the one at this time of the week is assumed."""
from __future__ import annotations

import datetime
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.cable_juice_planner.charger_unit import active_car_id
from custom_components.cable_juice_planner.const import (
    CONF_ACTIVE_CAR_AUTO,
    CONF_ACTIVE_CAR_METHOD,
    CONF_FIND_CAR_AUTO,
    METHOD_GUEST,
    METHOD_HISTORY,
    METHOD_MANUAL,
)

from .test_car_detection import CABLE, HOME, SELECT, STATUS, _later, _set, _setup, _unload
from .test_choose_notification import _ask, _sent


def _seed(charger, car_id: str, weeks: list[int], method: str = METHOD_MANUAL) -> None:
    """Plug-ins of this weekday and time of day in the given weeks back, each decided as `car_id`, in the way `method`."""
    now = dt_util.utcnow()
    for number in weeks:
        at = now - datetime.timedelta(weeks=number)
        local = dt_util.as_local(at)
        charger.runtime_data.log.plug_ins.insert(
            0, {"at": at.isoformat(), "weekday": local.weekday(), "minute": local.hour * 60 + local.minute, "car": car_id, "method": method, "decisions": []}
        )


async def _asked_then_an_hour(hass: HomeAssistant, freezer, charger) -> list[dict]:
    await _ask(hass, freezer, charger)
    with _sent(charger) as sent, patch.object(charger.runtime_data, "_clear_phone") as cleared:
        await _later(hass, freezer, 61)
    assert cleared.call_count == 0  # what is assumed replaces the question: it is not taken away first
    return [call.args[0] for call in sent.await_args_list]


async def test_the_car_that_it_almost_always_is_assumed_after_an_hour(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    _seed(charger, cars[0].entry_id, [5])
    [answer] = await _asked_then_an_hour(hass, freezer, charger)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    # its cable still says "out" from before the plug-in (the car sleeps): that is no contradiction, now or after the two minutes
    await _later(hass, freezer, 3)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    assert charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_HISTORY and charger.data[CONF_ACTIVE_CAR_AUTO] is True
    # the question on the phone is replaced silently, and says that it was assumed
    assert answer["data"]["actions"] == [] and answer["data"]["alert_once"] is True and answer["data"]["tag"] == "cjp_charger_1_choose_car"
    assert "Cable Juice Planner (two)" in answer["message"] and answer["message"] != answer["title"]
    await _unload(hass, cars)


async def test_nothing_is_assumed_before_the_hour(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    await _ask(hass, freezer, charger)
    await _later(hass, freezer, 55)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_too_few_or_unclear_plug_ins_are_no_basis(hass: HomeAssistant, freezer) -> None:
    for seeded in (([1, 2], []), ([1, 2, 3], [4, 5]), ([1, 2, 3, 4], [5, 6, 7])):  # two samples; 3:2; 4:3 is not twice and not 70 %
        charger, cars = await _setup(hass)
        _seed(charger, cars[1].entry_id, seeded[0])
        _seed(charger, cars[0].entry_id, seeded[1])
        assert await _asked_then_an_hour(hass, freezer, charger) == []
        assert active_car_id(hass, charger.entry_id) is None
        await _unload(hass, cars)
        await hass.config_entries.async_remove(charger.entry_id)


async def test_what_was_only_a_guess_or_a_guest_is_no_basis(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2], METHOD_HISTORY)
    _seed(charger, cars[1].entry_id, [3, 4], METHOD_GUEST)
    _seed(charger, cars[1].entry_id, [5])
    assert await _asked_then_an_hour(hass, freezer, charger) == []
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_a_car_that_is_not_at_home_is_not_assumed(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    await _ask(hass, freezer, charger)
    await _set(hass, HOME["two"], "not_home")
    await _later(hass, freezer, 61)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_nothing_is_assumed_when_the_user_answered_or_finding_is_off(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    await _ask(hass, freezer, charger)
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": "Cable Juice Planner (one)"}, blocking=True)
    await _later(hass, freezer, 61)
    assert active_car_id(hass, charger.entry_id) == cars[0].entry_id and charger.data[CONF_ACTIVE_CAR_METHOD] == METHOD_MANUAL
    await _unload(hass, cars)
    await hass.config_entries.async_remove(charger.entry_id)

    charger, cars = await _setup(hass)
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_FIND_CAR_AUTO: False})
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    assert await _asked_then_an_hour(hass, freezer, charger) == []
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_a_car_whose_cable_says_out_after_the_plug_in_is_not_assumed(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    await _ask(hass, freezer, charger)
    await _later(hass, freezer, 5)
    hass.states.async_set(CABLE["two"], "off")  # the car reports again: not plugged in
    await hass.async_block_till_done(wait_background_tasks=True)
    await _later(hass, freezer, 61)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_an_assumed_car_is_given_up_when_another_car_is_plugged_in_meanwhile(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    await _asked_then_an_hour(hass, freezer, charger)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    await _set(hass, CABLE["one"], "on")  # far from the charger's plug-in, but plugged in while it is: it may be this one
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) is None
    await _later(hass, freezer, 61)
    assert active_car_id(hass, charger.entry_id) is None  # and it is not assumed again for this plug-in
    await _unload(hass, cars)


async def test_an_unplug_ends_the_wait_for_the_hour(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    await _ask(hass, freezer, charger)
    await _later(hass, freezer, 30)
    await _set(hass, STATUS, "disconnected")
    await _later(hass, freezer, 5)
    await _set(hass, STATUS, "awaiting_start")  # another plug-in: its question starts its own hour
    await _later(hass, freezer, 31)  # the hour of the first question is over now
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


async def test_an_assumed_car_that_is_given_up_is_not_assumed_again_for_the_plug_in(hass: HomeAssistant, freezer) -> None:
    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    await _asked_then_an_hour(hass, freezer, charger)
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id
    charger.runtime_data._drop_found_car("what the cars report speaks against it")  # the same as an unplug of its cable or another car's report
    await hass.async_block_till_done(wait_background_tasks=True)
    assert active_car_id(hass, charger.entry_id) is None
    await _later(hass, freezer, 61)
    assert active_car_id(hass, charger.entry_id) is None
    await _unload(hass, cars)


def test_the_week_is_a_circle_for_the_log() -> None:
    from custom_components.cable_juice_planner.plug_log import PlugLog

    log = PlugLog.__new__(PlugLog)
    now = dt_util.as_local(dt_util.utcnow()).replace(hour=0, minute=45, second=0, microsecond=0)
    yesterday = now - datetime.timedelta(days=1)
    at = (yesterday.replace(hour=23, minute=30)).isoformat()
    log.plug_ins = [
        {"at": at, "weekday": (now.weekday() - 1) % 7, "minute": 23 * 60 + 30, "car": "a", "method": METHOD_MANUAL},
        {"at": at, "weekday": (now.weekday() - 1) % 7, "minute": 12 * 60, "car": "b", "method": METHOD_MANUAL},
        {"at": now.isoformat(), "weekday": now.weekday(), "minute": 45, "car": "c", "method": METHOD_MANUAL},  # the open plug-in
    ]
    log.plug_ins[0]["at"] = (now - datetime.timedelta(weeks=1, hours=1)).isoformat()
    log.plug_ins[1]["at"] = log.plug_ins[0]["at"]
    # Tuesday 00:45 (a week on) is within three hours of Monday 23:30 but not of Monday 12:00
    found = log.same_weekday(now + datetime.timedelta(weeks=0), weeks=12, window_minutes=180)
    assert [item["car"] for item in found] == ["a"]


async def test_the_guess_takes_the_question_off_the_dashboards(hass: HomeAssistant, freezer) -> None:
    from .test_choose_notification import _choose_car_on

    charger, cars = await _setup(hass)
    _seed(charger, cars[1].entry_id, [1, 2, 3, 4])
    await _ask(hass, freezer, charger)
    await hass.async_block_till_done()
    assert all(value for value in _choose_car_on(hass).values())
    await _later(hass, freezer, 61)
    await hass.async_block_till_done()
    assert active_car_id(hass, charger.entry_id) == cars[1].entry_id and all(value == [] for value in _choose_car_on(hass).values())
    await _unload(hass, cars)
