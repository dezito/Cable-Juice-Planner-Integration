"""The comparison under the departure plan: the plan of the other charging method next to the live one.

Foresighted AI charging is shown against Smart, Smart and the weekly method against Foresighted AI charging. The other plan is
a shadow run (engine/planner/shadow.py); the section is an extra, so a shadow run that fails or finds no plan hides it and
leaves the live plan as it is.
"""
from __future__ import annotations

import datetime
import logging
import re

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.planner.comparison import (
    DATABASE,
    FORECAST,
    MARK_DATABASE,
    MARK_FORECAST,
    MARK_UNKNOWN,
    OTHER_METHOD,
    UNKNOWN,
    ComparedHour,
    MethodComparison,
    price_source_kind,
)
from custom_components.cable_juice_planner.engine.planner.shadow import ShadowPlan
from custom_components.cable_juice_planner.utils.formatting import load_texts

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, _price_rows, default_settings, snapshot

TEXTS = load_texts("da", "DKK")  # the texts as the integration loads them (the currency and the units filled in)
TOMORROW = DAY + datetime.timedelta(days=1)
NAMES = {"fremsynet": "Fremsynet AI-opladning", "smart": "Smart", "weekly": "Optimal ugeopladning"}
NOTHING_PLANNED = "Skøn med Fremsynet AI-opladning: kan ikke vises, fordi planen med den ladeform ikke køber noget fra nettet"


def _at(day: datetime.date, hour: int, minute: int = 30) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute))


def _plan(method: str, hour: int = 21, *, level: float = 40.0, settings: dict | None = None, edit=None):
    """An engine started and planned once at <hour>:30 on DAY with the charging method `method`."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(_at(DAY, hour), level=level, settings={"charging_method": method, **(settings or {})}, **PLUGGED_IN)
    if edit:
        edit(snap)
    assert engine.run_job(snap, engine.startup, {}).error is None
    result = engine.run_job(snap, engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def _overview(result) -> str:
    return result.attributes["overview"]["overview"]


def _forecast_only_tomorrow(snap) -> None:
    """Before the prices of tomorrow are published (about 13:00): none in raw_tomorrow, the forecast has them."""
    attributes = snap.attributes["sensor.price"]
    forecast_rows = _price_rows(TOMORROW, 0.8)
    for row in forecast_rows:
        if datetime.datetime.fromisoformat(row["hour"]).hour <= 6:
            row["price"] = 0.2
    attributes["raw_tomorrow"] = []
    attributes["tomorrow_valid"] = False
    attributes["forecast"] = forecast_rows + attributes["forecast"]


def _hours(engine: CJPEngine) -> dict:
    return {key: value for key, value in engine.charge_hours.items() if isinstance(key, datetime.datetime)}


# --- which method is compared -------------------------------------------------------------------------------------------


def test_each_method_is_compared_with_the_one_the_user_is_not_on() -> None:
    assert OTHER_METHOD == {"fremsynet": "smart", "smart": "fremsynet", "weekly": "fremsynet"}
    assert set(OTHER_METHOD) == set(const.PLANNING_METHODS)  # Always charge and Do not charge plan nothing to compare


@pytest.mark.parametrize("live", const.PLANNING_METHODS)
def test_the_section_shows_the_other_method_without_a_work_plan(live: str) -> None:
    """Smart or the weekly method show Foresighted AI charging, Foresighted AI charging shows Smart. Nothing in it depends on a
    work plan or on the departure plan having a total."""
    engine, result = _plan(live)
    assert default_settings()["workplan_charging"] is False
    overview = _overview(result)
    other = NAMES[OTHER_METHOD[live]]
    assert f"Skøn med {other}:" in overview, overview
    assert f"Ladeoversigt (**Skøn med {other}**)" in overview  # (Foresighted AI charging charges for the typical daily distance)
    assert f"Skøn med {NAMES[live]}:" not in overview


@pytest.mark.parametrize("live", const.PLANNING_METHODS)
def test_the_shadow_plan_is_made_once_with_only_the_method_changed(live: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """One shadow run per plan (the clone makes none of its own), and only the method is overridden: the work plan and the
    other settings of the user carry through."""
    calls: list[dict] = []
    original = CJPEngine.shadow_plan

    def counting(self, settings):
        calls.append(dict(settings))
        return original(self, settings)

    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(_at(DAY, 21), settings={"charging_method": live}, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None
    monkeypatch.setattr(CJPEngine, "shadow_plan", counting)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert calls == [{"charging_method": OTHER_METHOD[live]}]


# --- the numbers ---------------------------------------------------------------------------------------------------------


def test_the_estimate_is_the_plan_the_other_method_makes_with_both_sides_and_the_difference() -> None:
    live, live_result = _plan("fremsynet")
    smart, _ = _plan("smart")
    live_kwh, live_cost = live.charge_hours["total_kwh"], live.charge_hours["total_cost"]
    kwh, cost = smart.charge_hours["total_kwh"], smart.charge_hours["total_cost"]
    assert kwh > live_kwh + 1.0, "Smart fills the battery to the max level, Foresighted AI charging only what is needed"

    overview = _overview(live_result)
    assert f"Skøn med Smart: {kwh:.1f}kWh {cost:.2f}kr ({cost / kwh:.2f}kr/kWh)" in overview
    assert f"nu {live_kwh:.1f}kWh {live_cost:.2f}kr" in overview
    assert f"forskel {kwh - live_kwh:+.1f}kWh {cost - live_cost:+.2f}kr" in overview
    assert "Forskel er skøn minus nu." in overview  # the sign of the difference is said
    assert "uden sol og husbatteri" in overview  # a grid purchase only: said
    assert "de to planer kan lade forskellige mængder" in overview  # the plans can charge different amounts: said


def test_the_hours_of_the_other_plan_are_listed_with_their_total() -> None:
    live, live_result = _plan("fremsynet")
    smart, _ = _plan("smart")
    overview = _overview(live_result)
    section = overview[overview.index("Skøn med Smart"):]
    for timestamp, value in _hours(smart).items():
        assert f"**{timestamp.strftime('%d/%m %H:%M')}**" in section
        assert f"**{value['kWh']:.2f}**" in section
    assert f"{TEXTS['ui.common.total']} {smart.charge_hours['total_kwh']:.1f}kWh" in section


def test_nothing_is_shown_when_neither_plan_charges() -> None:
    """At the max level and no driving to do: there is nothing to compare."""
    _, result = _plan("smart", level=100.0, settings={"typical_daily_distance": 0.0})
    assert "Skøn med" not in _overview(result)


def test_hours_that_run_on_are_one_row_and_a_new_price_source_starts_a_new_one() -> None:
    engine, _ = _plan("fremsynet")
    start = _at(DAY + datetime.timedelta(days=2), 1, 0)
    found: list = []

    def job() -> None:
        kwh = engine.period_kwh_capacity(start)  # a full hour: the next one starts where it ends
        compared = tuple(
            ComparedHour(start + datetime.timedelta(hours=index), "⚡", 10.0, kwh, 1.0 + index, kwh * (1.0 + index), source)
            for index, source in enumerate(("", "", FORECAST, FORECAST))
        )
        comparison = MethodComparison("smart", DAY, 4 * kwh, 10 * kwh, False, 0.0, 0.0, compared)
        found.extend((kwh, engine._comparison_windows(compared), "\n".join(engine._comparison_lines(comparison))))

    assert engine.run_job(snapshot(_at(DAY, 21), **PLUGGED_IN), job).error is None
    kwh, windows, text = found
    rows = [(begins.hour, ends.hour, len(held), held[0].source) for begins, ends, held in windows]
    assert rows == [(1, 3, 2, ""), (3, 5, 2, FORECAST)]
    day = start.strftime("%d/%m")
    assert f"**{day} 01:00-03:00** | **20** | **{2 * kwh:.2f}** | **1.50** | **{3 * kwh:.2f}**" in text, text
    assert f"**{day} 03:00-05:00**{MARK_FORECAST} | **20** |" in text, text
    assert text.count("<details>") == 2 and f"**{day} 02:00** |" in text, "every hour is still there, folded"


@pytest.mark.parametrize(
    ("other", "live", "cost", "difference"),
    [
        # (cost, unpriced kWh) of each plan of 20.4 kWh
        ((100.0, 10.4), (220.0, 0.0), "100.00", "–"),  # a difference would say that the kWh without a price are free
        ((100.0, 10.4), (112.0, 10.4), "100.00", "-12.00"),  # the same kWh have no price in both
        ((0.0, 20.4), (0.0, 20.4), "–", "–"),
        ((232.0, 0.0), (220.0, 0.0), "232.00", "+12.00"),
    ],
)
def test_the_difference_in_money_is_shown_only_when_the_same_kwh_have_no_price(other, live, cost, difference) -> None:
    engine, _ = _plan("fremsynet")
    comparison = MethodComparison("smart", DAY, 20.4, other[0], False, 20.4, live[0], (), unpriced_kwh=other[1], live_unpriced_kwh=live[1])
    job = engine.run_job(snapshot(_at(DAY, 21), settings={"charging_method": "fremsynet"}, **PLUGGED_IN), engine._comparison_lines, comparison)
    assert job.error is None
    text = "\n".join(job.value)
    assert f"Skøn med Smart: 20.4kWh {cost}kr" in text and f"forskel +0.0kWh {difference}kr" in text, text
    assert f"{TEXTS['ui.common.total']} 20.4kWh {cost}kr" in text and "0.00" not in text.replace("0.00kr/kWh", "").replace("00.00", "").replace("20.00", "")
    # the kWh without a price of both plans are told, each with its method
    for name, kwh in ((NAMES["smart"], other[1]), (NAMES["fremsynet"], live[1])):
        assert (f"{name}: {TEXTS['ui.common.kwh_without_price'].format(kwh=kwh)}" in text) is (kwh > 0.0), text


# --- the prices ------------------------------------------------------------------------------------------------------------


def test_hours_priced_by_the_forecast_are_marked_and_counted() -> None:
    _, result = _plan("fremsynet", hour=11, edit=_forecast_only_tomorrow)
    overview = _overview(result)
    assert MARK_FORECAST in overview, overview
    assert "timer er prissat efter prisprognosen" in overview
    assert "prishistorikken" not in overview


def test_published_prices_are_not_marked() -> None:
    """At 21:30 the prices of today and tomorrow are published; the days after them are the price provider's forecast."""
    _, result = _plan("fremsynet")
    overview = _overview(result)
    section = overview[overview.index("Skøn med Smart"):]
    rows = re.findall(r"\*\*(\d\d)/\d\d \d\d:\d\d\*\*(\S*) \|", section)
    published = [mark for day, mark in rows if int(day) <= TOMORROW.day]
    forecast = [mark for day, mark in rows if int(day) > TOMORROW.day]
    assert published and forecast, rows
    assert set(published) == {""} and set(forecast) == {MARK_FORECAST}
    assert MARK_DATABASE not in overview and MARK_UNKNOWN not in overview  # (every hour of the plan has a known source)


@pytest.mark.parametrize(
    ("source", "kind"),
    [("energidataservice:forecast", FORECAST), ("database", DATABASE), ("offline", DATABASE), ("energidataservice:real", "")],
)
def test_the_price_source_of_an_hour_is_found_also_when_the_hour_starts_inside_its_interval(source: str, kind: str) -> None:
    """A planned hour can start at a minute (a departure at 07:20): the interval that covers it holds the source."""
    start = _at(DAY, 7, 0)
    prices = {start + datetime.timedelta(hours=hour): 1.0 for hour in range(3)}
    sources = {start + datetime.timedelta(hours=1): source}
    assert price_source_kind(start + datetime.timedelta(hours=1), prices, sources) == kind
    assert price_source_kind(start + datetime.timedelta(hours=1, minutes=20), prices, sources) == kind
    assert price_source_kind(start, prices, sources) == UNKNOWN  # (no source for it in the cache)


def test_an_hour_the_cache_has_no_source_for_is_marked_unknown_and_counted() -> None:
    start = _at(DAY, 7, 0)
    prices = {start: 1.0, start + datetime.timedelta(hours=1): 1.0}
    assert price_source_kind(start, prices, {}) == UNKNOWN
    assert price_source_kind(start + datetime.timedelta(minutes=20), prices, {start: "x:real"}) == ""
    hours = tuple(ComparedHour(start + datetime.timedelta(minutes=15 * index), "⚡", 1.0, 1.0, 1.0, 1.0, UNKNOWN if index < 5 else "") for index in range(8))
    assert MethodComparison("smart", DAY, 8.0, 8.0, False, 0.0, 0.0, hours).unknown_hours == 2


def test_the_price_source_follows_quarter_hour_prices() -> None:
    start = _at(DAY, 7, 0)
    prices = {start + datetime.timedelta(minutes=15 * index): 1.0 for index in range(8)}
    sources = {start + datetime.timedelta(minutes=15 * index): "x:forecast" if index >= 4 else "x:real" for index in range(8)}
    assert price_source_kind(_at(DAY, 7, 40), prices, sources) == ""
    assert price_source_kind(_at(DAY, 8, 20), prices, sources) == FORECAST


# --- the live plan does not depend on it -----------------------------------------------------------------------------------


@pytest.mark.parametrize("live", const.PLANNING_METHODS)
def test_the_live_plan_is_the_same_with_and_without_the_comparison(live: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with_comparison, result = _plan(live)
    assert "Skøn med" in _overview(result)
    monkeypatch.setattr(CJPEngine, "comparison_plan", lambda self: None)
    without, plain = _plan(live)
    assert "Skøn med" not in _overview(plain)
    assert _hours(with_comparison) == _hours(without)
    assert with_comparison.charge_hours["total_kwh"] == without.charge_hours["total_kwh"]
    assert with_comparison.charge_hours["total_cost"] == without.charge_hours["total_cost"]
    assert with_comparison.charging_plan == without.charging_plan
    assert result.states == plain.states
    assert result.events == plain.events


@pytest.mark.parametrize("failure", ["raises", "no plan"])
def test_a_shadow_plan_that_fails_hides_the_section_and_leaves_the_plan_alone(failure: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    baseline, _ = _plan("fremsynet")

    def broken(self, settings):
        raise RuntimeError("no luck")

    monkeypatch.setattr(CJPEngine, "shadow_plan", broken if failure == "raises" else lambda self, settings: None)
    with caplog.at_level(logging.WARNING):
        engine, result = _plan("fremsynet")
    assert "Skøn med" not in _overview(result)
    assert "Afgangsplan" in _overview(result), "the rest of the overview is there"
    assert _hours(engine) == _hours(baseline)
    assert engine.charge_hours["total_kwh"] == baseline.charge_hours["total_kwh"]
    assert (failure == "raises") == any("could not be planned" in record.getMessage() for record in caplog.records)


def test_a_comparison_that_cannot_be_made_or_shown_hides_only_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(self, *args):
        raise ValueError("odd totals")

    monkeypatch.setattr(CJPEngine, "method_comparison", broken)
    _, result = _plan("fremsynet")
    overview = _overview(result)
    assert "Skøn med" not in overview and "Afgangsplan" in overview

    monkeypatch.undo()
    monkeypatch.setattr(CJPEngine, "_comparison_lines", broken)
    _, result = _plan("fremsynet")
    overview = _overview(result)
    assert "Skøn med" not in overview and "Afgangsplan" in overview


def test_a_method_with_no_rule_on_is_told_not_shown_as_a_saving() -> None:
    """Weekly is live: Foresighted AI charging has no rule that plans on, so its plan is empty. That is no saving: the section
    says so, with no kWh, price or difference."""
    engine, result = _plan("weekly", settings={"typical_daily_distance": 0.0})
    overview = _overview(result)
    assert NOTHING_PLANNED in overview
    assert "forskel" not in overview and "Ladeoversigt (**Skøn med" not in overview
    # with a rule that plans on (cheap power) the numbers are shown
    _, with_rule = _plan("weekly", settings={"typical_daily_distance": 0.0, "cheap_grid_charging": True})
    assert NOTHING_PLANNED not in _overview(with_rule) and "forskel" in _overview(with_rule)


@pytest.mark.parametrize(
    "rule", ["forced_charging_daily_battery_level", "allow_manual_charging_now", "allow_manual_charging_solar", "solar_charging", "calculate_charging_loss"]
)
def test_a_rule_that_only_acts_while_charging_is_not_shown_as_a_saving(rule: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Foresighted AI charging with only such a rule on does charge, but its plan books no hours: an empty plan, no saving."""
    settings: dict = {"typical_daily_distance": 0.0}
    if rule == "solar_charging":  # (its setting is only there with solar configured)
        monkeypatch.setattr(CJPEngine, "solar_charging_enabled", lambda self: True)
    else:
        settings[rule] = True
    engine, result = _plan("weekly", settings=settings)

    other = []
    assert engine.run_job(snapshot(_at(DAY, 21), settings={"charging_method": "weekly", **settings}, **PLUGGED_IN),
                          lambda: other.append(engine.shadow_plan({"charging_method": "fremsynet"}))).error is None
    assert other[0].total_kwh == 0.0, "the scenario: nothing is planned with that rule alone"
    overview = _overview(result)
    assert NOTHING_PLANNED in overview
    assert "forskel" not in overview


def _other_total(engine: CJPEngine, method: str, other: str, settings: dict) -> float:
    plans = []
    snap = snapshot(_at(DAY, 21), settings={"charging_method": method, **settings}, **PLUGGED_IN)
    assert engine.run_job(snap, lambda: plans.append(engine.shadow_plan({"charging_method": other}))).error is None
    return plans[0].total_kwh


# a rule that plans, but finds nothing to book: the work plan with no work day
NOTHING_TO_BOOK = {"typical_daily_distance": 0.0, "workplan_charging": True}


def test_a_planning_rule_with_nothing_to_book_and_forced_charging_is_not_shown_as_a_saving() -> None:
    settings = {**NOTHING_TO_BOOK, "forced_charging_daily_battery_level": True}
    engine, result = _plan("weekly", settings=settings)
    assert _other_total(engine, "weekly", "fremsynet", settings) == 0.0, "the scenario: the rule books nothing"
    overview = _overview(result)
    assert NOTHING_PLANNED in overview and "forskel" not in overview


def test_a_planning_rule_with_nothing_to_book_is_shown_as_zero_without_such_a_rule() -> None:
    """Nothing charges outside the plan: the other method would really buy nothing."""
    engine, result = _plan("weekly", settings=NOTHING_TO_BOOK)
    assert _other_total(engine, "weekly", "fremsynet", NOTHING_TO_BOOK) == 0.0
    overview = _overview(result)
    assert NOTHING_PLANNED not in overview and "forskel" in overview


@pytest.mark.parametrize("forced", [True, False])
def test_an_empty_live_plan_with_forced_charging_hides_the_section(forced: bool) -> None:
    """Foresighted AI charging is live with nothing to book, Smart would buy. With forced charging on the car is charged
    outside the live plan, so Smart's price is no extra cost against it; without it nothing is charged now, as shown."""
    settings = {"typical_daily_distance": 0.0, "forced_charging_daily_battery_level": forced}
    engine, result = _plan("fremsynet", settings=settings)
    assert engine.charge_hours["total_kwh"] == 0.0 and _other_total(engine, "fremsynet", "smart", settings) > 0.0
    assert ("Skøn med Smart" in _overview(result)) is not forced


def test_hours_that_are_planned_are_shown_whatever_the_flag_says() -> None:
    """The text is for an empty plan only: numbers are never hidden."""
    engine, _ = _plan("fremsynet")
    live = {"total_kwh": 10.0, "total_cost": 15.0}
    other = ShadowPlan(charge_hours={"total_kwh": 12.5, "total_cost": 25.0}, charging_plan={}, no_planned_rules=True, charges_outside_plan=True)
    plan = {0: {"start_of_day": _at(DAY, 0, 0)}}
    assert "forskel +2.5kWh" in " ".join(engine.method_comparison_overview(live, plan, other, {}))


def test_the_numbers_of_the_section_are_those_of_the_two_plans() -> None:
    """Hand-counted: 10 kWh for 15 kr now, 12.5 kWh for 25 kr with the other method."""
    engine, _ = _plan("fremsynet")
    live = {"total_kwh": 10.0, "total_cost": 15.0}
    other = ShadowPlan(charge_hours={"total_kwh": 12.5, "total_cost": 25.0}, charging_plan={})
    plan = {0: {"start_of_day": _at(DAY, 0, 0)}, 7: {"start_of_day": _at(DAY + datetime.timedelta(days=7), 0, 0)}}
    text = " ".join(engine.method_comparison_overview(live, plan, other, {}))
    assert "Skøn med Smart: 12.5kWh 25.00kr (2.00kr/kWh)" in text
    assert "nu 10.0kWh 15.00kr (1.50kr/kWh)" in text
    assert "forskel +2.5kWh +10.00kr" in text
    assert "frem til 29/10" in text
    # the other plan charges nothing: no price per kWh to show (0.00 would read as free power), and a negative difference
    nothing = ShadowPlan(charge_hours={"total_kwh": 0.0, "total_cost": 0.0}, charging_plan={})
    text = " ".join(engine.method_comparison_overview(live, plan, nothing, {}))
    assert "Skøn med Smart: 0.0kWh 0.00kr (–kr/kWh)" in text and "forskel -10.0kWh -15.00kr" in text
    # neither charges: nothing to show
    assert engine.method_comparison_overview({"total_kwh": 0.0, "total_cost": 0.0}, plan, nothing, {}) == []


def test_the_hours_priced_by_the_forecast_are_counted_as_clock_hours_not_price_periods() -> None:
    start = _at(DAY, 7, 0)
    quarters = tuple(
        ComparedHour(start + datetime.timedelta(minutes=15 * index), "⚡", 1.0, 1.0, 1.0, 1.0, FORECAST if index < 6 else "") for index in range(8)
    )
    comparison = MethodComparison("smart", DAY, 8.0, 8.0, False, 0.0, 0.0, quarters)
    assert comparison.forecast_hours == 2 and comparison.database_hours == 0  # 07:00-08:30 is two hours, not six periods


def test_the_other_plan_sees_the_reset_of_a_trip_that_has_left(monkeypatch: pytest.MonkeyPatch) -> None:
    """charge_if_needed resets a trip three hours after its departure and remembers the car as away, before it plans: the
    shadow plan is made after that, from the same settings and the same trip as the live plan."""
    shadows: list[ShadowPlan] = []
    original = CJPEngine.shadow_plan

    def keeping(self, settings):
        shadows.append(original(self, settings))
        return shadows[-1]

    monkeypatch.setattr(CJPEngine, "shadow_plan", keeping)
    trip = {"trip_date_time": _at(DAY, 18, 0), "trip_homecoming_date_time": _at(TOMORROW, 10, 0), "trip_charge_procent": 80.0}
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(_at(DAY, 21), level=40.0, settings=trip, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None
    shadows.clear()
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert snap.settings["trip_date_time"] is None and engine.trip_away, "the scenario: the trip is reset and remembered"
    other = shadows[-1]
    for key in ("trip", "trip_battery_level_needed", "offday", "workday"):
        assert [other.charging_plan[day][key] for day in range(8)] == [engine.charging_plan[day][key] for day in range(8)], key


# --- the log ---------------------------------------------------------------------------------------------------------------


def test_the_clone_of_a_shadow_plan_leaves_the_control_log_lines_out(caplog: pytest.LogCaptureFixture) -> None:
    """The shadow plan runs on every plan, and shares the checks of the car and the charger with the control: those say what
    they do in the log, and must not repeat the live plan's lines on every cycle."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(_at(DAY, 21), settings={"typical_daily_distance": 0.0}, **PLUGGED_IN)
    assert engine.run_job(snap, engine.startup, {}).error is None

    def job() -> None:
        clone = engine.shadow_clone({})
        assert clone.is_shadow and not engine.is_shadow
        clone.fire_ev_request("wake_up")
        engine.fire_ev_request("wake_up")

    with caplog.at_level(logging.INFO):
        assert engine.run_job(snap, job).error is None
    assert [record.getMessage() for record in caplog.records if "EV request" in record.getMessage()] == ["EV request: wake_up "]


def test_the_shadow_plan_does_not_log_the_hours_it_plans(caplog: pytest.LogCaptureFixture) -> None:
    """Live Foresighted AI charging, shadow Smart: the log has no hour added for Smart, which the user is not on."""

    def added(method: str) -> list[str]:
        caplog.clear()
        with caplog.at_level(logging.INFO):
            _plan(method)
        return [record.getMessage() for record in caplog.records if record.getMessage().startswith("Adding") and "'smart'" in record.getMessage()]

    assert added("smart"), "Smart does log the hours it adds when it is the live method"
    assert added("fremsynet") == []


# --- the texts -------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
def test_the_texts_of_the_comparison_fill_in_in_every_language(language: str) -> None:
    texts = load_texts(language, "DKK")
    base = "ui.cheap_grid_charge_hours.departure_plan."
    values = {
        "method": "X", "kwh": "1.0", "cost": "2.00", "per_kwh": "2.00", "other_kwh": "3.0", "other_cost": "4.00", "other_per_kwh": "1.33",
        "difference_kwh": "+2.0", "difference_cost": "+2.00", "until": "29/10", "hours": 3,
    }
    for key in ("comparison_summary", "comparison_plan", "comparison_note", "comparison_no_rules", "comparison_forecast_hours", "comparison_database_hours"):
        text = texts[base + key]
        filled = text.format(**values)  # a placeholder the code does not give is a KeyError here
        assert "{" not in filled and "}" not in filled and "'" not in text and '"' not in text, (language, key)
    for method in const.CHARGING_METHODS:
        assert texts[f"{base}method.{method}"]
    # "AI" is never translated
    assert "AI" in texts[f"{base}method.fremsynet"]
