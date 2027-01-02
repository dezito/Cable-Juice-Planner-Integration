"""Island operation: the grid-available sensor says off, so what the cars draw now is limited by the island limit.

Only an explicit off counts, only the live limit changes (never the plan's hours), and the phase sensors (on the grid side,
a valid 0 A without the grid) are not trusted while islanded: the island limit is what the cars may draw, the house taken off."""
from __future__ import annotations

import time

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.cable_juice_planner.const import DOMAIN, SITE_DEFAULTS, SITE_FIELDS
from custom_components.cable_juice_planner.flow.schema import SITE_SELECTORS, site_options
from custom_components.cable_juice_planner.site import SITE_GRID_OFF, SITE_RELEASE_SECONDS, CJPSite

from .conftest import make_site_entry
from .site_helpers import (
    FakeCar,
    POWER_A,
    STATUS_A,
    W,
    WATT_16A,
    _live_a,
    _power_site,
    _ramped,
    _result,
)

GRID = "binary_sensor.grid_available"
ISLAND = {"grid_available_entity_id": GRID, "offgrid_limit": 10.0}  # fuse 25 A, margin 1 A in _power_site


def _drop_pending(site) -> None:
    """Forget (and cancel) the recalculations scheduled so far."""
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()


def _grid(hass: HomeAssistant, state: str) -> None:
    hass.states.async_set(GRID, state)


async def _island_site(hass: HomeAssistant, state: str | None = "on", **options):
    if state is not None:
        _grid(hass, state)
    site, cars = await _power_site(hass, **{**ISLAND, **options})
    site._read_grid()
    return site, cars


async def test_an_explicit_off_limits_the_live_current_to_the_island_limit(hass: HomeAssistant) -> None:
    site, cars = await _island_site(hass)
    assert not site.islanded()
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]
    _grid(hass, "off")
    site._read_grid()
    assert site.islanded()
    assert _live_a(site, cars) == [9.0, 9.0, 9.0]  # 10 A less the 1 A margin
    _grid(hass, "on")
    site._read_grid()
    assert not site.islanded()
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]
    await site.async_stop()


async def test_a_limit_above_the_fuse_never_raises_it(hass: HomeAssistant) -> None:
    site, cars = await _island_site(hass, "off", offgrid_limit=63.0)
    assert site.islanded() and not site.island_binds()
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]
    # no island text for a limit that changes nothing
    assert site.snapshot_for(cars["a"], dt_util.now().replace(tzinfo=None))["islanded"] is False
    await site.async_stop()


@pytest.mark.parametrize("state", ["unavailable", "unknown"])
async def test_unavailable_and_unknown_change_nothing(hass: HomeAssistant, state) -> None:
    """The inverter's integration often goes unavailable during the outage itself: the last explicit state stays."""
    site, cars = await _island_site(hass, state)
    assert not site.islanded()  # no explicit state yet: no limit (and no limit that would be a guess)
    _grid(hass, "off")
    site._read_grid()
    _grid(hass, state)
    site._read_grid()
    assert site.islanded()
    assert _live_a(site, cars) == [9.0, 9.0, 9.0]
    _grid(hass, "on")
    site._read_grid()
    _grid(hass, state)
    site._read_grid()
    assert not site.islanded()
    await site.async_stop()


async def test_a_missing_sensor_or_no_limit_is_no_island(hass: HomeAssistant) -> None:
    site, cars = await _island_site(hass, None)  # the sensor does not exist
    assert not site.islanded()
    await site.async_stop()
    site, cars = await _island_site(hass, "off", offgrid_limit=0.0)  # no limit set: off means nothing
    assert not site.islanded()
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]
    await site.async_stop()


async def test_the_plan_is_the_same_with_and_without_island_operation(hass: HomeAssistant) -> None:
    """An outage has no known length: only the live limit changes, never the capacity of the planned hours."""
    site, cars = await _island_site(hass)
    now = dt_util.now().replace(tzinfo=None)
    before = site.snapshot_for(cars["b"], now)
    _grid(hass, "off")
    site._read_grid()
    during = site.snapshot_for(cars["b"], now)
    assert during["hour_capacity"] == before["hour_capacity"]
    assert during["live"] != before["live"] and during["islanded"] and not before["islanded"]
    assert site.plan_fuse() == [24.0, 24.0, 24.0]
    await site.async_stop()


async def test_the_grid_side_phase_sensors_are_not_trusted_while_islanded(hass: HomeAssistant) -> None:
    """Without the grid the phase sensors show a valid 0 A. The island limit is what the cars may draw (the house is already
    taken off it): neither the meter's 0 A nor a forecast of net grid import (which a home battery or solar hides) is the house,
    and the check sees the real draw of the chargers."""
    _grid(hass, "on")
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, "0", {"unit_of_measurement": "A"})
    site, cars = await _power_site(hass, **ISLAND, **phases)
    site._read_grid()
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]  # grid connected: the meter says the house draws nothing
    site.house_forecast = {hour: [6.0, 6.0, 6.0] for hour in range(24)}
    _grid(hass, "off")
    site._read_grid()
    assert site._measured() is None and not site._metered()
    assert site._house() == [0.0, 0.0, 0.0]
    assert _live_a(site, cars) == [9.0, 9.0, 9.0]  # 10 A less the margin, whatever the forecast and the meter say
    site.house_forecast = {}
    assert _live_a(site, cars) == [9.0, 9.0, 9.0]  # also without a forecast
    # a charges 16 A while the meter says 0 A: over the island limit, and the last charging car is limited at once
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    site.update_from_result(cars["b"], _result([16, 16, 16]))
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, WATT_16A, W)
    await hass.async_block_till_done()
    assert cars["b"].limited == 1
    await site.async_stop()


async def test_going_into_island_operation_limits_a_car_over_the_limit_at_once(hass: HomeAssistant) -> None:
    """The listener: off while a car draws 16 A on a 10 A island limit limits it without waiting for a sensor event."""
    site, cars = await _island_site(hass)
    await site.async_start()
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    _ramped(site, "a")
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, WATT_16A, W)
    await hass.async_block_till_done()
    assert getattr(cars["b"], "limited", 0) == 0 and getattr(cars["a"], "limited", 0) == 0
    _drop_pending(site)  # what the start and the plan changes scheduled: only the grid event may schedule now
    _grid(hass, "off")
    await hass.async_block_till_done()
    assert site.islanded()
    assert cars["a"].limited == 1  # the last car that charges (a is the only one that requests current)
    assert getattr(cars["b"], "limited", 0) == 0
    assert "a" in site._pending and "b" in site._pending  # every car is recalculated with the island limit
    await site.async_stop()
    # the listener is gone with the site: a later change is not seen
    _grid(hass, "on")
    await hass.async_block_till_done()
    assert site.islanded()


async def test_going_into_island_operation_limits_every_charging_car_not_only_the_last(hass: HomeAssistant) -> None:
    """Two cars at 10 A each (20 A, within the 24 A fuse) on a 9 A island limit: both are limited now, not one after the other
    20 s apart."""
    site, cars = await _island_site(hass)
    await site.async_start()
    site.update_from_result(cars["a"], _result([10, 10, 10]))
    site.update_from_result(cars["b"], _result([10, 10, 10]))
    await hass.async_block_till_done()
    assert getattr(cars["a"], "limited", 0) == 0 and getattr(cars["b"], "limited", 0) == 0
    _drop_pending(site)
    _grid(hass, "off")
    await hass.async_block_till_done()
    assert cars["a"].limited == 1 and cars["b"].limited == 1
    await site.async_stop()


async def test_the_home_battery_gets_no_share_while_islanded(hass: HomeAssistant) -> None:
    """BattMind's main fuse measures on the grid side too: no measurement means no share."""
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, "0", {"unit_of_measurement": "A"})
    site, cars = await _power_site(hass, **ISLAND, **phases)
    _grid(hass, "on")
    site._read_grid()
    assert site.home_battery_share() is not None
    _grid(hass, "off")
    site._read_grid()
    assert site.home_battery_share() is None
    await site.async_stop()


async def test_coming_back_releases_the_limit_and_recalculates(hass: HomeAssistant) -> None:
    site, cars = await _island_site(hass, "off")
    await site.async_start()
    assert site.islanded()
    _drop_pending(site)  # what the start scheduled
    _grid(hass, "on")
    await hass.async_block_till_done()
    assert not site.islanded()
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]
    assert "a" in site._pending and "b" in site._pending  # the cars are recalculated
    await site.async_stop()


async def test_unavailable_through_the_listener_changes_nothing_and_recalculates_nobody(hass: HomeAssistant) -> None:
    site, cars = await _island_site(hass, "on")
    await site.async_start()
    _grid(hass, "off")
    await hass.async_block_till_done()
    assert site.islanded()
    _drop_pending(site)
    for state in ("unavailable", "unknown"):
        _grid(hass, state)
        await hass.async_block_till_done()
        assert site.islanded() and not site._pending
    _grid(hass, "on")
    await hass.async_block_till_done()
    assert not site.islanded() and site._pending
    await site.async_stop()


async def test_a_reload_keeps_an_explicit_off_when_the_sensor_is_unavailable_just_then(hass: HomeAssistant) -> None:
    """A reload (an option saved, BattMind's main fuse changed) during the outage: the new site starts from the last explicit
    state of the same sensor, for a short while, and never from another sensor's or a state that is long gone."""
    site, cars = await _island_site(hass, "off")
    assert site.islanded()
    await site.async_stop()
    assert hass.data[DOMAIN][SITE_GRID_OFF][1] is True
    _grid(hass, "unavailable")
    again = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1, **ISLAND))
    assert again.islanded()  # unavailable: the last explicit state
    assert SITE_GRID_OFF not in hass.data[DOMAIN]  # used once
    # another sensor: nothing carries over
    site, cars = await _island_site(hass, "off")
    await site.async_stop()
    other = CJPSite(hass, make_site_entry(fuse_l1=25, margin=1, grid_available_entity_id="binary_sensor.other", offgrid_limit=10.0))
    assert not other.islanded()
    # too long ago
    site, cars = await _island_site(hass, "off")
    await site.async_stop()
    entity, off, _at = hass.data[DOMAIN][SITE_GRID_OFF]
    hass.data[DOMAIN][SITE_GRID_OFF] = (entity, off, time.monotonic() - SITE_RELEASE_SECONDS - 1)
    assert not CJPSite(hass, make_site_entry(margin=1, **ISLAND)).islanded()
    # no island limit now: nothing carries over, and no stale off waits for a limit set later
    site, cars = await _island_site(hass, "off")
    await site.async_stop()
    _grid(hass, "unavailable")
    assert not CJPSite(hass, make_site_entry(margin=1, grid_available_entity_id=GRID, offgrid_limit=0.0)).islanded()
    # an explicit on after the reload wins
    site, cars = await _island_site(hass, "off")
    await site.async_stop()
    _grid(hass, "on")
    back = CJPSite(hass, make_site_entry(margin=1, **ISLAND))
    back._read_grid()
    assert not back.islanded()


@pytest.mark.parametrize("limit", [float("nan"), float("inf") * -1, -5.0, "x", None, 0])
async def test_an_unreadable_or_negative_limit_is_no_limit(hass: HomeAssistant, limit) -> None:
    site, cars = await _island_site(hass, "off", offgrid_limit=limit)
    assert site.offgrid_limit == 0.0 and not site.islanded()
    assert _live_a(site, cars) == [24.0, 24.0, 24.0]
    await site.async_stop()


async def test_no_listener_without_a_limit(hass: HomeAssistant) -> None:
    site, cars = await _island_site(hass, "on", offgrid_limit=0.0)
    await site.async_start()
    assert site._unsubs == []
    await site.async_stop()


async def test_the_plans_house_fallback_uses_the_real_fuse_while_islanded(hass: HomeAssistant) -> None:
    """With phase sensors that have not measured anything and no forecast the plan counts the whole budget: the real fuse's."""
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    _grid(hass, "off")
    site, cars = await _power_site(hass, **ISLAND, **phases)  # the phase sensors have no state: nothing was measured
    site._read_grid()
    assert site.islanded() and not site._house_measured and not site.house_forecast
    assert site._planned_house(12) == [24.0, 24.0, 24.0] and site.fuse() == [9.0, 9.0, 9.0]
    await site.async_stop()


async def test_a_circuit_never_gets_more_than_the_island_limit(hass: HomeAssistant) -> None:
    site, cars = await _island_site(hass, "off")
    assert site.circuit_amps(["a", "b"]) == [0, 0, 0]
    site.requests["a"] = [16.0, 16.0, 16.0]
    assert site.circuit_amps(["a", "b"]) == [9, 9, 9]
    _grid(hass, "on")
    site._read_grid()
    assert site.circuit_amps(["a", "b"]) == [16, 16, 16]
    await site.async_stop()


async def test_the_site_text_says_island_operation(hass: HomeAssistant) -> None:
    from custom_components.cable_juice_planner.engine.site import Site

    class Engine(Site):
        def __init__(self, island: bool) -> None:
            self._snap = type("Snap", (), {"site": {"islanded": island}})()

        def t(self, key: str, **kwargs) -> str:
            return f"{key}:{sorted(kwargs.items())}"

    assert Engine(True).site_text([16, 16, 16], [9, 9, 9]) == "ui.site.island_limited:[('amps', 9), ('phases', 3)]"
    assert Engine(True).site_text([16, 16, 16], [0, 0, 0]) == "ui.site.island_waiting:[]"
    assert Engine(False).site_text([16, 16, 16], [9, 9, 9]) == "ui.site.limited:[('amps', 9), ('phases', 3)]"
    assert Engine(False).site_text([16, 16, 16], [16, 16, 16]) == ""


def test_the_two_fields_are_part_of_the_site_page() -> None:
    assert "grid_available_entity_id" in SITE_FIELDS and "offgrid_limit" in SITE_FIELDS
    assert SITE_DEFAULTS["grid_available_entity_id"] == "" and SITE_DEFAULTS["offgrid_limit"] == 0.0
    assert set(SITE_SELECTORS) == set(SITE_FIELDS)
    saved = site_options({"grid_available_entity_id": GRID, "offgrid_limit": 8})
    assert saved["grid_available_entity_id"] == GRID and saved["offgrid_limit"] == 8.0
    cleared = site_options({"offgrid_limit": 0})
    assert cleared["grid_available_entity_id"] == "" and cleared["offgrid_limit"] == 0.0


async def _shared_island_site(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, state: str = "on"):
    """Cars a (active) and b on one charger, car c on its own; fuse 25 A, island limit 10 A, margin 1 A."""
    _grid(hass, state)
    site = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1, **ISLAND))
    cars = {"a": FakeCar("a", 1), "b": FakeCar("b", 2), "c": FakeCar("c", 3)}
    for car in cars.values():
        site.register(car)
    monkeypatch.setattr(site, "_charger_group", lambda car: "shared" if car.entry.entry_id in ("a", "b") else car.entry.entry_id)
    monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"], cars["c"]])
    site._read_grid()
    return site, cars


def _live(site, cars, name: str) -> list[float]:
    return site.snapshot_for(cars[name], dt_util.now().replace(tzinfo=None))["live"]


async def test_a_shared_charger_is_counted_once_in_the_island_limit(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """a (active) and b share a charger: while islanded a's request counts once against the island limit, and b, which never
    charges at the same time, is not held back by it (it stands in for the same charger)."""
    site, cars = await _shared_island_site(hass, monkeypatch, "off")
    assert site.islanded()
    site.update_from_result(cars["a"], {"reservation": {}, "request": [6, 6, 6], "urgent": False})
    site.update_from_result(cars["b"], {"reservation": {}, "request": [6, 6, 6], "urgent": False})  # b's old request, not drawn
    _ramped(site, "a")
    _ramped(site, "b")
    assert _live(site, cars, "b") == [9.0, 9.0, 9.0]  # the island limit less the margin; a's 6 A is the same charger
    assert _live(site, cars, "c") == [3.0, 3.0, 3.0]  # 9 A less a's 6 A, counted once (not 12 A for a and b)
    await site.async_stop()


async def test_going_into_island_operation_limits_only_the_cars_that_ask_for_current(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """The idle car of a shared charger asks for nothing: only the charging car is limited at once, every car is recalculated."""
    site, cars = await _shared_island_site(hass, monkeypatch)
    await site.async_start()
    site.update_from_result(cars["a"], {"reservation": {}, "request": [16, 16, 16], "urgent": False})
    await hass.async_block_till_done()
    _drop_pending(site)
    _grid(hass, "off")
    await hass.async_block_till_done()
    assert site.islanded()
    assert cars["a"].limited == 1 and getattr(cars["b"], "limited", 0) == 0 and getattr(cars["c"], "limited", 0) == 0
    assert set(site._pending) == {"a", "b", "c"}
    await site.async_stop()


async def test_the_hours_of_a_shared_charger_are_planned_the_same_with_and_without_the_island(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Capacity per hour is the fuse less the largest reservation of every other charger ahead: a and b reserve the charger once
    (the larger one, not the sum), the island limit (a live limit only) does not change it."""
    site, cars = await _shared_island_site(hass, monkeypatch)
    now = dt_util.now().replace(tzinfo=None)
    hour = now.replace(minute=0, second=0, microsecond=0)
    for name, amps in (("a", 16), ("b", 10), ("c", 8)):
        site.update_from_result(cars[name], {"reservation": {hour: [amps] * 3}, "request": [0, 0, 0], "urgent": False})
    capacity = {name: site.snapshot_for(cars[name], now)["hour_capacity"][hour] for name in cars}
    # a and b: nothing ahead on another charger; c: 24 A less the shared charger's 16 A (the larger of the two, not 26 A)
    assert capacity == {"a": [24.0] * 3, "b": [24.0] * 3, "c": [8.0] * 3}
    _grid(hass, "off")
    site._read_grid()
    assert site.islanded()
    assert {name: site.snapshot_for(cars[name], now)["hour_capacity"][hour] for name in cars} == capacity
    await site.async_stop()
