"""The hours the user chooses (action choose_hours): charge from the grid in them, or never, with the rest of the plan worked out
around it (engine/planner/hour_rules.py) and the live control doing the same (engine/control/hour_choices.py)."""
from __future__ import annotations

import datetime
import json
import re

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.control import readiness
from custom_components.cable_juice_planner.engine.planner.hour_rules import (
    AUTOMATIC, CHARGE, QUIET, SKIP, HourRules, dump_choices, hour_start, load_choices, quiet_window,
)
from custom_components.cable_juice_planner.engine.state import JobResult
from custom_components.cable_juice_planner.utils.formatting import load_texts

from .conftest import OBJECT_PREFIX
from .test_car_detection import _setup, _unload
from .test_departure_readiness import NOT_READY, Car, _at, _snap, _workday
from .engine_helpers import DAY, MAX_WATT, PLUGGED_IN, TEXTS, TZ, _charger_amps, charge_hours
from .test_guest_charging import CAR_GUEST, _guest_arrives, _select
from .test_quiet_hours import quiet
from .test_shadow_plan import SOLAR, SOLAR_NOW, _started, _with_the_sun

TIME = datetime.time
UTC = datetime.UTC
WEEKLY = {"charging_method": "weekly", "typical_daily_distance": 0.0}
TOMORROW = DAY + datetime.timedelta(days=1)
EVENING = _at(18, 0)  # the dearest hours of the day


def _car(now: datetime.datetime, settings: dict | None = None, choices: dict | None = None, **kwargs) -> Car:
    """A car planned at <now> with the choices {(start, hours): choice}."""
    car = Car(now, settings=settings or WEEKLY, **{"level": 40, **PLUGGED_IN, **kwargs})
    for (start, hours), choice in (choices or {}).items():
        assert car.run(now, car.engine.choose_hours, start, hours, choice).value is None
    car.result = car.run(now, car.engine.charge_if_needed, True)
    return car


def _at_live(car: Car, now: datetime.datetime, **kwargs) -> str:
    car.result = car.run(now, car.engine.charge_if_needed, True, **kwargs)
    return car.engine.charger_action


def _total(car: Car) -> float:
    return sum(car.engine.charge_hours[ts]["kWh"] for ts in charge_hours(car.engine))


def _results(car: Car) -> list[tuple[str, str]]:
    """What the entity shows: the choice and what became of it."""
    return [(row["choice"], row["result"]) for row in car.engine.own_attr("chosen_hour", "choices")]


# ---------------------------------------------------------------------- #
# the plan
# ---------------------------------------------------------------------- #


def test_a_chosen_hour_is_charged_whatever_the_price_and_other_hours_are_dropped() -> None:
    free, car = _car(_at(12)), _car(_at(12), choices={(EVENING, 1): CHARGE})
    assert EVENING not in charge_hours(free.engine)
    assert EVENING in charge_hours(car.engine) and car.engine.charge_hours[EVENING]["chosen_hour"] is True
    # the dearest of the cheap hours is not needed any more, and the car gets the same in all
    assert _total(car) == pytest.approx(_total(free), abs=0.1)
    cheap = [car.engine.charge_hours[ts]["kWh"] for ts in charge_hours(car.engine) if ts != EVENING]
    assert sum(cheap) == pytest.approx(_total(free) - car.engine.charge_hours[EVENING]["kWh"], abs=0.1)
    # the real cost is in the plan
    hour = car.engine.charge_hours[EVENING]
    assert hour["Price"] == pytest.approx(2.68) and hour["Cost"] == pytest.approx(2.68 * hour["kWh"], rel=0.01)


def test_a_skipped_hour_moves_its_energy_to_another() -> None:
    free = _car(_at(12))
    cheapest = charge_hours(free.engine)[0]
    car = _car(_at(12), choices={(cheapest, 1): SKIP})
    assert cheapest not in charge_hours(car.engine)
    assert _total(car) == pytest.approx(_total(free), abs=0.1)
    assert set(charge_hours(car.engine)) > set(charge_hours(free.engine)) - {cheapest}


def test_without_a_choice_the_plan_is_the_same() -> None:
    free, car = _car(_at(12)), _car(_at(12), choices={(EVENING, 3): CHARGE, (EVENING.replace(hour=19), 1): SKIP, (EVENING, 4): AUTOMATIC})
    assert car.engine.hour_choices == {}
    assert free.engine.charge_hours == car.engine.charge_hours and free.engine.charging_plan == car.engine.charging_plan


def test_a_departure_gets_what_a_chosen_hour_gives() -> None:
    """The energy of the hour counts for the departure, so fewer cheap hours are bought for it."""
    settings = {"typical_daily_distance": 0.0, **_workday(TIME(7), 100.0)}
    now = _at(12, day=DAY - datetime.timedelta(days=1))
    evening = now.replace(hour=18, minute=0)
    free, car = _car(now, settings, level=25), _car(now, settings, {(evening, 1): CHARGE}, level=25)
    assert evening in charge_hours(car.engine)
    assert _total(car) == pytest.approx(_total(free), abs=0.3)
    assert car.engine.charging_plan[1]["departure_shortfall"] is None


# ---------------------------------------------------------------------- #
# the order of what decides
# ---------------------------------------------------------------------- #


def test_the_live_control_does_what_the_plan_says() -> None:
    car = _car(_at(17), choices={(EVENING, 1): CHARGE})
    assert _at_live(car, _at(17, 55)) == "stop"
    assert _at_live(car, _at(18, 0)) == "charge"
    assert car.result.states["charging_watts"] == MAX_WATT
    assert car.result.states["current_charging_rule"].endswith(TEXTS["ui.charge_if_needed.chosen_hour"].format(watt=MAX_WATT))
    assert _at_live(car, _at(19, 0)) == "stop"
    # Always charge would charge in every hour
    always = _car(_at(17), {**WEEKLY, "charging_method": "always"}, {(EVENING, 1): SKIP})
    assert [_at_live(always, moment) for moment in (_at(17, 55), _at(18, 0), _at(18, 55), _at(19, 0))] == ["charge", "stop", "stop", "charge"]


def test_the_live_control_and_the_plan_ask_the_same_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """One decision: a rule that closes every hour closes the plan and the charger."""
    monkeypatch.setattr(HourRules, "at", lambda self, moment, needed=False: SKIP)
    for method in ("weekly", "smart", "always"):
        car = _car(_at(3), {**WEEKLY, "charging_method": method, **quiet(12, 13)}, level=10)
        assert charge_hours(car.engine) == [] and car.engine.charger_action == "stop"


def test_a_choice_goes_before_the_quiet_hours() -> None:
    settings = {**WEEKLY, **quiet(17, 21)}
    car = _car(_at(17), settings, {(EVENING, 1): CHARGE})
    assert EVENING in charge_hours(car.engine)
    assert [_at_live(car, moment) for moment in (_at(17, 30), _at(18, 0), _at(19, 0))] == ["stop", "charge", "stop"]


def test_a_skipped_hour_goes_before_a_departure_and_the_user_is_told_once() -> None:
    now = _at(23, 30, DAY - datetime.timedelta(days=1))
    settings = {"typical_daily_distance": 0.0, **_workday(TIME(7), 100.0)}
    midnight = datetime.datetime.combine(DAY, TIME(0))
    car = _car(now, settings, {(midnight, 6): SKIP}, level=20)
    assert not [ts for ts in charge_hours(car.engine) if ts.hour < 6]
    shortfall = car.engine.charging_plan[1]["departure_shortfall"]
    assert shortfall["reason"] == readiness.REASON_CHOICE
    for moment in (_at(1), _at(3), _at(5, 0), _at(6, 40)):
        car.cron(moment)
        assert car.engine.charger_action == ("charge" if moment.hour == 6 else "stop")
    [notice] = car.titled(NOT_READY)
    assert TEXTS["ui.notify_departure.reason_skipped_hours"] in notice["message"]


def test_the_manual_switch_goes_before_a_skipped_hour() -> None:
    settings = {**WEEKLY, "allow_manual_charging_now": True}
    car = _car(_at(18), settings, {(EVENING, 1): SKIP})
    assert car.engine.charger_action == "charge"


def test_a_chosen_hour_does_not_charge_a_guest() -> None:
    car = _car(_at(18), choices={(EVENING, 1): CHARGE})
    assert car.engine.charger_action == "charge"
    snap = _snap(_at(18, 35), **car.kwargs)
    snap.charger_guest = True
    result = car.engine.run_job(snap, car.engine.charge_if_needed, True)
    assert result.error is None and car.engine.charger_action == "stop"
    assert _results(car) == [(CHARGE, "guest")]


@pytest.mark.parametrize(("live", "action", "amps"), [([10, 10, 10], "charge", [10, 10, 10]), ([0, 0, 0], "stop", [0, 0, 0])])
def test_the_load_balancing_goes_before_a_chosen_hour(live: list[int], action: str, amps: list[int]) -> None:
    car = _car(_at(18), choices={(EVENING, 1): CHARGE}, site={"live": live, "circuit_phases": None})
    assert car.engine.charger_action == action and _charger_amps(car.result) == amps


def test_the_kwh_limit_goes_before_a_chosen_hour() -> None:
    car = _car(_at(12), choices={(EVENING, 3): CHARGE}, options={"max_kwh_per_charge": 4.0})
    assert _total(car) == pytest.approx(4.0, abs=0.05)
    assert _results(car) == [(CHARGE, "planned"), (CHARGE, "kwh_limit")]


def test_do_not_charge_refuses_a_chosen_hour_and_stops_an_old_one() -> None:
    car = _car(_at(17), choices={(EVENING, 1): CHARGE})
    off = {"settings": {**WEEKLY, "charging_method": "off"}}
    assert _at_live(car, _at(18, 0), **off) == "stop"
    assert _results(car) == [(CHARGE, "charging_off")]
    assert car.run(_at(18), car.engine.choose_hours, _at(20, 0), 1, CHARGE, **off).value == "hours_charging_off"
    assert car.run(_at(18), car.engine.choose_hours, _at(20, 0), 1, SKIP, **off).value is None


# ---------------------------------------------------------------------- #
# a chosen hour that cannot be charged in
# ---------------------------------------------------------------------- #


def test_a_full_battery_does_nothing_in_a_chosen_hour_and_the_plan_says_why() -> None:
    car = _car(_at(17), choices={(EVENING, 1): CHARGE}, level=90)
    assert EVENING not in charge_hours(car.engine) and _results(car) == [(CHARGE, "full")]
    assert TEXTS["ui.cheap_grid_charge_hours.chosen_hours.full"] in car.engine.chosen_hours_shown()[0]["text"]
    assert TEXTS["ui.cheap_grid_charge_hours.chosen_hours.full"] in json.dumps(car.result.attributes, ensure_ascii=False, default=str)
    assert _at_live(car, _at(18, 0)) == "stop" and _charger_amps(car.result) == [0, 0, 0]


def test_a_car_that_is_not_plugged_in_does_nothing_in_a_chosen_hour() -> None:
    car = _car(_at(17), choices={(EVENING, 1): CHARGE}, status="disconnected", port="off")
    assert _at_live(car, _at(18, 0)) == "stop"
    assert _results(car) == [(CHARGE, "unplugged")]


def test_a_car_at_work_is_not_charged_in_a_chosen_hour() -> None:
    settings = {"typical_daily_distance": 0.0, **_workday(TIME(7), 50.0)}
    car = _car(_at(3), settings, {(_at(10, 0), 1): CHARGE})
    assert _at(10, 0) not in charge_hours(car.engine) and _results(car) == [(CHARGE, "away")]


def test_a_chosen_hour_whose_price_is_gone_is_charged_at_an_unknown_cost() -> None:
    car = _car(_at(12), choices={(EVENING, 1): CHARGE})
    snap_prices = car.engine.get_grid_prices

    def without(*args, **kwargs):
        return {start: price for start, price in snap_prices(*args, **kwargs).items() if start != EVENING}

    car.engine.get_grid_prices = without
    car.result = car.run(_at(12, 35), car.engine.charge_if_needed, True)
    hour = car.engine.charge_hours[EVENING]
    assert hour["Price"] is None and hour["Cost"] is None and hour["kWh"] > 5
    text = json.dumps(car.result.attributes, ensure_ascii=False, default=str)
    assert TEXTS["ui.common.kwh_without_price"].split("{", 1)[0].strip() in text


def _without_price(car: Car, hour: datetime.datetime) -> None:
    """The price of an hour the user chose is gone at the next calculation."""
    prices = car.engine.get_grid_prices
    car.engine.get_grid_prices = lambda *args, **kwargs: {start: price for start, price in prices(*args, **kwargs).items() if start != hour}


def test_kwh_without_a_price_are_in_no_price_per_kwh_of_the_comparison() -> None:
    """The estimate of the other method has the chosen hour too: its kWh are not in the price per kWh, and that is said."""
    settings = {**WEEKLY, "typical_daily_distance": 200.0}
    car = _car(_at(12), settings, {(EVENING, 1): CHARGE})
    car.engine.texts = load_texts("da", "DKK")  # with the units, as the integration loads them
    _without_price(car, EVENING)
    result = car.run(_at(12, 35), car.engine.charge_if_needed, True)
    other = car.run(_at(12, 35), car.engine.shadow_plan, {"charging_method": "fremsynet"}).value.charge_hours
    text = json.dumps(result.attributes["overview"], ensure_ascii=False, default=str)
    section = text[text.index("Skøn med"):]
    for plan in (other, car.engine.charge_hours):
        priced = plan["total_kwh"] - plan[EVENING]["kWh"]
        assert plan[EVENING]["Price"] is None and priced > 5
        expected = f"{plan['total_cost'] / priced:.2f}"
        assert expected != f"{plan['total_cost'] / plan['total_kwh']:.2f}"
        found = re.search(rf"{plan['total_kwh']:.1f}kWh {plan['total_cost']:.2f}\D+(\d+\.\d\d)", section)
        assert found and found.group(1) == expected, section
    assert section.count(TEXTS["ui.common.kwh_without_price"].format(kwh=round(other[EVENING]["kWh"], 2))) == 2  # of both plans


def test_a_plan_without_a_single_known_price_has_no_total_cost() -> None:
    before = DAY - datetime.timedelta(days=1)
    evening = _at(18, 0, before)
    settings = {"typical_daily_distance": 0.0, **_workday(TIME(7), 30.0)}
    car = _car(_at(12, day=before), settings, {(evening, 1): CHARGE}, level=80)
    car.engine.texts = load_texts("da", "DKK")
    _without_price(car, evening)
    result = car.run(_at(12, 35, before), car.engine.charge_if_needed, True)
    assert charge_hours(car.engine) == [evening] and car.engine.charge_hours["total_cost"] == 0.0
    total = result.attributes["current_charging_rule"]["charging_hours"]["Total cost"]
    assert isinstance(total, str) and total.startswith("– ")
    kwh = car.engine.charge_hours["total_kwh"]
    overview = result.attributes["overview"]["overview"].split("<details>\n<summary>Skøn")[0].replace(" kr", "kr")
    assert f"{kwh} kWh –kr (–kr/kWh)" in overview and f"købt {kwh:.1f}kWh –kr (–kr/kWh)" in overview, overview
    assert "0.00" not in overview


def test_an_empty_plan_and_free_energy_cost_0_and_not_a_dash(monkeypatch: pytest.MonkeyPatch) -> None:
    def total(car: Car) -> tuple[str, str]:
        overview = car.result.attributes["overview"]["overview"].split("<details>\n<summary>Skøn")[0].replace(" kr", "kr")
        return car.result.attributes["current_charging_rule"]["charging_hours"]["Total cost"], overview

    settings = {"typical_daily_distance": 0.0, **_workday(TIME(7), 30.0)}
    empty = _car(_at(12), {"typical_daily_distance": 0.0}, level=80)
    cost, overview = total(empty)
    assert not charge_hours(empty.engine) and cost.startswith("0.00") and "–kr" not in overview
    monkeypatch.setattr(CJPEngine, "get_grid_prices", lambda self, *args, _prices=CJPEngine.get_grid_prices, **kwargs: dict.fromkeys(_prices(self, *args, **kwargs), 0.0))
    free = _car(_at(12, day=DAY - datetime.timedelta(days=1)), settings, level=20)
    cost, overview = total(free)
    kwh = free.engine.charge_hours["total_kwh"]
    assert kwh > 0.0 and cost.startswith("0.00") and f"{kwh} kWh 0.00kr (0.0kr/kWh)" in overview and "–kr" not in overview, overview


def test_the_plan_attributes_and_the_rows_of_the_departures_never_show_an_unknown_price_as_0() -> None:
    settings = {"typical_daily_distance": 0.0, **_workday(TIME(7), 100.0)}
    before = DAY - datetime.timedelta(days=1)
    evening = _at(18, 0, before)

    def plan(hour: datetime.datetime, now: datetime.datetime, priced: bool) -> tuple[str, str]:
        car = _car(now, settings, {(hour, 1): CHARGE}, level=25)
        if not priced:
            _without_price(car, hour)
        car.result = car.run(now + datetime.timedelta(minutes=5), car.engine.charge_if_needed, True)
        assert (car.engine.charge_hours[hour]["Price"] is None) is not priced
        day = next(value for value in car.result.attributes["current_charging_rule"]["charging_plan"].values() if "Work total_cost" in value)
        overview = json.dumps(car.result.attributes["overview"], ensure_ascii=False, default=str)
        [row] = [line for line in overview.split("\\n") if line.startswith("|") and "22/10" in line and "07:00" in line and "km" in line]
        return day["Work total_cost"], row

    # an hour of the departure's own day: what is bought for it has no known price
    cost, row = plan(_at(3, 0), _at(1), False)
    assert cost.startswith("–") and "| **–**" in row, (cost, row)
    # the evening before: its energy is in no row, with a price or without, so the row is of the hours that have one
    known, unknown = plan(evening, _at(12, day=before), True), plan(evening, _at(12, day=before), False)
    assert known == unknown and "**0.00**" not in unknown[1], (known, unknown)


# ---------------------------------------------------------------------- #
# an hour that is booked for more than the choice
# ---------------------------------------------------------------------- #


def test_a_chosen_hour_does_not_stop_the_full_charge_that_is_booked_in_it() -> None:
    settings = {**WEEKLY, "charging_method": "fremsynet", "full_charge_recommended": 7.0}
    runtime = {"runtime": {"sensors": {"last_full_charge": _at(8, 0, DAY - datetime.timedelta(days=10))}}}
    now = _at(12)
    free = _car(now, settings, databases=runtime, level=60)
    hours = [ts for ts in charge_hours(free.engine) if "battery_health" in free.engine.charge_hours[ts]]
    assert len(hours) > 2
    chosen = hours[1]
    car = _car(now, settings, {(chosen, 1): CHARGE}, databases=runtime, level=60)
    # at the hour the car is above the max recommended level (90 %), and the plan still fills it
    for level, action in ((85, "charge"), (95, "charge"), (100, "stop")):
        assert _at_live(car, chosen + datetime.timedelta(minutes=5), level=level) == action, level
    assert _at_live(free, chosen + datetime.timedelta(minutes=5), level=95) == "charge"


def test_the_part_of_a_trip_above_the_max_level_takes_no_room_from_the_hours_chosen_before_it() -> None:
    """11 % in the morning, a trip in the evening that needs all of the battery, and a max level of 60 %: the last 40 % are charged
    right before the trip, so the hours chosen in the morning can give the car all up to 60 %."""
    settings = {
        **TYPICAL, "typical_daily_distance": 0.0, "max_recommended_charge_limit_battery_level": 60.0,
        "trip_date_time": _at(22, 0), "trip_homecoming_date_time": _at(23, 0), "trip_charge_procent": 100.0,
    }
    chosen = _at(4, 0)
    free, car = _car(_at(0, 5), settings, level=11), _car(_at(0, 5), settings, {(chosen, 3): CHARGE}, level=11)
    assert _results(car) == [("charge", "planned")]
    for hour in range(4, 7):
        assert car.engine.charge_hours[_at(hour, 0)]["kWh"] == pytest.approx(MAX_WATT / 1000, abs=0.05)
    assert _total(car) == pytest.approx(_total(free), abs=0.3)


@pytest.mark.parametrize("km", [105.0, 15.0], ids=["a long drive", "a short drive"])
@pytest.mark.parametrize("hours", [1, 3, 6])
def test_an_hour_chosen_before_work_counts_no_higher_than_the_charger_fills_the_car(hours: int, km: float) -> None:
    """30 % after midnight, a max level of 60 %, work and then a trip that needs all of the battery, with its last 40 % charged after
    work. In an hour chosen before work the charger stops at 60 %: the plan counts on no more, and has the car ready for the trip."""
    settings = {
        **TYPICAL, "typical_daily_distance": 0.0, "max_recommended_charge_limit_battery_level": 60.0, **_workday(TIME(7), km),
        "workday_homecoming_thursday": TIME(16), "trip_date_time": _at(20, 0), "trip_homecoming_date_time": _at(23, 0), "trip_charge_procent": 100.0,
    }
    ends = []
    for choices in ({}, {(_at(7 - hours, 0), hours): CHARGE}):
        car = _car(_at(0, 5), settings, choices, level=30)
        if choices:
            alone = [car.engine.charge_hours[ts]["battery_level"] for ts in charge_hours(car.engine) if ts < _at(7, 0) and "trip" not in car.engine.charge_hours[ts]]
            assert 0.0 < sum(alone) <= 30.0 + 0.1
        level, _ = _follow(car, 30.0, _at(0, 30), _at(7, 0))
        level, _ = _follow(car, level - km / 3, _at(16, 0), _at(20, 0))
        ends.append(min(level, 100.0))
    assert ends[0] > 97.0 and ends[1] >= ends[0] - 2.0


def test_a_chosen_hour_that_another_rule_charges_in_is_not_told_as_full(monkeypatch) -> None:
    """The cheap hours of tomorrow are the full charge's, above the max level: chosen or not, the car charges in them."""
    settings = {**WEEKLY, "charging_method": "fremsynet", "full_charge_recommended": 7.0}
    runtime = {"runtime": {"sensors": {"last_full_charge": _at(8, 0, DAY - datetime.timedelta(days=10))}}}
    chosen = _at(12, 0, TOMORROW)
    _two_cheap_hours(monkeypatch, chosen)
    car = _car(_at(18), settings, {(chosen, 2): CHARGE, (chosen.replace(hour=15), 1): CHARGE}, databases=runtime, level=60)
    assert all(car.engine.charge_hours[hour]["kWh"] > 5.0 for hour in (chosen, chosen.replace(hour=13)))
    assert _results(car) == [("charge", "planned"), ("charge", "full")]


def test_a_chosen_hour_does_not_stop_the_part_of_a_trip_above_the_max_level() -> None:
    """A trip soon after work: what it needs above the max level is charged before work, long before Always charge would hold it."""
    trip = {
        "typical_daily_distance": 0.0, **_workday(TIME(7), 6.0), "workday_homecoming_thursday": TIME(16), "trip_date_time": _at(16, 0),
        "trip_homecoming_date_time": _at(23, 0), "trip_range_needed": 220.0,
    }
    chosen, moment = _at(4, 0), _at(4, 5)
    free, car = _car(_at(1), trip, level=60), _car(_at(1), trip, {(chosen, 1): CHARGE}, level=60)
    assert "trip" in free.engine.charge_hours[chosen]
    assert car.run(moment, car.engine.always_trip_level).value == 0.0
    assert _at_live(free, moment, level=93) == _at_live(car, moment, level=93) == "charge"


# ---------------------------------------------------------------------- #
# the typical distance and a chosen hour the day after
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize(("hour", "in_time"), [(4, True), (5, False), (14, False)])
def test_the_typical_distance_leaves_room_for_an_hour_chosen_before_it_is_needed(hour: int, in_time: bool) -> None:
    """At noon the car covers today, so today's distance is charged for tomorrow's, whose driving starts at 06:00. An hour chosen
    before it gives it when the hours after it could, should it fail: 04 (05 can), not 05 (none is left). One after the start comes
    too late for it."""
    settings = {"charging_method": "fremsynet", "typical_daily_distance": 100.0}
    chosen = _at(hour, 0, TOMORROW)
    free, car = _car(_at(12), settings, level=35), _car(_at(12), settings, {(chosen, 1): CHARGE}, level=35)
    # what is bought for today's distance, in the night before tomorrow's driving
    bought, without = (engine.charging_plan[0]["offday_total_kwh"] for engine in (car.engine, free.engine))
    given = car.engine.charge_hours[chosen]["kWh"]
    assert without > 5 and given > without
    assert bought == pytest.approx(0.0 if in_time else without, abs=0.1)


def test_the_room_for_a_chosen_hour_is_what_the_learned_power_gives() -> None:
    """The car is known to take half of what the charger gives: the hour is booked so, and only that is left out."""
    settings = {"charging_method": "fremsynet", "typical_daily_distance": 100.0, "learn_soc_charge_power": True}
    chosen, plans = _at(2, 0, TOMORROW), []
    for choices in ({}, {(chosen, 1): CHARGE}):
        car = _car(_at(12), settings, level=35)
        car.engine.planning_kw_capacity = lambda hour, start, end, kw: kw / 2
        for (start, hours), choice in choices.items():
            assert car.run(_at(12), car.engine.choose_hours, start, hours, choice).value is None
        _at_live(car, _at(12, 35))
        plans.append(car.engine)
    free, engine = plans
    given = engine.charge_hours[chosen]["kWh"]
    without, bought = free.charging_plan[0]["offday_total_kwh"], engine.charging_plan[0]["offday_total_kwh"]
    assert given == pytest.approx(5.52, abs=0.02) and without > given + 1
    assert bought == pytest.approx(without - given, abs=0.1)


def test_a_chosen_hour_with_room_for_nothing_is_not_in_the_plan_and_says_why() -> None:
    """The learned power leaves less than a hundredth of a kWh in the hour: it is told as one without power for the car, not as planned
    with 0 kWh, nor as a full car (it is at 40 %)."""
    chosen = _at(16, 0)
    car = Car(_at(12), settings=WEEKLY, **{"level": 40, **PLUGGED_IN})
    car.engine.planning_kw_capacity = lambda hour, start, end, kw: 0.004 if hour == chosen else kw
    car.engine.soc_power_learning_enabled = lambda: True
    assert car.run(_at(12), car.engine.choose_hours, chosen, 1, CHARGE).value is None
    _at_live(car, _at(12, 35))
    assert chosen not in charge_hours(car.engine)
    assert _results(car) == [("charge", "no_capacity")]


def _follow(car: Car, level: float, now: datetime.datetime, until: datetime.datetime, dead: tuple = (None, 0), new_plan: bool = True) -> tuple[float, set]:
    """The level at `until` and the hours charged in, when the plan is made again every half hour (new_plan=False: only when something
    has changed, as in a home) and the car is charged as the live control says. The load balancing gives nothing in the hours dead:
    (start, hours)."""
    start, charged = dead[0] or until, set()
    while now < until:
        site = {"live": [0, 0, 0] if start <= now < start + datetime.timedelta(hours=dead[1]) else [16, 16, 16], "circuit_phases": None}
        car.result = car.run(now, car.engine.charge_if_needed, new_plan, level=round(level, 1), site=site)
        if car.engine.charger_action == "charge":
            level += sum(_charger_amps(car.result)) * 230 / 1000 / 2 / 11.04 * 14.0
            charged.add(now.replace(minute=0))
        now += datetime.timedelta(minutes=30)
    return level, charged


def _two_cheap_hours(monkeypatch: pytest.MonkeyPatch, first: datetime.datetime, last_day: datetime.date = TOMORROW) -> None:
    """Dear until the last day ends, but for two hours. The days after are the cheapest of all, so what they need is not bought
    before."""

    def price(start: datetime.datetime) -> float:
        return 0.1 if start.date() > last_day else 0.5 if first <= start < first + datetime.timedelta(hours=2) else 3.0

    grid_prices = CJPEngine.get_grid_prices
    monkeypatch.setattr(CJPEngine, "get_grid_prices", lambda self, *args, **kwargs: {start: price(start) for start in grid_prices(self, *args, **kwargs)})


TYPICAL = {"charging_method": "fremsynet", "typical_daily_distance": 60.0, "cheap_grid_charging": False, "workplan_charging": False}


@pytest.mark.parametrize("cheapest", [22, 25], ids=["before midnight", "after midnight"])
@pytest.mark.parametrize(("hour", "hours"), [(5, 1), (4, 2)])
def test_a_chosen_hour_that_gives_nothing_does_not_leave_the_car_empty(monkeypatch, cheapest: int, hour: int, hours: int) -> None:
    """24 % in the evening, and tomorrow's driving and the minimum need 40 %: the hour chosen right before the driving is not counted
    on, neither the evening before nor after midnight, because no hour after it could make up for it."""
    _two_cheap_hours(monkeypatch, _at(0) + datetime.timedelta(hours=cheapest))
    chosen, night = _at(hour, 0, TOMORROW), (_at(18, 30), _at(6, 0, TOMORROW))
    free, _ = _follow(_car(_at(18), TYPICAL, level=24), 24.0, *night, dead=(chosen, hours))
    car, _ = _follow(_car(_at(18), TYPICAL, {(chosen, hours): CHARGE}, level=24), 24.0, *night, dead=(chosen, hours))
    assert 37.0 < free < 48.0
    assert car >= free - 1.0


@pytest.mark.parametrize(("hour", "hours"), [(5, 1), (4, 2)])
def test_weekly_charging_does_not_count_on_the_chosen_hours_right_before_the_driving_either(monkeypatch, hour: int, hours: int) -> None:
    """5 % after midnight, and 01-03 is cheapest: the driving and the minimum need 40 %, and the hours chosen right before the driving
    give nothing."""
    _two_cheap_hours(monkeypatch, _at(1, 0), DAY)
    settings, chosen, night = {**TYPICAL, "charging_method": "weekly"}, _at(hour, 0), (_at(0, 30), _at(6, 0))
    free, _ = _follow(_car(_at(0, 5), settings, level=5), 5.0, *night, dead=(chosen, hours))
    car, _ = _follow(_car(_at(0, 5), settings, {(chosen, hours): CHARGE}, level=5), 5.0, *night, dead=(chosen, hours))
    assert free > 30.0 and car >= free - 1.0


@pytest.mark.parametrize("new_plan", [True, False], ids=["a new plan every time", "when something has changed"])
@pytest.mark.parametrize("method", ["fremsynet", "weekly"])
@pytest.mark.parametrize(("hour", "hours"), [(3, 3), (2, 4)])
def test_the_driving_is_charged_beside_the_chosen_hours_that_could_fill_the_car(monkeypatch, hour: int, hours: int, method: str, new_plan: bool) -> None:
    """5 % after midnight, a max level of 60 % and the hours until the driving chosen: they could fill the car alone. What the driving
    needs is charged before them all the same, as without the choice, and they fill up to the max level when they work."""
    _two_cheap_hours(monkeypatch, _at(1, 0), DAY)
    settings, chosen, night = {**TYPICAL, "charging_method": method, "max_recommended_charge_limit_battery_level": 60.0}, _at(hour, 0), (_at(0, 30), _at(6, 0))
    free, _ = _follow(_car(_at(0, 5), settings, level=5), 5.0, *night, dead=(chosen, hours), new_plan=new_plan)
    car = _car(_at(0, 5), settings, {(chosen, hours): CHARGE}, level=5)
    planned = [car.engine.charge_hours[ts]["battery_level"] for ts in charge_hours(car.engine) if ts < night[1]]
    assert 5.0 + sum(planned) == pytest.approx(60.0, abs=0.5)
    level, _ = _follow(car, 5.0, *night, dead=(chosen, hours), new_plan=new_plan)
    assert free > 25.0 and level >= free - 1.0
    # all of them give what they can
    level, charged = _follow(_car(_at(0, 5), settings, {(chosen, hours): CHARGE}, level=5), 5.0, *night, new_plan=new_plan)
    assert 59.0 < level < 62.0 and {_at(1, 0), chosen} <= charged


@pytest.mark.parametrize("method", ["fremsynet", "weekly"])
def test_nothing_is_bought_before_a_chosen_hour_that_the_hours_after_it_can_make_up_for(monkeypatch, method: str) -> None:
    """01 is chosen, 04-06 is cheapest: 02-06 has room for all the driving needs, so 00 is not used."""
    _two_cheap_hours(monkeypatch, _at(4, 0), DAY)
    car = _car(_at(0, 5), {**TYPICAL, "charging_method": method}, {(_at(1, 0), 1): CHARGE}, level=10)
    assert _at(1, 0) in charge_hours(car.engine) and not [ts for ts in charge_hours(car.engine) if ts < _at(1, 0)]


@pytest.mark.parametrize("hours", [1, 2, 6])
def test_an_hour_chosen_after_the_driving_starts_does_not_take_the_nights_charging(monkeypatch, hours: int) -> None:
    """24 %, tomorrow needs 40 % and 01-03 is cheapest: the hours chosen from 14 come too late for the morning, before midnight and
    after it. Once the driving has started they count: nothing is charged beside them."""
    _two_cheap_hours(monkeypatch, _at(1, 0, TOMORROW))
    chosen, morning = _at(14, 0, TOMORROW), _at(6, 0, TOMORROW)
    free, at_night = _follow(_car(_at(18), TYPICAL, level=24), 24.0, _at(18, 30), morning)
    car = _car(_at(18), TYPICAL, {(chosen, hours): CHARGE}, level=24)
    level, charged = _follow(car, 24.0, _at(18, 30), morning)
    assert level == free > 37.0 and charged == at_night
    # (the car has driven 10 % when the first of them comes)
    _, charged = _follow(car, level - 10.0, morning, _at(21, 0, TOMORROW))
    assert charged and charged <= {chosen + datetime.timedelta(hours=index) for index in range(hours)}


@pytest.mark.parametrize("now", [_at(20, 0, DAY - datetime.timedelta(days=1)), _at(0, 5)], ids=["the evening before", "after midnight"])
@pytest.mark.parametrize("hours", [1, 6])
@pytest.mark.parametrize(
    ("settings", "leaves"),
    [
        (TYPICAL, 6),
        ({**TYPICAL, "charging_method": "weekly"}, 6),
        ({**TYPICAL, "charging_method": "smart"}, 7),
        ({**TYPICAL, "typical_daily_distance": 0.0, **_workday(TIME(7), 200.0), "workday_homecoming_thursday": TIME(16)}, 7),
        ({**TYPICAL, "typical_daily_distance": 0.0, "trip_date_time": _at(8, 0), "trip_homecoming_date_time": _at(16, 0), "trip_range_needed": 180.0}, 8),
    ],
    ids=["typical", "weekly", "smart", "work", "trip"],
)
def test_the_hours_chosen_after_the_car_leaves_change_nothing_before_it(monkeypatch, settings: dict, leaves: int, hours: int, now: datetime.datetime) -> None:
    _two_cheap_hours(monkeypatch, _at(1, 0), DAY)
    chosen, leave = _at(17, 0), _at(leaves, 0)
    free, car = _car(now, settings, level=30), _car(now, settings, {(chosen, hours): CHARGE}, level=30)
    before = [{ts: engine.charge_hours[ts]["kWh"] for ts in charge_hours(engine) if ts < leave} for engine in (free.engine, car.engine)]
    assert sum(before[0].values()) > 1.0 and before[1] == before[0]
    # and they are charged in: the car has room again
    assert car.engine.charge_hours[chosen]["kWh"] == pytest.approx(MAX_WATT / 1000, abs=0.05)


def test_weekly_charging_with_less_than_the_days_driving_charges_before_it_when_the_evening_is_chosen(monkeypatch) -> None:
    """5 % at night, the evening is the cheapest and the night cheap: without a choice the filling up gives the morning its level. The
    hours chosen in the evening do that instead, so what the driving needs comes first."""
    grid_prices = CJPEngine.get_grid_prices

    def price(start: datetime.datetime) -> float:
        return 1.0 if start.date() != DAY else 0.3 if 18 <= start.hour < 22 else 0.32 if start.hour in (1, 2) else 3.0

    monkeypatch.setattr(CJPEngine, "get_grid_prices", lambda self, *args, **kwargs: {start: price(start) for start in grid_prices(self, *args, **kwargs)})
    settings = {**TYPICAL, "charging_method": "weekly", "max_recommended_charge_limit_battery_level": 80.0}
    free, car = _car(_at(0, 5), settings, level=5), _car(_at(0, 5), settings, {(EVENING, 6): CHARGE}, level=5)
    needed = free.engine.charging_plan[0]["offday_battery_level_needed"]
    leaves = [5.0 + sum(engine.charge_hours[ts]["battery_level"] for ts in charge_hours(engine) if ts < _at(6, 0)) for engine in (free.engine, car.engine)]
    assert leaves[0] >= needed > 10.0 and leaves[1] >= needed


@pytest.mark.parametrize("hours", [1, 3, 6])
@pytest.mark.parametrize("level", [10, 30])
@pytest.mark.parametrize("trip_first", [False, True], ids=["work first", "trip first"])
def test_the_hours_chosen_between_two_departures_leave_room_for_the_charge_before_the_first(monkeypatch, trip_first: bool, level: int, hours: int) -> None:
    """Work and a trip the same day, and hours chosen while the car is home between them: they fill what the charge before the first
    departure leaves, not the room it needs."""
    _two_cheap_hours(monkeypatch, _at(1, 0), DAY)
    work, trip = ((TIME(20), TIME(22)), (_at(7, 0), _at(12, 0))) if trip_first else ((TIME(7), TIME(12)), (_at(20, 0), _at(23, 0)))
    settings = {
        **TYPICAL, "typical_daily_distance": 0.0, **_workday(work[0], 200.0), "workday_homecoming_thursday": work[1],
        "trip_date_time": trip[0], "trip_homecoming_date_time": trip[1], "trip_range_needed": 200.0,
    }
    chosen = _at(13, 0)
    free, car = _car(_at(0, 5), settings, level=level), _car(_at(0, 5), settings, {(chosen, hours): CHARGE}, level=level)
    plan_day = free.engine.charging_plan[0]
    needed = plan_day["trip_battery_level_needed"] + plan_day["trip_battery_level_above_max"] if trip_first else plan_day["work_battery_level_needed"] + 10.0
    leaves = [level + sum(engine.charge_hours[ts]["battery_level"] for ts in charge_hours(engine) if ts < _at(7, 0)) for engine in (free.engine, car.engine)]
    assert leaves[0] >= needed - 0.5 > level + 10.0 and leaves[1] >= needed - 0.5
    assert car.engine.charge_hours[chosen].get("chosen_hour") is True


def test_an_evening_hour_does_not_stand_in_for_the_morning_when_the_cheap_hours_between_are_quiet(monkeypatch) -> None:
    """The cheapest hours of a day off are quiet hours, so its morning level is bought at night: also when an hour in the evening is
    chosen, which comes too late for it."""
    grid_prices, now = CJPEngine.get_grid_prices, _at(23, 30, DAY - datetime.timedelta(days=1))

    def price(start: datetime.datetime) -> float:
        return 2.5 if start.date() != DAY else 0.5 if start.hour in (12, 13) else 2.0

    monkeypatch.setattr(CJPEngine, "get_grid_prices", lambda self, *args, **kwargs: {start: price(start) for start in grid_prices(self, *args, **kwargs)})
    settings = {**TYPICAL, "charging_method": "weekly", "max_recommended_charge_limit_battery_level": 50.0, **quiet(11, 18, quiet_hours_charge_when_needed=False)}
    free, car = _car(now, settings, level=45), _car(now, settings, {(EVENING, 1): CHARGE}, level=45)
    before = [sum(engine.charge_hours[ts]["kWh"] for ts in charge_hours(engine) if ts < _at(6, 0)) for engine in (free.engine, car.engine)]
    assert before[0] > 15.0 and before[1] == pytest.approx(before[0], abs=0.05)
    assert EVENING in charge_hours(car.engine)


@pytest.mark.parametrize("hours", [1, 4])
def test_hours_chosen_after_the_driving_starts_come_before_the_sun_of_the_day(hours: int) -> None:
    """A sunny day off, planned at night: the chosen hours are booked in full and the sun gets the room that is left."""
    plans = []
    for choice in (None, CHARGE):
        engine, snap = _started({**TYPICAL, "solar_charging": True}, SOLAR, SOLAR_NOW, _with_the_sun)
        if choice:
            assert engine.run_job(snap, engine.choose_hours, SOLAR_NOW.replace(hour=14, minute=0), hours, choice).value is None
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        plans.append(engine)
    free, engine = plans
    first = SOLAR_NOW.replace(hour=14, minute=0)
    for index in range(hours):
        assert engine.charge_hours[first + datetime.timedelta(hours=index)].get("chosen_hour") is True
    assert engine.charging_plan[0]["offday_total_kwh"] > free.charging_plan[0]["offday_total_kwh"]
    assert 0.0 < sum(engine.charging_plan[0]["solar_prediction"]) <= sum(free.charging_plan[0]["solar_prediction"])
    assert sum(engine.charging_plan[0]["battery_level_at_midnight"]) <= engine.get_max_recommended_charge_limit_battery_level() + 0.01


# ---------------------------------------------------------------------- #
# what can be chosen, and how long it lasts
# ---------------------------------------------------------------------- #


def test_what_cannot_be_chosen_changes_nothing() -> None:
    car = _car(_at(12), choices={(EVENING, 1): SKIP})
    before = dict(car.engine.hour_choices)
    for start, hours, choice, why in (
        (_at(11, 0), 1, CHARGE, "hours_not_in_plan"),  # over
        (_at(18, 0, DAY + datetime.timedelta(days=9)), 1, CHARGE, "hours_not_in_plan"),  # no price
        (_at(18, 0, DAY + datetime.timedelta(days=3)), 24, SKIP, "hours_not_in_plan"),  # the last ones have no price
        (EVENING, 0, CHARGE, "hours_not_valid"),
        (EVENING, 25, CHARGE, "hours_not_valid"),
        (None, 1, CHARGE, "hours_not_valid"),
        (EVENING, 1, "maybe", "hours_not_valid"),
    ):
        assert car.run(_at(12), car.engine.choose_hours, start, hours, choice).value == why
    assert car.engine.hour_choices == before
    assert car.run(_at(12), car.engine.choose_hours, None, 1, AUTOMATIC).value is None
    assert car.engine.hour_choices == {}


def test_a_choice_ends_with_its_hour() -> None:
    car = _car(_at(17), choices={(EVENING, 2): CHARGE})
    assert len(car.engine.hour_choices) == 2
    _at_live(car, _at(18, 59))
    assert len(car.engine.hour_choices) == 2
    _at_live(car, _at(19, 0))
    assert list(car.engine.hour_choices) == [_at(19, 0).replace(tzinfo=TZ).astimezone(UTC)]
    _at_live(car, _at(20, 0))
    assert car.engine.hour_choices == {} and car.engine.chosen_hours_shown() == []
    assert car.result.attributes["chosen_hour"]["choices"] == []


def test_the_choices_survive_a_restart_and_an_unknown_one_is_left_out() -> None:
    car = _car(_at(17), choices={(EVENING, 1): CHARGE})
    runtime = json.loads(json.dumps(car.engine._runtime_state(), default=str))
    runtime["hour_choices"].update({"?": CHARGE, "2026-10-22T18:00:00+00:00": "maybe", "2026-10-22T19:00:00": CHARGE, "2026-10-22T10:00:00+00:00": SKIP})
    again = Car(_at(18, 1), settings=WEEKLY, databases={"runtime": runtime}, level=40, **PLUGGED_IN)
    assert again.engine.hour_choices == car.engine.hour_choices
    assert _at_live(again, _at(18, 2)) == "charge"
    # the first plan and the first decision know them: the hour is not charged in, though Always charge would
    left_out = {"hour_choices": {"2026-10-22T16:00:00+00:00": SKIP}}
    first = Car(_at(18, 1), settings={**WEEKLY, "charging_method": "always"}, databases={"runtime": left_out}, level=40, **PLUGGED_IN)
    assert first.engine.charger_action == "stop" and _at_live(first, _at(18, 2)) == "stop" and _at_live(first, _at(19, 0)) == "charge"
    # a record from before the choices, or a broken one
    for broken in (None, [], "x"):
        assert load_choices(broken, datetime.datetime.now(UTC)) == {}


@pytest.mark.parametrize(
    ("day", "now", "start", "expected"),
    [
        # 25/10 2026: 02 is there twice; 3 hours from 01:00 are 01, 02 and 02 again
        (datetime.date(2026, 10, 25), 0, 1, [23, 0, 1]),
        # 29/3 2026: 02 is not there; 3 hours from 01:00 are 01, 03 and 04
        (datetime.date(2026, 3, 29), 0, 1, [0, 1, 2]),
    ],
)
def test_the_hours_are_real_hours_over_a_change_of_the_clock(day: datetime.date, now: int, start: int, expected: list[int]) -> None:
    now = datetime.datetime.combine(day, TIME(now, 10))
    car = _car(now, choices={(now.replace(hour=start, minute=0), 3): CHARGE})
    assert [hour.hour for hour in sorted(car.engine.hour_choices)] == expected
    assert load_choices(dump_choices(car.engine.hour_choices), now.replace(tzinfo=TZ).astimezone(UTC)) == car.engine.hour_choices
    [row] = car.engine.chosen_hours_shown()
    assert datetime.datetime.fromisoformat(row["end"]) - datetime.datetime.fromisoformat(row["start"]) == datetime.timedelta(hours=3)


def test_the_hour_that_is_skipped_in_the_spring_cannot_be_chosen() -> None:
    now = datetime.datetime(2026, 3, 29, 0, 10)
    car = _car(now)
    assert car.run(now, car.engine.choose_hours, now.replace(hour=2, minute=0), 1, CHARGE).value == "hours_not_in_plan"


def test_only_the_chosen_one_of_the_two_equal_autumn_hours_is_charged_live() -> None:
    first = datetime.datetime(2026, 10, 25, 0, tzinfo=UTC)  # 02:00 summer time
    rules = HourRules(TZ, first - datetime.timedelta(hours=1), quiet_window(True, TIME(2), TIME(3)), choices={first + datetime.timedelta(hours=1): CHARGE})
    assert [rules.at(first), rules.at(first + datetime.timedelta(hours=1))] == [QUIET, CHARGE]
    # the plan has one period for the two: it is charged when one of them is
    assert rules.planned(datetime.datetime(2026, 10, 25, 2, 0)) == CHARGE
    assert hour_start(datetime.datetime(2026, 10, 25, 2, 40, tzinfo=TZ, fold=1), TZ) == first + datetime.timedelta(hours=1)


@pytest.mark.parametrize("fold", [0, 1])
def test_the_charger_follows_the_chosen_one_of_the_two_autumn_hours(fold: int) -> None:
    """02:00 on 25/10 is there twice. A start without an offset is the first of them; the second is chosen with its offset."""
    day = datetime.date(2026, 10, 25)
    twice = datetime.datetime.combine(day, TIME(2, 0))
    start = twice.replace(tzinfo=TZ, fold=1) if fold else twice
    car = _car(datetime.datetime.combine(day, TIME(1, 10)), {**WEEKLY, **quiet(2, 4)}, {(start, 1): CHARGE})
    assert list(car.engine.hour_choices) == [datetime.datetime(2026, 10, 25, fold, tzinfo=UTC)]
    moments = [twice.replace(minute=5), twice.replace(minute=5, fold=1), twice.replace(hour=3, minute=5)]
    assert [_at_live(car, moment) for moment in moments] == (["stop", "charge", "stop"] if fold else ["charge", "stop", "stop"])


def test_the_choice_is_a_charging_type_with_a_description() -> None:
    assert "chosen_hour" in const.CHARGING_TYPES and TEXTS["charging_type.chosen_hour.description"]

# ---------------------------------------------------------------------- #
# the action and the entities
# ---------------------------------------------------------------------- #


def _entity(platform: str, key: str) -> str:
    return f"{platform}.{OBJECT_PREFIX}_{key}"


async def _choose(hass: HomeAssistant, **data) -> dict:
    return await hass.services.async_call(const.DOMAIN, "choose_hours", data, blocking=True, return_response=True)


async def test_the_action_answers_with_what_is_chosen(hass: HomeAssistant, loaded_entry) -> None:
    start = (dt_util.now() + datetime.timedelta(hours=3)).replace(minute=20, second=0, microsecond=0)
    naive = start.replace(tzinfo=None).isoformat()
    [row] = (await _choose(hass, start=naive, hours=2, choice="no_charge"))["choices"]
    first = start.replace(minute=0)
    assert datetime.datetime.fromisoformat(row["start"]) == first and row["choice"] == "no_charge" and row["result"] == "kept_free"
    assert datetime.datetime.fromisoformat(row["end"]) == first + datetime.timedelta(hours=2)
    assert hass.states.get(_entity("select", "chosen_hour")).attributes["choices"] == [row]
    # one of the two back to automatic, then all of them
    [left] = (await _choose(hass, start=start.isoformat(), choice="automatic"))["choices"]
    assert datetime.datetime.fromisoformat(left["start"]) == first + datetime.timedelta(hours=1)
    assert await _choose(hass, choice="automatic") == {"choices": []}


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"start": "2020-01-01 12:00:00", "choice": "charge"}, "hours_not_in_plan"),
        ({"choice": "charge"}, "hours_not_valid"),
        ({"start": "off", "choice": "charge"}, "hours_charging_off"),
    ],
)
async def test_the_action_says_why_it_refuses(hass: HomeAssistant, loaded_entry, data: dict, key: str) -> None:
    if data.get("start") == "off":
        loaded_entry.runtime_data.settings["charging_method"] = "off"
        data = {**data, "start": (dt_util.now() + datetime.timedelta(hours=2)).isoformat()}
    with pytest.raises(ServiceValidationError) as refused:
        await _choose(hass, **data)
    assert refused.value.translation_key == key
    assert loaded_entry.runtime_data.engine.hour_choices == {}


@pytest.mark.parametrize(("failing", "key"), [("choose_hours", "action_failed"), ("recalculate", "hours_plan_failed"), ("quietly", "hours_plan_failed")])
async def test_the_action_tells_of_a_job_that_failed(hass: HomeAssistant, loaded_entry, monkeypatch, failing: str, key: str) -> None:
    """An internal error is not a wrong choice, and a choice without a new plan is told: both jobs count, and a plan that failed
    without an error of its job (the fail-safe took over)."""
    coordinator = loaded_entry.runtime_data
    run_job = coordinator.async_run_job

    async def failed(name, *args, **kwargs):
        if name == failing:
            return JobResult(error=RuntimeError("boom"))
        result = await run_job(name, *args, **kwargs)
        if name == "recalculate" and failing == "quietly":
            coordinator.attributes["charger_action"]["plan_failed"] = True
        return result

    monkeypatch.setattr(coordinator, "async_run_job", failed)
    with pytest.raises(HomeAssistantError) as refused:
        await _choose(hass, start=(dt_util.now() + datetime.timedelta(hours=2)).isoformat(), choice="no_charge")
    assert refused.value.translation_key == key
    assert len(coordinator.engine.hour_choices) == (0 if failing == "choose_hours" else 1)


async def test_the_action_answers_with_the_stored_choices_while_the_charger_is_tested(hass: HomeAssistant, loaded_entry) -> None:
    """The test of the charger's automation holds the charger, and nothing is planned until it ends. The choice is stored."""
    coordinator, now = loaded_entry.runtime_data, dt_util.now().replace(tzinfo=None)
    coordinator.engine._charger_hold = {"kind": "charge", "amps": [16, 16, 16], "until": now + datetime.timedelta(hours=1), "since": now}
    coordinator.attributes["charger_action"]["plan_failed"] = True  # of the plan before the test: it says nothing of this choice
    start = (dt_util.now() + datetime.timedelta(hours=2)).isoformat()
    [row] = (await _choose(hass, start=start, choice="no_charge"))["choices"]
    assert row["choice"] == "no_charge" and len(coordinator.engine.hour_choices) == 1
    assert await _choose(hass, choice="automatic") == {"choices": []}
    coordinator.engine._charger_hold = None


async def test_a_step_that_fails_after_the_plan_does_not_say_that_the_plan_failed(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    engine = loaded_entry.runtime_data.engine
    monkeypatch.setattr(engine, "publish_economy", lambda: 1 / 0)
    start = (dt_util.now() + datetime.timedelta(hours=2)).isoformat()
    [row] = (await _choose(hass, start=start, choice="no_charge"))["choices"]
    assert row["result"] == "kept_free"
    # but when the plan was not worked out, it does (also when none ever was)
    monkeypatch.delattr(engine, "plan_built_at")
    monkeypatch.setattr(engine, "recalculate", lambda: 1 / 0)
    with pytest.raises(HomeAssistantError) as refused:
        await _choose(hass, start=start, choice="charge")
    assert refused.value.translation_key == "hours_plan_failed"


async def test_the_action_with_a_guest_on_the_charger(hass: HomeAssistant, freezer) -> None:
    """The choice is kept for the car, and the answer says that it does not charge the guest."""
    _charger, cars = await _guest_arrives(hass, freezer)
    await _select(hass, CAR_GUEST)
    await hass.async_block_till_done(wait_background_tasks=True)
    two = cars[1]
    assert two.runtime_data.charger_guest()
    start = dt_util.now().isoformat()
    [row] = (await _choose(hass, config_entry_id=two.entry_id, start=start, choice="charge"))["choices"]
    assert (row["choice"], row["result"]) == ("charge", "guest")
    assert two.runtime_data.data["charger_action"] == "stop"
    [row] = (await _choose(hass, config_entry_id=two.entry_id, start=start, choice="no_charge"))["choices"]
    assert (row["choice"], row["result"]) == ("no_charge", "kept_free")
    await _unload(hass, cars)


async def test_an_hour_can_be_kept_free_with_charging_off(hass: HomeAssistant, loaded_entry) -> None:
    loaded_entry.runtime_data.settings["charging_method"] = "off"
    start = (dt_util.now() + datetime.timedelta(hours=2)).isoformat()
    [row] = (await _choose(hass, start=start, choice="no_charge"))["choices"]
    assert (row["choice"], row["result"]) == ("no_charge", "kept_free")


async def test_the_action_is_for_one_car(hass: HomeAssistant) -> None:
    _charger, cars = await _setup(hass)
    with pytest.raises(ServiceValidationError) as refused:
        await _choose(hass, choice="automatic")
    assert refused.value.translation_key == "choose_instance"
    start = (dt_util.now() + datetime.timedelta(hours=2)).isoformat()
    assert len((await _choose(hass, config_entry_id=cars[1].entry_id, start=start, choice="no_charge"))["choices"]) == 1
    assert [len(car.runtime_data.engine.hour_choices) for car in cars[:2]] == [0, 1]
    await _unload(hass, cars)


async def test_an_hour_is_chosen_with_the_entities_and_kept_over_a_reload(hass: HomeAssistant, loaded_entry) -> None:
    async def press(key: str) -> None:
        await hass.services.async_call("button", "press", {"entity_id": _entity("button", key)}, blocking=True)

    async def pick(key: str, option: str) -> None:
        await hass.services.async_call("select", "select_option", {"entity_id": _entity("select", key), "option": option}, blocking=True)

    # nothing is picked yet: another hour is never used instead
    with pytest.raises(ServiceValidationError) as refused:
        await press("apply_chosen_hour")
    assert refused.value.translation_key == "hours_not_picked"
    options = hass.states.get(_entity("select", "chosen_hour")).attributes["options"]
    assert 24 <= len(options) <= 49 and options[0] == dt_util.now().strftime("%d/%m %H:00")
    await pick("chosen_hour", options[4])
    assert hass.states.get(_entity("select", "chosen_hour")).state == options[4]
    await pick("chosen_hour_action", "no_charge")
    await press("apply_chosen_hour")
    [row] = hass.states.get(_entity("select", "chosen_hour")).attributes["choices"]
    assert datetime.datetime.fromisoformat(row["start"]).strftime("%d/%m %H:%M") == options[4] and row["choice"] == "no_charge"

    old = loaded_entry.runtime_data
    choices = dict(old.engine.hour_choices)
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.async_add_executor_job(old._executor.shutdown, True)
    assert loaded_entry.runtime_data.engine.hour_choices == choices
    assert [item["choice"] for item in hass.states.get(_entity("select", "chosen_hour")).attributes["choices"]] == ["no_charge"]
    await press("clear_chosen_hours")
    assert hass.states.get(_entity("select", "chosen_hour")).attributes["choices"] == []


async def test_only_the_next_two_days_are_offered_and_an_hour_that_is_over_is_not_replaced(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    coordinator.engine.known_hours = frozenset(now + datetime.timedelta(hours=hour) for hour in range(60))
    assert len(coordinator.hour_options()) == 49 and list(coordinator.hour_options().values())[0] == now
    coordinator.chosen_hour_start = now - datetime.timedelta(hours=1)
    assert coordinator.chosen_hour() is None  # over: no other hour takes its place


async def test_the_two_equal_hours_of_the_autumn_have_a_label_each(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    first = datetime.datetime(2026, 10, 25, 0, tzinfo=UTC)
    coordinator = loaded_entry.runtime_data
    coordinator.engine.known_hours = frozenset(first + datetime.timedelta(hours=hour) for hour in range(-1, 3))
    monkeypatch.setattr(dt_util, "utcnow", lambda: first - datetime.timedelta(hours=1))
    assert list(coordinator.hour_options()) == ["25/10 01:00", "25/10 02:00", "25/10 02:00 (2)", "25/10 03:00"]
