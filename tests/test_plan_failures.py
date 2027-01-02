"""A plan that cannot be calculated is the error mode (charge at max), never a silent fall back on the old or a partial plan."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, TZ, _price_rows, snapshot


def _started(method: str = "fremsynet") -> tuple[CJPEngine, object]:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(
        datetime.datetime.combine(DAY, datetime.time(21, 30)),
        level=40.0, settings={"charging_method": method, "workplan_charging": True}, **PLUGGED_IN,
    )
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


def _run(engine: CJPEngine, snap, force: bool = True):
    result = engine.run_job(snap, engine.charge_if_needed, force)
    assert result.error is None, result.error
    return result


def _broken(error: type[Exception]):
    def broken(*args, **kwargs):
        raise error("missing")

    return broken


@pytest.mark.parametrize(
    ("method", "part", "error"),
    [
        ("fremsynet", "get_forecast_type", KeyError),  # before the plan
        ("fremsynet", "future_charging", KeyError),  # the plan itself
        ("fremsynet", "scheduled_planner", RuntimeError),  # the departures
        ("smart", "smart_departure", RuntimeError),  # inside the Smart rule
    ],
)
def test_a_plan_that_fails_is_the_error_mode(method: str, part: str, error: type[Exception], monkeypatch: pytest.MonkeyPatch) -> None:
    engine, snap = _started(method)
    _run(engine, snap)
    assert engine.charger_mode == "normal"
    monkeypatch.setattr(CJPEngine, part, _broken(error))
    _run(engine, snap)
    assert engine.charger_mode == "error" and engine.charger_action == "charge"


def test_the_run_after_a_failed_plan_plans_again_instead_of_keeping_the_old_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    """A forced recalculation that fails leaves the inputs' hash as it was: the next cron must not skip on it."""
    # the error's history entry can change the hash by chance: without it nothing but the plan itself differs
    monkeypatch.setattr(CJPEngine, "charging_history", lambda *args, **kwargs: None)
    engine, snap = _started()
    _run(engine, snap)
    _run(engine, snap)  # the inputs' hash has settled: an unchanged run now skips the planning
    with monkeypatch.context() as patch:
        patch.setattr(CJPEngine, "future_charging", _broken(RuntimeError))
        _run(engine, snap)
        _run(engine, snap, force=False)
        assert engine.charger_mode == "error"
    _run(engine, snap, force=False)
    assert engine.charger_mode == "normal"


def test_a_failure_in_the_fill_up_and_full_charge_rules_is_the_error_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    original = CJPEngine.unscheduled_planner

    def broken_inside(self, ctx, day):
        # the first line of the planner's own try compares the two
        ctx.days_need_between_recommended_full_charge, ctx.days_since_last_fully_charged = 1, None
        return original(self, ctx, day)

    engine, snap = _started()
    _run(engine, snap)
    assert engine.charger_mode == "normal"
    monkeypatch.setattr(CJPEngine, "unscheduled_planner", broken_inside)
    result = _run(engine, snap)
    assert any("Error in fill up or need recommended full charge" in message for message, _title, _id in result.notifications)
    assert engine.charger_mode == "error" and engine.charger_action == "charge"


@pytest.mark.parametrize(
    "settings",
    [{"charging_method": const.CHARGING_METHOD_WEEKLY}, {"charging_method": "fremsynet", "cheap_grid_charging": "on"}],
    ids=["weekly", "cheap grid charging"],
)
def test_a_price_on_the_day_after_the_plan_is_left_out_of_it(settings: dict) -> None:
    """The last day's window ends just after midnight, in a day the plan does not have: a cheap price there must neither
    fail the plan nor end the last day's charging."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(
        datetime.datetime.combine(DAY, datetime.time(21, 30)),
        level=20.0, settings={"workplan_charging": True, **settings}, **PLUGGED_IN,
    )
    forecast = snap.price_data["attributes"]["sensor.price"]["forecast"]
    for days in range(4, 8):
        forecast += _price_rows(DAY + datetime.timedelta(days=days), 1.0)
    midnight = datetime.datetime.combine(DAY + datetime.timedelta(days=8), datetime.time(0), tzinfo=TZ)
    forecast.append({"hour": midnight.isoformat(), "price": 0.01})
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = _run(engine, snap)
    assert not [message for message, _title, _id in result.notifications if "what_day:8" in message]
    assert engine.charger_mode == "normal"


def test_a_failed_check_of_the_room_in_a_booked_hour_books_no_more_than_the_hour_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The booking itself takes what the hour already has off: never more than the charger can give."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(
        datetime.datetime.combine(DAY, datetime.time(21, 30)),
        level=10.0, settings={"charging_method": "fremsynet", "workplan_charging": True, "cheap_grid_charging": "on"}, **PLUGGED_IN,
    )
    assert engine.run_job(snap, engine.startup, {}).error is None
    book, check = CJPEngine.add_to_charge_hours, CJPEngine.kwh_available_in_hour
    plan, failed = {}, {}

    def recording(self, charge_hours, *args, **kwargs):
        if not self.is_shadow:
            plan["hours"] = charge_hours
        return book(self, charge_hours, *args, **kwargs)

    def failing(self, charge_hours, hour):
        # only the check's own reading fails, once per booked hour: the booking right after it reads fine
        if hour not in charge_hours or hour in failed:
            return check(self, charge_hours, hour)
        self.period_kwh_capacity = _broken(RuntimeError)
        try:
            failed[hour] = check(self, charge_hours, hour)
        finally:
            del self.period_kwh_capacity
        return failed[hour]

    monkeypatch.setattr(CJPEngine, "add_to_charge_hours", recording)
    monkeypatch.setattr(CJPEngine, "kwh_available_in_hour", failing)
    _run(engine, snap)
    assert failed and all(answer == [False, False] for answer in failed.values())  # the callers go on to the booking
    booked = {hour: value["kWh"] for hour, value in plan["hours"].items() if isinstance(hour, datetime.datetime)}
    over = {hour: kwh for hour, kwh in booked.items() if kwh > engine.run_job(snap, engine.period_kwh_capacity, hour).value + 0.05}
    assert booked and not over, over


def test_a_partly_booked_hour_gets_only_its_rest_whatever_the_check_said() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(21, 30)), level=10.0, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None
    hour = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(2))
    charge_hours: dict = {}

    def book(kwh_needed: float) -> float:
        # kwh_available False for a booked hour: what a failed check answers
        result = engine.run_job(snap, lambda: engine.add_to_charge_hours(charge_hours, {}, kwh_needed, 0.0, 0.0, hour, 1.0, False, False, False))
        assert result.error is None, result.error
        return charge_hours[hour]["kWh"]

    capacity = engine.run_job(snap, engine.period_kwh_capacity, hour).value
    assert book(3.0) == pytest.approx(3.0)
    assert book(100.0) == pytest.approx(capacity, abs=0.01)  # the rest, not the whole hour on top
    assert book(100.0) == pytest.approx(capacity, abs=0.01)  # a full hour takes nothing more


def test_a_failed_booking_of_an_hour_is_notified_and_skipped_whichever_line_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """add_to_charge_hours handles its own errors. A failure in its first calls used to crash the handler itself."""
    engine, snap = _started("smart")
    monkeypatch.setattr(CJPEngine, "period_charge_capacity", _broken(RuntimeError))
    result = _run(engine, snap)
    assert engine.charger_mode == "normal"
    assert any("Error adding to charge hours" in message for message, _title, _id in result.notifications)


def test_a_failure_in_the_shadow_plan_alone_does_not_touch_the_live_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    original = CJPEngine.smart_departure

    def only_the_shadow_fails(self, ctx, day):
        if self.is_shadow:
            raise RuntimeError("the shadow only")
        return original(self, ctx, day)

    engine, snap = _started("fremsynet")
    monkeypatch.setattr(CJPEngine, "smart_departure", only_the_shadow_fails)
    result = _run(engine, snap)
    assert engine.charger_mode == "normal"
    assert "Skøn med" not in result.attributes["overview"]["overview"]
