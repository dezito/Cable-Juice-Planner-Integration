"""Load balancing: several cars behind one main fuse (site config entry)."""
from __future__ import annotations

import asyncio
import datetime
import time
from unittest.mock import patch
from types import SimpleNamespace

import pytest

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.charger_unit import async_set_charger
from custom_components.cable_juice_planner.const import CONF_CHARGER_ENTITIES, CONF_DEFAULT_CHARGER
from custom_components.cable_juice_planner.const import CONF_CIRCUITS, DOMAIN, SITE_SENSORS
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.site import (
    OVERLOAD_THROTTLE,
    RAMP_UP,
    SHOWN_SECONDS,
    SITE_RELEASE_SECONDS,
    STALE_CHECK_SECONDS,
    STALE_SECONDS,
    CJPSite,
    update_circuits,
)

from .conftest import (
    CHARGER_STATUS,
    MOCK_OPTIONS,
    async_advance,
    async_setup,
    async_unload_and_join,
    make_entry,
    make_site_entry,
    register_charger,
    set_source_states,
)

EV_B_LEVEL = "sensor.ev_b_battery_level"
CHARGER_B_STATUS = "sensor.charger_b_status"


def _amps(hass: HomeAssistant, prefix: str) -> list[int]:
    return [int(hass.states.get(f"sensor.cjp_{prefix}_charger_phase_{i}_amps").state) for i in (1, 2, 3)]


SETTLED = 20  # s: _settle() can pass a mark of the clock ahead of time, and the next interval is counted from there


async def _settle(hass: HomeAssistant) -> None:
    """Let the site recalculate the cars behind a changed plan (15 s delay) until nothing changes."""
    for _ in range(4):
        await async_advance(hass, 16)
        await hass.async_block_till_done(wait_background_tasks=True)


async def _setup_two_cars(
    hass: HomeAssistant, b_level: float = 60, circuits: list | None = None
) -> tuple[MockConfigEntry, MockConfigEntry, MockConfigEntry]:
    set_source_states(hass, charger_status="awaiting_start")
    hass.states.async_set(EV_B_LEVEL, str(b_level), {"unit_of_measurement": "%", "device_class": "battery"})
    hass.states.async_set(CHARGER_B_STATUS, "awaiting_start")
    site = make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1, **({CONF_CIRCUITS: circuits} if circuits else {}))
    await async_setup(hass, site)
    car_a = make_entry("a", {**MOCK_OPTIONS, "site_priority": 1})
    car_b = make_entry("b", {**MOCK_OPTIONS, "site_priority": 2, "usable_battery_level_entity_id": EV_B_LEVEL, "status_entity_id": CHARGER_B_STATUS})
    await async_setup(hass, car_a)
    await async_setup(hass, car_b)
    await _settle(hass)
    return site, car_a, car_b


async def _unload(hass: HomeAssistant, *entries: MockConfigEntry) -> None:
    for entry in entries:
        await async_unload_and_join(hass, entry)


async def test_site_sensors(hass: HomeAssistant) -> None:
    set_source_states(hass)
    site = make_site_entry()
    await async_setup(hass, site)
    for key in SITE_SENSORS:
        assert hass.states.get(f"sensor.cjp_{key}") is not None, key
    # fuse 25 A - 1 A margin, no house sensors, no cars
    assert float(hass.states.get("sensor.cjp_site_available_l1").state) == 24.0
    await hass.config_entries.async_unload(site.entry_id)


async def test_cars_register_with_the_site(hass: HomeAssistant) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    members = hass.data[DOMAIN]["site"].members
    assert set(members) == {car_a.entry_id, car_b.entry_id}
    assert hass.data[DOMAIN]["site"].order() == [car_a.entry_id, car_b.entry_id]
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
async def test_lower_priority_gets_what_is_left(hass: HomeAssistant) -> None:
    """Both cars want 3 x 16 A (manual charging = max), the fuse allows 24 A per phase."""
    site, car_a, car_b = await _setup_two_cars(hass)
    assert _amps(hass, "a") == [16, 16, 16]
    assert _amps(hass, "b") == [8, 8, 8]
    assert float(hass.states.get("sensor.cjp_site_available_l1").state) == 0.0
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
async def test_urgent_car_overtakes(hass: HomeAssistant) -> None:
    """Car b under its daily minimum (30 %) charges first despite the lower priority."""
    site, car_a, car_b = await _setup_two_cars(hass, b_level=10)
    assert hass.data[DOMAIN]["site"].order() == [car_b.entry_id, car_a.entry_id]
    assert _amps(hass, "b") == [16, 16, 16]
    assert _amps(hass, "a") == [8, 8, 8]
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
async def test_fuse_budget_respected_after_cron(hass: HomeAssistant) -> None:
    """Both cars recalculate in the same cron minute; the sum must stay within 24 A per phase."""
    site, car_a, car_b = await _setup_two_cars(hass, b_level=10)
    for cron in range(1, 4):
        # the cron trigger is rescheduled from the fired time, so each run fires 5 min later
        await async_advance(hass, cron * 5 * 60 + SETTLED)
        await _settle(hass)
        total = [a + b for a, b in zip(_amps(hass, "a"), _amps(hass, "b"))]
        assert max(total) <= 24, (cron, total)
    assert _amps(hass, "b") == [16, 16, 16]
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
async def test_unloading_the_site_releases_the_limit(hass: HomeAssistant) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    await hass.config_entries.async_unload(site.entry_id)
    await _settle(hass)
    await hass.services.async_call(DOMAIN, "enforce_planning", {"config_entry_id": car_b.entry_id}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _amps(hass, "b") == [16, 16, 16]
    await _unload(hass, car_a, car_b)


@pytest.mark.usefixtures("charges_at_max")
async def test_reloading_the_site_never_gives_both_cars_the_fuse(hass: HomeAssistant) -> None:
    """A changed site option reloads it: no car may take the whole fuse while the new site learns what the others have."""
    site, car_a, car_b = await _setup_two_cars(hass)
    seen: list[tuple[int, int]] = []

    @callback
    def changed(_event) -> None:
        seen.append((_amps(hass, "a")[0], _amps(hass, "b")[0]))

    unsub = async_track_state_change_event(hass, [f"sensor.cjp_{car}_charger_phase_1_amps" for car in ("a", "b")], changed)
    assert await hass.config_entries.async_reload(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _settle(hass)
    unsub()
    assert all(a + b <= 24 for a, b in seen), seen
    assert (_amps(hass, "a"), _amps(hass, "b")) == ([16, 16, 16], [8, 8, 8])
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
async def test_a_removed_site_releases_the_cars_by_itself(hass: HomeAssistant) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    await hass.config_entries.async_unload(site.entry_id)
    await async_advance(hass, SITE_RELEASE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _amps(hass, "b") == [16, 16, 16]
    await _unload(hass, car_a, car_b)


@pytest.mark.usefixtures("charges_at_max")
async def test_a_car_reloaded_after_the_site_went_gets_no_job_on_its_old_instance(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    old = car_a.runtime_data
    await hass.config_entries.async_unload(site.entry_id)
    assert await hass.config_entries.async_reload(car_a.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert old.started is False
    await async_advance(hass, SITE_RELEASE_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "cannot schedule new futures" not in caplog.text
    await _unload(hass, car_a, car_b)


def _circuit(hass: HomeAssistant, prefix: str) -> tuple[list[int], list[str] | None]:
    attributes = hass.states.get(f"sensor.cjp_{prefix}_charger_action").attributes
    amps = [attributes[f"circuit_phase_{i}_amps"] for i in (1, 2, 3)]
    # the blueprint triggers on the decision: it must carry the circuit sum too
    assert f"circuit {'/'.join(map(str, amps))} A" in attributes["decision"]
    return amps, attributes.get("circuit_chargers")


@pytest.mark.usefixtures("charges_at_max")
async def test_cars_on_one_circuit_publish_the_sum(hass: HomeAssistant) -> None:
    """Two chargers behind one circuit (Easee master): both cars publish the sum, so the master's
    automation sets the circuit for both (16 A + 8 A per phase)."""
    easee_a = register_charger(hass, CHARGER_STATUS, "Easee A")
    easee_b = register_charger(hass, CHARGER_B_STATUS, "Easee B")
    site, car_a, car_b = await _setup_two_cars(hass, circuits=[[easee_a, easee_b]])
    assert _amps(hass, "a") == [16, 16, 16]
    assert _amps(hass, "b") == [8, 8, 8]
    assert _circuit(hass, "a") == ([24, 24, 24], ["a", "b"])
    assert _circuit(hass, "b") == ([24, 24, 24], ["a", "b"])
    cars = hass.states.get("sensor.cjp_site_available_l1").attributes["cars"]
    assert [car["circuit"] for car in cars] == [["a", "b"], ["a", "b"]]
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
async def test_the_charger_limit_lowers_a_car_and_leaves_the_rest_to_the_car_behind(hass: HomeAssistant) -> None:
    """A 16 A car on a charger limited to 10 A never asks for more; the other car gets what is left of 24 A."""
    site, car_a, car_b = await _setup_two_cars(hass)
    charger = hass.config_entries.async_get_entry(car_a.data[CONF_DEFAULT_CHARGER])
    async_set_charger(hass, charger, charger.data[CONF_CHARGER_ENTITIES], {"charging_max_amp": 10.0})
    await hass.async_block_till_done(wait_background_tasks=True)
    await _settle(hass)
    assert car_a.options["charging_max_amp"] == MOCK_OPTIONS.get("charging_max_amp", car_a.options.get("charging_max_amp"))  # the car keeps its own
    assert _amps(hass, "a") == [10, 10, 10]
    assert _amps(hass, "b") == [14, 14, 14]
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
async def test_a_charger_limited_to_one_phase_asks_current_on_one_phase_only(hass: HomeAssistant) -> None:
    """A 3-phase car on a charger limited to 1 phase asks for L1 only, so the car behind gets more on L2 and L3."""
    site, car_a, car_b = await _setup_two_cars(hass)
    charger = hass.config_entries.async_get_entry(car_a.data[CONF_DEFAULT_CHARGER])
    async_set_charger(hass, charger, charger.data[CONF_CHARGER_ENTITIES], {"charging_phases": 1.0})
    await hass.async_block_till_done(wait_background_tasks=True)
    await _settle(hass)
    assert car_a.runtime_data.config["charger"]["charging_phases"] == 1.0
    amps = _amps(hass, "a")
    assert amps[0] == 16 and not any(amps[1:])
    assert _amps(hass, "b")[0] == 8  # what is left of 24 A on L1
    await _unload(hass, car_a, car_b, site)


@pytest.mark.usefixtures("charges_at_max")
async def test_without_a_circuit_each_car_keeps_its_own_limit(hass: HomeAssistant) -> None:
    site, car_a, car_b = await _setup_two_cars(hass)
    assert _circuit(hass, "a") == ([16, 16, 16], None)
    assert _circuit(hass, "b") == ([8, 8, 8], None)
    await _unload(hass, car_a, car_b, site)


# --------------------------------------------------------------------------- #
# CJPSite logic with stand-in cars (deterministic, no worker jobs)
# --------------------------------------------------------------------------- #


class FakeCar:
    def __init__(self, entry_id: str, priority: int, phases: int = 3) -> None:
        self.entry = SimpleNamespace(entry_id=entry_id)
        self.prefix = entry_id
        self.site_priority = priority
        self.site_phase_order = "L1-L2-L3"
        self.config = {"charger": {"charging_phases": phases, "entity_ids": {}}}
        self.attributes: dict = {}
        self.signal = f"test_site_car_{entry_id}"
        self.recalculated = 0

    def async_site_recalculate(self) -> None:
        self.recalculated += 1

    def async_site_limit(self) -> None:
        self.limited = getattr(self, "limited", 0) + 1

    def canonical_status(self, value):
        return value  # no states of the charger blueprint (coordinator/status_states.py)


@pytest.fixture
async def fake_site(hass: HomeAssistant):
    site = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1))
    cars = {"a": FakeCar("a", 1), "b": FakeCar("b", 2)}
    for car in cars.values():
        site.register(car)
    yield site, cars
    await site.async_stop()


@pytest.fixture
async def shared_charger_site(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch):
    """Cars a (active) and b on one charger, car c on its own."""
    site = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1))
    cars = {"a": FakeCar("a", 1), "b": FakeCar("b", 2), "c": FakeCar("c", 3)}
    for car in cars.values():
        site.register(car)
    monkeypatch.setattr(site, "_charger_group", lambda car: "shared" if car.entry.entry_id in ("a", "b") else car.entry.entry_id)
    monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"], cars["c"]])
    yield site, cars
    await site.async_stop()


async def test_the_cars_of_one_charger_reserve_it_once(shared_charger_site) -> None:
    site, cars = shared_charger_site
    hour = dt_util.now().replace(tzinfo=None, minute=0, second=0, microsecond=0)
    for name, amps in (("a", 16), ("b", 10)):
        site.update_from_result(cars[name], {"reservation": {hour: [amps] * 3}, "request": [0, 0, 0], "urgent": False})
    now = dt_util.now().replace(tzinfo=None)
    # the car on its own charger: the most one of the two reserved, not the sum
    assert site.snapshot_for(cars["c"], now)["hour_capacity"][hour] == [8.0, 8.0, 8.0]
    # the car behind on the same charger: they never charge at the same time
    assert site.snapshot_for(cars["b"], now)["hour_capacity"][hour] == [24.0, 24.0, 24.0]


async def test_the_active_car_is_not_limited_by_the_other_car_of_its_charger(shared_charger_site) -> None:
    site, cars = shared_charger_site
    site.update_from_result(cars["a"], {"reservation": {}, "request": [16, 16, 16], "urgent": False})
    now = dt_util.now().replace(tzinfo=None)
    assert site.snapshot_for(cars["b"], now)["live"] == [24.0, 24.0, 24.0]
    assert site.snapshot_for(cars["c"], now)["live"] == [8.0, 8.0, 8.0]


@pytest.mark.parametrize(("phases_b", "unknown", "house"), [(3, True, [8.0, 8.0, 8.0]), (1, True, [24.0, 24.0, 24.0]), (1, False, [8.0, 8.0, 8.0])])
async def test_unlike_cars_with_none_chosen_take_nothing_off_the_house(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, phases_b: int, unknown: bool, house: list[float]
) -> None:
    """Which phases a shared charger draws on is not known: nothing is taken off a phase it may not use."""
    site = CJPSite(hass, make_site_entry(phase_l1_entity_id="sensor.l1", phase_l2_entity_id="sensor.l2", phase_l3_entity_id="sensor.l3"))
    cars = [FakeCar("a", 1), FakeCar("b", 2, phases=phases_b)]
    for car in cars:
        car.config["charger"].update(power_voltage=230.0, charging_max_amp=16, entity_ids={"charger_power_entity_id": "sensor.shared_power"})
        site.register(car)
        site.requests[car.entry.entry_id] = [0.0, 0.0, 0.0]
    monkeypatch.setattr(site, "_charger_group", lambda car: "shared")
    monkeypatch.setattr(site, "_counted_members", lambda: [cars[0]])
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.charger_source", lambda *_: ("a", unknown))
    for phase in (1, 2, 3):
        hass.states.async_set(f"sensor.l{phase}", "24", {"unit_of_measurement": "A"})
    hass.states.async_set("sensor.shared_power", "11040", {"unit_of_measurement": "W"})

    assert site._house() == house
    await site.async_stop()


@pytest.mark.parametrize("unknown", [False, True])
async def test_a_shared_chargers_overdraw_stays_on_the_chosen_cars_phase(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, unknown: bool
) -> None:
    site = CJPSite(hass, make_site_entry())
    cars = [FakeCar("a", 1, phases=1), FakeCar("b", 2, phases=3)]
    for car in cars:
        car.config["charger"].update(power_voltage=230.0, charging_max_amp=16, entity_ids={"charger_power_entity_id": "sensor.shared_power"})
        site.register(car)
    site.requests.update({"a": [6.0, 0.0, 0.0], "b": [0.0, 0.0, 0.0]})
    monkeypatch.setattr(site, "_charger_group", lambda car: "shared")
    monkeypatch.setattr(site, "_counted_members", lambda: [cars[0]])
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.charger_source", lambda *_: ("a", unknown))
    hass.states.async_set("sensor.shared_power", "3680", {"unit_of_measurement": "W"})

    for draw in (site._ahead_draw(cars[0]), site._cars_draw()):
        if unknown:
            assert draw[1] > 0.0 and draw[2] > 0.0
        else:
            assert [round(a, 1) for a in draw] == [15.4, 0.0, 0.0]  # all of it above the margin on its own phase
    await site.async_stop()


async def test_site_order_by_priority_then_urgency(fake_site) -> None:
    site, cars = fake_site
    assert site.order() == ["a", "b"]
    site.update_from_result(cars["b"], {"reservation": {}, "request": [8, 8, 8], "urgent": True})
    assert site.order() == ["b", "a"]
    assert site.behind("b") == ["a"]


async def test_site_signals_when_initial_calculation_is_ready(fake_site) -> None:
    site, _cars = fake_site
    waiter = asyncio.create_task(site.async_wait_started())
    await asyncio.sleep(0)
    assert not waiter.done()

    await site.async_start()
    await waiter
    assert waiter.done()


async def test_site_capacity_for_the_car_behind(fake_site) -> None:
    site, cars = fake_site
    site.update_from_result(cars["a"], {"reservation": {}, "request": [16, 16, 16], "urgent": False})
    now = dt_util.now().replace(tzinfo=None)
    assert site.snapshot_for(cars["b"], now)["live"] == [8.0, 8.0, 8.0]
    assert site.snapshot_for(cars["a"], now)["live"] == [24.0, 24.0, 24.0]


async def test_changed_plan_recalculates_the_cars_behind(fake_site) -> None:
    site, cars = fake_site
    hour = dt_util.now().replace(tzinfo=None, minute=0, second=0, microsecond=0)
    site.update_from_result(cars["a"], {"reservation": {hour: [16, 16, 16]}, "request": [0, 0, 0], "urgent": False})
    assert "b" in site._pending


async def test_car_turning_urgent_is_recalculated_itself(fake_site) -> None:
    site, cars = fake_site
    site.update_from_result(cars["b"], {"reservation": {}, "request": [8, 8, 8], "urgent": True})
    assert "b" in site._pending


async def test_changed_request_recalculates_the_cars_behind(fake_site) -> None:
    site, cars = fake_site
    site.update_from_result(cars["a"], {"reservation": {}, "request": [8, 8, 8], "urgent": False})
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()
    site.update_from_result(cars["a"], {"reservation": {}, "request": [16, 16, 16], "urgent": False})
    assert "b" in site._pending


async def test_unchanged_result_recalculates_nobody(fake_site) -> None:
    """Recalculations stop when the results stop changing (no ping-pong between the cars)."""
    site, cars = fake_site
    result = {"reservation": {}, "request": [16, 16, 16], "urgent": False}
    site.update_from_result(cars["a"], result)
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()
    site.update_from_result(cars["a"], dict(result))
    assert site._pending == {}


# --------------------------------------------------------------------------- #
# Current a car ahead was given but doesn't draw goes to the cars behind
# --------------------------------------------------------------------------- #

POWER_A = "sensor.fake_power_a"
POWER_B = "sensor.fake_power_b"
STATUS_A = "sensor.fake_status_a"
STATUS_B = "sensor.fake_status_b"
WATT_16A = str(3 * 16 * 230)
W = {"unit_of_measurement": "W"}


def _powered(car: FakeCar, power: str, status: str) -> FakeCar:
    car.config["charger"].update({"power_voltage": 230.0, "entity_ids": {"charger_power_entity_id": power, "status_entity_id": status}})
    return car


async def _power_site(hass: HomeAssistant, power_b: str = POWER_B, **site_options):
    for entity_id in (POWER_A, POWER_B):
        hass.states.async_set(entity_id, "0", W)
    for entity_id in (STATUS_A, STATUS_B):
        hass.states.async_set(entity_id, "ready_to_charge")
    site = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1, **site_options))
    cars = {"a": _powered(FakeCar("a", 1), POWER_A, STATUS_A), "b": _powered(FakeCar("b", 2), power_b, STATUS_B)}
    for car in cars.values():
        site.register(car)
    return site, cars


def _ramped(site: CJPSite, entry_id: str) -> None:
    """The car ahead got its current longer ago than the ramp-up."""
    site._raised_at[entry_id] -= RAMP_UP + 1
    site._given[entry_id] = [(at - RAMP_UP - 1, *given) for at, *given in site._given[entry_id]]


def _long_drawn(site: CJPSite) -> None:
    """The cars have drawn what they draw now for longer than the phase sensors need to show it (test_site_sensor_lag.py)."""
    site._note_draws()
    for entry_id, noted in site._draws.items():
        site._draws[entry_id] = [(time.monotonic() - SHOWN_SECONDS - 1, noted[-1][1])]


def _live_b(site: CJPSite, cars) -> list[float]:
    return site.snapshot_for(cars["b"], dt_util.now().replace(tzinfo=None))["live"]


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


def _make_stale(hass: HomeAssistant, entity_id: str) -> None:
    """The sensor's last report was longer ago than STALE_SECONDS (same value)."""
    state = hass.states.get(entity_id)
    hass.states.async_remove(entity_id)
    hass.states.async_set(entity_id, state.state, state.attributes, timestamp=time.time() - STALE_SECONDS - 1)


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


async def test_a_sensor_going_silent_limits_the_car_behind_without_an_event(hass: HomeAssistant) -> None:
    """b took a's unused current; a's sensors stop reporting (no event at all): the timed check counts a with its request
    again and limits b."""
    site, cars = await _b_took_a_current(hass)
    with patch("custom_components.cable_juice_planner.site.STALE_SECONDS", -1):  # every report is now too old
        await async_advance(hass, STALE_CHECK_SECONDS + 1)
        await hass.async_block_till_done()
    assert cars["b"].limited == 1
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


async def test_unequal_requests_on_one_power_sensor_are_counted_exactly(hass: HomeAssistant) -> None:
    """a 3 x 10 A and b 1 x 14 A on one sensor, both drawing what they were given: 24/10/10 A, nothing extra."""
    site, cars = await _power_site(hass, power_b=POWER_A)
    site.update_from_result(cars["a"], _result([10, 10, 10]))
    site.update_from_result(cars["b"], _result([14, 0, 0]))
    hass.states.async_set(POWER_A, str((30 + 14) * 230), W)
    await hass.async_block_till_done()
    assert site._cars_draw() == [24.0, 10.0, 10.0]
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


async def _phase_site(hass: HomeAssistant, amps: float):
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, str(amps), {"unit_of_measurement": "A"})
    return await _power_site(hass, **phases)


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


def _live_a(site: CJPSite, cars) -> list[float]:
    return site.snapshot_for(cars["a"], dt_util.now().replace(tzinfo=None))["live"]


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


async def test_circuit_sum_is_at_most_the_fuse(circuit_site) -> None:
    """b got the 16 A a doesn't draw: the circuit limit stays at the fuse, so it holds both if a starts."""
    site, cars = circuit_site
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    site.update_from_result(cars["b"], _result([16, 16, 16]))
    assert site.circuit_amps(["a", "b"]) == [24, 24, 24]


# --------------------------------------------------------------------------- #
# Shared circuit (chargers behind one circuit limit, e.g. an Easee master)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("circuits", "own", "selected", "expected"),
    [
        # the car's circuit is replaced by the new choice
        ([["a", "b"], ["c", "d"]], {"a"}, ["a", "e"], [["c", "d"], ["a", "e"]]),
        # a charger moved from another circuit leaves it (a charger is on one circuit only)
        ([["c", "d", "e"]], {"a"}, ["a", "c"], [["d", "e"], ["a", "c"]]),
        ([["c", "d"]], {"a"}, ["a", "c"], [["a", "c"]]),
        # cleared from one car: gone for every car of it
        ([["a", "b"]], {"b"}, [], []),
        # a circuit needs two chargers
        ([], {"a"}, ["a"], []),
        # a car without a circuit changes nothing
        ([["c", "d"]], {"a"}, [], [["c", "d"]]),
    ],
)
def test_update_circuits(circuits, own, selected, expected) -> None:
    assert update_circuits(circuits, own, selected) == expected


@pytest.fixture
async def circuit_site(hass: HomeAssistant):
    """Cars a and b share a circuit, c has its own charger."""
    site = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1, **{CONF_CIRCUITS: [["easee_a", "easee_b"]]}))
    cars = {"a": FakeCar("a", 1), "b": FakeCar("b", 2), "c": FakeCar("c", 3)}
    for car in cars.values():
        site.register(car)
    site.devices.update({"a": {"easee_a"}, "b": {"easee_b", "shelly_b"}, "c": {"easee_c"}})
    yield site, cars
    await site.async_stop()


def _result(request: list) -> dict:
    return {"reservation": {}, "request": request, "urgent": False}


async def test_circuit_sum_reaches_every_car_of_it(hass: HomeAssistant, circuit_site) -> None:
    site, cars = circuit_site
    signals = []

    @callback
    def _signal(key) -> None:
        signals.append(key)

    async_dispatcher_connect(hass, cars["a"].signal, _signal)
    cars["b"].site_phase_order = "L2-L3-L1"  # b's L1 is grid L2
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    site.update_from_result(cars["b"], _result([6, 0, 0]))
    # car a was patched when b changed, so the master's automation sees it at once
    assert signals == ["charger_action"]
    assert [cars["a"].attributes["charger_action"][f"circuit_phase_{i}_amps"] for i in (1, 2, 3)] == [16, 22, 16]
    assert cars["a"].attributes["charger_action"]["circuit_chargers"] == ["a", "b"]
    assert site.circuit_patch(cars["b"]) is False  # b was patched by its own update
    assert cars["b"].attributes["charger_action"]["circuit_phase_2_amps"] == 22
    assert site.circuit_patch(cars["b"]) is False  # unchanged
    assert site.circuit_members("c") == []
    assert site.circuit_patch(cars["c"]) is False
    assert cars["c"].attributes == {}


async def test_the_car_that_publishes_has_the_new_circuit_sum_when_the_other_cars_of_it_are_told(hass: HomeAssistant, circuit_site) -> None:
    """A car on the same charger reads the publisher's circuit values: it must not be told before they are the new ones."""
    site, cars = circuit_site
    seen = []

    @callback
    def _signal(key) -> None:
        seen.append(cars["a"].attributes["charger_action"]["circuit_phase_1_amps"])

    async_dispatcher_connect(hass, cars["b"].signal, _signal)
    site.update_from_result(cars["b"], _result([6, 0, 0]))
    seen.clear()
    assert site.update_from_result(cars["a"], _result([10, 0, 0])) is True
    assert seen == [16]  # 10 of its own and 6 of b's, not the 6 of before
    assert site.update_from_result(cars["a"], _result([10, 0, 0])) is False  # unchanged: the car's own sensor is not refreshed again


async def test_circuit_is_zero_when_nobody_on_it_charges(circuit_site) -> None:
    site, cars = circuit_site
    site.update_from_result(cars["a"], _result([0, 0, 0]))
    site.update_from_result(cars["b"], _result([0, 0, 0]))
    site.update_from_result(cars["c"], _result([16, 16, 16]))
    site.circuit_patch(cars["a"])
    assert [cars["a"].attributes["charger_action"][f"circuit_phase_{i}_amps"] for i in (1, 2, 3)] == [0, 0, 0]


async def test_circuit_with_one_loaded_car_is_no_circuit(circuit_site) -> None:
    site, cars = circuit_site
    site.unregister("b")
    assert site.circuit_members("a") == []


async def test_the_snapshot_says_whether_the_charger_is_on_a_circuit_of_the_site_entry(hass: HomeAssistant) -> None:
    """The option that closes a circuit at a stop never applies to a charger on a circuit of the site options. The answer
    comes from the site entry's options (not from the loaded site), and is True when it cannot be told."""
    from custom_components.cable_juice_planner.coordinator.data import CoordinatorData  # noqa: PLC0415

    easee_a = register_charger(hass, "sensor.car_a_power", "Easee A")
    register_charger(hass, "sensor.car_c_power", "Easee C")
    car = lambda power: SimpleNamespace(hass=hass, config={"charger": {"entity_ids": {"charger_power_entity_id": power}}})  # noqa: E731
    car_a, car_c, car_none = car("sensor.car_a_power"), car("sensor.car_c_power"), car("")
    linked = lambda who: CoordinatorData._circuit_linked(who)  # noqa: E731

    assert linked(car_a) is False  # no site entry
    site = make_site_entry()
    site.add_to_hass(hass)  # never set up: nothing is loaded
    assert (linked(car_a), linked(car_none)) == (False, False)  # a site without circuits
    # a circuit with a charger that has no car here: the site would not count it, so it is linked all the same
    hass.config_entries.async_update_entry(site, options={**site.options, CONF_CIRCUITS: [[easee_a, "easee_without_a_car"]]})
    # car_none: no charger entity with a device, so whether its charger is on that circuit cannot be told
    assert (linked(car_a), linked(car_c), linked(car_none)) == (True, False, True)
    with patch("custom_components.cable_juice_planner.site.charger_devices", side_effect=RuntimeError("registry")):
        assert linked(car_c) is True  # cannot be told: never closed


async def test_first_charging_car_on_the_circuit_decides_the_phases(circuit_site) -> None:
    site, cars = circuit_site
    now = dt_util.now().replace(tzinfo=None)
    assert site.snapshot_for(cars["b"], now)["circuit_phases"] is None  # nobody ahead charges
    site.update_from_result(cars["a"], _result([6, 0, 0]))
    assert site.snapshot_for(cars["b"], now)["circuit_phases"] == 1
    assert site.circuit_phases("a") is None  # nobody ahead of a
    assert site.circuit_phases("c") is None  # not on the circuit
    site.update_from_result(cars["a"], _result([16, 16, 16]))
    assert site.circuit_phases("b") == 3
    # a charger that only charges on one phase is not switched by the circuit
    cars["a"].config["charger"]["charging_phases"] = 1
    site.update_from_result(cars["a"], _result([16, 0, 0]))
    assert site.circuit_phases("b") is None


def _clamp_engine(live: list, circuit_phases: int | None, charging_phases: int = 3) -> CJPEngine:
    options = {
        **const.default_options(),
        "charging_phases": float(charging_phases),
        "charging_max_amp": 16.0,
        "power_voltage": 230.0,
        "charging_single_phase_min_amp": 6.0,
        "charging_single_phase_max_amp": 16.0,
        "charging_three_phase_min_amp": 6.0,
    }
    engine = CJPEngine(const.build_config(options), "cjp_test", {})
    engine._snap = SimpleNamespace(site={"live": live, "circuit_phases": circuit_phases})
    return engine


@pytest.mark.parametrize(
    ("requested", "circuit_phases", "charging_phases", "expected"),
    [
        ([16, 16, 16], None, 3, [16, 16, 16]),
        # the car ahead charges on 1 phase: only 1 phase for this car
        ([16, 16, 16], 1, 3, [16, 0, 0]),
        # 1 phase solar while the car ahead charges on 3 phases: 3 x 6 A is more than asked, so wait
        ([6, 0, 0], 3, 3, [0, 0, 0]),
        ([10, 10, 10], 3, 3, [10, 10, 10]),
        # a 1 phase charger is not switched by the circuit
        ([16, 0, 0], 3, 1, [16, 0, 0]),
    ],
)
def test_site_clamp_keeps_to_the_circuit_phases(requested, circuit_phases, charging_phases, expected) -> None:
    engine = _clamp_engine([24.0, 24.0, 24.0], circuit_phases, charging_phases)
    assert engine.site_clamp(requested) == expected


@pytest.mark.parametrize(
    ("meta_unit", "expected"),
    # HA converts power to W and current to A (the units asked for), whatever the recorded or the state's unit
    [("W", 1150 / 230), ("kW", 1150 / 230), ("A", 1150), ("mA", 1150), (None, None)],
)
async def test_house_forecast_uses_the_recorded_unit(hass: HomeAssistant, meta_unit, expected) -> None:
    """Right after a restart the phase sensors have no state yet: the unit comes from the statistics.
    Watts read as amps (the bug) left no current for the cars."""
    from unittest.mock import MagicMock  # noqa: PLC0415

    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    site = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1, **phases))
    site.house_forecast = {3: [1.0, 1.0, 1.0]}
    hass.config.components.add("recorder")
    start = dt_util.utcnow().replace(hour=3, minute=0, second=0, microsecond=0) - datetime.timedelta(days=1)
    stats = {entity_id: [{"start": start, "mean": 1150.0}] for entity_id in phases.values()}
    metadata = {entity_id: (1, {"unit_of_measurement": meta_unit}) for entity_id in phases.values()} if meta_unit else {}
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job)
    during = MagicMock(return_value=stats)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", during),
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value=metadata),
    ):
        await site._async_refresh_forecast()
    assert during.call_args.args[5] == {"power": "W", "electric_current": "A", "apparent_power": "VA"}
    hour = dt_util.as_local(start).hour
    if expected is None:
        # unknown unit: the previous forecast is kept
        assert site.house_forecast == {3: [1.0, 1.0, 1.0]}
    else:
        assert site.house_forecast[hour] == [round(expected, 2)] * 3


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


async def test_two_cars_with_always_charge_share_the_main_fuse(hass: HomeAssistant) -> None:
    """Both always want 3 x 16 A and the fuse allows 24 A: the first by priority takes its 16, the other the rest."""
    site, car_a, car_b = await _setup_two_cars(hass)
    for prefix in ("a", "b"):
        await hass.services.async_call(
            "select", "select_option", {"entity_id": f"select.cjp_{prefix}_charging_method", "option": "always"}, blocking=True
        )
    await async_advance(hass, 6)  # the debounced recalculation of a changed setting
    await _settle(hass)
    assert _amps(hass, "a") == [16, 16, 16], _amps(hass, "a")
    assert _amps(hass, "b") == [8, 8, 8], _amps(hass, "b")
    await _unload(hass, car_a, car_b, site)


# --------------------------------------------------------------------------- #
# The home battery's share of the phases (BattMind's main fuse protection)
# --------------------------------------------------------------------------- #

WATT_8A = str(3 * 8 * 230)


async def _battery_site(hass: HomeAssistant, house: float = 5, **site_options):
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, str(house), {"unit_of_measurement": "A"})
    return await _power_site(hass, **phases, **site_options)


def _wish(request: list, wish: list, urgent: bool = False) -> dict:
    return {"reservation": {}, "request": request, "wish": wish, "urgent": urgent}


async def test_home_battery_first_may_take_what_the_cars_draw(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    assert "home_battery_priority" not in site.config  # BattMind's main fuse has it and passes it in
    assert site.home_battery_share() == [0.0, 0.0, 0.0]  # the default: battery first
    assert site.home_battery_share("not a priority") == [0.0, 0.0, 0.0]  # an unknown one: the default
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx([16.0, 16.0, 16.0])
    # at most what the car was given: CJP can't limit a draw above it
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16]))
    assert site.home_battery_share() == pytest.approx([8.0, 8.0, 8.0])
    # a car that charges without having been given current (without a rule, by itself) gives nothing
    site.update_from_result(cars["a"], _wish([0, 0, 0], [0, 0, 0]))
    assert site.home_battery_share() == [0.0, 0.0, 0.0]
    # a draw that is not known now gives the battery nothing (no stale reading)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    _ramped(site, "a")  # past the ramp-up: the first minutes of a raise keep the not yet drawn current free, see below
    _make_stale(hass, POWER_A)
    assert site.home_battery_share() == [0.0, 0.0, 0.0]
    await site.async_stop()


async def test_home_battery_first_leaves_the_current_a_car_was_just_given_and_does_not_draw_yet(hass: HomeAssistant) -> None:
    """A car that was just given 16 A and has not started to draw: a battery that starts now would take current the car draws
    a minute later, and the phase would go above the fuse less the margin. During the ramp-up the not yet drawn part is kept
    free; the battery still takes what the car draws."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    assert site.home_battery_share() == pytest.approx([-16.0, -16.0, -16.0])  # nothing drawn yet
    hass.states.async_set(POWER_A, WATT_8A, W)
    # the 8 A it does not draw yet are kept free (not offset by the 8 A it draws: BattMind's start only sees a phase below 0)
    assert site.home_battery_share() == pytest.approx([-8.0, -8.0, -8.0])
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx([16.0, 16.0, 16.0])  # all drawn: nothing left to keep free
    # a reading that is not known now keeps all of it free, like a car ahead of the battery
    _make_stale(hass, POWER_A)
    assert site.home_battery_share() == pytest.approx([-16.0, -16.0, -16.0])
    # past the ramp-up a car that draws less than it was given for good (tapering, full) holds nothing back
    hass.states.async_set(POWER_A, WATT_8A, W)
    _ramped(site, "a")
    assert site.home_battery_share() == pytest.approx([8.0, 8.0, 8.0])
    # a new raise (a higher request) opens the ramp-up again: 8 A drawn of the 16 A it is given now
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16]))
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    assert site.home_battery_share() == pytest.approx([-8.0, -8.0, -8.0])
    # a car ahead of the battery (cars first) is not changed by it
    assert site.home_battery_share("cars_first") == pytest.approx([-8.0, -8.0, -8.0])
    await site.async_stop()


async def test_what_one_car_draws_does_not_cancel_the_current_another_car_was_just_given(hass: HomeAssistant) -> None:
    """BattMind sees the sum per phase: the 16 A car a draws must not hide that car b was just given 8 A it does not draw yet
    (the incident: a charging car, a car that starts and the battery's start in the same minute)."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    _ramped(site, "a")
    assert site.home_battery_share() == pytest.approx([16.0, 16.0, 16.0])  # a alone: the battery may take it
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))
    hass.states.async_set(POWER_B, "0", W)
    assert site.home_battery_share() == pytest.approx([-8.0, -8.0, -8.0])  # not +8: b's 8 A are kept free
    _ramped(site, "b")
    assert site.home_battery_share() == pytest.approx([16.0, 16.0, 16.0])  # b past its ramp-up draws nothing for good
    await site.async_stop()


async def test_a_charger_a_little_under_its_setpoint_does_not_hide_what_the_cars_draw(hass: HomeAssistant) -> None:
    """A charger draws 15.8 A of the 16 A it was given: 0.2 A kept free is the charger's tolerance, not a reservation, so the
    battery still gets what the cars draw (a charging battery would else be cut instead of the car limited)."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16], urgent=True))
    hass.states.async_set(POWER_A, str(3 * 158 * 23), W)  # 15.8 A, just raised
    assert site.home_battery_share() == pytest.approx([15.6, 15.6, 15.6])
    _ramped(site, "a")
    assert site.home_battery_share() == pytest.approx([15.8, 15.8, 15.8])
    # an urgent car that draws 15.8 of its wish of 16 A: the other car's draw (8 A) is not hidden by its 0.2 A either
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))
    _ramped(site, "b")
    hass.states.async_set(POWER_B, WATT_8A, W)
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([7.8, 7.8, 7.8])
    # more than the tolerance is a reservation: the other car's 8 A do not cancel it
    hass.states.async_set(POWER_A, str(3 * 150 * 23), W)  # 15 A of 16 A
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([-1.0, -1.0, -1.0])
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()
    await site.async_stop()


async def test_two_cars_in_their_ramp_up_keep_what_they_do_not_draw_yet_free(hass: HomeAssistant) -> None:
    """The midnight case: both cars were given current within the ramp-up, one draws all of it and the other nothing yet. The
    sum of the draws and the reservations is +8 A, but the battery must see a phase below 0."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    hass.states.async_set(POWER_B, "0", W)
    assert site.home_battery_share() == pytest.approx([-8.0, -8.0, -8.0])
    # urgent cars first: the urgent car b keeps what it asks for, the draw of the other car does not cancel it
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8], urgent=True))
    _ramped(site, "a")
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([-8.0, -8.0, -8.0])
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()
    await site.async_stop()


async def test_a_power_sensor_two_cars_share_gives_the_battery_nothing(hass: HomeAssistant) -> None:
    """One reading shows both cars: it can't be split, so a car behind gives nothing and a car ahead keeps all it wants."""
    site, cars = await _battery_site(hass)
    _powered(cars["b"], POWER_A, STATUS_B)
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    # just given the current: not known how much of it each draws, so it all stays free for the ramp-up (8 A each)
    assert site.home_battery_share() == pytest.approx([-16.0, -16.0, -16.0])
    _ramped(site, "a")
    _ramped(site, "b")
    assert site.home_battery_share() == [0.0, 0.0, 0.0]
    assert site.home_battery_share("cars_first") == pytest.approx([-16.0, -16.0, -16.0])
    await site.async_stop()


async def test_cars_first_keeps_room_for_what_a_car_wants_and_does_not_draw_yet(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_8A, W)
    assert site.home_battery_share("cars_first") == pytest.approx([-8.0, -8.0, -8.0])
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share("cars_first") == pytest.approx([0.0, 0.0, 0.0])
    # without a fresh reading the whole wish stays free
    _make_stale(hass, POWER_A)
    assert site.home_battery_share("cars_first") == pytest.approx([-16.0, -16.0, -16.0])
    # a car that stopped wants nothing
    site.update_from_result(cars["a"], _wish([0, 0, 0], [0, 0, 0]))
    assert site.home_battery_share("cars_first") == [0.0, 0.0, 0.0]
    await site.async_stop()


async def test_a_result_without_a_wish_counts_its_request(hass: HomeAssistant) -> None:
    """A car that has not published its wish yet (e.g. right after an update) keeps what it was given free."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _result([10, 10, 10]))
    assert site.home_battery_share("cars_first") == pytest.approx([-10.0, -10.0, -10.0])
    site.unregister("a")
    assert "a" not in site.wishes and site.home_battery_share("cars_first") == [0.0, 0.0, 0.0]
    await site.async_stop()


async def test_urgent_cars_first_puts_only_urgent_cars_ahead_of_the_battery(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16], urgent=True))
    site.update_from_result(cars["b"], _wish([8, 8, 8], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_8A, W)
    hass.states.async_set(POWER_B, WATT_8A, W)
    # a (urgent) keeps its 8 A more free; what b (behind the battery) draws does not cancel it: BattMind's start sees a phase below 0
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([-8.0, -8.0, -8.0])
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16], urgent=False))
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([16.0, 16.0, 16.0])
    await site.async_stop()


async def test_a_car_outside_the_phase_meter_counts_what_the_sensors_never_saw(hass: HomeAssistant) -> None:
    """BattMind's room from the phase sensors already holds an outside car's current: behind the battery it gives nothing
    more, and what it draws above what it was given (which CJP can't limit) is taken off; ahead of it, all it wants is kept."""
    site, cars = await _battery_site(hass)
    cars["a"].site_in_phase_meter = False
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    _ramped(site, "a")
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx([0.0, 0.0, 0.0])
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    # 48 A on the sensor less 10 % of the 24 A given (the voltage) spread over 3 phases is 15.2 A, less the 8 A given
    assert site.home_battery_share() == pytest.approx([-7.2, -7.2, -7.2])
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16]))
    hass.states.async_set(POWER_A, "0", W)
    assert site.home_battery_share("cars_first") == pytest.approx([-16.0, -16.0, -16.0])
    await site.async_stop()


async def test_the_home_battery_share_needs_the_meter(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    _make_stale(hass, "sensor.grid_l2")
    assert site.home_battery_share() is None
    await site.async_stop()


async def test_the_wishes_survive_a_reload_of_the_site(hass: HomeAssistant) -> None:
    """A reload (e.g. a change of BattMind's main fuse) keeps what the cars wanted until they are calculated again."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([0, 0, 0], [16, 16, 16]))
    await site.async_stop()
    again = CJPSite(hass, make_site_entry(**{**site.config}))
    for car in cars.values():
        again.register(car)
    assert again.wishes["a"] == [16.0, 16.0, 16.0]
    assert again.home_battery_share("cars_first") == pytest.approx([-16.0, -16.0, -16.0])
    await again.async_stop()
    hass.data.get(DOMAIN, {}).pop("site_handover", None)


@pytest.mark.parametrize(
    ("in_meter", "mixed", "battery_first", "cars_first"),
    [
        # the charger's sensor shows the car on it: behind the battery a gives the 8 A it was given of its 16 A, ahead of it
        # a draws more than it wishes for, so nothing more is kept free
        (True, False, [8.0, 8.0, 8.0], [0.0, 0.0, 0.0]),
        # its cars charge on different phases: the car chosen may not be the one plugged in (a 1-phase car's 16 A spread
        # over a's 3 phases is room on two phases nobody frees), so nothing given, all a wants kept free
        (True, True, [0.0, 0.0, 0.0], [-8.0, -8.0, -8.0]),
        # outside the meter the charger's draw is taken off once (48 A less 10 % of the 24 A given over 3 phases is 15.2 A):
        # behind what it draws above the 8 A a was given, ahead all of it
        (False, False, [-7.2, -7.2, -7.2], [-15.2, -15.2, -15.2]),
    ],
)
async def test_the_cars_of_a_shared_charger_count_once_for_the_home_battery(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, in_meter: bool, mixed: bool, battery_first: list, cars_first: list
) -> None:
    """a is on the charger, b is away from it (it asks for nothing and wishes for nothing): the charger counts once."""
    site, cars = await _battery_site(hass)
    _powered(cars["b"], POWER_A, STATUS_A)  # one charger: one power sensor
    monkeypatch.setattr(site, "_charger_group", lambda car: "shared")
    monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"]])
    monkeypatch.setattr(site, "_mixed_phases", lambda car: mixed)
    for car in cars.values():
        car.site_in_phase_meter = in_meter
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    site.update_from_result(cars["b"], _wish([0, 0, 0], [0, 0, 0]))
    _ramped(site, "a")
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx(battery_first)
    assert site.home_battery_share("cars_first") == pytest.approx(cars_first)
    await site.async_stop()


async def test_only_the_car_on_a_shared_charger_gives_its_draw_to_the_home_battery(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Right after the car on the charger changed, the other may still have what it was given: the charger's draw is
    given once, by the car that stands for it."""
    site, cars = await _battery_site(hass)
    _powered(cars["b"], POWER_A, STATUS_A)
    monkeypatch.setattr(site, "_charger_group", lambda car: "shared")
    monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"]])
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))  # not calculated since a came on the charger
    _ramped(site, "a")
    _ramped(site, "b")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx([8.0, 8.0, 8.0])
    await site.async_stop()


@pytest.mark.parametrize(
    ("phases", "mixed"),
    [
        ([3, 3], False),
        ([3, None], False),  # not set: the default 3 phases
        ([3, 1], True),  # e.g. a 1-phase car that can use the charger and is on another one now
        ([3, "x"], True),  # can't be read: not sure
    ],
)
async def test_the_cars_that_can_use_a_charger_tell_whether_its_phases_are_sure(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, phases: list, mixed: bool
) -> None:
    site, cars = await _battery_site(hass)
    candidates = [SimpleNamespace(options={} if value is None else {"charging_phases": value}) for value in phases]
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.current_charger_id", lambda entry: "charger_x")
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.candidate_cars", lambda _hass, charger_id: candidates)
    cars["a"].entry.data = {}
    assert site._candidates_mixed(cars["a"]) is mixed
    # a car without a charger: nothing to compare
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.current_charger_id", lambda entry: None)
    assert site._candidates_mixed(cars["a"]) is False
    await site.async_stop()


@pytest.mark.parametrize("case", ["guest", "meter_disagrees", "other_charger", "candidate_elsewhere"])
async def test_a_charger_whose_phases_are_not_sure_gives_the_home_battery_nothing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """a gets 8 A and its charger's sensor shows 16 A a phase: where it may be another car or another phase, nothing."""
    site, cars = await _battery_site(hass)
    _powered(cars["b"], POWER_A, STATUS_A)
    if case == "other_charger":
        # b is on another charger that has the same sensor (it shows both); a's charger is shared with a car not here
        monkeypatch.setattr(site, "_charger_group", lambda car: "shared" if car is cars["a"] else "other")
        monkeypatch.setattr(site, "_group_members", lambda car: [car])
        monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"], cars["b"]])
    else:
        monkeypatch.setattr(site, "_charger_group", lambda car: "shared")
        monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"]])
    if case == "guest":
        # a guest's car charges as a, on phases nobody knows
        cars["a"].entry.data = {}
        monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.charger_guest", lambda _hass, entry: entry.entry_id == "a")
    if case == "meter_disagrees":
        cars["b"].site_in_phase_meter = False  # the cars of the charger do not agree whether the phase sensors measure it
    if case == "candidate_elsewhere":
        # a car with other phases that can use the charger is on another one now: it may be the one plugged in here
        monkeypatch.setattr(site, "_candidates_mixed", lambda car: True)
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    site.update_from_result(cars["b"], _wish([0, 0, 0], [0, 0, 0]))
    _ramped(site, "a")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == [0.0, 0.0, 0.0]
    await site.async_stop()


@pytest.mark.parametrize(
    ("charger_data", "car_data", "share"),
    [
        # a guest's car is plugged in on a's own charger (not shared) and charges as a: its phases are not known
        ({const.CONF_GUEST: True, const.CONF_ACTIVE_CAR: "a"}, None, [0.0, 0.0, 0.0]),
        # no guest: a counts with what its charger's sensor shows, at most the 8 A it was given
        ({}, None, [8.0, 8.0, 8.0]),
        # the guest charges as another car: a is on its charger itself
        ({const.CONF_GUEST: True, const.CONF_ACTIVE_CAR: "other"}, None, [8.0, 8.0, 8.0]),
        # a car without a charger: nothing to ask, no error
        ({const.CONF_GUEST: True, const.CONF_ACTIVE_CAR: "a"}, {}, [8.0, 8.0, 8.0]),
    ],
)
async def test_a_guest_on_a_cars_own_charger_gives_the_home_battery_nothing(
    hass: HomeAssistant, charger_data: dict, car_data: dict | None, share: list
) -> None:
    """With Home Assistant's real config entries: the charger entry says a guest's car is plugged in."""
    site, cars = await _battery_site(hass)
    charger = MockConfigEntry(domain=DOMAIN, data=charger_data, entry_id="charger_a")
    charger.add_to_hass(hass)
    # the car's entry is not added: no other car can use its charger, which is not shared
    cars["a"].entry = MockConfigEntry(
        domain=DOMAIN, entry_id="a", data={CONF_DEFAULT_CHARGER: "charger_a"} if car_data is None else car_data
    )
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    _ramped(site, "a")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx(share)
    await site.async_stop()


async def test_the_home_battery_share_follows_the_charger_phase_order(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    cars["a"].site_phase_order = "L2-L3-L1"
    cars["a"].config["charger"]["charging_phases"] = 1
    site.update_from_result(cars["a"], _wish([16, 0, 0], [16, 0, 0]))
    hass.states.async_set(POWER_A, str(16 * 230), W)
    assert site.home_battery_share() == pytest.approx([0.0, 16.0, 0.0])
    await site.async_stop()
