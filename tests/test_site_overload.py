"""Load balancing: more current than the fuse less the margin limits the last car."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner.site import OVERLOAD_THROTTLE, STALE_CHECK_SECONDS

from .conftest import async_advance
from .site_helpers import POWER_A, POWER_B, STATUS_A, W, WATT_16A, _live_b, _phase_site, _power_site, _ramped, _result


async def test_a_sensor_going_silent_limits_the_car_behind_without_an_event(hass: HomeAssistant) -> None:
    """b took a's unused current; a's sensors stop reporting (no event at all): the timed check counts a with its request
    again and limits b."""
    site, cars = await _b_took_a_current(hass)
    with patch("custom_components.cable_juice_planner.site.measurements.STALE_SECONDS", -1):  # every report is now too old
        await async_advance(hass, STALE_CHECK_SECONDS + 1)
        await hass.async_block_till_done()
    assert cars["b"].limited == 1
    await site.async_stop()


async def test_a_charger_taking_more_than_it_was_given_is_an_overload(hass: HomeAssistant) -> None:
    """b was limited to 8 A, but its charger still takes 16 A (the automation did not follow yet): with a's 16 A that
    is 32 A, not hidden behind the 8 A b was given."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    site.update_from_result(cars["b"], _result([8, 8, 8]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    hass.states.async_set(POWER_B, WATT_16A, W)
    await hass.async_block_till_done()
    # b's 48 A less the 10 % voltage margin of its 24 A, on its three phases: 15.2 A each, plus a's 16 A
    assert site._cars_draw() == pytest.approx([31.2, 31.2, 31.2])
    assert cars["b"].limited >= 1
    await site.async_stop()


async def test_an_overdraw_on_more_phases_than_given_is_spread_over_the_chargers_phases(hass: HomeAssistant) -> None:
    """a was given 16 A on one phase, but its charger did not switch and takes 3 x 16 A: counted 16/15.5/15.5 A (what
    it really takes), not 48 A on L1 (a false overload of a car alone) and not 0 A on L2/L3."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["a"], _result([16, 0, 0]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    await hass.async_block_till_done()
    assert site._cars_draw() == pytest.approx([16.0, 46.4 / 3, 46.4 / 3])
    assert getattr(cars["a"], "limited", 0) == 0 and site._overload_recheck is None
    _ramped(site, "a")
    assert _live_b(site, cars) == [8.0, 8.5, 8.5]  # the budget sees it too (24 - 15.5 A, to the charger's half amps)
    await site.async_stop()


async def test_a_higher_real_voltage_is_no_overdraw(hass: HomeAssistant) -> None:
    """24 A at 240 V reads as 25 A at the configured 230 V: still what it was given, no limit and no rechecks."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["b"], _result([24, 24, 24]))
    hass.states.async_set(POWER_B, str(3 * 24 * 240), W)
    await hass.async_block_till_done()
    assert site._cars_draw() == [24.0, 24.0, 24.0]
    assert getattr(cars["b"], "limited", 0) == 0 and site._overload_recheck is None
    await site.async_stop()


async def test_car_ahead_starting_to_draw_limits_the_last_car_without_phase_sensors(hass: HomeAssistant) -> None:
    """b took a's unused current; a starts to draw: b is limited at once, at most every OVERLOAD_THROTTLE, and checked
    again after it while still too much (no new sensor event)."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    site.update_from_result(cars["b"], _result([16, 16, 16]))
    hass.states.async_set(POWER_B, WATT_16A, W)
    await hass.async_block_till_done()
    assert getattr(cars["b"], "limited", 0) == 0  # 16 A on 25 A
    assert site._overload_recheck is None
    hass.states.async_set(POWER_A, WATT_16A, W)
    await hass.async_block_till_done()
    assert cars["b"].limited == 1
    assert getattr(cars["a"], "limited", 0) == 0
    hass.states.async_set(POWER_A, str(3 * 15 * 230), W)
    await hass.async_block_till_done()
    assert cars["b"].limited == 1  # throttled
    site._last_overload["b"] -= OVERLOAD_THROTTLE
    await async_advance(hass, OVERLOAD_THROTTLE + 2)
    await hass.async_block_till_done()
    assert cars["b"].limited == 2  # the recheck, without a new event
    # within the fuse again: no more rechecks
    hass.states.async_set(POWER_B, str(3 * 8 * 230), W)
    site.update_from_result(cars["b"], _result([8, 8, 8]))
    site._last_overload["b"] -= OVERLOAD_THROTTLE
    await async_advance(hass, OVERLOAD_THROTTLE + 2)
    await hass.async_block_till_done()
    assert cars["b"].limited == 2
    assert site._overload_recheck is None
    await site.async_stop()


async def test_the_overload_check_keeps_what_a_phase_shows(hass: HomeAssistant) -> None:
    """No car is calculated between the rise on L1 and the loss of its sensor: only the phase readings came."""
    site, cars = await _phase_site(hass, 2)
    site._house()
    hass.states.async_set("sensor.grid_l2", "unavailable", {"unit_of_measurement": "A"})
    hass.states.async_set("sensor.grid_l1", "15", {"unit_of_measurement": "A"})
    site._check_overload()
    hass.states.async_set("sensor.grid_l1", "unavailable", {"unit_of_measurement": "A"})
    assert site._house() == [15.0, 2.0, 2.0]
    await site.async_stop()


async def _b_took_a_current(hass: HomeAssistant):
    """a was given 10 A but draws nothing; b took it over and draws 16 A."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["a"], _result([10, 10, 10]))
    _ramped(site, "a")
    site.update_from_result(cars["b"], _result([16, 16, 16]))
    hass.states.async_set(POWER_B, WATT_16A, W)
    await hass.async_block_till_done()
    assert getattr(cars["b"], "limited", 0) == 0
    return site, cars


async def test_car_ahead_whose_status_says_charging_limits_the_last_car(hass: HomeAssistant) -> None:
    """a's power sensor is slow; its status says charging: b is limited at once."""
    site, cars = await _b_took_a_current(hass)
    hass.states.async_set(STATUS_A, "charging")
    await hass.async_block_till_done()
    assert cars["b"].limited == 1
    assert getattr(cars["a"], "limited", 0) == 0
    await site.async_stop()


async def test_car_ahead_getting_more_current_limits_the_last_car(hass: HomeAssistant) -> None:
    """a gets more current: what it was given counts at once (it starts), so b is limited without a sensor event."""
    site, cars = await _b_took_a_current(hass)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    assert cars["b"].limited == 1
    assert getattr(cars["a"], "limited", 0) == 0
    await site.async_stop()


async def test_car_drawing_without_request_is_no_false_overload(hass: HomeAssistant) -> None:
    """a charges 16 A in all without a rule (one phase or three, unknown): spread over its phases for the overload
    check, so b is not limited for a draw that may not be there."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["b"], _result([16, 16, 16]))
    hass.states.async_set(POWER_B, WATT_16A, W)
    hass.states.async_set(POWER_A, str(16 * 230), W)
    await hass.async_block_till_done()
    assert getattr(cars["b"], "limited", 0) == 0
    assert site._overload_recheck is None
    await site.async_stop()


async def test_overload_without_a_car_to_limit_is_not_checked_again(hass: HomeAssistant) -> None:
    """Above the fuse but no car has current to give back: no endless rechecks."""
    site, cars = await _power_site(hass)
    hass.states.async_set(POWER_A, str(3 * 30 * 230), W)
    await hass.async_block_till_done()
    assert site._cars_draw() == [30.0, 30.0, 30.0]
    assert site._overload_recheck is None
    assert getattr(cars["a"], "limited", 0) == 0
    assert getattr(cars["b"], "limited", 0) == 0
    await site.async_stop()


async def _metered_power_site(hass: HomeAssistant, house: float):
    """Fuse 25 A, margin 1 A (24 A per phase for the cars and the battery), phase sensors in A, both cars asking for 8 A."""
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, str(house), {"unit_of_measurement": "A"})
    site, cars = await _power_site(hass, **phases)
    site.update_from_result(cars["a"], _result([8, 8, 8]))
    site.update_from_result(cars["b"], _result([8, 8, 8]))
    return site, cars


async def test_a_phase_between_the_fuse_less_the_margin_and_the_fuse_limits_the_last_car(hass: HomeAssistant) -> None:
    """Fuse 25 A less 1 A margin: a phase that the cars and the home battery load to more than 24 A is limited at once, not
    first above 25 A (the margin is not a buffer for the load: the budget of the cars is the same 24 A)."""
    site, cars = await _metered_power_site(hass, house=20)
    site._check_overload()
    assert getattr(cars["b"], "limited", 0) == 0  # 20 A of 24 A
    hass.states.async_set("sensor.grid_l3", "24", {"unit_of_measurement": "A"})
    site._check_overload()
    assert getattr(cars["b"], "limited", 0) == 0  # exactly at the limit is within it
    hass.states.async_set("sensor.grid_l3", "24.5", {"unit_of_measurement": "A"})  # above 24 A, below the fuse of 25 A
    site._check_overload()
    assert cars["b"].limited == 1  # the last car, at once
    assert getattr(cars["a"], "limited", 0) == 0
    assert site._overload_recheck is not None  # and checked again while still too much
    await site.async_stop()


async def test_a_load_above_the_fuse_less_the_margin_without_a_car_to_limit_is_not_checked_again(hass: HomeAssistant) -> None:
    """The house alone (the battery's start before a car has current) above 24 A: nothing for CJP to limit, no endless rechecks."""
    site, cars = await _metered_power_site(hass, house=24.5)
    site.update_from_result(cars["a"], _result([0, 0, 0]))
    site.update_from_result(cars["b"], _result([0, 0, 0]))
    site._check_overload()
    assert getattr(cars["a"], "limited", 0) == 0 and getattr(cars["b"], "limited", 0) == 0
    assert site._overload_recheck is None
    await site.async_stop()


async def test_without_phase_sensors_the_chargers_power_is_checked_against_the_fuse_less_the_margin(hass: HomeAssistant) -> None:
    """Fuse 25 A, margin 1 A, no phase sensors: the house counts as 0 A and the chargers' power is the measurement."""
    site, cars = await _power_site(hass)
    assert not site._metered()
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    site.update_from_result(cars["b"], _result([8, 8, 8]))
    _ramped(site, "a")
    _ramped(site, "b")
    hass.states.async_set(POWER_A, WATT_16A, W)
    hass.states.async_set(POWER_B, str(3 * 8 * 230), W)
    site._check_overload()
    assert getattr(cars["b"], "limited", 0) == 0  # 24 A of 24 A
    site.update_from_result(cars["b"], _result([8.5, 8.5, 8.5]))
    _ramped(site, "b")
    hass.states.async_set(POWER_B, str(3 * 85 * 23), W)  # 8.5 A: 24.5 A together, above 24 A and below the fuse of 25 A
    await hass.async_block_till_done()
    assert cars["b"].limited >= 1  # 24.5 A of 24 A: the last car is limited (by the raise or the power event, both check)
    assert getattr(cars["a"], "limited", 0) == 0
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()
    await site.async_stop()


async def test_the_overload_check_uses_the_island_limit_less_the_margin(hass: HomeAssistant) -> None:
    """Islanded the limit is what the system gives without the grid, less the margin (fuse() already holds both)."""
    site, cars = await _metered_power_site(hass, house=10)
    site.config["offgrid_limit"] = 12.0
    site._grid_off = True
    assert site.islanded() and site.fuse() == [11.0, 11.0, 11.0]
    before = getattr(cars["b"], "limited", 0)
    site._last_overload.clear()
    site._limit_on_overload([11.0, 11.0, 11.0])  # at the limit
    assert getattr(cars["b"], "limited", 0) == before
    site._limit_on_overload([11.5, 10.0, 10.0])  # above 11 A, below the island limit of 12 A
    assert cars["b"].limited == before + 1
    await site.async_stop()
