"""The load balancing's limits in the engine without Home Assistant: the capacity of the car, the circuit limit and the closed circuit."""
from __future__ import annotations

import datetime
import functools

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine, Snapshot

from .engine_helpers import (
    ALL_FREE,
    DAY,
    ONE_PHASE,
    OPEN_CIRCUIT,
    OPTIONS,
    PLUGGED_IN,
    TEXTS,
    THREE_PHASES,
    UNPLUGGED,
    _circuit_amps,
    _phase_run,
    _site_snapshot,
    run,
    snapshot,
)


def test_site_live_capacity_limits_amps() -> None:
    """Load balancing: only 10 A per phase left on the grid connection."""
    site = {"live": [10.0, 10.0, 10.0], "hour_capacity": {}, "urgent_hours": 12.0}
    engine, result = run(12, settings={"allow_manual_charging_now": True}, site=site, **PLUGGED_IN)
    assert engine.charger_action == "charge"
    assert [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)] == [10, 10, 10]
    assert result.site["request"] == [10, 10, 10]
    # what the plan asked for before the site's limit (BattMind keeps it free for a car ahead of the home battery)
    assert result.site["wish"] == [16, 16, 16]


def test_site_without_capacity_waits() -> None:
    site = {"live": [0.0, 0.0, 0.0], "hour_capacity": {}, "urgent_hours": 12.0}
    engine, result = run(12, settings={"allow_manual_charging_now": True}, site=site, **PLUGGED_IN)
    assert [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)] == [0, 0, 0]
    # stopped by the site, not by the plan: it still wants its current (BattMind keeps it free with cars first)
    assert engine.charger_action == "stop" and result.site["request"] == [0, 0, 0]
    assert result.site["wish"] == [16, 16, 16]


def test_a_plan_that_does_not_charge_wishes_nothing() -> None:
    site = {"live": [16.0, 16.0, 16.0], "hour_capacity": {}, "urgent_hours": 12.0}
    engine, result = run(12, level=60, settings={"charging_method": "weekly"}, site=site, **PLUGGED_IN)
    assert engine.charger_action == "stop" and result.site["wish"] == [0, 0, 0]


def test_site_urgent_when_under_daily_minimum() -> None:
    site = {"live": [16.0, 16.0, 16.0], "hour_capacity": {}, "urgent_hours": 12.0}
    _, result = run(12, level=10, settings={"charging_method": "weekly"}, site=site, **PLUGGED_IN)
    assert result.site["urgent"] is True
    _, result = run(12, level=60, settings={"charging_method": "weekly"}, site=site, **PLUGGED_IN)
    assert result.site["urgent"] is False


# --- load balancing: the circuit limit is never below what the charger is given -----------------------------------
# A 3 phase solar step is a low current (6 A); moved to 1 phase it is a high one (16 A). The circuit limit has to follow.

L2_FULL = {"live": [16, 4, 16], "circuit_phases": None}


@pytest.mark.parametrize(
    ("watt", "settings", "site"),
    [
        (4140, {}, L2_FULL),
        (4830, {}, L2_FULL),
        (4140, {"allow_manual_charging_solar": True}, L2_FULL),
        (4140, {}, {"live": [16, 16, 16], "circuit_phases": 1}),
    ],
    ids=["solar 6 A step", "solar 7 A step", "manual solar only", "circuit on one phase"],
)
def test_the_circuit_limit_follows_a_charge_the_load_balancing_moves_to_one_phase(
    monkeypatch: pytest.MonkeyPatch, watt: int, settings: dict, site: dict
) -> None:
    engine, run = _phase_run(monkeypatch)
    assert run(0, watt, site=site, **settings) == ONE_PHASE
    assert engine.current_circuit_amps == ONE_PHASE


def test_the_circuit_limit_follows_when_the_site_job_moves_the_charge(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch)
    assert run(0, 4140, site=ALL_FREE) == THREE_PHASES
    assert engine.current_circuit_amps == THREE_PHASES
    for minute, site, expected in ((1, L2_FULL, ONE_PHASE), (2, ALL_FREE, THREE_PHASES)):
        result = engine.run_job(_site_snapshot(site, minute), engine.site_limit)
        assert result.error is None, result.error
        assert (engine.current_charging_amps, engine.current_circuit_amps) == (expected, expected)


def test_the_circuit_limit_follows_a_held_test_current(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = _phase_run(monkeypatch)
    result = engine.run_job(_site_snapshot(L2_FULL), engine.charger_test_hold, "charge", 6, 3, 120)
    assert result.error is None, result.error
    assert result.value["published"] == ONE_PHASE
    assert engine.current_circuit_amps == ONE_PHASE


@pytest.mark.parametrize(
    ("watt", "settings", "live", "expected"),
    [
        (0, {"allow_manual_charging_now": True}, [10, 10, 10], [10, 10, 10]),
        (0, {"allow_manual_charging_now": True}, [16, 4, 16], ONE_PHASE),
        (6900, {}, [16, 16, 16], [10, 10, 10]),
        (6900, {}, [8, 8, 8], [8, 8, 8]),
        (4140, {}, [0, 0, 0], [0, 0, 0]),
    ],
    ids=["max charging, fewer amps", "max charging, one phase", "solar, free", "solar, fewer amps", "site stop"],
)
def test_the_circuit_limit_is_unchanged_where_it_was_already_right(
    monkeypatch: pytest.MonkeyPatch, watt: int, settings: dict, live: list, expected: list
) -> None:
    engine, run = _phase_run(monkeypatch, {"inverter_discharging_power_limit": 11000.0})
    assert run(0, watt, site={"live": live, "circuit_phases": None}, **settings) == expected
    assert engine.current_circuit_amps == expected


def test_a_limited_circuit_is_always_exactly_what_the_charger_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the load balancing changes: the circuit allows the charger's current, and never more than the site has."""
    engine, _ = _phase_run(monkeypatch)
    limited_cases = 0
    for requested in ([6, 6, 6], [7, 7, 7], [16, 16, 16], [13, 0, 0]):
        for live in ([16, 16, 16], [16, 4, 16], [10, 10, 10], [7, 16, 16], [4, 16, 16], [6, 0, 0], [0, 0, 0]):
            for circuit in (requested, [16, 16, 16]):
                job = functools.partial(engine._apply_site_limit, list(circuit), list(requested))
                result = engine.run_job(_site_snapshot({"live": live, "circuit_phases": None}), job)
                assert result.error is None, result.error
                published, charger = result.value
                if charger != requested:
                    limited_cases += 1
                    assert published == charger, (requested, live, circuit)
                    assert all(amps <= free for amps, free in zip(published, live)), (requested, live)
                else:
                    assert published == circuit, (requested, live, circuit)
    assert limited_cases > 20


# --- a stop leaves the circuit open, also when there is a solar surplus --------------------------------------------


@pytest.mark.parametrize(
    ("settings", "car", "level"),
    [
        ({}, PLUGGED_IN, 40),
        ({"solar_charging": True}, PLUGGED_IN, 95),
        ({"solar_charging": True}, UNPLUGGED, 40),
        ({"allow_manual_charging_solar": True}, UNPLUGGED, 40),
    ],
    ids=["every rule off", "battery at the max level", "solar, unplugged", "manual solar only, unplugged"],
)
@pytest.mark.parametrize("site", [None, ALL_FREE], ids=["no load balancing", "load balancing"])
def test_a_stop_with_a_solar_surplus_leaves_the_circuit_open(
    monkeypatch: pytest.MonkeyPatch, settings: dict, car: dict, level: int, site: dict | None
) -> None:
    """The surplus asks for 6 A on 3 phases, but nothing charges: the circuit must not be left at that step (a charger
    set by its circuit would be held there until the next change)."""
    engine, _ = _phase_run(monkeypatch)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 0)), level=level, settings=settings, site=site, **car)
    snap.states["sensor.solar"] = "5000"
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda: (4140.0, 4140.0))
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert (engine.charger_action, engine.current_charging_amps) == ("stop", [0, 0, 0])
    assert engine.current_circuit_amps == OPEN_CIRCUIT
    assert [int(a) for a in _circuit_amps(result)] == OPEN_CIRCUIT


def test_selling_the_surplus_in_an_expensive_hour_leaves_the_circuit_open(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {"enable_selling_during_expensive_hours": True, "production_price": -1.0})
    monkeypatch.setattr(engine, "is_solar_production_available", lambda *_: True)
    assert run(datetime.datetime.combine(DAY, datetime.time(18, 0)), 4140) == [0, 0, 0]
    sold = TEXTS["ui.charge_if_needed.solar_production_but_expensive"].split("{")[0]
    assert engine.charger_action == "stop" and engine.last_charging_rule_text.startswith(sold)
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_manual_solar_charging_without_a_surplus_leaves_the_circuit_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """A car on the charger at night with manual solar-only on: nothing charges, so the circuit is not closed either."""
    engine, run = _phase_run(monkeypatch)
    assert run(0, 0, allow_manual_charging_solar=True) == [0, 0, 0]
    assert engine.charger_action == "stop"
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_a_one_phase_chargers_open_circuit_has_one_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {"charging_phases": 1.0})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 3000, solar_charging=False) == [0, 0, 0]  # a surplus, but no rule that charges
    assert engine.current_circuit_amps == [16, 0, 0]


# --- close the circuit at a stop: only when the user said the charger is alone on its circuit --------------------------
# Easee resets the charger's own limit at every plug-in but not the circuit's: a closed circuit keeps a car that starts by
# itself from charging. Off by default, so every stop above still leaves the circuit open.

CLOSED_CIRCUIT = [0, 0, 0]
CLOSE_CIRCUIT = {"close_circuit_on_stop": True}
STOP_CASES = pytest.mark.parametrize(
    ("settings", "car", "level"),
    [
        ({}, PLUGGED_IN, 40),
        ({"solar_charging": True}, PLUGGED_IN, 95),
        ({"solar_charging": True}, UNPLUGGED, 40),
        ({"allow_manual_charging_solar": True}, UNPLUGGED, 40),
        ({"allow_manual_charging_now": True}, UNPLUGGED, 40),
    ],
    ids=["every rule off", "battery at the max level", "solar, unplugged", "manual solar only, unplugged", "manual, unplugged"],
)


def _stop_with_a_surplus(
    monkeypatch: pytest.MonkeyPatch, options: dict, settings: dict, car: dict, level: int, site: dict | None, linked: bool = False
):
    """The same stops as test_a_stop_with_a_solar_surplus_leaves_the_circuit_open, with the options given."""
    engine, _ = _phase_run(monkeypatch, options)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, 0)), level=level, settings=settings, site=site, circuit_linked=linked, **car)
    snap.states["sensor.solar"] = "5000"
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda: (4140.0, 4140.0))
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert (engine.charger_action, engine.current_charging_amps) == ("stop", [0, 0, 0])
    return engine, result


def test_closing_the_circuit_at_a_stop_is_off_by_default_and_on_the_charger_specs_page() -> None:
    assert const.DEFAULT_CONFIG["charger"]["close_circuit_on_stop"] is False
    assert const.OPTION_PATHS["close_circuit_on_stop"] == "charger.close_circuit_on_stop"
    assert "close_circuit_on_stop" in const.FLOW_STEPS["charger_specs"]
    # an entry stored before the option existed keeps the circuit open
    assert const.build_config({})["charger"]["close_circuit_on_stop"] is False
    assert const.build_config(CLOSE_CIRCUIT)["charger"]["close_circuit_on_stop"] is True


@STOP_CASES
@pytest.mark.parametrize("site", [None, ALL_FREE], ids=["no load balancing", "load balancing"])
def test_a_stop_closes_the_circuit_when_the_charger_is_alone_on_it(
    monkeypatch: pytest.MonkeyPatch, settings: dict, car: dict, level: int, site: dict | None
) -> None:
    engine, result = _stop_with_a_surplus(monkeypatch, CLOSE_CIRCUIT, settings, car, level, site)
    assert engine.current_circuit_amps == CLOSED_CIRCUIT
    assert [int(a) for a in _circuit_amps(result)] == CLOSED_CIRCUIT


@STOP_CASES
def test_a_charger_on_a_linked_circuit_is_never_closed_by_the_option(
    monkeypatch: pytest.MonkeyPatch, settings: dict, car: dict, level: int
) -> None:
    """The site decides a linked circuit, and it may hold a charger that has no car here: it stays open. The site does not
    have to be loaded for that: the snapshot's circuit_linked comes from the site entry's options."""
    for site in (None, ALL_FREE):
        engine, result = _stop_with_a_surplus(monkeypatch, CLOSE_CIRCUIT, settings, car, level, site, linked=True)
        assert engine.current_circuit_amps == OPEN_CIRCUIT
        assert [int(a) for a in _circuit_amps(result)] == OPEN_CIRCUIT


def test_a_snapshot_that_cannot_tell_never_closes_the_circuit() -> None:
    """A real snapshot says True when the coordinator cannot judge it, and so does an engine without a snapshot."""
    assert Snapshot.__dataclass_fields__["circuit_linked"].default is True
    engine = CJPEngine(const.build_config({**OPTIONS, **CLOSE_CIRCUIT}), "cjp_test", TEXTS)
    assert engine._snap is None
    assert engine._stop_circuit_amps() == engine._max_amps()


@pytest.mark.parametrize("value", [False, "yes", 1, None], ids=["off", "text", "one", "none"])
def test_only_an_explicit_true_closes_the_circuit(monkeypatch: pytest.MonkeyPatch, value) -> None:
    engine, _ = _stop_with_a_surplus(monkeypatch, {"close_circuit_on_stop": value}, {}, PLUGGED_IN, 40, None)
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_a_one_phase_charger_closes_its_circuit_too(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, run = _phase_run(monkeypatch, {**CLOSE_CIRCUIT, "charging_phases": 1.0})
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 3000, solar_charging=False) == [0, 0, 0]  # a surplus, but no rule that charges
    assert engine.current_circuit_amps == CLOSED_CIRCUIT


def test_a_charge_opens_a_closed_circuit_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """The circuit is published with the charge (the blueprint sets it before it starts the charger), at the amps."""
    engine, run = _phase_run(monkeypatch, CLOSE_CIRCUIT)
    assert run(0, 3000) == [13, 0, 0]
    assert run(5, 3000, solar_charging=False) == [0, 0, 0]
    assert engine.current_circuit_amps == CLOSED_CIRCUIT
    assert run(10, 3000) == [13, 0, 0]  # run() checks that the circuit is exactly the charger's amps
    assert engine.current_circuit_amps == [13, 0, 0]
    assert run(15, 0, allow_manual_charging_now=True) == [16, 16, 16]
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_the_stop_of_the_charger_test_leaves_the_circuit_open_also_when_closing_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test's stop step tests the charger's own stop: the circuit stays open (documented), like before the option."""
    engine, _ = _phase_run(monkeypatch, CLOSE_CIRCUIT)
    result = engine.run_job(_site_snapshot(ALL_FREE), engine.charger_test_hold, "stop", 0, 0, 120)
    assert result.error is None, result.error
    assert engine.current_charging_amps == [0, 0, 0]
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_the_fail_safe_charges_at_max_with_the_circuit_open_also_when_closing_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The restarts gave up: CJP charges at full power whatever the plan says, and the circuit is open for it."""
    engine, run = _phase_run(monkeypatch, CLOSE_CIRCUIT)
    engine._charger_restart_gave_up = True
    assert run(0, 3000) == [16, 16, 16]  # run() checks that the circuit is exactly these amps
    assert engine.current_circuit_amps == OPEN_CIRCUIT


def test_charging_without_a_rule_closes_the_circuit_when_closing_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case the option is for: the car charges by itself while the plan says stop (the forced stop is sent as well)."""
    engine, run = _phase_run(monkeypatch, CLOSE_CIRCUIT)
    monkeypatch.setattr(engine, "charging_without_rule", lambda: True)
    assert run(0, 0, solar_charging=False) == [0, 0, 0]
    assert engine.charger_action == "stop"
    assert engine.current_circuit_amps == CLOSED_CIRCUIT


def test_the_error_mode_charges_at_max_with_the_circuit_open_also_when_closing_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = _phase_run(monkeypatch, CLOSE_CIRCUIT)

    def broken(*args, **kwargs):
        raise RuntimeError("the plan failed")

    monkeypatch.setattr(engine, "cheap_grid_charge_hours", broken)
    result = engine.run_job(_site_snapshot(ALL_FREE), engine.charge_if_needed, True)
    assert result.error is None, result.error
    assert engine.charger_mode == "error" and engine.charger_action == "charge"
    assert engine.current_circuit_amps == OPEN_CIRCUIT
