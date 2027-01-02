"""Load balancing: what the phase sensors and the chargers' power sensors measure, and the current that leaves for the cars behind."""
from __future__ import annotations

import datetime
import time
from unittest.mock import patch
from types import SimpleNamespace

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.site import RAMP_UP, SHOWN_SECONDS, CJPSite

from .conftest import MOCK_OPTIONS, make_site_entry
from .site_helpers import (
    POWER_A,
    POWER_B,
    STATUS_A,
    STATUS_B,
    W,
    WATT_16A,
    FakeCar,
    _live_a,
    _live_b,
    _make_stale,
    _phase_site,
    _power_site,
    _powered,
    _ramped,
    _result,
)


# --------------------------------------------------------------------------- #
# Current a car ahead was given but doesn't draw goes to the cars behind
# --------------------------------------------------------------------------- #


def _long_drawn(site: CJPSite) -> None:
    """The cars have drawn what they draw now for longer than the phase sensors need to show it (test_site_sensor_lag.py)."""
    site._note_draws()
    for entry_id, noted in site._draws.items():
        site._draws[entry_id] = [(time.monotonic() - SHOWN_SECONDS - 1, noted[-1][1])]


async def test_unused_current_goes_to_the_car_behind_without_phase_sensors(hass: HomeAssistant) -> None:
    """A fails to start (0 W at 16 A) on a site without phase sensors: after the ramp-up, b gets the fuse."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]  # a is still starting
    _ramped(site, "a")
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]
    site.update_from_result(cars["a"], _result([16, 16, 16]))  # unchanged: no new ramp-up
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]
    # a raise starts a new ramp-up: the new request counts again
    site.update_from_result(cars["a"], _result([10, 10, 10]))
    _ramped(site, "a")
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]
    await site.async_stop()


@pytest.mark.parametrize(
    ("watt", "unit", "expected"),
    [
        # 16 A may all be on one phase (a car charging on fewer phases than given): nothing is freed
        (3680, "W", [8.0, 8.0, 8.0]),
        # 3 x 10 A could be 16 A on each phase (the charger keeps to 16 A): nothing is freed either
        (6900, "W", [8.0, 8.0, 8.0]),
        # 10 A in all: at most 10 A on a phase
        (2300, "W", [14.0, 14.0, 14.0]),
        (2.3, "kW", [14.0, 14.0, 14.0]),
        # a unit that is not W/kW is never guessed: what a was given counts
        (2300, None, [8.0, 8.0, 8.0]),
        (2300, "A", [8.0, 8.0, 8.0]),
    ],
)
async def test_measured_power_frees_only_what_no_phase_can_draw(hass: HomeAssistant, watt, unit, expected) -> None:
    site, cars = await _power_site(hass)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    hass.states.async_set(POWER_A, str(watt), {"unit_of_measurement": unit} if unit else {})
    assert _live_b(site, cars) == expected
    await site.async_stop()


async def test_one_phase_car_ahead_frees_only_its_phase(hass: HomeAssistant) -> None:
    """a was given 16 A on its L1 (grid L2 with its phase order) and draws nothing: grid L1/L3 were free anyway."""
    site, cars = await _power_site(hass)
    cars["a"].site_phase_order = "L2-L3-L1"
    site.update_from_result(cars["a"], _result([16, 0, 0]))
    assert _live_b(site, cars) == [24.0, 8.0, 24.0]
    _ramped(site, "a")
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]
    await site.async_stop()


@pytest.mark.parametrize("state", ["unavailable", "unknown", "nan", "inf"])
async def test_missing_power_counts_as_the_request_without_phase_sensors(hass: HomeAssistant, state) -> None:
    """No reading from a's charger is not 0 A: b gets only what a's request leaves."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    hass.states.async_set(POWER_A, state, W)
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]
    await site.async_stop()


@pytest.mark.parametrize("status", ["charging", "unavailable", "unknown", None, "on", "connected", "ready", "error"])
async def test_power_frees_nothing_while_the_charger_says_charging(hass: HomeAssistant, status) -> None:
    """A power sensor that hangs at 0 W while the charger charges must not give a's current away; nor without a
    known status."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    if status is None:
        hass.states.async_remove(STATUS_A)
    else:
        hass.states.async_set(STATUS_A, status)
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]
    hass.states.async_set(STATUS_A, "completed")  # a full battery frees it
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]
    await site.async_stop()


async def test_car_without_power_sensor_counts_as_the_request(hass: HomeAssistant) -> None:
    """a has no power sensor (its status says ready, past the ramp-up): what it was given counts."""
    site, cars = await _power_site(hass)
    cars["a"].config["charger"]["entity_ids"]["charger_power_entity_id"] = ""
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]
    await site.async_stop()


@pytest.mark.parametrize("stale", [STATUS_A, POWER_A])
async def test_a_sensor_that_has_not_reported_frees_nothing(hass: HomeAssistant, stale) -> None:
    """A lost cloud push keeps the last status and 0 W: a sensor without a report for STALE_SECONDS gives a's current
    no longer away; a report of the unchanged value (no new state, only last_reported) frees it again."""
    site, cars = await _power_site(hass)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]
    _make_stale(hass, stale)
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]
    before = hass.states.get(stale)
    hass.states.async_set(stale, before.state, before.attributes)
    assert hass.states.get(stale).last_updated == before.last_updated  # only reported, not updated
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]
    await site.async_stop()


async def test_shared_power_sensor_counts_as_the_request(hass: HomeAssistant) -> None:
    """a and b on one power sensor (one charger, two cars): it shows b's own charging, so a counts as given."""
    site, cars = await _power_site(hass, power_b=POWER_A)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]
    # the overload check counts the sensor once: 10 A on it against the 24 A given on it. Counted per car it would be
    # min(16, 10) + min(8, 10) = 18 A
    site.update_from_result(cars["b"], _result([8, 8, 8]))
    _ramped(site, "b")
    hass.states.async_set(POWER_A, str(3 * 10 * 230 / 3), W)
    await hass.async_block_till_done()
    assert getattr(cars["b"], "limited", 0) == 0
    assert site._cars_draw() == [10.0, 10.0, 10.0]
    await site.async_stop()


async def test_two_cars_ahead_on_one_power_sensor_count_as_given(hass: HomeAssistant) -> None:
    """a (nothing given) and b (16 A, charging) share one charger's sensor; c behind gets what b's 16 A leave, not 0 A
    (a judged alone against b's power would take 48 A)."""
    site, cars = await _power_site(hass, power_b=POWER_A)
    cars["c"] = _powered(FakeCar("c", 3), "sensor.fake_power_c", "sensor.fake_status_c")
    hass.states.async_set("sensor.fake_power_c", "0", W)
    hass.states.async_set("sensor.fake_status_c", "ready_to_charge")
    site.register(cars["c"])
    site.update_from_result(cars["b"], _result([16, 16, 16]))
    _ramped(site, "b")
    hass.states.async_set(POWER_A, WATT_16A, W)
    await hass.async_block_till_done()
    assert site.snapshot_for(cars["c"], dt_util.now().replace(tzinfo=None))["live"] == [8.0, 8.0, 8.0]
    await site.async_stop()


async def test_unequal_requests_on_one_power_sensor_are_counted_exactly(hass: HomeAssistant) -> None:
    """a 3 x 10 A and b 1 x 14 A on one sensor, both drawing what they were given: 24/10/10 A, nothing extra."""
    site, cars = await _power_site(hass, power_b=POWER_A)
    site.update_from_result(cars["a"], _result([10, 10, 10]))
    site.update_from_result(cars["b"], _result([14, 0, 0]))
    hass.states.async_set(POWER_A, str((30 + 14) * 230), W)
    await hass.async_block_till_done()
    assert site._cars_draw() == [24.0, 10.0, 10.0]
    await site.async_stop()


async def test_power_sensors_are_followed_as_cars_join_and_leave(hass: HomeAssistant) -> None:
    """The power and status sensors that are followed change with the members."""
    site, cars = await _power_site(hass)
    checks: list[int] = []
    site._check_overload = lambda: checks.append(1)  # what a followed sensor's event runs

    async def _events(*entities: str) -> int:
        checks.clear()
        for entity_id in entities:
            hass.states.async_set(entity_id, str(float(hass.states.get(entity_id).state or 0) + 1) if entity_id.startswith("sensor.fake_power") else "charging")
        await hass.async_block_till_done()
        return len(checks)

    assert await _events(POWER_A, STATUS_B) == 2
    site.unregister("a")
    assert await _events(POWER_A, STATUS_A) == 0  # no longer a member: not followed
    assert await _events(POWER_B) == 1
    site.register(cars["a"])
    assert await _events(POWER_A) == 1
    await site.async_stop()
    assert site._power_unsub is None
    assert await _events(POWER_A, POWER_B) == 0


async def test_unused_current_goes_to_the_car_behind_with_phase_sensors(hass: HomeAssistant) -> None:
    """With phase sensors the measured draw counts, after the ramp-up (test_site_sensor_lag.py has the 2 minutes in detail)."""
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, "0", {"unit_of_measurement": "A"})
    site, cars = await _power_site(hass, **phases)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]  # a is still starting
    _ramped(site, "a")
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]
    # the phase sensors are the measurement: a charger power sensor is no overload
    site.update_from_result(cars["b"], _result([16, 16, 16]))
    hass.states.async_set(POWER_A, str(3 * 30 * 230), W)
    hass.states.async_set(STATUS_A, "charging")
    await hass.async_block_till_done()
    assert getattr(cars["b"], "limited", 0) == 0
    await site.async_stop()


@pytest.mark.parametrize("state", ["nan", "unavailable"])
async def test_phase_sensor_without_a_number_falls_back_to_the_power_sensors(hass: HomeAssistant, state) -> None:
    """A phase sensor that measures nothing is not 0 A: the chargers' power sensors are the measurement then (the house
    counts with its last measured 0 A)."""
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, "0", {"unit_of_measurement": "A"})
    site, cars = await _power_site(hass, **phases)
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]  # measured once
    hass.states.async_set("sensor.grid_l2", state, {"unit_of_measurement": "A"})
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]  # a is still starting
    _ramped(site, "a")
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]
    site.update_from_result(cars["b"], _result([16, 16, 16]))
    hass.states.async_set(STATUS_A, "charging")
    await hass.async_block_till_done()
    assert cars["b"].limited == 1
    await site.async_stop()


async def test_a_phase_sensor_that_has_not_reported_falls_back_to_the_power_sensors(hass: HomeAssistant) -> None:
    """A meter that hangs (a lost connection keeps its last, low value) measures nothing: the chargers' power sensors are
    the measurement then, carefully."""
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, "0", {"unit_of_measurement": "A"})
    site, cars = await _power_site(hass, **phases)
    hass.states.async_set(STATUS_A, "charging")
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    assert site._metered() and _live_b(site, cars) == [24.0, 24.0, 24.0]
    _make_stale(hass, "sensor.grid_l3")
    assert not site._metered()
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]  # a may well charge: its request counts
    await site.async_stop()


async def test_a_missing_phase_sensor_does_not_hide_the_house_on_the_others(hass: HomeAssistant) -> None:
    """L2 gives nothing and the house rises on L1: the budget and the overload check follow L1's own sensor."""
    site, cars = await _phase_site(hass, 2)
    hass.states.async_set(STATUS_A, "charging")
    assert _live_a(site, cars) == [22.0, 22.0, 22.0]
    hass.states.async_set("sensor.grid_l2", "unavailable", {"unit_of_measurement": "A"})
    hass.states.async_set("sensor.grid_l1", "15", {"unit_of_measurement": "A"})
    assert _live_a(site, cars) == [9.0, 22.0, 22.0]  # L2 by its last measurement
    site.house_forecast = {hour: [3.0, 6.0, 3.0] for hour in range(24)}
    assert _live_a(site, cars) == [9.0, 18.0, 21.0]  # the forecast where it is higher
    # a charges at 9 A and the house goes on to 20 A: 29 A on L1
    site.update_from_result(cars["a"], _result([9, 9, 9]))
    hass.states.async_set(POWER_A, str(3 * 9 * 230), W)
    hass.states.async_set("sensor.grid_l1", "24", {"unit_of_measurement": "A"})
    hass.states.async_set("sensor.grid_l3", "11", {"unit_of_measurement": "A"})
    _long_drawn(site)
    site._phase_changed(None)
    assert getattr(cars["a"], "limited", 0) == 0  # at the limit, not above it
    hass.states.async_set("sensor.grid_l1", "29", {"unit_of_measurement": "A"})
    site._phase_changed(None)
    assert cars["a"].limited == 1
    assert _live_a(site, cars)[0] == 4.0
    await site.async_stop()


async def test_a_raise_waits_for_the_healthy_phases_when_one_sensor_is_missing(hass: HomeAssistant) -> None:
    """Another car's charger shows its draw before the phase sensors do: the house on a measured phase does not look smaller."""
    site, cars = await _phase_site(hass, 10)
    site._house()
    hass.states.async_set("sensor.grid_l2", "unavailable", {"unit_of_measurement": "A"})
    hass.states.async_set("sensor.grid_l1", "18", {"unit_of_measurement": "A"})
    hass.states.async_set(STATUS_B, "charging")
    site._note_draws()
    hass.states.async_set(POWER_B, str(3 * 8 * 230), W)
    site.requests["b"] = [8.0, 8.0, 8.0]
    assert _live_a(site, cars)[0] == 6.0  # not 24 - (18 - 8)
    await site.async_stop()


async def test_a_phase_that_goes_later_counts_with_what_it_showed_last(hass: HomeAssistant) -> None:
    """L2 gives nothing, the house rises on L1, then L1 gives nothing too: L1 counts with the 15 A, not with the 2 A from before."""
    site, cars = await _phase_site(hass, 2)
    site._house()
    hass.states.async_set("sensor.grid_l2", "unavailable", {"unit_of_measurement": "A"})
    hass.states.async_set("sensor.grid_l1", "20", {"unit_of_measurement": "A"})
    assert site._house() == [20.0, 2.0, 2.0]
    hass.states.async_set("sensor.grid_l1", "15", {"unit_of_measurement": "A"})
    assert site._house() == [15.0, 2.0, 2.0]  # a peak does not stick
    hass.states.async_set("sensor.grid_l1", "unavailable", {"unit_of_measurement": "A"})
    assert site._house() == [15.0, 2.0, 2.0]
    hass.states.async_set("sensor.grid_l3", "unavailable", {"unit_of_measurement": "A"})
    assert site._house() == [15.0, 2.0, 2.0]
    for phase in (1, 2, 3):
        hass.states.async_set(f"sensor.grid_l{phase}", "4", {"unit_of_measurement": "A"})
    assert site._house() == [4.0, 4.0, 4.0]
    hass.states.async_set("sensor.grid_l1", "unavailable", {"unit_of_measurement": "A"})
    assert site._house() == [4.0, 4.0, 4.0]  # all three were measured since
    await site.async_stop()


async def test_one_phase_field_is_no_phase_sensors(hass: HomeAssistant) -> None:
    """Only L1 is set: the fuse is a fixed budget for the cars, and a car within it is not limited."""
    hass.states.async_set("sensor.grid_l1", "20", {"unit_of_measurement": "A"})
    site, cars = await _power_site(hass, phase_l1_entity_id="sensor.grid_l1")
    assert not site.has_phase_sensors
    hass.states.async_set(STATUS_A, "charging")
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    hass.states.async_set(POWER_A, str(3 * 16 * 230), W)
    site._check_overload()
    assert getattr(cars["a"], "limited", 0) == 0
    await site.async_stop()


async def test_a_car_keeps_what_it_has_when_one_phase_sensor_is_missing(hass: HomeAssistant) -> None:
    """Its own draw is not surely shown yet: that holds a raise back, it does not take what the car was given."""
    site, cars = await _phase_site(hass, 2)
    site._house()
    hass.states.async_set("sensor.grid_l2", "unavailable", {"unit_of_measurement": "A"})
    hass.states.async_set("sensor.grid_l1", "18", {"unit_of_measurement": "A"})
    hass.states.async_set(STATUS_A, "charging")
    site._note_draws()
    hass.states.async_set(POWER_A, str(3 * 10 * 230), W)
    site.requests["a"] = [10.0, 10.0, 10.0]
    assert _live_a(site, cars)[0] == 10.0  # not 24 - 18, and not 24 - (18 - 10)
    await site.async_stop()


async def test_a_phase_that_hangs_counts_as_missing(hass: HomeAssistant) -> None:
    """L2 has not reported for a while: it counts with its last measurement, L1 with what it shows."""
    site, cars = await _phase_site(hass, 2)
    site._house()
    _make_stale(hass, "sensor.grid_l2")
    hass.states.async_set("sensor.grid_l1", "15", {"unit_of_measurement": "A"})
    assert site._measured() is None
    assert site._house() == [15.0, 2.0, 2.0]
    await site.async_stop()


async def test_a_stale_charger_power_reading_counts_at_most_the_request_from_the_house(hass: HomeAssistant) -> None:
    """The meter says 16 A on each phase and a's power sensor hangs at 3 x 16 A (it only reports a change)."""
    site, cars = await _phase_site(hass, 16)
    hass.states.async_set(STATUS_A, "charging")
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    _long_drawn(site)
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]  # fresh: the 16 A measured are a's own charging
    _make_stale(hass, POWER_A)
    _long_drawn(site)  # the sensor was removed and set again
    # a still has its 16 A and says charging: it may well charge steadily, so its own charging is not the house
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]
    # a's fresh status says it is full: a reading that hangs high must not hide the house's 16 A
    hass.states.async_set(STATUS_A, "completed")
    assert _live_a(site, cars) == [8.0, 8.0, 8.0]
    hass.states.async_set(STATUS_A, "charging")
    # the plan stopped a: neither
    site.update_from_result(cars["a"], _result([0, 0, 0]))
    assert _live_a(site, cars) == [8.0, 8.0, 8.0]
    await site.async_stop()


async def test_without_any_house_data_the_cars_get_no_current_until_the_meter_reports(hass: HomeAssistant) -> None:
    """After a start the meter has not reported and there is no forecast: no current for the cars (user choice), and
    with a forecast that lacks this hour its highest hour counts."""
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, "unavailable", {"unit_of_measurement": "A"})
    site, cars = await _power_site(hass, **phases)
    assert _live_a(site, cars) == [0.0, 0.0, 0.0]
    other = (dt_util.now().hour + 1) % 24
    site.house_forecast = {other: [9.0, 2.0, 3.0], (other + 1) % 24: [1.0, 4.0, 3.0]}
    assert _live_a(site, cars) == [15.0, 20.0, 21.0]
    recalculated: list[str] = []
    site.recalculate_all = lambda: recalculated.append("all")
    for entity_id in phases.values():
        hass.states.async_set(entity_id, "5", {"unit_of_measurement": "A"})
        site._phase_changed(None)  # what the phase sensors' events run (the site is not started here)
    site._phase_changed(None)
    assert recalculated == ["all"]  # once, when the meter measures again: the cars don't wait for their next run
    assert _live_a(site, cars) == [19.0, 19.0, 19.0]  # its value counts
    await site.async_stop()


async def test_a_planned_hour_without_a_house_forecast_does_not_count_an_empty_house(hass: HomeAssistant) -> None:
    """The hours of the plan follow the live rule: the forecast's highest hour for an hour it lacks, the last measured value
    without a forecast, and no current at all while there is neither."""
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, "unavailable", {"unit_of_measurement": "A"})
    site, cars = await _power_site(hass, **phases)
    now = dt_util.now().replace(tzinfo=None)
    start = now.replace(minute=0, second=0, microsecond=0)

    def planned(offset: int) -> list[float]:
        return site.snapshot_for(cars["a"], now)["hour_capacity"][start + datetime.timedelta(hours=offset)]

    assert planned(1) == [0.0, 0.0, 0.0]
    assert site.snapshot_for(cars["a"], now)["house_unknown"] is True
    site.house_forecast ={(start.hour + 2) % 24: [9.0, 2.0, 3.0], (start.hour + 3) % 24: [1.0, 4.0, 3.0]}
    assert planned(2) == [15.0, 22.0, 21.0]  # its own hour
    assert planned(1) == [15.0, 20.0, 21.0]  # no forecast for it: the highest hour of each phase
    site.house_forecast = {}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, "10", {"unit_of_measurement": "A"})
    assert planned(1) == [14.0, 14.0, 14.0]  # measured, no forecast: what the meter showed
    assert site.snapshot_for(cars["a"], now)["house_unknown"] is False
    await site.async_stop()


@pytest.mark.parametrize("reading", ["stale", "unavailable", "amps"])
async def test_a_car_ahead_without_a_fresh_power_reading_counts_its_request_with_phase_sensors(hass: HomeAssistant, reading) -> None:
    """The meter says nothing is drawn, a was given 16 A and charges (its status says so) but its power sensor shows no
    fresh W/kW: b gets what a's 16 A leave, not the whole fuse."""
    site, cars = await _phase_site(hass, 0)
    hass.states.async_set(STATUS_A, "charging")
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    if reading == "stale":
        _make_stale(hass, POWER_A)
    elif reading == "unavailable":
        hass.states.async_set(POWER_A, "unavailable", W)
    else:
        hass.states.async_set(POWER_A, "16", {"unit_of_measurement": "A"})
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]
    await site.async_stop()


async def test_a_power_reading_in_another_unit_is_not_taken_from_the_house(hass: HomeAssistant) -> None:
    """a's power sensor reports amps (never guessed as watts): the meter's 16 A stay the house's."""
    site, cars = await _phase_site(hass, 16)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    hass.states.async_set(POWER_A, "11040", {"unit_of_measurement": "A"})
    assert _live_a(site, cars) == [8.0, 8.0, 8.0]
    await site.async_stop()


async def test_a_meter_that_measures_nothing_keeps_the_house(hass: HomeAssistant) -> None:
    """The house used 10 A; the meter stops reporting: the house counts with its last 10 A (or the hour's forecast when
    that is higher), in the budget and in the overload check, never 0 A."""
    site, cars = await _phase_site(hass, 10)
    assert _live_a(site, cars) == [14.0, 14.0, 14.0]
    for i in (1, 2, 3):
        _make_stale(hass, f"sensor.grid_l{i}")
    assert not site._metered()
    assert _live_a(site, cars) == [14.0, 14.0, 14.0]
    site.house_forecast = {hour: [12.0, 5.0, 5.0] for hour in range(24)}
    assert _live_a(site, cars) == [12.0, 14.0, 14.0]
    # a charges its 14 A (fresh power): with the house's 12/10/10 A that is over the fuse on L1, and the check sees it
    site.update_from_result(cars["a"], _result([14, 14, 14]))
    hass.states.async_set(POWER_A, str(3 * 14 * 230), W)
    await hass.async_block_till_done()
    assert cars["a"].limited >= 1
    await site.async_stop()


# --------------------------------------------------------------------------- #
# A charger on its own meter: the phase sensors do not include it (charger_in_phase_meter off)
# --------------------------------------------------------------------------- #


async def test_a_car_outside_the_phase_meter_is_not_taken_off_the_meter(hass: HomeAssistant) -> None:
    """The meter shows the house's 10 A. a draws 10 A on each phase: inside the meter that is the meter's own 10 A (the house
    is 0 A and b keeps 14 A); outside it, the house is the meter's 10 A and a's 10 A come on top (b keeps 4 A)."""
    site, cars = await _phase_site(hass, 10)
    site.update_from_result(cars["a"], _result([10, 10, 10]))
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, str(3 * 10 * 230), W)
    _long_drawn(site)
    assert _live_b(site, cars) == [14.0, 14.0, 14.0]
    cars["a"].site_in_phase_meter = False
    assert _live_b(site, cars) == [4.0, 4.0, 4.0]
    await site.async_stop()


async def _overload_site(hass: HomeAssistant, a_outside: bool):
    """The meter shows the house's 20 A; b has 4 A; a charges 16 A on each phase (its status says charging)."""
    site, cars = await _phase_site(hass, 20)
    cars["a"].site_in_phase_meter = not a_outside
    site.update_from_result(cars["b"], _result([4, 4, 4]))
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, str(3 * 16 * 230), W)
    await hass.async_block_till_done()
    return site, cars


async def test_an_overload_from_a_car_outside_the_phase_meter_is_caught(hass: HomeAssistant) -> None:
    """20 A measured + 16 A from a's own meter = 36 A on a 25 A fuse: the last car with current is limited at once."""
    site, cars = await _overload_site(hass, a_outside=True)
    assert site._metered()
    assert cars["b"].limited == 1
    assert getattr(cars["a"], "limited", 0) == 0
    await site.async_stop()


async def test_the_same_draw_inside_the_phase_meter_is_what_the_sensors_show(hass: HomeAssistant) -> None:
    """Control for the test above: with a's charger in the meter the 20 A measured already include its 16 A, and a's
    power sensor alone is no overload (the phase sensors are the measurement)."""
    site, cars = await _overload_site(hass, a_outside=False)
    assert getattr(cars["b"], "limited", 0) == 0
    await site.async_stop()


async def test_a_car_outside_the_phase_meter_that_starts_is_seen_without_a_new_phase_reading(hass: HomeAssistant) -> None:
    """The plan gives a (outside) its current: the check runs at once, as for a car ahead without phase sensors, not first
    when its power sensor shows it."""
    site, cars = await _phase_site(hass, 20)
    cars["a"].site_in_phase_meter = False
    site.update_from_result(cars["b"], _result([4, 4, 4]))
    assert getattr(cars["b"], "limited", 0) == 0
    site.update_from_result(cars["a"], _result([16, 16, 16]))  # no power reading yet: it counts with what it was given
    assert cars["b"].limited == 1
    await site.async_stop()


async def test_an_outside_car_without_a_reading_counts_what_it_was_given(hass: HomeAssistant) -> None:
    """Its power sensor is unavailable: the protection is not lower than with a reading (the request counts)."""
    site, cars = await _phase_site(hass, 20)
    cars["a"].site_in_phase_meter = False
    site.update_from_result(cars["b"], _result([4, 4, 4]))
    hass.states.async_set(POWER_A, "unavailable", W)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    assert cars["b"].limited == 1
    # past the ramp-up the request still counts (not only because the car has just been given its current)
    _ramped(site, "a")
    site._last_overload.clear()
    site._check_overload()
    assert cars["b"].limited == 2
    await site.async_stop()


async def test_a_car_ahead_outside_the_phase_meter_frees_nothing_on_a_fresh_zero_right_after_a_raise(hass: HomeAssistant) -> None:
    """The sensors never show a's charger, so unlike a car inside the meter its fresh 0 W does not free its current until it
    has had time to start and its status says it does not charge (as without phase sensors)."""
    site, cars = await _phase_site(hass, 0)
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]  # inside the meter it is kept for the same 2 minutes, whatever its status
    hass.states.async_set(STATUS_A, "charging")
    given = site._given["a"]
    site._given["a"] = [(at - RAMP_UP - 1, *amps) for at, *amps in given]
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]  # after them the sensors' 0 A count, also when it says that it charges
    site._given["a"] = given
    hass.states.async_set(STATUS_A, "ready_to_charge")
    cars["a"].site_in_phase_meter = False
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]  # outside: it is still starting
    _ramped(site, "a")
    assert _live_b(site, cars) == [24.0, 24.0, 24.0]  # ready_to_charge and a fresh 0 W: settled, nothing drawn
    hass.states.async_set(STATUS_A, "charging")
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]  # the status may mean charging: its request counts
    await site.async_stop()


async def test_a_one_phase_draw_of_a_car_outside_the_phase_meter_is_not_spread_over_the_phases(hass: HomeAssistant) -> None:
    """a was given 16 A on three phases and draws 3.7 kW (16 A on one phase): as without phase sensors all of it may be on one
    phase, so b keeps 8 A, not the 18.7 A that a spread of 5.3 A per phase would leave."""
    site, cars = await _phase_site(hass, 0)
    cars["a"].site_in_phase_meter = False
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, str(16 * 230), W)
    assert _live_b(site, cars) == [8.0, 8.0, 8.0]
    await site.async_stop()


async def test_a_power_sensor_shared_by_a_car_inside_and_one_outside_is_taken_off_the_meter_for_neither(hass: HomeAssistant) -> None:
    """One power sensor shows both cars: its reading would take the outside car's draw off a meter that never held it."""
    for entity_id in ("sensor.grid_l1", "sensor.grid_l2", "sensor.grid_l3"):
        hass.states.async_set(entity_id, "20", {"unit_of_measurement": "A"})
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    site, cars = await _power_site(hass, power_b=POWER_A, **phases)
    hass.states.async_set(POWER_A, str(3 * 10 * 230), W)
    cars["a"].site_in_phase_meter = False
    # a outside: the reading shows both cars, none of it is taken off the 20 A (b alone would take 10 A off)
    assert site._house() == [20.0, 20.0, 20.0]
    # the overload check counts the shared sensor with all its cars (a is asked for, b rides along)
    assert site._cars_draw([cars["a"]]) == site._cars_draw()
    await site.async_stop()


async def test_a_settled_car_outside_the_phase_meter_is_no_false_overload(hass: HomeAssistant) -> None:
    """a has stopped (status completed, fresh 0 W, past the ramp-up): 20 A measured + 0 A is under the fuse."""
    site, cars = await _phase_site(hass, 20)
    cars["a"].site_in_phase_meter = False
    site.update_from_result(cars["b"], _result([4, 4, 4]))
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    cars["b"].limited = 0
    _ramped(site, "a")
    hass.states.async_set(STATUS_A, "completed")
    hass.states.async_set(POWER_A, "0", W)
    site._last_overload.clear()
    site._check_overload()
    assert cars["b"].limited == 0
    await site.async_stop()


async def test_a_car_outside_the_phase_meter_with_a_stale_reading_counts_its_request(hass: HomeAssistant) -> None:
    """Its power sensor stopped reporting at 0 W while the meter measures: its request counts, never the stale 0 W."""
    site, cars = await _phase_site(hass, 20)
    cars["a"].site_in_phase_meter = False
    _make_stale(hass, POWER_A)
    hass.states.async_set(STATUS_A, "completed")
    site.update_from_result(cars["b"], _result([4, 4, 4]))
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    site._last_overload.clear()
    site._check_overload()
    assert cars["b"].limited >= 1
    await site.async_stop()


async def test_the_house_forecast_is_refreshed_when_a_car_joins_with_phase_sensors(hass: HomeAssistant) -> None:
    from unittest.mock import MagicMock  # noqa: PLC0415

    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    site = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1, **phases))
    site._refresh_forecast = refreshed = MagicMock()
    site.register(FakeCar("a", 1))
    refreshed.assert_called_once()
    plain = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1))
    plain._refresh_forecast = never = MagicMock()
    plain.register(FakeCar("a", 1))
    never.assert_not_called()
    await site.async_stop()
    await plain.async_stop()


async def test_a_coordinator_reads_the_option_from_its_entry(hass: HomeAssistant, mock_entry) -> None:
    from custom_components.cable_juice_planner.coordinator import CJPCoordinator  # noqa: PLC0415

    mock_entry.add_to_hass(hass)
    for value, expected in ((None, True), (True, True), (False, False)):
        options = {**MOCK_OPTIONS, **({"charger_in_phase_meter": value} if value is not None else {})}
        hass.config_entries.async_update_entry(mock_entry, options=options)
        coordinator = CJPCoordinator(hass, mock_entry)
        assert coordinator.site_in_phase_meter is expected
        for name in ("_executor", "_what_if_executor"):
            await hass.async_add_executor_job(getattr(coordinator, name).shutdown, True)


async def test_the_meter_hanging_with_a_car_outside_still_counts_both(hass: HomeAssistant) -> None:
    """The phase sensors measure nothing: the chargers' power sensors are the measurement (a car outside the meter is one of
    them like the others) and the house counts with its last value."""
    site, cars = await _phase_site(hass, 10)
    cars["a"].site_in_phase_meter = False
    for i in (1, 2, 3):
        _make_stale(hass, f"sensor.grid_l{i}")
    assert not site._metered()
    site.update_from_result(cars["b"], _result([8, 8, 8]))
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, str(3 * 16 * 230), W)
    await hass.async_block_till_done()
    assert cars["b"].limited >= 1  # 10 A house + 16 A a = 26 A on a 25 A fuse
    await site.async_stop()


async def test_the_fuse_check_judges_nothing_when_an_outside_cars_statistics_are_missing(hass: HomeAssistant) -> None:
    """A charger without statistics would be added as 0 A: the repair must not be removed on that, so nothing is judged."""
    from unittest.mock import MagicMock  # noqa: PLC0415

    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    site, cars = await _power_site(hass, **phases)
    cars["a"].site_in_phase_meter = False
    hass.config.components.add("recorder")
    start = dt_util.utcnow().replace(hour=3, minute=0, second=0, microsecond=0) - datetime.timedelta(days=1)
    stats = {entity_id: [{"start": start, "mean": 20.0}] for entity_id in phases.values()}
    metadata = {entity_id: (1, {"unit_of_measurement": "A"}) for entity_id in phases.values()}
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job)
    site._check_fuse = judged = MagicMock()
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", MagicMock(return_value=stats)),
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value=metadata),
    ):
        await site._async_refresh_forecast()
    judged.assert_not_called()
    hour = dt_util.as_local(start).hour
    assert site.house_forecast[hour] == [20.0] * 3  # the forecast itself is not held up
    await site.async_stop()


@pytest.mark.parametrize("a_outside", [True, False])
async def test_the_house_forecast_and_the_fuse_check_know_the_outside_car(hass: HomeAssistant, a_outside) -> None:
    """The statistics show 20 A on each phase and a's charger drawing 16 A. In the meter the house forecast is 4 A and the fuse
    check judges the 20 A; outside the meter the house is the 20 A and the fuse carries 36 A."""
    from unittest.mock import MagicMock  # noqa: PLC0415

    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    site, cars = await _power_site(hass, **phases)
    cars["a"].site_in_phase_meter = not a_outside
    hass.config.components.add("recorder")
    start = dt_util.utcnow().replace(hour=3, minute=0, second=0, microsecond=0) - datetime.timedelta(days=1)
    ids = [*phases.values(), POWER_A, POWER_B]
    stats = {entity_id: [{"start": start, "mean": 20.0}] for entity_id in phases.values()}
    stats[POWER_A] = [{"start": start, "mean": 3 * 16 * 230.0}]
    stats[POWER_B] = [{"start": start, "mean": 0.0}]
    metadata = {entity_id: (1, {"unit_of_measurement": "A" if entity_id in phases.values() else "W"}) for entity_id in ids}
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job)
    site._check_fuse = judged = MagicMock()
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", MagicMock(return_value=stats)),
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value=metadata),
    ):
        await site._async_refresh_forecast()
    hour = dt_util.as_local(start).hour
    assert site.house_forecast[hour] == ([20.0] * 3 if a_outside else [4.0] * 3)
    judged.assert_called_once()
    fuse_phases = judged.call_args.args[0]
    assert [phase[start.timestamp()] for phase in fuse_phases] == ([36.0] * 3 if a_outside else [20.0] * 3)
    await site.async_stop()


async def test_the_house_forecast_takes_nothing_off_for_a_sensor_shared_by_a_car_inside_and_one_outside(hass: HomeAssistant) -> None:
    """The statistics of the shared sensor hold the outside car's draw too, which the phases never held: like _house(), the
    forecast takes it off for neither car (after a restart before the meter reports, the house is the forecast)."""
    from unittest.mock import MagicMock  # noqa: PLC0415

    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    site, cars = await _power_site(hass, power_b=POWER_A, **phases)
    cars["a"].site_in_phase_meter = False
    hass.config.components.add("recorder")
    start = dt_util.utcnow().replace(hour=3, minute=0, second=0, microsecond=0) - datetime.timedelta(days=1)
    stats = {entity_id: [{"start": start, "mean": 20.0}] for entity_id in phases.values()}
    stats[POWER_A] = [{"start": start, "mean": 3 * 16 * 230.0}]
    metadata = {entity_id: (1, {"unit_of_measurement": "A" if entity_id in phases.values() else "W"}) for entity_id in stats}
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job)
    site._check_fuse = MagicMock()
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", MagicMock(return_value=stats)),
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value=metadata),
    ):
        await site._async_refresh_forecast()
    assert site.house_forecast[dt_util.as_local(start).hour] == [20.0] * 3
    await site.async_stop()


async def test_cars_without_a_power_sensor_do_not_share_one(hass: HomeAssistant) -> None:
    """An outside car without a power sensor must not count the requests of an inside car without one: that car is already in
    the 20 A the meter shows, and the sum would be an overload that is not there (checked again every 21 s)."""
    site, cars = await _phase_site(hass, 20)
    for car in cars.values():
        car.config["charger"]["entity_ids"]["charger_power_entity_id"] = ""
    cars["a"].site_in_phase_meter = False
    site.update_from_result(cars["b"], _result([16, 16, 16]))  # b is inside: its 16 A are in the 20 A measured
    assert site._cars_draw([cars["a"]]) == [0.0, 0.0, 0.0]  # a has no current and no sensor
    site._last_overload.clear()
    site._check_overload()
    assert getattr(cars["b"], "limited", 0) == 0
    assert site._overload_recheck is None
    await site.async_stop()


def test_the_option_is_on_by_default_and_on_the_load_balancing_page() -> None:
    assert const.DEFAULT_CONFIG["site"]["charger_in_phase_meter"] is True
    assert const.OPTION_PATHS["charger_in_phase_meter"] == "site.charger_in_phase_meter"
    assert "charger_in_phase_meter" in const.FLOW_STEPS["load_balancing"]
    # an entry stored before the option existed (or one that stores nothing) keeps the sensors including the charger
    config = const.build_config({})
    assert config["site"]["charger_in_phase_meter"] is True
    assert const.build_config({"charger_in_phase_meter": False})["site"]["charger_in_phase_meter"] is False
