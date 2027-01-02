"""The economy cards with kWh that have no known price, rendered with Home Assistant's own template engine: a fully unpriced month
(and the running subscription month) shows a dash as its price, never 0; a partly unpriced month shows its priced cost and the note."""
from __future__ import annotations

import re

import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard

from .dashboard_helpers import _cards, _own
from .engine_helpers import OPTIONS

PRICED = {"month": "2026-09", "kwh": 10.0, "kwh_without_price": 0.0, "cost": 20.0, "unit_price": 2.0, "price_per_km": None}
PARTLY = {"month": "2026-10", "kwh": 15.0, "kwh_without_price": 5.0, "cost": 20.0, "unit_price": 2.0, "price_per_km": None}
FULLY = {"month": "2026-11", "kwh": 8.0, "kwh_without_price": 8.0, "cost": None, "unit_price": None, "price_per_km": None}
BASE_ROW = {"average_unit": None, "daily_unit": None, "scored_lowest_unit": None, "saving_daily": None, "score": None, "left_out_windows": 0, "windows": 0}


def _card(marker: str) -> str:
    views = yaml.safe_load(render_dashboard(const.build_config({**OPTIONS, "language": "en"}), "tesla", "entry1", _own("tesla")))["views"]
    for view in views:
        for card in _cards(view):
            content = card.get("content")
            if isinstance(content, str) and marker in content:
                return content
    raise AssertionError(f"no card with {marker}")


def _rows(text: str, month: str) -> list[list[str]]:
    return [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in text.splitlines() if line.startswith(f"| **{month}**")]


def _set_referenced(hass: HomeAssistant, card: str, attributes: dict) -> None:
    """Every sensor the card reads gets the attributes (the card names the economy sensor with the dashboard's prefix)."""
    for entity in set(re.findall(r"states\.sensor\.(\w+)", card)):
        hass.states.async_set(f"sensor.{entity}", "0", attributes)


async def test_a_fully_unpriced_month_and_total_show_a_dash_not_0_in_the_economy_card(hass: HomeAssistant) -> None:
    attributes = {
        "months": [{**PRICED, **BASE_ROW}, {**PARTLY, **BASE_ROW}, {**FULLY, **BASE_ROW}],
        "total": {"kwh": 33.0, "kwh_without_price": 13.0, "cost": None, "compared_kwh": 0, "score": None, "left_out_windows": 0, "windows": 0},
    }
    card = _card("e.months | reverse")
    _set_referenced(hass, card, attributes)
    text = Template(card, hass).async_render()

    [priced] = _rows(text, "2026-09")
    assert priced[2].startswith("20") and priced[3] == "2.0"
    [partly] = _rows(text, "2026-10")
    assert "without a known price" in partly[1] and partly[2].startswith("20") and partly[3] == "2.0"
    [fully] = _rows(text, "2026-11")
    assert fully[2] == "–" and fully[3] == "–", fully  # the paid and the price cells: a dash, never 0 kr
    total_line = next(line for line in text.splitlines() if line.startswith("**") and "kWh" in line and "2026" not in line)
    assert total_line.rstrip().endswith("–"), total_line
    assert " 0 " not in total_line and "0 kr" not in total_line


async def test_the_running_subscription_month_with_no_priced_kwh_shows_a_dash(hass: HomeAssistant) -> None:
    attributes = {
        "subscription_total": {"enabled": True, "comparable_months": 0},
        "months": [{"month": "2026-11", "cost": None, "subscription_status": "current"}],
    }
    card = _card("subscription_status == 'current'")
    _set_referenced(hass, card, attributes)
    text = Template(card, hass).async_render()
    [row] = [line for line in text.splitlines() if "2026-11" in line]
    assert row.count("&ndash;") >= 2 and "0.00" not in row, row


async def test_the_running_subscription_month_with_some_unpriced_kwh_shows_its_cost_and_the_note(hass: HomeAssistant) -> None:
    attributes = {
        "subscription_total": {"enabled": True, "comparable_months": 0},
        "months": [{"month": "2026-11", "cost": 20.0, "kwh_without_price": 0.4, "subscription_status": "current"},
                   {"month": "2026-10", "cost": 30.0, "kwh_without_price": 0.0, "subscription_status": "current"}],
    }
    card = _card("subscription_status == 'current'")
    _set_referenced(hass, card, attributes)
    text = Template(card, hass).async_render()
    [partly] = [line for line in text.splitlines() if "2026-11" in line]
    assert "20.00" in partly and "0.4 kWh without a known price" in partly, partly
    [priced] = [line for line in text.splitlines() if "2026-10" in line]
    assert "without a known price" not in priced
