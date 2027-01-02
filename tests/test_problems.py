"""The problem sensor: the list with its delays (management/problems.py), what the coordinator asks (coordinator/problems.py), what
the engine says, the entity, the texts and the dashboard."""
from __future__ import annotations

import dataclasses
import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from homeassistant.components.automation import DOMAIN as AUTOMATION
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_mock_service

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.charger_unit import car_automation_issue_id
from custom_components.cable_juice_planner.coordinator import problems as source
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.history.history import History
from custom_components.cable_juice_planner.management import health_checks as health
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard
from custom_components.cable_juice_planner.management.debug_export import async_debug_data
from custom_components.cable_juice_planner.management.problems import DELAY, DELAYS, PROBLEMS, RESTORE_MAX_AGE, RESTORE_WAIT, ProblemList, Silence, any_of
from custom_components.cable_juice_planner.utils.formatting import load_texts

from .conftest import CHARGER_KWH, CHARGER_POWER, CHARGER_STATUS, CONSUMPTION, OBJECT_PREFIX, async_unload_and_join, set_source_states
from .dashboard_helpers import _own
from .engine_helpers import DAY, OPTIONS, TEXTS, snapshot

COMPONENT = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner"
LANGUAGES = sorted(path.stem for path in (COMPONENT / "texts").glob("*.json"))
SENSOR = f"binary_sensor.{OBJECT_PREFIX}_problem"
KEY = "consumption_frozen"  # one with the usual delays
BEFORE, AFTER = DELAY
LONG = 2000.0  # longer than every delay


# --- the list ----------------------------------------------------------------------------------------------------------


def judged(found: ProblemList, now: float) -> bool | None:
    found.evaluate(now, True)
    return found.state


def test_a_problem_counts_after_its_delay_and_is_over_after_another() -> None:
    found = ProblemList()
    assert judged(found, 0.0) is False
    found.report(KEY, True, 10.0)
    assert judged(found, 10.0 + BEFORE - 1) is False and found.shown == []
    assert judged(found, 10.0 + BEFORE) is True and found.shown == [(KEY, 10.0)]  # since it was first seen
    found.report(KEY, False, 1000.0)
    assert judged(found, 1000.0 + AFTER - 1) is True
    assert judged(found, 1000.0 + AFTER) is False and found.shown == []


def test_a_problem_that_is_gone_is_over_although_it_is_judged_every_minute() -> None:
    found = ProblemList()
    found.report(KEY, True, 0.0)
    assert judged(found, BEFORE) is True
    for minute in range(int(AFTER / 60.0) + 1):
        found.report(KEY, False, 1000.0 + minute * 60.0)
        judged(found, 1000.0 + minute * 60.0)
    assert found.shown == []


def test_the_oldest_problem_is_first() -> None:
    found = ProblemList()
    for key, since in (("history_failed", 5.0), ("sensor_units", 9.0), ("plan_failed", 5.0)):
        found.report(key, True, since)
    judged(found, 5000.0)
    assert found.shown == [("plan_failed", 5.0), ("history_failed", 5.0), ("sensor_units", 9.0)]


@pytest.mark.parametrize("key", ["prices_missing", "sell_prices_missing"])
def test_missing_prices_wait_half_an_hour(key: str) -> None:
    problems = ProblemList()
    problems.report(key, True, 0.0)
    problems.evaluate(1799.0, True)
    assert problems.shown == [] and problems.state is None
    problems.evaluate(1800.0, True)
    assert problems.shown == [(key, 0.0)]


def test_a_short_absence_is_no_problem_and_a_short_return_is_not_its_end() -> None:
    found = ProblemList()
    assert judged(found, 0.0) is False
    for start in range(0, 3000, 200):  # away for 100 s, there for 100 s
        found.report(KEY, True, start)
        assert judged(found, start + 100) is False
        found.report(KEY, False, start + 100)
    found.report(KEY, True, 4000.0)
    assert judged(found, 4000.0 + BEFORE) is True
    found.report(KEY, False, 5000.0)
    found.report(KEY, True, 5000.0 + AFTER - 10)
    assert judged(found, 6000.0) is True and found.shown == [(KEY, 4000.0)]


def test_not_judged_changes_nothing_and_an_unknown_key_is_left_out() -> None:
    found = ProblemList()
    found.report(KEY, None, 0.0)
    found.report("storm", True, 0.0)
    assert judged(found, 1e6) is False
    found.report(KEY, True, 1e6)
    assert judged(found, 1e6 + BEFORE) is True
    found.report(KEY, None, 1e6 + 2 * BEFORE)
    assert judged(found, 2e6) is True


def test_a_short_answer_before_it_can_not_be_judged_does_not_end_a_problem() -> None:
    found = ProblemList()
    found.report(KEY, True, 0.0)
    judged(found, BEFORE)
    for second in range(0, 7200, 60):  # it answers for 2 minutes of every 10, and says nothing in the others
        found.report(KEY, False if second % 600 < 120 else None, 1000.0 + second)
        assert judged(found, 1000.0 + second) is True and found.shown == [(KEY, 0.0)]
    for second in range(0, int(AFTER) + 1, 60):
        found.report(KEY, False, 9000.0 + second)
        assert judged(found, 9000.0 + second) is (second < AFTER)


def test_the_state_is_unknown_until_everything_is_judged_and_nothing_waits() -> None:
    found = ProblemList()
    found.evaluate(0.0, False)
    assert found.state is None
    found.report(KEY, True, 0.0)
    assert judged(found, 1.0) is None  # something is waiting: not "off" first and then "on"
    assert judged(found, BEFORE) is True
    # a problem counts also before the rest is judged
    found = ProblemList()
    found.report("start_failed", True, 0.0)
    found.evaluate(0.0, False)
    assert found.state is True
    # once it has been known, a new one that waits does not make it unknown again
    found = ProblemList()
    assert judged(found, 0.0) is False
    found.report(KEY, True, 1.0)
    assert judged(found, 2.0) is False


def restarted(problems: dict, saved: float = 1000.0, now: float = 1060.0) -> ProblemList:
    found = ProblemList()
    found.restore({"saved": saved, "problems": problems}, now)
    return found


def test_a_problem_that_waited_before_the_restart_goes_on_from_there() -> None:
    """The time nothing ran is not counted: an hour of it is not an hour of a problem."""
    before = ProblemList()
    before.report(KEY, True, 100.0)
    judged(before, 200.0)
    kept = before.as_dict(200.0)  # it has lasted 100 s
    found = ProblemList()
    found.restore(kept, 4000.0)
    found.evaluate(4000.0, False)
    assert found.state is None and found.shown == []
    assert found.as_dict(4005.0)["waiting"] == {KEY: 100.0}  # a restart again before it is seen
    found.report(KEY, True, 4010.0)
    assert judged(found, 4010.0) is None and judged(found, 3910.0 + BEFORE - 1) is None
    assert judged(found, 3910.0 + BEFORE) is True and found.shown == [(KEY, 3910.0)]
    # the same when it is seen again before the state is restored
    found = ProblemList()
    found.report(KEY, True, 4010.0)
    found.restore(kept, 4011.0)
    assert judged(found, 3910.0 + BEFORE - 1) is None and judged(found, 3910.0 + BEFORE) is True
    # it was solved meanwhile, or nobody judges it any more
    found = ProblemList()
    found.restore(kept, 4000.0)
    found.report(KEY, False, 4010.0)
    assert judged(found, 4010.0) is False
    found = ProblemList()
    found.restore(kept, 4000.0)
    assert judged(found, 4000.0 + RESTORE_WAIT - 1) is None and judged(found, 4000.0 + RESTORE_WAIT) is False
    for waiting in ([KEY], {KEY: "x"}, {KEY: -1.0}, {"storm": 1.0}):
        found = ProblemList()
        found.restore({"saved": 200.0, "problems": {}, "waiting": waiting}, 4000.0)
        assert judged(found, 4000.0) is False, waiting


def test_a_plan_that_fails_and_reloads_faster_than_the_delay_is_shown() -> None:
    """Planning every minute: the third failure reloads the integration after two minutes."""
    found, now = ProblemList(), 0.0
    for _ in range(4):
        for _ in range(3):
            found.report("plan_failed", True, now)
            found.evaluate(now, True)
            now += 60.0
        kept, found = found.as_dict(now - 60.0), ProblemList()
        found.restore(kept, now)
    assert found.state is True and [key for key, _ in found.shown] == ["plan_failed"]


def test_a_problem_that_was_shown_stays_shown_until_it_is_judged() -> None:
    """A plan that keeps failing reloads the integration every quarter of an hour: the sensor must not go off "on" and back each time."""
    def reloaded() -> ProblemList:
        before = ProblemList()
        before.report(KEY, True, 100.0)
        before.report("sensor_units", True, 200.0)
        before.report("history_failed", True, 900.0)  # (does not count yet)
        assert judged(before, 1000.0) is True
        found = ProblemList()
        found.restore(before.as_dict(1000.0), 1060.0)
        return found

    found = reloaded()
    assert judged(found, 1060.0) is True and found.shown == [(KEY, 100.0), ("sensor_units", 200.0)]
    found.report(KEY, None, 1100.0)
    found.report("sensor_units", False, 1100.0)
    assert judged(found, 1100.0) is True
    found.report(KEY, True, 1200.0)
    assert judged(found, 1060.0 + RESTORE_WAIT) is True and found.shown == [(KEY, 100.0)]
    # it is over: after the usual delay, not at once
    found = reloaded()
    found.report(KEY, False, 1100.0)
    found.report("sensor_units", False, 1100.0)
    assert judged(found, 1100.0 + AFTER - 1) is True and judged(found, 1100.0 + AFTER) is None  # (the one that waits is not judged)
    # nobody judges it any more
    found = reloaded()
    assert judged(found, 1060.0 + RESTORE_WAIT - 1) is True and judged(found, 1060.0 + RESTORE_WAIT) is False
    # it was solved, and the answer takes longer than RESTORE_WAIT to count: only the delay decides
    found = reloaded()
    found.report(KEY, False, 1060.0 + RESTORE_WAIT - 1)
    assert judged(found, 1060.0 + RESTORE_WAIT) is True


def test_what_was_over_before_the_restart_or_is_malformed_or_old_is_not_kept() -> None:
    before = ProblemList()
    before.report(KEY, True, 100.0)
    judged(before, 1000.0)
    before.report(KEY, False, 1001.0)
    assert before.as_dict(1002.0)["problems"] == {}
    for data in (None, [], {"saved": "x", "problems": {KEY: 1.0}}, {"saved": 1000.0, "problems": [KEY]}, {"saved": 1000.0, "problems": {KEY: "x", "storm": 1.0, "sensor_units": 1e9}}):
        found = ProblemList()
        found.restore(data, 1060.0)
        assert judged(found, 1060.0) is False, data
    late = 1000.0 + RESTORE_MAX_AGE
    assert judged(restarted({KEY: 100.0}, now=late), late) is True and judged(restarted({KEY: 100.0}, now=late + 1), late + 1) is False
    # what is seen before the state is restored keeps its report, with the earlier time
    found = ProblemList()
    found.report(KEY, True, 1050.0)
    found.restore({"saved": 1000.0, "problems": {KEY: 100.0}}, 1060.0)
    assert judged(found, 1060.0) is True and found.shown == [(KEY, 100.0)]


def test_how_long_a_sensor_gave_nothing_is_counted_over_a_restart() -> None:
    silence = Silence()
    assert silence.silent("sensor.a", 100.0, 1000.0) == 900.0
    assert silence.silent("sensor.a", 950.0, 1000.0) == 900.0  # (from unavailable to unknown: it still gives nothing)
    silence.silent("sensor.b", 100.0, 1000.0)
    after = Silence()
    after.restore(silence.as_dict(), 1000.0, 5000.0)
    assert after.silent("sensor.a", 5000.0, 5060.0) == 960.0  # the time Home Assistant was off is not counted
    after.heard("sensor.a")
    assert after.silent("sensor.a", 5050.0, 5060.0) == 10.0
    after.only({"sensor.a"})
    assert set(after.as_dict()) == {"sensor.a"}
    for data, saved in ((None, 1000.0), ([], 1000.0), ({"sensor.a": "x"}, 1000.0), ({"sensor.a": 1.0}, None), ({"sensor.a": 1.0}, 9000.0),
                        ({"sensor.a": 1.0}, 5000.0 - RESTORE_MAX_AGE - 1), ({"sensor.a": 2000.0}, 1000.0), ({5: 1.0}, 1000.0)):
        after = Silence()
        after.restore(data, saved, 5000.0)
        assert after.as_dict() == {}, (data, saved)


def test_one_answer_of_several_sources() -> None:
    assert any_of([None, True, False]) is True
    assert any_of([False, None]) is None  # "it is fine" needs all of them
    assert any_of([False, False]) is False and any_of([]) is False


def test_every_repair_of_the_integration_is_a_problem_or_left_out_on_purpose() -> None:
    """A new repair has to be put in one of the lists."""
    repairs = set(json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))["issues"])
    used = [name for names in (*source.ISSUES.values(), *source.SITE_ISSUES.values()) for name in names]
    assert len(used) == len(set(used)) and not set(used) & set(source.NOT_PROBLEMS)
    assert {*used, *source.NOT_PROBLEMS} == repairs
    asked = {"start_failed", "plan_failed", "charger_offline", "charger_fault", "sensors_unavailable", "history_failed"}
    assert set(source.ISSUES) | set(source.SITE_ISSUES) | set(source.CONDITIONS) | asked == set(PROBLEMS)
    assert set(DELAYS) <= set(PROBLEMS)


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_problem_has_a_short_text_in_every_language(language: str) -> None:
    texts, english = load_texts(language), load_texts("en")
    found = [texts[f"ui.problem.{key}"] for key in PROBLEMS]
    assert language in ("en", "en-GB") or not {english[f"ui.problem.{key}"] for key in PROBLEMS} & set(found)  # (a missing one falls back to English)
    assert len(set(found)) == len(PROBLEMS) and all(10 < len(text) < 220 and "{" not in text for text in found)
    assert texts["dashboard.section_attention"] and "dashboard.help_attention" not in texts  # (no Read more on the overview)


# --- the engine --------------------------------------------------------------------------------------------------------


NOON = datetime.datetime.combine(DAY, datetime.time(12, 30))
SOLAR = {"production_entity_id": "sensor.solar"}
SELL = {"energidataservice_sell_entity_id": "sensor.price"}


def started(options: dict | None = None) -> CJPEngine:
    engine = CJPEngine(const.build_config({**OPTIONS, **(options or {})}), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(NOON), engine.startup, {}).error is None
    return engine


def said(engine: CJPEngine, snap=None) -> dict:
    """What the engine says in a calculation whose plan does not read the prices again."""
    with patch.object(engine, "_charge_if_needed"):
        result = engine.run_job(snap or snapshot(NOON), engine.charge_if_needed)
    assert result.error is None
    return result.conditions


def test_the_engine_says_when_there_are_no_prices() -> None:
    engine = started()
    result = engine.run_job(snapshot(NOON), engine.charge_if_needed, True)
    assert result.error is None and result.conditions == {"prices_missing": False, "sell_prices_missing": False, "battery_level_lost": False}
    engine.grid_price_cache["using_offline_prices"] = True
    assert said(engine)["prices_missing"] is True
    with patch.object(type(engine.price_provider), "prices_loaded", return_value=False):  # right after the start: nobody can tell
        assert "prices_missing" not in said(engine)


@pytest.mark.parametrize(
    ("options", "buy_offline", "nothing", "expected"),
    [
        ({**SOLAR, **SELL}, False, False, True),
        (SELL, False, False, False),  # nothing to sell
        (SOLAR, False, False, False),  # no sensor chosen: the sell price is made from the buy price
        ({**SOLAR, **SELL}, False, True, False),  # a sale is worth nothing whatever happens
        ({**SOLAR, **SELL}, True, False, False),  # no prices at all: one problem, not two
    ],
)
def test_the_engine_says_when_there_are_no_sell_prices_where_they_matter(options: dict, buy_offline: bool, nothing: bool, expected: bool) -> None:
    engine = started(options)
    engine.sell_price_cache["using_offline_prices"] = True
    engine.grid_price_cache["using_offline_prices"] = buy_offline
    with patch.object(type(engine.price_provider.providers[0]), "sells_nothing", nothing, create=True):
        assert said(engine)["sell_prices_missing"] is expected
    engine.sell_price_cache["using_offline_prices"] = False
    assert said(engine)["sell_prices_missing"] is False


def test_the_level_of_the_car_is_lost_only_after_a_day_and_at_home() -> None:
    engine = started()
    engine.charger_plugged = True
    snap = snapshot(NOON)
    snap.states["sensor.ev_battery_level"] = "unavailable"
    minute = datetime.timedelta(minutes=1)
    with patch.object(History, "get_last_value", return_value=40.0):  # it sleeps: its last level is known
        assert said(engine, snap)["battery_level_lost"] is False
    with patch.object(History, "get_last_value", return_value=None):
        assert said(engine, snap)["battery_level_lost"] is True
        away = snapshot(NOON + minute)
        away.states.update({"sensor.ev_battery_level": "unavailable", "device_tracker.ev": "not_home"})
        assert said(engine, away)["battery_level_lost"] is False
        gone = snapshot(NOON + 2 * minute)
        del gone.states["sensor.ev_battery_level"]
        assert "battery_level_lost" not in said(engine, gone)  # (a missing sensor is a repair of its own)


def test_the_level_of_the_car_is_only_missed_while_it_is_plugged_in() -> None:
    minute = datetime.timedelta(minutes=1)

    def lost(engine: CJPEngine, when: int = 0, **changes) -> bool:
        snap = dataclasses.replace(snapshot(NOON + when * minute), **changes)
        snap.states["sensor.ev_battery_level"] = "unavailable"
        with patch.object(History, "get_last_value", return_value=None):
            return said(engine, snap)["battery_level_lost"]

    engine = started()
    for plugged, expected in ((True, True), (False, False), (None, True)):  # None: nothing tells, so home is enough
        engine.charger_plugged = plugged
        assert lost(engine) is expected, plugged
    engine.charger_plugged = True
    assert lost(engine, 1, charger_guest=True) is False  # a guest's car is the one plugged in
    engine.charge_left = True  # the charger does not tell the unplug, the cable or the location does
    assert lost(engine, 2) is False
    engine.charge_left, engine.charger_plugged, engine.charge_cable_in = False, None, False
    assert lost(engine, 3) is True  # (the charger's status is asked first, and it does not tell)
    with patch.dict(engine.config["charger"]["entity_ids"], {"status_entity_id": ""}):
        assert lost(engine, 4) is False


def test_a_plan_that_fails_still_says_what_it_knows() -> None:
    engine = started()
    engine.grid_price_cache["using_offline_prices"] = True
    with patch.object(engine, "cheap_grid_charge_hours", side_effect=RuntimeError("boom")):
        result = engine.run_job(snapshot(NOON), engine.charge_if_needed, True)
    assert result.attributes["charger_action"]["plan_failed"] is True and result.conditions["prices_missing"] is True


def test_a_check_for_the_sensor_that_breaks_does_not_touch_the_charging() -> None:
    plain, broken = started(), started()
    with patch.object(broken, "report_conditions", side_effect=RuntimeError("boom")):
        results = [engine.run_job(snapshot(NOON, status="awaiting_start", port="on"), engine.charge_if_needed, True) for engine in (plain, broken)]
    assert results[1].error is None and results[1].conditions == {}
    assert results[0].states["charger_action"] == results[1].states["charger_action"]
    assert results[0].attributes["charger_action"] == results[1].attributes["charger_action"]


# --- the coordinator and the entity ------------------------------------------------------------------------------------


class Clock:
    """The time of the list; the sensors' own times are set with their states."""

    def __init__(self, coordinator, monkeypatch) -> None:
        self.now = dt_util.utcnow().timestamp()
        self.coordinator = coordinator
        monkeypatch.setattr(source, "time", SimpleNamespace(time=lambda: self.now))

    def later(self, seconds: float) -> None:
        self.now += seconds
        self.coordinator.check_problems()

    def settle(self) -> list[str]:
        """What is shown when it has been as it is for longer than every delay."""
        self.later(0)
        self.later(LONG)
        return [key for key, _ in self.coordinator.problems.shown]


@pytest.fixture
async def clock(hass: HomeAssistant, loaded_entry, monkeypatch) -> Clock:
    clock = Clock(loaded_entry.runtime_data, monkeypatch)
    clock.later(0)
    await hass.async_block_till_done()
    return clock


def keys(hass: HomeAssistant) -> list[str]:
    return hass.states.get(SENSOR).attributes["keys"]


def repair(hass: HomeAssistant, entry_id: str, name: str) -> str:
    issue_id = car_automation_issue_id(entry_id) if name.startswith("car_automation") else f"{entry_id}_{name}"
    ir.async_create_issue(
        hass, const.DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key=name, translation_placeholders={},
    )
    return issue_id


def since(hass: HomeAssistant, entity_id: str, state: str, minutes: float) -> None:
    """The sensor has had this state for so long."""
    hass.states.async_set(entity_id, state, timestamp=dt_util.utcnow().timestamp() - minutes * 60)


async def test_nothing_wrong_is_off(hass: HomeAssistant, clock: Clock) -> None:
    state = hass.states.get(SENSOR)
    assert state.state == "off" and state.attributes["count"] == 0 and state.attributes["problems"] == []
    assert state.attributes["device_class"] == "problem"


async def test_before_the_checks_have_run_it_is_unknown(hass: HomeAssistant, clock: Clock) -> None:
    coordinator = clock.coordinator
    coordinator.problems = ProblemList()
    coordinator.health_watcher.checked = False
    coordinator.restore_problems({"saved": clock.now, "problems": {"sensor_units": clock.now - 500}})
    clock.later(AFTER)
    clock.later(AFTER)
    assert [key for key, _ in coordinator.problems.shown] == ["sensor_units"]  # a repair that is not there yet does not say that it is over
    coordinator.problems = ProblemList()
    clock.later(1)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "unknown"
    coordinator.health_watcher.checked = True
    del coordinator.attributes["charger_action"]["plan_failed"]  # no plan yet
    clock.later(1)
    assert coordinator.problems.state is None


async def test_a_repair_is_a_problem_until_it_is_gone_or_ignored(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    issue_id = repair(hass, loaded_entry.entry_id, health.ISSUE_UNITS)
    clock.later(1)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "off"
    clock.later(BEFORE)
    await hass.async_block_till_done()
    state = hass.states.get(SENSOR)
    assert state.state == "on" and state.attributes["count"] == 1
    [problem] = state.attributes["problems"]
    assert problem["key"] == "sensor_units" and problem["text"] == clock.coordinator.t("ui.problem.sensor_units")
    assert datetime.datetime.fromisoformat(problem["since"]).utcoffset() is not None
    ir.async_ignore_issue(hass, const.DOMAIN, issue_id, True)  # the user has decided that it is none
    await hass.async_block_till_done()
    clock.later(AFTER)
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "off"


async def test_every_repair_that_counts_is_found_by_its_id(hass: HomeAssistant, loaded_entry, clock: Clock, monkeypatch) -> None:
    monkeypatch.setattr(clock.coordinator, "_price_hour_missing", lambda: True)  # (its repair is open until the hour has a price)
    for key, names in source.ISSUES.items():
        for name in names:
            issue_id = repair(hass, loaded_entry.entry_id, name)
            clock.later(0)
            assert key in clock.coordinator.problems._found, name
            ir.async_delete_issue(hass, const.DOMAIN, issue_id)
            clock.later(0)
            assert key not in clock.coordinator.problems._found, name


async def test_a_repair_from_before_the_restart_that_is_not_raised_again_is_no_problem(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    issue_id = repair(hass, loaded_entry.entry_id, health.ISSUE_UNITS)
    issues = ir.async_get(hass).issues
    issues[(const.DOMAIN, issue_id)] = dataclasses.replace(issues[(const.DOMAIN, issue_id)], active=False)
    assert clock.settle() == []


async def test_a_hint_or_a_choice_of_the_user_is_no_problem(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    for name in source.NOT_PROBLEMS:
        repair(hass, loaded_entry.entry_id, name)
    assert clock.settle() == []


async def test_what_the_engine_says_counts_and_is_kept_when_it_is_not_judged(hass: HomeAssistant, clock: Clock) -> None:
    coordinator = clock.coordinator
    coordinator.problem_conditions({"prices_missing": True, "battery_level_lost": True})
    clock.later(BEFORE)
    assert [key for key, _ in coordinator.problems.shown] == ["battery_level_lost"]  # prices wait longer: a price sensor can come late
    coordinator.problem_conditions({})
    coordinator.problem_conditions({"prices_missing": None})
    clock.later(LONG)
    await hass.async_block_till_done()
    assert set(keys(hass)) == {"battery_level_lost", "prices_missing"}
    coordinator.problem_conditions({"prices_missing": False, "battery_level_lost": False})
    assert clock.settle() == []


async def test_a_repair_the_user_ignores_does_not_count_by_another_way(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    coordinator = clock.coordinator
    coordinator.problem_conditions({"prices_missing": True, "sell_prices_missing": True})
    assert clock.settle() == ["prices_missing", "sell_prices_missing"]
    issue_id = repair(hass, loaded_entry.entry_id, health.ISSUE_PRICE_MISSING)
    with patch.object(coordinator, "_price_hour_missing", return_value=True):
        assert clock.settle() == ["prices_missing", "sell_prices_missing"]
        ir.async_ignore_issue(hass, const.DOMAIN, issue_id, True)
        assert clock.settle() == ["sell_prices_missing"]
        ir.async_delete_issue(hass, const.DOMAIN, issue_id)  # the prices came back, and are gone again
        assert clock.settle() == ["sell_prices_missing", "prices_missing"]


async def test_the_prices_that_are_back_end_it_before_the_hourly_check(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    repair(hass, loaded_entry.entry_id, health.ISSUE_PRICE_MISSING)
    clock.coordinator.problem_conditions({"prices_missing": True})
    with patch.object(clock.coordinator, "_price_hour_missing", return_value=None) as missing:  # (not judged: the repair counts)
        assert clock.settle() == ["prices_missing"]
        missing.return_value = False
        clock.coordinator.problem_conditions({"prices_missing": False})  # the repair is there until the next hour
        clock.later(AFTER - 1)
        assert [key for key, _ in clock.coordinator.problems.shown] == ["prices_missing"]
        clock.later(1)
        assert clock.coordinator.problems.shown == []


async def test_a_calculation_brings_its_answers_along(hass: HomeAssistant, clock: Clock) -> None:
    engine = clock.coordinator.engine
    with patch.object(type(engine), "report_conditions", lambda self: self._out.conditions.update(battery_level_lost=True)):
        await clock.coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    assert clock.settle() == ["battery_level_lost"]


async def test_a_plan_that_fails_or_does_not_come_is_a_problem(hass: HomeAssistant, clock: Clock) -> None:
    action = clock.coordinator.attributes["charger_action"]
    good = dict(action)
    action["plan_failed"] = True
    assert clock.settle() == ["plan_failed"]
    action.update(good)
    assert clock.settle() == []
    for minutes, shown in ((source.PLAN_AGE_MINUTES - 1, []), (source.PLAN_AGE_MINUTES + 1, ["plan_failed"])):
        action["updated"] = (dt_util.now() - datetime.timedelta(minutes=minutes)).isoformat()
        assert clock.settle() == shown, minutes
    for broken in (None, "x", "2026-01-01T00:00:00"):  # (without an offset nobody can tell how old it is)
        action["updated"] = broken
        assert clock.settle() == [], broken


@pytest.mark.parametrize("state", ["unavailable", "unknown"])
async def test_a_charger_that_gives_nothing_is_a_problem(hass: HomeAssistant, clock: Clock, state: str) -> None:
    since(hass, CHARGER_STATUS, state, 29)
    assert clock.settle() == []  # (a cloud charger is away for a moment now and then)
    since(hass, CHARGER_STATUS, "disconnected", 0)
    since(hass, CHARGER_STATUS, state, 31)
    since(hass, CHARGER_KWH, "unavailable", 31)  # the same device: one problem, not two
    assert clock.settle() == ["charger_offline"]
    since(hass, CHARGER_STATUS, "disconnected", 0)
    assert clock.settle() == ["sensors_unavailable"]
    since(hass, CHARGER_KWH, "unknown", 31)  # some have no number while nothing is charged
    assert clock.settle() == []


async def test_a_charger_with_an_error_is_a_problem_and_one_without_a_car_is_not(hass: HomeAssistant, clock: Clock) -> None:
    for status, shown in (("error", ["charger_fault"]), ("awaiting_start", []), ("Error", ["charger_fault"]), ("disconnected", [])):
        since(hass, CHARGER_STATUS, status, 0)
        assert clock.settle() == shown, status


async def test_the_power_sensor_of_the_charger_that_gives_nothing_is_a_problem(hass: HomeAssistant, clock: Clock) -> None:
    since(hass, CHARGER_POWER, "unavailable", 29)
    assert clock.settle() == []
    since(hass, CHARGER_POWER, "0", 0)
    since(hass, CHARGER_POWER, "unavailable", 31)
    assert clock.settle() == ["sensors_unavailable"]
    since(hass, CHARGER_STATUS, "unavailable", 31)  # the same device: one problem, not two
    assert clock.settle() == ["charger_offline"]
    since(hass, CHARGER_STATUS, "disconnected", 0)
    since(hass, CHARGER_POWER, "unknown", 31)  # some have no number before the first charge
    assert clock.settle() == []
    since(hass, CHARGER_STATUS, "charging", 0)
    assert clock.settle() == ["sensors_unavailable"]


async def test_a_sensor_that_answers_for_a_moment_between_two_checks_starts_over(hass: HomeAssistant, clock: Clock) -> None:
    since(hass, CONSUMPTION, "unavailable", 31)
    clock.later(0)
    assert "sensors_unavailable" in clock.coordinator.problems._found
    hass.states.async_set(CONSUMPTION, "500", {"unit_of_measurement": "W"})
    hass.states.async_set(CONSUMPTION, "unavailable")
    await hass.async_block_till_done()
    assert clock.coordinator._silence.as_dict() == {}
    clock.coordinator.problems = ProblemList()
    assert clock.settle() == []


@pytest.mark.parametrize("hours", [20, 30])
async def test_a_nightly_restart_does_not_hide_a_dead_house_sensor(hass: HomeAssistant, loaded_entry, clock: Clock, hours: int) -> None:
    """24 hours are never reached when every restart starts the time again, and a problem that is shown was dropped after 75 minutes."""
    clock.coordinator.solar_configured = True
    since(hass, CONSUMPTION, "unavailable", hours * 60)
    shown = clock.settle()
    assert shown == (["sensors_unavailable"] if hours > 24 else [])
    kept = clock.coordinator.problems_kept()
    told = dict(clock.coordinator.problems.shown)
    coordinator = clock.coordinator
    coordinator.problems, coordinator._silence = ProblemList(), Silence()  # a restart: nothing is known, and last_changed is now
    hass.states.async_set(CONSUMPTION, "unknown")
    since(hass, CONSUMPTION, "unavailable", 0)
    await hass.async_block_till_done()
    coordinator.restore_problems(kept)
    for _ in range(4):
        clock.later(RESTORE_WAIT / 2)
        assert dict(coordinator.problems.shown) == told
    coordinator.attributes["charger_action"]["updated"] = None  # (no plan is made in these 5 hours)
    with patch.object(source.dt_util, "utcnow", return_value=dt_util.utcnow() + datetime.timedelta(hours=5)):
        assert clock.settle() == ["sensors_unavailable"]


@pytest.mark.parametrize(
    ("minutes", "solar", "powerwall", "shown"),
    [
        (29, False, False, []),
        (31, False, False, ["sensors_unavailable"]),
        (31, True, True, ["sensors_unavailable"]),
        (12 * 60, True, False, []),  # the inverter sleeps at night, and the house sensor with it
        (25 * 60, True, False, ["sensors_unavailable"]),
    ],
)
async def test_a_sensor_the_plan_reads_that_gives_nothing_is_a_problem(hass: HomeAssistant, clock: Clock, minutes: int, solar: bool, powerwall: bool, shown: list) -> None:
    coordinator = clock.coordinator
    coordinator.solar_configured = solar
    coordinator.config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"] = "sensor.powerwall" if powerwall else ""
    since(hass, CONSUMPTION, "unavailable", minutes)
    try:
        assert clock.settle() == shown
    finally:
        coordinator.solar_configured = False


async def test_the_load_balancing_of_the_car(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    coordinator = clock.coordinator
    status = {"now": "active"}
    phases = [f"sensor.phase_{i}" for i in (1, 2, 3)]
    site = SimpleNamespace(
        status=lambda: status["now"], members={loaded_entry.entry_id: coordinator}, entry=SimpleNamespace(entry_id="the_site"),
        phase_entities=phases, phase_units_wrong=((phases[0], "kWh"),),
    )
    with patch.dict(hass.data[const.DOMAIN], {"site": site}):
        assert clock.settle() == []
        status["now"] = "no_measurement"
        clock.later(0)
        clock.later(599)
        assert coordinator.problems.shown == []
        clock.later(1)
        assert [key for key, _ in coordinator.problems.shown] == ["fuse_no_measurement"]
        status["now"] = "islanded"  # the phase sensors see nothing while the grid is gone: nobody can tell
        assert clock.settle() == ["fuse_no_measurement"]
        status["now"] = "overloaded"
        assert clock.settle() == []
        issue_id = repair(hass, "the_site", "site_fuse_exceeded")
        assert clock.settle() == ["fuse_exceeded"]
        ir.async_delete_issue(hass, const.DOMAIN, issue_id)
        issue_id = repair(hass, "the_site", "site_phases_below_grid_power")
        assert clock.settle() == ["meter_settings"]
        ir.async_delete_issue(hass, const.DOMAIN, issue_id)
        # the repair about a unit that is ignored counts for the missing measurement too, but not for another phase sensor that is gone
        status["now"] = "no_measurement"
        for entity_id in phases:
            hass.states.async_set(entity_id, "5")
        issue_id = repair(hass, "the_site", "site_phase_units")
        assert clock.settle() == ["fuse_no_measurement"]
        ir.async_ignore_issue(hass, const.DOMAIN, issue_id, True)
        assert clock.settle() == []
        hass.states.async_set(phases[1], "unavailable")
        assert clock.settle() == ["fuse_no_measurement"]
        ir.async_delete_issue(hass, const.DOMAIN, issue_id)
        site.members = {}  # its charger is not balanced
        status["now"] = "no_measurement"
        assert clock.settle() == []
    coordinator._site_untold = True
    assert clock.settle() == ["load_balancing_failed"]
    coordinator._site_untold = False
    coordinator._circuit_failed = True
    assert clock.settle() == ["load_balancing_failed"]
    coordinator._circuit_failed = False
    assert clock.settle() == []


async def test_a_history_that_is_not_saved_is_a_problem(hass: HomeAssistant, clock: Clock) -> None:
    coordinator = clock.coordinator
    with patch.object(coordinator.storage, "async_save", side_effect=OSError("full")):
        coordinator.engine.save_again("charging_history")
        await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
        assert clock.settle() == ["history_failed"]
    await coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    assert clock.settle() == []


async def test_a_failed_start_is_shown_at_once(hass: HomeAssistant, mock_entry, monkeypatch) -> None:
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    with patch("custom_components.cable_juice_planner.coordinator.CJPCoordinator._register_triggers", side_effect=RuntimeError("boom")):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(SENSOR).state == "on" and keys(hass) == ["start_failed"]
    # the missing plan is the same problem: it is not told twice
    clock = Clock(mock_entry.runtime_data, monkeypatch)
    clock.coordinator.attributes.setdefault("charger_action", {})["plan_failed"] = True
    assert clock.settle() == ["start_failed"]
    clock.coordinator.problem_start(failed=False)
    assert clock.settle() == ["plan_failed"]
    await async_unload_and_join(hass, mock_entry)


@pytest.fixture
async def start_job_failed(hass: HomeAssistant, mock_entry, monkeypatch) -> Clock:
    """A start whose calculation failed: Cable Juice Planner goes on."""
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    with patch("custom_components.cable_juice_planner.engine.CJPEngine.startup", side_effect=RuntimeError("boom")):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    clock = Clock(mock_entry.runtime_data, monkeypatch)
    yield clock
    await async_unload_and_join(hass, mock_entry)


def planned(clock: Clock, failed: bool, minutes: int) -> None:
    """A calculation so many minutes after the failed start."""
    updated = (clock.coordinator._start_failed_at or dt_util.utcnow()) + datetime.timedelta(minutes=minutes)
    clock.coordinator.attributes["charger_action"] = {"plan_failed": failed, "updated": updated.isoformat()}


async def test_a_failed_start_is_over_with_the_first_plan_that_gets_through(hass: HomeAssistant, start_job_failed: Clock) -> None:
    clock = start_job_failed
    coordinator = clock.coordinator
    clock.later(0)
    assert coordinator.started and [key for key, _ in coordinator.problems.shown] == ["start_failed"]
    planned(clock, False, -1)  # from before it failed
    assert clock.settle() == ["start_failed"]
    planned(clock, False, 1)
    clock.later(0)
    assert coordinator.problems.shown == []


async def test_a_failed_start_is_not_hidden_by_a_failed_plan_from_before_it(hass: HomeAssistant, mock_entry, monkeypatch) -> None:
    set_source_states(hass)
    mock_entry.add_to_hass(hass)
    with patch("custom_components.cable_juice_planner.coordinator.CJPCoordinator._register_triggers", side_effect=RuntimeError("boom")):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    clock = Clock(mock_entry.runtime_data, monkeypatch)
    coordinator = clock.coordinator
    assert not coordinator.started
    coordinator.problems.restore({"saved": clock.now, "problems": {"plan_failed": clock.now - 900}}, clock.now)
    clock.later(0)
    assert {key for key, _ in coordinator.problems.shown} == {"plan_failed", "start_failed"}
    clock.later(RESTORE_WAIT)
    assert [key for key, _ in coordinator.problems.shown] == ["start_failed"] and coordinator.problems.state is True
    await async_unload_and_join(hass, mock_entry)


@pytest.mark.parametrize("plan_failed", [True, False])
async def test_a_plan_judged_before_the_start_failed_is_not_left_beside_it(hass: HomeAssistant, clock: Clock, plan_failed: bool) -> None:
    """The first plan is made inside the start, before it can fail."""
    coordinator = clock.coordinator
    coordinator.problems.restore({"saved": clock.now, "problems": {"plan_failed": clock.now - 900}}, clock.now)
    coordinator.problems.report("plan_failed", plan_failed, clock.now)
    with patch.object(coordinator, "started", False):
        coordinator.problem_start(failed=True)
        assert [key for key, _ in coordinator.problems.shown] == ["start_failed"] and clock.settle() == ["start_failed"]


async def test_a_plan_that_gets_through_in_a_failed_start_ends_the_failed_plan_from_before_it(hass: HomeAssistant, start_job_failed: Clock) -> None:
    clock = start_job_failed
    clock.coordinator.problems.restore({"saved": clock.now, "problems": {"plan_failed": clock.now - 900}}, clock.now)
    planned(clock, False, -1)
    assert clock.settle() == ["start_failed"]


async def test_a_failed_start_becomes_a_failed_plan_when_none_gets_through(hass: HomeAssistant, start_job_failed: Clock) -> None:
    clock = start_job_failed
    planned(clock, True, 1)
    for seconds, shown in ((0, "start_failed"), (BEFORE - 1, "start_failed"), (1, "plan_failed"), (60, "plan_failed")):  # one, never none
        clock.later(seconds)
        assert [key for key, _ in clock.coordinator.problems.shown] == [shown]
    clock.coordinator.attributes["charger_action"]["plan_failed"] = False
    assert clock.settle() == []


async def test_a_reload_keeps_the_time_of_a_problem_that_goes_on(hass: HomeAssistant, loaded_entry, clock: Clock) -> None:
    repair(hass, loaded_entry.entry_id, "phase_meter_charger_extra")  # (one the reload neither raises nor removes)
    clock.later(0)
    clock.coordinator.problems._found["meter_settings"].since = clock.now - 5000
    clock.later(0)
    await hass.async_block_till_done()
    told = hass.states.get(SENSOR).attributes["problems"][0]["since"]
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get(SENSOR)
    assert state.state == "on" and state.attributes["problems"][0]["since"] == told


async def test_a_source_that_fails_does_not_take_the_calculation_with_it(hass: HomeAssistant, clock: Clock) -> None:
    before = clock.coordinator.attributes["charger_action"]["updated"]
    with patch.object(clock.coordinator, "_charger_offline", side_effect=RuntimeError("boom")):
        await clock.coordinator.async_run_job("charge_if_needed", True, include_forecast=True)
    action = clock.coordinator.attributes["charger_action"]
    assert action["plan_failed"] is False and action["updated"] >= before


@pytest.mark.parametrize("broken", ["_charger_offline", "_fuse_unmeasured", "_sensors_unavailable", "_price_hour_missing"])
async def test_a_source_that_fails_only_keeps_its_own_problems(hass: HomeAssistant, loaded_entry, clock: Clock, caplog, broken: str) -> None:
    coordinator = clock.coordinator
    since(hass, CHARGER_STATUS, "unavailable", 31)
    repair(hass, loaded_entry.entry_id, health.ISSUE_PRICE_MISSING)
    with patch.object(coordinator, "_price_hour_missing", return_value=True):
        assert clock.settle() == ["charger_offline", "prices_missing"]
    caplog.clear()
    with patch.object(coordinator, broken, side_effect=RuntimeError("boom")):
        repair(hass, loaded_entry.entry_id, health.ISSUE_UNITS)
        for _ in range(3):
            shown = clock.settle()
        # the others are judged, and its own stay as they were
        assert "sensor_units" in shown and "charger_offline" in shown and (broken != "_price_hour_missing" or "prices_missing" in shown)
    assert caplog.text.count("Traceback") == 1
    clock.later(1)
    with patch.object(coordinator, broken, side_effect=RuntimeError("boom")):
        clock.later(1)
        clock.later(1)
    assert caplog.text.count("Traceback") == 2  # it worked in between


async def test_the_debug_export_has_the_problems(hass: HomeAssistant, clock: Clock) -> None:
    clock.coordinator.problem_conditions({"battery_level_lost": True})
    clock.later(BEFORE)
    data = (await async_debug_data(hass, clock.coordinator, dt_util.now()))[0]
    assert [problem["key"] for problem in data["status"]["problems"]] == ["battery_level_lost"]


# --- the automation of the docs ----------------------------------------------------------------------------------------


async def test_the_automation_of_the_docs_tells_every_new_problem_once(hass: HomeAssistant) -> None:
    faq = (COMPONENT.parents[1] / "docs" / "faq-troubleshooting.md").read_text(encoding="utf-8").replace("\r\n", "\n")
    section = faq[faq.index("## One sensor for everything that needs attention"):]
    automation = yaml.safe_load(section[section.index("```yaml\n") + 8 : section.index("\n```\n")])
    first, second = automation["triggers"][0]["entity_id"][0], "binary_sensor.cjp_van_problem"
    automation["triggers"][0]["entity_id"].append(second)
    calls = async_mock_service(hass, "notify", "mobile_app_your_phone")
    assert await async_setup_component(hass, AUTOMATION, {AUTOMATION: automation})
    await hass.async_block_till_done()
    [loaded] = hass.states.async_all(AUTOMATION)
    assert loaded.state == "on"

    async def told(state: str, *problems: str, entity_id: str = first) -> list[tuple[str, str]]:
        calls.clear()
        hass.states.async_set(entity_id, state, {"keys": list(problems), "problems": [{"key": key, "text": f"<{key}>"} for key in problems], "count": len(problems)}
                              if state != "unavailable" else {})
        await hass.async_block_till_done()
        return [(call.data["message"], call.data["data"]["tag"]) for call in calls]

    assert await told("unknown") == []  # the first state
    assert await told("on", "a") == [("<a>", first)]
    assert await told("on", "a", "b") == [("<a>\n<b>", first)]
    assert await told("on", "b") == []  # one is solved
    assert await told("on", "c") == [("<c>", first)]  # as many as before, but another one
    assert await told("unavailable") == [] and await told("on", "c") == []  # a restart
    assert await told("off") == []
    assert await told("off", entity_id=second) == [] and await told("on", "a", entity_id=second) == [("<a>", second)]


# --- the dashboard -----------------------------------------------------------------------------------------------------


async def test_the_dashboard_lists_the_problems_only_while_there_are_some(hass: HomeAssistant) -> None:
    entity_id = "binary_sensor.cjp_tesla_problem"
    usual = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}

    def cards(existing: set[str]) -> list[dict]:
        content = yaml.safe_load(render_dashboard(const.build_config({**OPTIONS, "language": "en"}), "tesla", "entry", existing))
        return next(section["cards"] for section in content["views"][0]["sections"] if any(card["type"] == "custom:cjp-status-card" for card in section["cards"]))

    found = cards(usual | {entity_id})
    status = next(i for i, card in enumerate(found) if card["type"] == "custom:cjp-status-card")
    listed = found[status + 1]  # one card right below the status card, only while there is something in it
    assert listed["visibility"] == [{"condition": "state", "entity": entity_id, "state": "on"}] and "@@" not in listed["content"]
    hass.states.async_set(entity_id, "on", {"problems": [
        {"key": "plan_failed", "text": "No plan.", "since": "2026-10-22T10:05:00+02:00"}, {"key": "price_sensors", "text": "No price.", "since": "2026-10-22T11:00:00+02:00"},
    ]})
    lines = [line for line in str(Template(listed["content"], hass).async_render(parse_result=False)).splitlines() if line.startswith("- ")]
    assert listed["content"].startswith("**Needs your attention**") and "<details>" not in listed["content"]
    assert len(lines) == 2 and "No plan." in lines[0] and "22/10" in lines[0] and "No price." in lines[1]
    assert not any("_problem" in str(card) for card in cards(usual))  # (not there yet: no empty card)
