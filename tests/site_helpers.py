"""What the load balancing tests share (test_site*.py): two real cars behind one fuse, and a fake car with its sensors."""
from __future__ import annotations

import time
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner.const import CONF_CIRCUITS
from custom_components.cable_juice_planner.site import RAMP_UP, STALE_SECONDS, CJPSite

from .conftest import MOCK_OPTIONS, async_advance, async_setup, async_unload_and_join, make_entry, make_site_entry, set_source_states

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


def _live_b(site: CJPSite, cars) -> list[float]:
    return site.snapshot_for(cars["b"], dt_util.now().replace(tzinfo=None))["live"]


def _make_stale(hass: HomeAssistant, entity_id: str) -> None:
    """The sensor's last report was longer ago than STALE_SECONDS (same value)."""
    state = hass.states.get(entity_id)
    hass.states.async_remove(entity_id)
    hass.states.async_set(entity_id, state.state, state.attributes, timestamp=time.time() - STALE_SECONDS - 1)


async def _phase_site(hass: HomeAssistant, amps: float):
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, str(amps), {"unit_of_measurement": "A"})
    return await _power_site(hass, **phases)


def _live_a(site: CJPSite, cars) -> list[float]:
    return site.snapshot_for(cars["a"], dt_util.now().replace(tzinfo=None))["live"]


def _result(request: list) -> dict:
    return {"reservation": {}, "request": request, "urgent": False}


def _wish(request: list, wish: list, urgent: bool = False) -> dict:
    return {"reservation": {}, "request": request, "wish": wish, "urgent": urgent}
