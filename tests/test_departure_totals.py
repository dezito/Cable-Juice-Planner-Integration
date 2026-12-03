"""The bought kWh in the departure plan: a row's price is for what is bought, not only for the drive the row shows."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner.utils.formatting import load_texts

from .test_method_comparison import _overview, _plan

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


def test_nothing_bought_shows_no_price_per_kwh() -> None:
    """A full battery covers the drives: nothing is bought, and no 0.00 per kWh."""
    engine, result = _plan("fremsynet", level=100.0, settings={"typical_daily_distance": 5.0})
    assert engine.charge_hours["total_kwh"] == 0.0
    assert "**I alt købt 0.0kWh 0.00kr (–kr/kWh)**" in _departure_plan(result).replace(" kr", "kr")
