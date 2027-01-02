"""The site's phase meter check: the repair of a car whose charger the phase sensors do not show (option on) or do show (option
off). The verdict comes from the charger's steps (engine/energy/phase_meter_watch.py); the option and the load balancing are
never changed. Each repair is raised once, cleared by a verdict that agrees with the option, and dropped when the option changes."""
from __future__ import annotations

import dataclasses
import datetime
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.engine.energy.phase_meter_watch import EVAL_AFTER_S, NOT_SEEN, SEEN
from custom_components.cable_juice_planner.site import (
    ISSUE_PHASE_METER_EXTRA,
    ISSUE_PHASE_METER_MISSING,
    CJPSite,
    measurements,
    phase_meter,
    phase_meter_issue_id,
)

from .conftest import make_site_entry

CHARGER = "sensor.charger_power"
PHASES = ("sensor.l1", "sensor.l2", "sensor.l3")
VOLTAGE_TEST = 230.0
T0 = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)


class MeterCar:
    """The parts of a car the site reads for the phase meter check."""

    def __init__(self, entry_id: str, in_meter: bool = True) -> None:
        self.entry = SimpleNamespace(entry_id=entry_id)
        self.prefix = entry_id
        self.site_priority = 1
        self.site_phase_order = "L1-L2-L3"
        self.config = {"charger": {"charging_phases": 1, "entity_ids": {"charger_power_entity_id": CHARGER}}}
        if not in_meter:
            self.site_in_phase_meter = False


def _at(seconds: float) -> datetime.datetime:
    return T0 + datetime.timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def car_entry(hass: HomeAssistant):
    """The repairs belong to the car's config entry (the issue registry needs a real one)."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="car", data={}, options={})
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch):
    """The site's clock and the reporting time of the sensors, both set by the test."""
    state = {"now": _at(0)}
    monkeypatch.setattr(phase_meter.dt_util, "utcnow", lambda: state["now"])
    # every sensor reports at the evaluation time (after the settling time of the step)
    for module in (phase_meter, measurements):
        monkeypatch.setattr(module, "_reported", lambda _state: state["now"])
    return state


def _site(hass: HomeAssistant, car: MeterCar) -> CJPSite:
    site = CJPSite(hass, make_site_entry(phase_l1_entity_id=PHASES[0], phase_l2_entity_id=PHASES[1], phase_l3_entity_id=PHASES[2]))
    site.members[car.entry.entry_id] = car
    return site


def _set_phases(hass: HomeAssistant, *amps: float) -> None:
    for entity_id, value in zip(PHASES, amps):
        hass.states.async_set(entity_id, str(value), {"unit_of_measurement": "A"})


def _one_step(hass: HomeAssistant, site: CJPSite, clock: dict, index: int, after_phases: tuple[float, float, float]) -> None:
    """A charger step of 2300 W (10 A on 230 V) at 300 s * index, judged EVAL_AFTER_S later."""
    t = 300 * index
    watch = site._meter_watch
    clock["now"] = _at(t - 400)
    _set_phases(hass, 6.0, 0.5, 0.5)
    watch.sample_phases(_at(t - 400), (6.0, 0.5, 0.5))  # before the lag window: the step is judged only with a reading from there
    clock["now"] = _at(t - 30)
    watch.sample_phases(_at(t - 30), (6.0, 0.5, 0.5))
    hass.states.async_set(CHARGER, "0", {"unit_of_measurement": "W"})
    watch.sample_power(CHARGER, _at(t - 30), 0.0)
    hass.states.async_set(CHARGER, "2300", {"unit_of_measurement": "W"})
    clock["now"] = _at(t)
    site._meter_watch.sample_power(CHARGER, _at(t), 2300.0)
    _set_phases(hass, *after_phases)
    clock["now"] = _at(t + EVAL_AFTER_S + 1)
    site._meter_evaluate()


def _issue(hass: HomeAssistant, entry_id: str, issue: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, phase_meter_issue_id(entry_id, issue))


async def test_charger_the_phase_sensors_do_not_show_raises_the_repair_with_the_option_on(hass: HomeAssistant, clock):
    car = MeterCar("car")
    site = _site(hass, car)
    for index in range(3):
        _one_step(hass, site, clock, index, (6.0, 0.5, 0.5))
    assert site._meter_watch.verdict(CHARGER) == NOT_SEEN
    issue = _issue(hass, "car", ISSUE_PHASE_METER_MISSING)
    assert issue is not None
    assert issue.translation_key == ISSUE_PHASE_METER_MISSING
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_placeholders["steps"] == "3"
    assert _issue(hass, "car", ISSUE_PHASE_METER_EXTRA) is None
    # the option is never changed by the check
    assert car.config["charger"]["entity_ids"]["charger_power_entity_id"] == CHARGER


async def test_no_repair_before_three_clean_steps(hass: HomeAssistant, clock):
    car = MeterCar("car")
    site = _site(hass, car)
    for index in range(2):
        _one_step(hass, site, clock, index, (6.0, 0.5, 0.5))
    assert _issue(hass, "car", ISSUE_PHASE_METER_MISSING) is None


async def test_steps_the_phase_sensors_follow_raise_the_extra_repair_with_the_option_off(hass: HomeAssistant, clock):
    car = MeterCar("car", in_meter=False)
    site = _site(hass, car)
    for index in range(3):
        _one_step(hass, site, clock, index, (16.0, 0.5, 0.5))
    assert site._meter_watch.verdict(CHARGER) == SEEN
    assert _issue(hass, "car", ISSUE_PHASE_METER_EXTRA) is not None
    assert _issue(hass, "car", ISSUE_PHASE_METER_MISSING) is None


async def test_steps_the_phase_sensors_follow_clear_the_repair_with_the_option_on(hass: HomeAssistant, clock):
    car = MeterCar("car")
    site = _site(hass, car)
    for index in range(3):
        _one_step(hass, site, clock, index, (6.0, 0.5, 0.5))
    assert _issue(hass, "car", ISSUE_PHASE_METER_MISSING) is not None
    site._set_phase_meter_issue(car, SEEN)
    assert _issue(hass, "car", ISSUE_PHASE_METER_MISSING) is None


async def test_no_conclusion_leaves_the_repair_as_it_is(hass: HomeAssistant, clock):
    car = MeterCar("car")
    site = _site(hass, car)
    for index in range(3):
        _one_step(hass, site, clock, index, (6.0, 0.5, 0.5))
    site._set_phase_meter_issue(car, None)
    assert _issue(hass, "car", ISSUE_PHASE_METER_MISSING) is not None


async def test_the_repair_of_the_other_option_is_removed_when_the_car_joins(hass: HomeAssistant, clock):
    car = MeterCar("car")
    site = _site(hass, car)
    ir.async_create_issue(hass, DOMAIN, phase_meter_issue_id("car", ISSUE_PHASE_METER_EXTRA), is_fixable=False,
                          severity=ir.IssueSeverity.WARNING, translation_key=ISSUE_PHASE_METER_EXTRA)
    site._clear_other_phase_meter_issue(car)  # option on: the extra repair (option off) goes
    assert _issue(hass, "car", ISSUE_PHASE_METER_EXTRA) is None


async def test_a_step_the_phase_sensors_cannot_judge_is_no_evidence(hass: HomeAssistant, clock):
    car = MeterCar("car")
    site = _site(hass, car)
    for index in range(3):
        _one_step(hass, site, clock, index, (11.0, 0.5, 0.5))  # half of what the charger draws: no conclusion
    assert site._meter_watch.verdict(CHARGER) is None
    assert _issue(hass, "car", ISSUE_PHASE_METER_MISSING) is None


async def test_no_site_phase_sensors_means_no_check(hass: HomeAssistant):
    site = CJPSite(hass, make_site_entry(fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1))
    car = MeterCar("car")
    site.members["car"] = car
    site._track_meter()
    assert site._meter_unsub is None
    await site.async_stop()


async def test_a_signed_phase_reading_keeps_its_sign_so_a_crossing_of_zero_is_a_change(hass: HomeAssistant) -> None:
    site = _site(hass, MeterCar("car"))
    _set_phases(hass, -3.5, 0.5, 0.5)
    assert site._phase_amps(VOLTAGE_TEST)[0] == pytest.approx(-3.5)  # noqa: SLF001 - the reading the watch gets
    _set_phases(hass, 3.5, 0.5, 0.5)
    assert site._phase_amps(VOLTAGE_TEST)[0] == pytest.approx(3.5)  # noqa: SLF001


async def test_a_repair_that_is_there_is_not_raised_again_after_a_restart(hass: HomeAssistant, clock, monkeypatch) -> None:
    """After a restart (no verdict remembered) the same verdict must not raise the repair again: an ignored repair stays ignored."""
    car = MeterCar("car")
    site = _site(hass, car)
    ir.async_create_issue(
        hass, DOMAIN, phase_meter_issue_id("car", ISSUE_PHASE_METER_MISSING), config_entry_id="car", is_fixable=False,
        severity=ir.IssueSeverity.WARNING, translation_key=ISSUE_PHASE_METER_MISSING,
    )
    created: list[str] = []
    original = phase_meter.ir.async_create_issue

    def spy(*args, **kwargs):
        created.append(args[2])
        return original(*args, **kwargs)

    monkeypatch.setattr(phase_meter.ir, "async_create_issue", spy)
    for index in range(3):
        _one_step(hass, site, clock, index, (6.0, 0.5, 0.5))
    assert site._meter_watch.verdict(CHARGER) == NOT_SEEN
    assert created == [], "the repair is there already: it is not raised again"
    assert _issue(hass, "car", ISSUE_PHASE_METER_MISSING) is not None


async def test_after_a_restart_the_repair_comes_back_active_when_the_steps_show_the_charger_is_missing(hass: HomeAssistant, clock) -> None:
    """A non-persistent issue loads inactive after a restart (active=False) and async_get_issue still returns it: the repair must
    be created again (reactivated), not left as an inactive entry that never shows."""
    car = MeterCar("car")
    site = _site(hass, car)
    ir.async_create_issue(
        hass, DOMAIN, phase_meter_issue_id("car", ISSUE_PHASE_METER_MISSING), config_entry_id="car", is_fixable=False,
        severity=ir.IssueSeverity.WARNING, translation_key=ISSUE_PHASE_METER_MISSING,
    )
    registry = ir.async_get(hass)
    key = (DOMAIN, phase_meter_issue_id("car", ISSUE_PHASE_METER_MISSING))
    registry.issues[key] = dataclasses.replace(registry.issues[key], active=False)  # the state after a restart
    for index in range(3):
        _one_step(hass, site, clock, index, (6.0, 0.5, 0.5))
    assert site._meter_watch.verdict(CHARGER) == NOT_SEEN
    found = _issue(hass, "car", ISSUE_PHASE_METER_MISSING)
    assert found is not None and found.active, "an inactive entry after a restart is not a repair that shows"


async def test_a_phase_state_change_reaches_the_watch_through_the_listener(hass: HomeAssistant, clock) -> None:
    """The site listens to the phase sensors and the charger's power (_track_meter), not only to the test's own calls."""
    car = MeterCar("car")
    site = _site(hass, car)
    _set_phases(hass, 6.0, 0.5, 0.5)
    hass.states.async_set(CHARGER, "0", {"unit_of_measurement": "W"})
    site._track_meter()  # noqa: SLF001 - the wiring under test
    clock["now"] = _at(0)
    _set_phases(hass, 16.0, 0.5, 0.5)
    await hass.async_block_till_done()
    series = site._meter_watch._series["phases"]  # noqa: SLF001 - the watch's internal key for the three phases
    assert series and series[-1][1] == (16.0, 0.5, 0.5)
    await site.async_stop()


async def test_a_home_battery_keeps_its_sign_in_the_watch(hass: HomeAssistant) -> None:
    """A battery that discharges (negative) and then charges (positive) is a change of its full size: the sign is kept."""
    car = MeterCar("car")
    site = _site(hass, car)
    hass.states.async_set("sensor.home_battery_power", "-3000", {"unit_of_measurement": "W"})
    assert site._signed_watt("sensor.home_battery_power") == -3000  # noqa: SLF001
    hass.states.async_set("sensor.home_battery_power", "3000", {"unit_of_measurement": "W"})
    assert site._signed_watt("sensor.home_battery_power") == 3000  # noqa: SLF001
    await site.async_stop()


async def test_cars_on_one_charger_name_the_counted_car(hass: HomeAssistant, clock) -> None:
    """Cars on one charger share its meter: the car counted for that charger has the repair."""
    first, second = MeterCar("first"), MeterCar("second", in_meter=False)
    site = _site(hass, first)
    site.members[second.entry.entry_id] = second
    site._charger_group = lambda coordinator: "one-charger"  # noqa: SLF001 - both cars use one charger
    site._counted_members = lambda: [first]  # noqa: SLF001 - the car counted for that charger (one per charger, see charger_unit/)
    assert site._member_by_power(CHARGER) is first  # noqa: SLF001
    await site.async_stop()


async def test_cars_on_different_chargers_sharing_one_sensor_name_no_car(hass: HomeAssistant, clock) -> None:
    """Cars on different chargers that share one sensor: the step is not one car's alone, so no repair is named to a car."""
    first, second = MeterCar("first"), MeterCar("second")
    site = _site(hass, first)
    site.members[second.entry.entry_id] = second
    assert site._member_by_power(CHARGER) is None  # noqa: SLF001
    await site.async_stop()


async def test_a_car_with_its_own_sensor_is_named(hass: HomeAssistant, clock) -> None:
    car = MeterCar("car")
    site = _site(hass, car)
    assert site._member_by_power(CHARGER) is car  # noqa: SLF001
    await site.async_stop()
