"""The phase sensors against the total grid power (engine/energy/grid_power_watch.py) and its repair (site/)."""
from __future__ import annotations

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.engine.energy.grid_power_watch import BLOCK_SAMPLES, BLOCKS, GridPowerWatch
from custom_components.cable_juice_planner.site import CJPSite, grid_power_issue_id

from .conftest import make_site_entry
from .site_helpers import _make_stale

TOTAL = "sensor.grid_total"
PHASES = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}


def _feed(watch: GridPowerWatch, total: float, phases: float, blocks: int = BLOCKS) -> bool | None:
    for _ in range(blocks * BLOCK_SAMPLES):
        watch.sample(total, phases)
    return watch.verdict


@pytest.mark.parametrize(
    ("total", "phases", "verdict"),
    [
        (3000, 1000, True),  # a phase is missing
        (-5000, 0, None),  # export, and phase sensors that only show import
        (3000, 3000, False),
        (3000, 2700, False),  # the real voltage is higher than the one that is set
        (1500, 9000, False),  # reactive power, or export on one phase and import on another
        (900, 0, None),  # too little to tell
    ],
)
def test_only_phases_that_show_too_little_are_found(total: float, phases: float, verdict: bool | None) -> None:
    assert _feed(GridPowerWatch(), total, phases) is verdict


def test_it_takes_three_blocks_in_a_row() -> None:
    watch = GridPowerWatch()
    assert _feed(watch, 3000, 1000, BLOCKS - 1) is None
    assert _feed(watch, 3000, 3000, 1) is None
    assert _feed(watch, 3000, 1000) is True
    assert _feed(watch, 3000, 3000, BLOCKS - 1) is True
    assert _feed(watch, 3000, 3000, 1) is False


def _amps(hass: HomeAssistant, *values: float) -> None:
    for entity_id, value in zip(PHASES.values(), values):
        hass.states.async_set(entity_id, str(value), {"unit_of_measurement": "A"})


def _ticks(site: CJPSite, blocks: int = BLOCKS) -> None:
    for _ in range(blocks * BLOCK_SAMPLES):
        site._tick(None)


async def test_the_repair_comes_and_goes(hass: HomeAssistant) -> None:
    entry = make_site_entry(grid_power_entity_id=TOTAL, **PHASES)
    entry.add_to_hass(hass)
    site = CJPSite(hass, entry)
    registry = ir.async_get(hass)
    issue_id = grid_power_issue_id(site.entry.entry_id)
    hass.states.async_set(TOTAL, "6.9", {"unit_of_measurement": "kW"})
    _amps(hass, 10, 0, 0)
    _ticks(site)
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue.translation_placeholders == {"entity": TOTAL, "entities": ", ".join(PHASES.values()), "total": "6900", "phases": "2300"}
    _make_stale(hass, TOTAL)
    _amps(hass, 10, 10, 10)
    _ticks(site)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None  # a sensor that is silent judges nothing
    hass.states.async_set(TOTAL, "6.9", {"unit_of_measurement": "kW"}, force_update=True)
    _ticks(site)
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    await site.async_stop()


@pytest.mark.parametrize("now", [{}, {"grid_power_entity_id": "sensor.another"}, {"grid_power_entity_id": TOTAL}])
async def test_the_repair_goes_when_it_is_about_other_sensors(hass: HomeAssistant, now: dict) -> None:
    entry = make_site_entry(grid_power_entity_id=TOTAL, **PHASES)
    entry.add_to_hass(hass)
    site = CJPSite(hass, entry)
    hass.states.async_set(TOTAL, "6900", {"unit_of_measurement": "W"})
    _amps(hass, 10, 0, 0)
    _ticks(site)
    site.config = {**site.config, "grid_power_entity_id": "", **now}
    site._clear_old_grid_power_issue()
    kept = ir.async_get(hass).async_get_issue(DOMAIN, grid_power_issue_id(entry.entry_id)) is not None
    assert kept is (now.get("grid_power_entity_id") == TOTAL)
    await site.async_stop()
