"""Load balancing: several cars behind one main fuse (site config entry)."""
from __future__ import annotations

import asyncio
import datetime
from unittest.mock import patch
from types import SimpleNamespace

import pytest

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.charger_unit import async_set_charger
from custom_components.cable_juice_planner.const import CONF_CHARGER_ENTITIES, CONF_DEFAULT_CHARGER
from custom_components.cable_juice_planner.const import CONF_CIRCUITS, DOMAIN, SITE_SENSORS
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.site import SITE_RELEASE_SECONDS, CJPSite, update_circuits

from .conftest import CHARGER_STATUS, MOCK_OPTIONS, async_advance, async_setup, make_site_entry, register_charger, set_source_states
from .site_helpers import CHARGER_B_STATUS, SETTLED, FakeCar, _amps, _result, _settle, _setup_two_cars, _unload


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
