"""The bought kWh in the departure plan: a row's price is for what is bought, not only for the drive the row shows."""
from __future__ import annotations

import datetime
import re

import pytest

from custom_components.cable_juice_planner.utils.formatting import load_texts

from .test_method_comparison import _overview, _plan
from .test_smart_charging import _set_prices

TEXTS = load_texts("da", "DKK")

WORK = {"workplan_charging": True, "typical_daily_distance": 0.0}
for _day in ("monday", "tuesday", "wednesday", "thursday", "friday"):
    WORK.update({
        f"workday_{_day}": True,
        f"workday_departure_{_day}": datetime.time(7),
        f"workday_homecoming_{_day}": datetime.time(15),
        f"workday_distance_needed_{_day}": 80.0,
    })
TRIP = {
    "trip_date_time": datetime.datetime(2026, 10, 24, 10, 0),  # Saturday
    "trip_homecoming_date_time": datetime.datetime(2026, 10, 24, 20, 0),
    "trip_charge_procent": 100.0,
}


def _departure_plan(result) -> str:
    text = _overview(result)
    text = text[text.index("Afgangsplan"):]
    return text.split("<details>")[0]


@pytest.mark.parametrize("method", ["smart", "weekly"])
def test_the_total_is_what_the_plan_buys_and_a_row_shows_its_bought_kwh(method: str) -> None:
    """Thursday 21:30: Friday is a day off, filled up far beyond the day's own drive."""
    engine, result = _plan(method)
    departure_plan = _departure_plan(result)

    kwh, cost = engine.charge_hours["total_kwh"], engine.charge_hours["total_cost"]
    assert f"**I alt købt {kwh:.1f}kWh {cost:.2f}kr ({cost / kwh:.2f}kr/kWh)**" in departure_plan.replace(" kr", "kr")

    friday = engine.charging_plan[1]
    assert friday["offday_total_kwh"] > friday["offday_kwh_needed"] + 5.0, "the scenario fills up"
    (row,) = [line for line in departure_plan.splitlines() if line.startswith("|") and "23/10" in line]
    assert f"**{friday['offday_total_cost']:.2f}**<br>købt {friday['offday_total_kwh']:.1f}kWh |" in row


@pytest.mark.parametrize(
    "settings",
    [{"charging_method": "smart"}, {"charging_method": "weekly"}, {**WORK}, {**WORK, **TRIP}, {"charging_method": "smart", **WORK}],
    ids=["smart", "weekly", "work plan", "work plan and trip", "smart with work plan"],
)
def test_every_bought_kwh_is_counted_to_a_day(settings: dict) -> None:
    """The days' bought kWh (rows, and today's day off which has none) add up to the plan's."""
    engine, _ = _plan(settings.get("charging_method", "fremsynet"), settings=settings)
    days = [day for key, day in engine.charging_plan.items() if isinstance(key, int)]
    counted = sum(day[key] for day in days for key in ("offday_total_kwh", "work_total_kwh", "trip_total_kwh"))
    # (Smart's charging on a work day belongs to no row: only the total has it)
    if settings.get("charging_method") == "smart" and settings.get("workplan_charging"):
        assert 0.0 < counted <= engine.charge_hours["total_kwh"] + 0.05
    else:
        assert counted == pytest.approx(engine.charge_hours["total_kwh"], abs=0.05)
    if "trip_date_time" in settings:
        assert sum(day["trip_total_kwh"] for day in days) > 0.0


@pytest.mark.parametrize("level", [10.0, 25.0])
def test_a_bought_kwh_label_never_stands_beside_a_price_that_is_not_its_own(level: float) -> None:
    """A row's price can be cut to the drive's share (a low battery) or count stored energy and solar: the label then
    says what its kWh cost, else the row's price is that cost."""
    engine, result = _plan("fremsynet", level=level, settings=WORK)
    dates = {day["start_of_day"].strftime("%d/%m"): day for key, day in engine.charging_plan.items() if isinstance(key, int)}
    pattern = re.compile(r"\*(\d\d/\d\d)\*.*\| \*\*([\d.]+)\*\*<br>købt ([\d.]+)kWh(?: ([\d.]+) ?kr)? \|$")
    rows = [match for line in _departure_plan(result).splitlines() if (match := pattern.search(line))]

    assert rows
    for match in rows:
        date, price, kwh, cost = match.groups()
        day = dates[date]
        assert kwh == f"{day['work_total_kwh']:.1f}"
        if cost is None:
            assert price == f"{day['work_total_cost']:.2f}", match.group(0)
        else:
            assert cost == f"{day['work_total_cost']:.2f}" and cost != price, match.group(0)
    assert any(match.group(4) for match in rows), "the scenario has a row whose price is not what was bought"


@pytest.mark.parametrize("settings", [WORK, {**WORK, **TRIP}], ids=["work plan", "work plan and trip"])
def test_a_row_shows_its_departure_and_homecoming_as_one_span_without_stray_asterisks(settings: dict) -> None:
    """The times come in italic: bolded one by one they ran together as ***07:00*****-*15:00***."""
    _, result = _plan("fremsynet", settings=settings)
    rows = [line for line in _departure_plan(result).splitlines() if line.startswith("|") and "<br>" in line]

    assert rows
    for row in rows:
        day_cell = row.split("|")[2]
        assert "****" not in day_cell, row
        assert re.search(r"<br>\*\*\*\d\d:\d\d(-\d\d:\d\d)?\*\*\* $", day_cell), row
    assert any("***07:00-15:00***" in row for row in rows), rows
    if "trip_date_time" in settings:
        assert any("***10:00-20:00***" in row for row in rows), rows


def test_a_price_of_nothing_is_shown_beside_the_bought_kwh() -> None:
    def free(snap) -> None:
        for day in (snap.now.date(), snap.now.date() + datetime.timedelta(days=1)):
            _set_prices(snap, day, lambda hour: 0.0)

    _, result = _plan("smart", edit=free)
    (row,) = [line for line in _departure_plan(result).splitlines() if line.startswith("|") and "23/10" in line]
    assert "| **0.00**<br>købt " in row


@pytest.mark.parametrize("method", ["always", "off"])
def test_a_method_that_plans_nothing_shows_no_total_of_bought_kwh(method: str) -> None:
    """Nothing is planned, and with Always charge the car charges at once: a total of 0 bought kWh would be false."""
    _, result = _plan(method, settings=WORK)
    departure_plan = _departure_plan(result)
    assert "I alt" not in departure_plan and "købt" not in departure_plan


def test_nothing_bought_shows_no_price_per_kwh() -> None:
    """A full battery covers the drives: nothing is bought, and no 0.00 per kWh."""
    engine, result = _plan("fremsynet", level=100.0, settings={"typical_daily_distance": 5.0})
    assert engine.charge_hours["total_kwh"] == 0.0
    assert "**I alt købt 0.0kWh 0.00kr (–kr/kWh)**" in _departure_plan(result).replace(" kr", "kr")
