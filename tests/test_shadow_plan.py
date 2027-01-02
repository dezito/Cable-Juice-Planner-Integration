"""The shadow run of the charging plan (engine/planner/shadow.py): the plan other settings would give, without a trace.

It is what the comparison under the departure plan runs: the plan of another charging method next to the live one. It
must give the plan the engine gives when those settings are changed, and leave the engine, its job result and what the job
publishes exactly as they were. The plan calls checks that act (the car is woken, the charger started, the charging rule
set, a virtual battery level reset), so the tests run those paths too.
"""
from __future__ import annotations

import datetime
import threading

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.planner import lookup
from custom_components.cable_juice_planner.engine.planner.planner import Planner
from custom_components.cable_juice_planner.utils.helpers import reset_datetime

from .test_departure_readiness import VIRTUAL
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, SAT, SOLAR_FORECAST_OPTIONS, TEXTS, _solcast_rows, charge_hours, snapshot

NOW = datetime.datetime.combine(DAY, datetime.time(1, 30))
# the live settings: a work plan day at 07:00; the shadow plan is the weekly one
WORK_PLAN = {
    "workplan_charging": True,
    "workday_thursday": True,
    "workday_departure_thursday": datetime.time(7),
    "workday_homecoming_thursday": datetime.time(14),
    "workday_distance_needed_thursday": 60.0,
}
WEEKLY = {"workplan_charging": False, "charging_method": "weekly"}
# the other way round: live weekly, the shadow plan has a work plan day today (the plan then asks ready_to_charge())
LIVE_WEEKLY = {"charging_method": "weekly"}
SHADOW_WORK_PLAN = {**WORK_PLAN, "charging_method": "fremsynet"}


def _engine(options: dict | None = None) -> CJPEngine:
    return CJPEngine(const.build_config(options or OPTIONS), "cjp_test", TEXTS)


def _snap(now: datetime.datetime, settings: dict, tweak=None, **kwargs):
    snap = snapshot(now, level=30, settings=settings, **{**PLUGGED_IN, **kwargs})
    if tweak is not None:
        tweak(snap)
    return snap


def _started(settings: dict, options: dict | None = None, now: datetime.datetime = NOW, tweak=None, **kwargs) -> tuple[CJPEngine, object]:
    engine = _engine(options)
    snap = _snap(now, settings, tweak, **kwargs)
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


def _plan(engine: CJPEngine, snap):
    """The live plan inside a job."""
    result = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert result.error is None, result.error
    return result


def _look(engine: CJPEngine) -> dict[str, str]:
    """Every attribute of the engine as text (nested containers, the job result and the snapshot included), which attributes there
    are, and what is inside the objects the clone shares with the engine and that have no value of their own: the price provider
    and the history of the job."""
    look = {key: repr(value) for key, value in vars(engine).items()}
    look["<the attributes>"] = repr(sorted(vars(engine)))
    look["<the price provider>"] = repr(vars(engine.price_provider))
    look["<the history>"] = repr(vars(engine._history)) if engine._history is not None else ""
    return look


def _shadow(engine: CJPEngine, snap, overrides: dict):
    """A shadow plan inside a job, which also checks that the engine is the same after it as before it (inside the job: a new
    job starts from empty job containers). The plan fills caches of the price provider and the history, with values that are
    the same for the same snapshot: a first plan warms them, the second is the one that is compared."""

    def job():
        engine.shadow_plan(overrides)
        before = _look(engine)
        plan = engine.shadow_plan(overrides)
        after = _look(engine)
        changed = sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))
        assert not changed, f"the shadow plan changed {changed}"
        return plan

    result = engine.run_job(snap, job)
    assert result.error is None, result.error
    return result


def _hours(charge: dict) -> dict:
    return {key: value for key, value in charge.items() if isinstance(key, datetime.datetime)}


def _nothing_published(result) -> None:
    """A job that only ran a shadow plan publishes nothing."""
    assert result.states == {} and result.attributes == {}
    assert result.settings == {} and result.setting_limits == {}
    assert result.events == [] and result.notifications == [] and result.mobile_notifications == []
    assert result.db_saves == {} and result.config_updates == {} and result.charger_problems == []
    assert result.request_reload is False and result.site is None and result.charger_meter is None


def _real_plan_after_the_change(live: dict, overrides: dict, options: dict | None = None, now: datetime.datetime = NOW, tweak=None, **kwargs) -> CJPEngine:
    """What the engine plans when the settings are changed: the live plan first, then a plan on a snapshot with them."""
    engine, snap = _started(live, options, now, tweak, **kwargs)
    _plan(engine, snap)
    _plan(engine, _snap(now, {**live, **overrides}, tweak, **kwargs))
    return engine


def test_a_shadow_plan_is_the_plan_the_engine_makes_when_the_settings_are_changed() -> None:
    engine, snap = _started(WORK_PLAN)
    _plan(engine, snap)
    result = _shadow(engine, snap, WEEKLY)
    shadow = result.value
    assert shadow is not None and _hours(shadow.charge_hours), "the weekly plan from 30 % should charge"

    real = _real_plan_after_the_change(WORK_PLAN, WEEKLY)
    assert _hours(shadow.charge_hours) == _hours(real.charge_hours)
    assert shadow.total_kwh == pytest.approx(real.charge_hours["total_kwh"])
    assert shadow.total_cost == pytest.approx(real.charge_hours["total_cost"])
    assert shadow.charging_plan == real.charging_plan


def _live_then_shadow(engine: CJPEngine, snap, overrides: dict):
    """What the comparison will do: the live plan and a shadow plan in one job (the job cache holds what the live plan worked out)."""

    def job():
        engine.cheap_grid_charge_hours(force_recalculate=True)
        return engine.shadow_plan(overrides)

    result = engine.run_job(snap, job)
    assert result.error is None, result.error
    assert result.value is not None
    return result.value


def test_a_shadow_plan_after_the_live_plan_in_the_same_job_is_the_same_plan() -> None:
    engine, snap = _started(WORK_PLAN)
    shadow = _live_then_shadow(engine, snap, WEEKLY)
    real = _real_plan_after_the_change(WORK_PLAN, WEEKLY)
    assert _hours(shadow.charge_hours) == _hours(real.charge_hours)
    assert shadow.charging_plan == real.charging_plan

    # and the other way round, with a work plan day today (the plan asks ready_to_charge(), the car is home)
    engine, snap = _started(LIVE_WEEKLY)
    shadow = _live_then_shadow(engine, snap, SHADOW_WORK_PLAN)
    real = _real_plan_after_the_change(LIVE_WEEKLY, SHADOW_WORK_PLAN)
    assert _hours(shadow.charge_hours) == _hours(real.charge_hours)
    assert shadow.charging_plan == real.charging_plan


def test_a_shadow_plan_is_not_the_live_plan_when_the_settings_differ() -> None:
    """The work plan charges for the 07:00 departure, the weekly plan does not."""
    engine, snap = _started(WORK_PLAN)
    _plan(engine, snap)
    shadow = _shadow(engine, snap, WEEKLY).value
    assert _hours(shadow.charge_hours) != _hours(engine.charge_hours)
    assert shadow.charging_plan[0]["rules"] != engine.charging_plan[0]["rules"]


SOLAR = {**SOLAR_FORECAST_OPTIONS, "forecast_entity_id": "sensor.solcast_today"}
SOLAR_NOW = datetime.datetime.combine(SAT, datetime.time(1, 30))


def _with_the_sun(snap) -> None:
    """A Solcast forecast of sunny days next to the car: the solar forecast of the plan depends on the work plan."""
    snap.platforms = {"sensor.solcast_today": "solcast_solar"}
    snap.states["sensor.solar"] = "0"
    snap.forecast_dict = {
        "hourly": [],
        "daily": [{"datetime": datetime.datetime.combine(SAT + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)],
    }
    snap.solcast = _solcast_rows()


def test_a_shadow_plan_reads_the_solar_forecast_with_its_own_settings() -> None:
    """The forecast of the solar surplus depends on the work plan and the departure: a plan of other settings that reuses the
    live prediction would count on the sun in the hours the car is at work."""
    saturday = {
        "workplan_charging": True, "workday_saturday": True, "workday_departure_saturday": datetime.time(7),
        "workday_homecoming_saturday": datetime.time(16), "workday_distance_needed_saturday": 60.0,
    }
    live = {"solar_charging": True, "charging_method": "weekly"}
    engine, snap = _started(live, SOLAR, SOLAR_NOW, _with_the_sun)
    _plan(engine, snap)
    shadow = _shadow(engine, snap, {**saturday, "charging_method": "fremsynet"}).value
    assert shadow is not None
    assert any(sum(day["solar_kwh_prediction"]) > 0 for key, day in shadow.charging_plan.items() if isinstance(key, int)), "no sun in the plan"

    real = _real_plan_after_the_change(live, {**saturday, "charging_method": "fremsynet"}, SOLAR, SOLAR_NOW, _with_the_sun)
    assert _hours(shadow.charge_hours) == _hours(real.charge_hours)
    # in the job of the live plan too
    same_job_engine, same_job_snap = _started(live, SOLAR, SOLAR_NOW, _with_the_sun)
    assert _live_then_shadow(same_job_engine, same_job_snap, {**saturday, "charging_method": "fremsynet"}).charging_plan == real.charging_plan
    assert shadow.charging_plan == real.charging_plan
    # and it is not the plan the live settings give
    assert shadow.charging_plan != engine.charging_plan


def test_a_shadow_plan_changes_nothing_in_the_engine_and_publishes_nothing() -> None:
    engine, snap = _started(WORK_PLAN)
    _plan(engine, snap)
    result = _shadow(engine, snap, WEEKLY)
    assert result.value is not None
    _nothing_published(result)


def test_a_shadow_plan_does_not_act_on_the_car_or_the_charger() -> None:
    """A work plan day today makes the plan ask ready_to_charge(): with the car home and no cable entity it wakes the car and sets
    the charging rule. The live plan (weekly) never asks it that way; the shadow plan must not do it for it."""
    engine, snap = _started(LIVE_WEEKLY)
    engine.last_wake_up_datetime = reset_datetime()  # the start has woken the car: a wake-up is blocked for 14 minutes
    result = _shadow(engine, snap, SHADOW_WORK_PLAN)
    assert result.value is not None
    assert engine.last_wake_up_datetime == reset_datetime()
    _nothing_published(result)

    # the same settings as the live ones do ask it (the check is only worth something if the plan really wakes the car)
    other, other_snap = _started({**LIVE_WEEKLY, **SHADOW_WORK_PLAN})
    other.last_wake_up_datetime = reset_datetime()
    woken_by_the_plan = other.run_job(other_snap, lambda: other.cheap_grid_charge_hours(force_recalculate=True))
    assert other.last_wake_up_datetime == NOW, "the scenario must make the plan wake the car"
    assert any(event[0] == "wake_up" for event in woken_by_the_plan.events)


def test_a_shadow_plan_does_not_start_a_charger_that_is_off() -> None:
    options = {**OPTIONS, "enabled_entity_id": "switch.charger_enabled"}
    engine, snap = _started(LIVE_WEEKLY, options, tweak=lambda snap: snap.states.update({"switch.charger_enabled": "off"}))
    engine.charger_enabled = False
    result = _shadow(engine, snap, SHADOW_WORK_PLAN)
    assert result.value is not None
    assert engine.charger_enabled is False
    _nothing_published(result)

    # the live plan with those settings does turn it on again (the check is only worth something if the plan really does)
    other, other_snap = _started({**LIVE_WEEKLY, **SHADOW_WORK_PLAN}, options, tweak=lambda snap: snap.states.update({"switch.charger_enabled": "off"}))
    other.charger_enabled = False
    other.run_job(other_snap, lambda: other.cheap_grid_charge_hours(force_recalculate=True))
    assert other.charger_enabled is True, "the scenario must make the plan turn the charger on"


def test_a_shadow_plan_does_not_reset_the_level_of_a_virtual_car() -> None:
    """A virtual car that is unplugged has its level reset to 0 by ready_to_charge(): that is the live plan's to do."""
    options = {**OPTIONS, **VIRTUAL}
    engine, snap = _started(LIVE_WEEKLY, options, status="disconnected", port="off")
    snap.settings["battery_level"] = 50.0  # the start has reset it: the owner enters it again
    result = _shadow(engine, snap, SHADOW_WORK_PLAN)
    assert result.value is not None
    assert snap.settings["battery_level"] == 50.0
    _nothing_published(result)

    # the live plan with those settings does reset it
    other, other_snap = _started({**LIVE_WEEKLY, **SHADOW_WORK_PLAN}, options, status="disconnected", port="off")
    other_snap.settings["battery_level"] = 50.0
    reset = other.run_job(other_snap, lambda: other.cheap_grid_charge_hours(force_recalculate=True))
    assert reset.settings.get("battery_level") == 0.0, "the scenario must make the plan reset the level"


def test_a_job_with_a_shadow_plan_publishes_what_it_publishes_without_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """charge_if_needed twice from the same start, one with a shadow plan of other settings after the live plan."""
    outcomes = []
    published = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
    for with_shadow in (False, True):
        monkeypatch.setattr(lookup, "_utcnow", lambda: published)  # the AI lookup stamps the real clock: the same moment in both runs
        engine, snap = _started(LIVE_WEEKLY)
        if with_shadow:
            plan = Planner.cheap_grid_charge_hours

            def planned_with_a_shadow(self, force_recalculate=False, _plan=plan):
                charge = _plan(self, force_recalculate)
                assert self.shadow_plan(SHADOW_WORK_PLAN) is not None
                return charge

            monkeypatch.setattr(Planner, "cheap_grid_charge_hours", planned_with_a_shadow)
        result = engine.run_job(snap, engine.charge_if_needed, True)
        monkeypatch.undo()
        assert result.error is None, result.error
        outcomes.append((engine, result))
    (plain, plain_result), (shadowed, shadowed_result) = outcomes
    for field in ("states", "attributes", "settings", "setting_limits", "events", "notifications", "mobile_notifications", "db_saves", "config_updates", "charger_problems"):
        assert getattr(shadowed_result, field) == getattr(plain_result, field), field
    assert shadowed.charger_action == plain.charger_action and shadowed.charger_enabled == plain.charger_enabled
    assert shadowed.last_wake_up_datetime == plain.last_wake_up_datetime
    assert (shadowed.rule_set_this_run, shadowed.last_charging_rule_text) == (plain.rule_set_this_run, plain.last_charging_rule_text)
    assert shadowed.charge_hours == plain.charge_hours and shadowed.charging_plan == plain.charging_plan


def test_a_failed_shadow_plan_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, snap = _started(WORK_PLAN)
    _plan(engine, snap)

    def fails(self, energy_prediction):
        self.set_state("overview", "changed by the shadow plan")
        self.set_attr("current_charging_rule", "charge_plan", ["changed"])
        self.persistent_notification("changed", "changed")
        self.last_hash_results["x"] = "changed"
        self._job_cache["x"] = "changed"
        self.charging_plan = {"changed": True}
        self.charger_enabled = not self.charger_enabled
        self.local_energy_prediction_db["solar_prediction"]["changed"] = {"x": 1}
        raise ValueError("the plan failed")

    monkeypatch.setattr(Planner, "build_charging_plan", fails)

    def job():
        engine.price_provider.update_prices()  # the first use in a job merges the prices: that is the job's, not the clone's
        before = _look(engine)
        with pytest.raises(ValueError, match="the plan failed"):
            engine.shadow_plan(WEEKLY)
        return before, _look(engine)

    result = engine.run_job(snap, job)
    assert result.error is None, result.error
    before, after = result.value
    assert {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)} == set()
    _nothing_published(result)

    # the check has teeth: the same changes made on the engine itself are seen
    def on_the_engine():
        seen = _look(engine)
        engine.set_state("overview", "changed")
        return seen != _look(engine)

    assert engine.run_job(snap, on_the_engine).value is True


def test_there_is_no_shadow_plan_where_there_is_no_live_plan() -> None:
    """No price data has arrived yet: the live plan makes no plan, and neither does the shadow plan. Nothing is published."""
    engine = _engine()
    snap = _snap(NOW, WORK_PLAN)
    snap.price_data = None
    live = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert live.error is None and live.value is None
    shadow = engine.run_job(snap, lambda: engine.shadow_plan(WEEKLY))
    assert shadow.error is None and shadow.value is None
    assert live.notifications, "the live plan warns that the price sensor is not there"
    assert shadow.notifications == [], "the clone's warning is not the job's"
    assert shadow.states == {} and shadow.attributes == {} and shadow.events == [] and shadow.db_saves == {}


def test_a_shadow_plan_fails_where_the_live_plan_fails() -> None:
    """Price data has arrived but no price is online and there is no price history: the plan raises, as it always did (the
    error mode of charge_if_needed). The shadow plan raises the same, and leaves the job's notifications and states alone."""
    engine = _engine()
    snap = _snap(NOW, WORK_PLAN)
    snap.price_data = {"attributes": {}, "values": {}}
    live = engine.run_job(snap, lambda: engine.cheap_grid_charge_hours(force_recalculate=True))
    assert isinstance(live.error, ValueError) and "Offline prices error" in str(live.error)
    shadow = engine.run_job(snap, lambda: engine.shadow_plan(WEEKLY))
    assert type(shadow.error) is type(live.error) and str(shadow.error) == str(live.error)
    # the live plan warns in the job (the price sensor is not there); the clone's warning is not the job's
    assert live.notifications and shadow.notifications == []
    assert shadow.states == {} and shadow.attributes == {} and shadow.db_saves == {}


def test_a_cancelled_plan_gives_no_shadow_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan is cancelled (a KeyError of a task that was cancelled) after the inputs are read: chargeHours is None."""
    engine, snap = _started(WORK_PLAN)
    monkeypatch.setattr(Planner, "build_charging_plan", lambda self, energy_prediction: None)
    assert _shadow(engine, snap, WEEKLY).value is None


def test_a_shadow_plan_needs_the_thread_of_a_job_and_settings_of_the_entry() -> None:
    engine, snap = _started(WORK_PLAN)
    with pytest.raises(RuntimeError):
        engine.shadow_plan(WEEKLY)

    def from_another_thread():
        caught: list[BaseException] = []

        def call():
            try:
                engine.shadow_plan(WEEKLY)
            except RuntimeError as err:
                caught.append(err)

        thread = threading.Thread(target=call)
        thread.start()
        thread.join()
        return caught

    result = engine.run_job(snap, from_another_thread)
    assert result.error is None and len(result.value) == 1, "a thread that is not the job's must be refused"

    result = engine.run_job(snap, lambda: engine.shadow_plan({"charging_methodd": "smart"}))
    assert isinstance(result.error, KeyError) and "charging_methodd" in str(result.error)


@pytest.mark.parametrize(
    ("overrides", "refused"),
    [
        ({"workplan_charging": "off"}, True),  # a text is truthy
        ({"workplan_charging": 0}, True),
        ({"min_daily_battery_level": True}, True),
        ({"min_daily_battery_level": "30"}, True),
        ({"forecast_type": 3}, True),
        ({"charging_method": "weekly", "workplan_charging": False, "min_daily_battery_level": 40}, False),
        ({"workday_departure_thursday": datetime.time(6)}, False),
        ({"trip_date_time": datetime.datetime.combine(DAY, datetime.time(18))}, False),
    ],
)
def test_the_overrides_of_a_shadow_plan_are_of_the_kind_of_the_setting(overrides: dict, refused: bool) -> None:
    engine, snap = _started(WORK_PLAN)
    result = engine.run_job(snap, lambda: engine.shadow_plan(overrides))
    if refused:
        assert isinstance(result.error, TypeError), result.error
    else:
        assert result.error is None, result.error


@pytest.mark.parametrize("overrides", [{"charging_method": "weekley"}, {"charging_method": 0}])
def test_an_override_the_plan_would_not_read_is_refused(overrides: dict) -> None:
    """A method that is not one would plan the default method without a word."""
    engine, snap = _started(WORK_PLAN)
    result = engine.run_job(snap, lambda: engine.shadow_plan(overrides))
    assert isinstance(result.error, ValueError), result.error


def test_the_removed_fill_up_switch_is_not_a_setting_to_override() -> None:
    engine, snap = _started(WORK_PLAN)
    result = engine.run_job(snap, lambda: engine.shadow_plan({"fill_up": True}))
    assert isinstance(result.error, KeyError), result.error


def test_the_live_plan_after_a_shadow_plan_is_the_plan_without_it() -> None:
    plain, plain_snap = _started(WORK_PLAN)
    _plan(plain, plain_snap)
    shadowed, shadowed_snap = _started(WORK_PLAN)
    _shadow(shadowed, shadowed_snap, WEEKLY)
    _plan(shadowed, shadowed_snap)
    assert charge_hours(shadowed) == charge_hours(plain)
    assert shadowed.charge_hours == plain.charge_hours
    assert shadowed.charging_plan == plain.charging_plan


EVERYTHING_ON = {
    "solar_charging": True,
    "temperature_efficiency": True,
    "use_measured_charging_loss": True,
    "learn_soc_charge_power": True,
    "learn_departure_time": True,
    "auto_forecast_type": True,
    "workplan_charging": True,
    "workday_saturday": True,
    "workday_departure_saturday": datetime.time(7),
    "workday_homecoming_saturday": datetime.time(16),
    "workday_distance_needed_saturday": 60.0,
    "trip_date_time": datetime.datetime.combine(SAT + datetime.timedelta(days=2), datetime.time(8)),
    "trip_homecoming_date_time": datetime.datetime.combine(SAT + datetime.timedelta(days=3), datetime.time(18)),
    "trip_range_needed": 80.0,
}


@pytest.mark.parametrize(("live", "other"), [("fremsynet", "smart"), ("smart", "fremsynet"), ("weekly", "fremsynet")])
def test_a_shadow_plan_with_the_optional_features_on_is_the_plan_the_engine_makes_and_leaves_no_trace(live: str, other: str) -> None:
    """Solar, a trip, the work plan, the temperature adjusted km/kWh, the measured charging loss and the learning on: the
    comparison runs next to all of them, so the shadow plan must be the real plan of the other method there too."""
    settings = {**EVERYTHING_ON, "charging_method": live}
    if live == "weekly":
        settings["workplan_charging"] = False  # the weekly method and the work plan exclude each other
    engine, snap = _started(settings, SOLAR, SOLAR_NOW, _with_the_sun)
    _plan(engine, snap)
    shadow = _shadow(engine, snap, {"charging_method": other}).value  # also: the engine is the same after it as before
    assert shadow is not None
    if live != "weekly":  # (with the weekly method the work plan is off, and the other plan has nothing to charge for)
        assert _hours(shadow.charge_hours), "the plan should charge for the work plan and the trip"

    real = _real_plan_after_the_change(settings, {"charging_method": other}, SOLAR, SOLAR_NOW, _with_the_sun)
    assert _hours(shadow.charge_hours) == _hours(real.charge_hours)
    assert shadow.charging_plan == real.charging_plan
    assert shadow.total_kwh == pytest.approx(real.charge_hours["total_kwh"])
    # and in the job of the live plan, as the comparison runs it
    same_job_engine, same_job_snap = _started(settings, SOLAR, SOLAR_NOW, _with_the_sun)
    assert _live_then_shadow(same_job_engine, same_job_snap, {"charging_method": other}).charging_plan == real.charging_plan
