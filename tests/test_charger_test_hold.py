"""The charger test holds the charger: the held current, the rule that is shown, and what is published when the hold ends."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from charger_test_helpers.py (pytest needs them by name)
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant

from .conftest import CHARGER_POWER
from .charger_test_helpers import (  # noqa: F401 - with the fixtures
    ACTION,
    FOUND,
    _start,
    _steps_of,
    charger_entry,
    fast_runner,
    wire_charger,
)


async def test_the_held_current_survives_the_cron_and_the_plans_stop(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    held = (await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)).value
    assert held["status"] == "ok" and held["published"] == [10, 10, 10]
    for job in ("charge_trigger", "recalculate"):
        await coordinator.async_run_job(job, include_forecast=True)
        state = hass.states.get(ACTION)
        assert state.state == "charge" and [state.attributes[f"phase_{i}_amps"] for i in (1, 2, 3)] == [10, 10, 10]
    engine = coordinator.engine
    await coordinator.async_run_job("stop_charging", None, True)  # what "charging without a rule" does: the test is not stopped by it
    assert engine.charger_action == "charge" and engine._charger_hold is not None
    await coordinator.async_run_job("charger_test_release", include_forecast=True)
    assert engine._charger_hold is None


async def test_a_hold_that_ran_out_is_dropped_by_the_next_calculation(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    await coordinator.async_run_job("charge_trigger", include_forecast=True)
    before = _published(hass)
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    coordinator.engine._charger_hold["until"] = coordinator.engine._charger_hold["since"]  # it ended
    await coordinator.async_run_job("charge_trigger", include_forecast=True)
    assert coordinator.engine._charger_hold is None and coordinator.engine._charger_abort == "expired"
    assert coordinator.engine._charger_saved is None
    assert _published(hass) == before and before[2] != (10, 10, 10)


RULE = "sensor.cjp_test_current_charging_rule"


async def test_the_rule_says_that_the_test_runs_and_what_it_publishes(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    await coordinator.async_run_job("charge_trigger", include_forecast=True)
    assert "🧪" not in hass.states.get(RULE).state
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    charging = hass.states.get(RULE).state
    assert charging.startswith("🧪") and engine.t("ui.charger_test.rule_charge", amps=10, phases=3) in charging, charging
    await coordinator.async_run_job("charge_trigger", include_forecast=True)  # the cron while held keeps it
    assert hass.states.get(RULE).state == charging
    await coordinator.async_run_job("charger_test_hold", "stop", 0, 0, 600)
    stopping = hass.states.get(RULE).state
    assert stopping.startswith("🧪") and engine.t("ui.charger_test.step.stop") in stopping, stopping
    await coordinator.async_run_job("charger_test_release", include_forecast=True)
    assert "🧪" not in hass.states.get(RULE).state  # the plan's own rule again


async def test_a_hold_that_ran_out_outside_a_calculation_puts_the_plans_rule_back(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    with _site(engine, [16, 16, 16]):
        await coordinator.async_run_job("charge_trigger", include_forecast=True)
        before = hass.states.get(RULE).state
        await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
        assert hass.states.get(RULE).state.startswith("🧪")
        await coordinator.async_run_job("charger_test_hold", "stop", 0, 0, 600)  # a second hold keeps the plan's rule
        engine._charger_hold["until"] = engine._charger_hold["since"]
        await coordinator.async_run_job("site_limit")  # the site's job finds that it ran out
        assert engine._charger_hold is None and hass.states.get(RULE).state == before


async def test_a_hold_after_a_test_rule_was_left_never_brings_the_test_rule_back(hass, charger_entry) -> None:
    """A hold that ran out before the plan had set its own rule again: the next test must not save the old 🧪 text."""
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    engine._charger_saved["rule"] = ""  # no rule of the plan before the test
    engine._charger_hold["until"] = engine._charger_hold["since"]
    await coordinator.async_run_job("charger_test_published")  # a job that only asks finds that it ran out
    assert engine._charger_hold is None and not hass.states.get(RULE).state.startswith("🧪")
    engine.last_charging_rule_text = "🧪left over"  # as if the restore had not set a rule
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    engine._charger_hold["until"] = engine._charger_hold["since"]
    await coordinator.async_run_job("charger_test_published")
    assert not hass.states.get(RULE).state.startswith("🧪")


async def test_the_rule_of_the_limit_step_shows_the_published_charge_limit(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    await coordinator.async_run_job("charger_test_hold", "stop", 0, 0, 600)
    await coordinator.async_run_job("charger_test_limit", 90.0, 80.0, 600)
    rule = hass.states.get(RULE).state
    assert rule.startswith("🧪") and engine.t("ui.charger_test.step.stop") in rule and "90 %" in rule, rule
    await coordinator.async_run_job("charger_test_limit", 80.0, 80.0, 600)  # the car's own limit put back
    assert "80 %" in hass.states.get(RULE).state
    await coordinator.async_run_job("charger_test_release", include_forecast=True)
    assert "🧪" not in hass.states.get(RULE).state


async def test_other_jobs_do_not_replace_the_rule_while_a_test_holds_the_charger(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    held = hass.states.get(RULE).state
    await coordinator.async_run_job("set_charging_rule", "⚠️another job")  # e.g. a notification checking the car's port
    assert hass.states.get(RULE).state == held
    await coordinator.async_run_job("charger_test_release", include_forecast=True)
    assert "🧪" not in hass.states.get(RULE).state


async def test_a_text_after_a_hold_ran_out_wins_although_nothing_had_noticed_it_yet(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    engine._charger_hold["until"] = engine._charger_hold["since"]  # ran out, not noticed by any job yet
    await coordinator.async_run_job("set_charging_rule", "⚠️cable out")
    assert engine._charger_hold is None and hass.states.get(RULE).state.startswith("⚠️cable out")


@pytest.mark.parametrize("gave_up", [False, True])
async def test_a_restart_the_test_ended_does_not_come_back_but_a_give_up_does(hass, charger_entry, gave_up) -> None:
    """A restart in progress is ended by the test, so its text is obsolete; a give-up is kept, and so is its text."""
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    restart_rule = "⛔restart text"
    engine._charger_restart_rule = restart_rule
    engine.restarting_charger = not gave_up
    engine._charger_restart_gave_up = gave_up
    await coordinator.async_run_job("set_charging_rule", restart_rule)
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    engine._charger_hold["until"] = engine._charger_hold["since"]
    await coordinator.async_run_job("charger_test_published")  # a job that only asks finds that it ran out
    rule = hass.states.get(RULE).state
    if gave_up:
        assert rule.startswith(restart_rule), rule
    else:
        assert rule.startswith(engine.t("ui.charger_test.rule_ended")), rule


async def test_a_hold_that_ran_out_found_by_the_cron_shows_the_plans_rule(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    engine._charger_hold["until"] = engine._charger_hold["since"]
    await coordinator.async_run_job("charge_trigger", include_forecast=True)
    assert engine._charger_hold is None and not hass.states.get(RULE).state.startswith("🧪")


async def test_a_held_charge_the_site_stops_shows_a_stop_in_the_rule(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    stop = engine.t("ui.charger_test.step.stop")
    with _site(engine, [16, 16, 16]) as site:
        await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
        assert stop not in hass.states.get(RULE).state
        site["live"] = [0, 0, 0]
        await coordinator.async_run_job("site_limit")
        assert hass.states.get(RULE).state.startswith("🧪") and stop in hass.states.get(RULE).state
        site["live"] = [16, 16, 16]
        await coordinator.async_run_job("site_limit")
        assert stop not in hass.states.get(RULE).state
        await coordinator.async_run_job("charger_test_release", include_forecast=True)


@contextmanager
def _site(engine, live: list[int]):
    """A site whose live capacity for this car is live (amps per phase), changed by the test; the real clamp is used."""
    site = {"live": list(live), "hour_capacity": {}, "urgent_hours": 12.0}
    with patch.object(type(engine), "site_active", lambda self: True), patch.object(type(engine), "_site", lambda self: site):
        yield site


async def test_a_held_charge_the_site_has_no_current_for_is_published_as_stop(hass, charger_entry) -> None:
    """A blueprint starts the charger on "charge" also with 0 A: the site's stop must not be lost while a test holds a current."""
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    with _site(engine, [16, 16, 16]) as site:
        held = (await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)).value
        assert held["published"] == [10, 10, 10] and _published(hass) == ("charge", True, (10, 10, 10))
        site["live"] = [0, 0, 0]  # another car or the house takes it all: the site's own job applies the limit
        await coordinator.async_run_job("site_limit")
        assert _published(hass) == ("stop", True, (0, 0, 0))
        await coordinator.async_run_job("charge_trigger", include_forecast=True)  # the cron while held: still a stop
        assert _published(hass) == ("stop", True, (0, 0, 0))
        site["live"] = [16, 16, 16]
        await coordinator.async_run_job("site_limit")
        assert _published(hass) == ("charge", True, (10, 10, 10))
        held = (await coordinator.async_run_job("charger_test_hold", "charge", 16, 3, 600)).value
        site["live"] = [0, 0, 0]
        held = (await coordinator.async_run_job("charger_test_hold", "charge", 16, 3, 600)).value
        assert held["published"] == [0, 0, 0] and _published(hass) == ("stop", True, (0, 0, 0))  # also on the hold itself
        await coordinator.async_run_job("charger_test_release", include_forecast=True)


async def test_a_site_stop_of_a_hold_ends_when_the_site_is_gone(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    with _site(engine, [0, 0, 0]):
        await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
        assert _published(hass)[0] == "stop"
    await coordinator.async_run_job("charge_trigger", include_forecast=True)  # the site entry was unloaded
    assert _published(hass) == ("charge", True, (10, 10, 10))
    await coordinator.async_run_job("charger_test_release", include_forecast=True)


async def test_the_release_after_a_plan_the_site_had_stopped_puts_back_the_stop_without_amps(hass, charger_entry) -> None:
    """The plan asked for 16 A, the site gave none: the stop must not come back with the 16 A the site has later."""
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    with _site(engine, [0, 0, 0]) as site:
        await coordinator.async_run_job("start_charging")
        await coordinator.async_run_job("set_charger_phase_limits", [16, 16, 16], [16, 16, 16])
        assert _published(hass)[0] == "stop" and _published(hass)[2] == (0, 0, 0)
        site["live"] = [16, 16, 16]
        await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
        with patch.object(type(engine), "_charge_if_needed", return_value=None):
            await coordinator.async_run_job("charger_test_release", include_forecast=True)
        assert _published(hass)[0] == "stop" and _published(hass)[2] == (0, 0, 0)


async def test_the_release_does_not_put_back_requested_amps_the_site_never_saw(hass, charger_entry) -> None:
    """The site came after the plan's last run: requested_* are still zeros, the published amps are the plan's."""
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    await coordinator.async_run_job("start_charging")
    await coordinator.async_run_job("set_charger_phase_limits", [16, 16, 16], [16, 16, 16])  # no site yet
    engine.requested_charger_amps, engine.requested_circuit_amps = [0, 0, 0], [0, 0, 0]
    with _site(engine, [16, 16, 16]):
        await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
        with patch.object(type(engine), "_charge_if_needed", return_value=None):
            await coordinator.async_run_job("charger_test_release", include_forecast=True)
        assert _published(hass) == ("charge", True, (16, 16, 16))


async def test_a_test_with_a_site_that_has_no_current_never_publishes_charge_without_amps(hass, charger_entry, fast_runner) -> None:
    seen = wire_charger(hass)
    engine = charger_entry.runtime_data.engine
    with _site(engine, [0, 0, 0]), patch(FOUND, return_value=[]):
        start = len(seen)
        await _start(hass)
    steps = _steps_of(hass)
    assert steps["max"]["status"] == "skip" and steps["max"]["reason"] == "site_limited"
    assert steps["stop"]["reason"] == "no_baseline"
    assert ("charge", (0, 0, 0)) not in seen[start:]


async def test_the_wait_ends_at_once_when_the_site_limits_the_published_amps(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    hass.states.async_set(CHARGER_POWER, "11040", {"unit_of_measurement": "W"})
    coordinator.attributes["charger_action"] = {**(coordinator.attributes.get("charger_action") or {}), "phase_1_amps": 6, "phase_2_amps": 6, "phase_3_amps": 6}
    assert coordinator._published_amps() == [6, 6, 6]  # read at once: a calculation of the plan may publish its own later
    with (
        patch("custom_components.cable_juice_planner.coordinator.charger_test.SAMPLE_SECONDS", 0.01),
        patch("custom_components.cable_juice_planner.coordinator.charger_test.SETTLE_SECONDS", 0),
        patch.object(coordinator, "_published_amps", return_value=[6, 6, 6]),
    ):
        verdict, _mean, _seconds = await coordinator._async_wait_for_power(CHARGER_POWER, lambda value: True, None, [16, 16, 16])
        assert verdict == "limited"
        verdict, _mean, _seconds = await coordinator._async_wait_for_power(CHARGER_POWER, lambda value: True, None, [6, 6, 6])
        assert verdict != "limited"


async def test_power_above_the_overdraw_never_passes_a_check_that_is_a_lower_bound(hass, charger_entry) -> None:
    """With the real order of the times (settle, the first possible pass, the overdraw): a start or the stop step's charging
    that takes clearly more than it was given is an overdraw, not a pass."""
    coordinator = charger_entry.runtime_data
    hass.states.async_set(CHARGER_POWER, "20000", {"unit_of_measurement": "W"})
    base = "custom_components.cable_juice_planner.coordinator.charger_test"
    with (
        patch(f"{base}.ATTEMPT_TIMEOUT", 3.0), patch(f"{base}.SETTLE_SECONDS", 0.1), patch(f"{base}.SAMPLE_SECONDS", 0.02),
        patch(f"{base}.OVERDRAW_AFTER_SECONDS", 0.5),
    ):
        verdict, mean, seconds = await coordinator._async_wait_for_power(CHARGER_POWER, lambda value: value >= 1000, 5000.0)
        assert verdict == "over" and mean == 20000.0
        verdict, _mean, _seconds = await coordinator._async_wait_for_power(CHARGER_POWER, lambda value: value >= 1000, 25000.0)
        assert verdict == "ok"  # under the overdraw it passes as before


async def test_a_hold_that_ran_out_while_the_site_applies_its_limit_puts_back_the_plans_amps(hass, charger_entry) -> None:
    """The site's job read the test's amps before the hold was dropped: it must publish what was there before the test."""
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    with _site(engine, [16, 16, 16]):
        await coordinator.async_run_job("start_charging")
        await coordinator.async_run_job("set_charger_phase_limits", [16, 16, 16], [16, 16, 16])
        before = _published(hass)
        await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
        engine._charger_hold["until"] = engine._charger_hold["since"]
        await coordinator.async_run_job("site_limit")
        assert engine._charger_hold is None and _published(hass) == before == ("charge", True, (16, 16, 16))


async def test_the_release_puts_back_what_the_plan_asked_for_not_what_the_site_allowed_then(hass, charger_entry) -> None:
    """A plan that returns early: the site's job must find the plan's amps, not the clamped ones."""
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    with _site(engine, [6, 6, 6]) as site:
        await coordinator.async_run_job("start_charging")
        await coordinator.async_run_job("set_charger_phase_limits", [16, 16, 16], [16, 16, 16])
        assert engine.current_charging_amps == [6, 6, 6]
        await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
        with patch.object(type(engine), "_charge_if_needed", return_value=None):
            await coordinator.async_run_job("charger_test_release", include_forecast=True)
            site["live"] = [16, 16, 16]
            await coordinator.async_run_job("site_limit")
        assert engine.requested_charger_amps == [16, 16, 16] and engine.current_charging_amps == [16, 16, 16]


def _published(hass: HomeAssistant) -> tuple:
    state = hass.states.get(ACTION)
    return state.state, state.attributes["charger_enabled"], tuple(state.attributes[f"phase_{i}_amps"] for i in (1, 2, 3))


async def test_the_release_puts_back_what_was_published_before_also_when_the_plan_returns_early(hass, charger_entry) -> None:
    """A plan that publishes nothing: the test's own values must not stay."""
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    await coordinator.async_run_job("charge_trigger", include_forecast=True)
    before = _published(hass)
    for kind, amps in (("charge", 10), ("stop", 0), ("charge", 7)):  # the first hold is what is put back
        await coordinator.async_run_job("charger_test_hold", kind, amps, 3, 600)
    assert _published(hass)[0] == "charge" and _published(hass)[2] == (7, 7, 7)
    with patch.object(type(engine), "_charge_if_needed", return_value=None):
        await coordinator.async_run_job("charger_test_release", include_forecast=True)
    assert _published(hass) == before and engine._charger_saved is None


async def test_the_release_plans_again_with_force(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    calls: list[bool] = []
    original = type(engine).charge_if_needed

    def spy(self, force_recalculate=False):
        calls.append(force_recalculate)
        return original(self, force_recalculate)

    with patch.object(type(engine), "charge_if_needed", spy):
        await coordinator.async_run_job("charger_test_release", include_forecast=True)
    assert calls == [True]


async def test_a_held_stop_leaves_the_circuit_open_like_the_plans_stop(hass, charger_entry) -> None:
    coordinator = charger_entry.runtime_data
    engine = coordinator.engine
    await coordinator.async_run_job("charger_test_hold", "charge", 10, 3, 600)
    assert engine.current_circuit_amps == [10, 10, 10]
    await coordinator.async_run_job("charger_test_hold", "stop", 0, 0, 600)
    assert engine.current_charging_amps == [0, 0, 0] and engine.current_circuit_amps == [int(a) for a in engine._max_amps()]
    await coordinator.async_run_job("charger_test_release", include_forecast=True)
