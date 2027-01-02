"""The Driving and temperature section of the analysis: the learned efficiency in Wh per distance as well as distance per kWh."""
from __future__ import annotations

import functools
import re

import pytest
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard

from .dashboard_helpers import _cards, _own
from .engine_helpers import OPTIONS

FIT = {"per_degree": 0.05, "at_minus_10": 4.0, "at_0": 5.0, "at_10": 6.25, "at_20": 8.0, "cold_cost": 0.6}


@functools.cache
def _card(language: str, distance: str) -> str:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    text = render_dashboard(const.build_config({**OPTIONS, "language": language}), "tesla", "entry1", existing, "DKK", distance)
    assert "@@" not in text
    for view in yaml.safe_load(text)["views"]:
        for card in _cards(view):
            if card.get("type") == "custom:cjp-markdown-card" and "temperature_fit" in card.get("content", ""):
                return card["content"]
    raise AssertionError("the driving and temperature card is gone")


async def _render(hass: HomeAssistant, language: str, distance: str, fit: dict | None, adjustment: dict | None) -> str:
    content = _card(language, distance)
    analysis = re.search(r"states\.(sensor\.\w+)\.attributes", content).group(1)
    km_per_kwh = re.search(r"state_attr\('(sensor\.\w+)', 'temperature_adjustment'\)", content).group(1)
    switch = re.search(r"is_state\('(switch\.\w+)', 'on'\)", content).group(1)
    hass.states.async_set(analysis, "0", {"temperature_fit": fit, "drives": []})
    hass.states.async_set(km_per_kwh, "0", {"temperature_adjustment": adjustment})
    hass.states.async_set(switch, "on")
    return Template(content, hass).async_render(parse_result=False, strict=True)


async def test_the_fit_is_shown_in_wh_per_distance_too(hass: HomeAssistant) -> None:
    out = await _render(hass, "en", "km", FIT, None)
    assert "| km/kWh | 4.0 | 5.0 | 6.25 | 8.0 |" in out
    # 1000 / km per kWh, whole numbers
    assert "| Wh/km | 250 | 200 | 160 | 125 |" in out
    assert "None" not in out and "Undefined" not in out and "@@" not in out


async def test_a_temperature_without_a_value_shows_a_dash_not_an_error(hass: HomeAssistant) -> None:
    out = await _render(hass, "en", "km", {**FIT, "at_minus_10": None}, None)
    assert "| Wh/km | – | 200 | 160 | 125 |" in out
    # an extrapolated fit can reach 0 or below: no Wh figure of it
    out = await _render(hass, "en", "km", {**FIT, "at_minus_10": -0.5, "at_0": 0}, None)
    assert "| Wh/km | – | – | 160 | 125 |" in out


async def test_the_plan_table_shows_the_learned_and_planned_values_in_wh_per_distance(hass: HomeAssistant) -> None:
    drives = [
        {"start": "2026-12-20T07:00:00+01:00", "end": "2026-12-20T16:00:00+01:00", "temp": -2, "learned": 6.0, "km_per_kwh": 5.0},
        # the learned value is used: the reason in place of a planned value
        {"start": "2026-12-21T07:00:00+01:00", "end": None, "temp": None, "learned": 6.0, "km_per_kwh": None, "reason": "too_narrow"},
    ]
    out = await _render(hass, "en", "km", FIT, {"enabled": True, "reason": None, "drives_used": drives})
    assert "| 6.0 (167 Wh/km) | **5.0** (200 Wh/km) |" in out
    assert "| 6.0 (167 Wh/km) | 6.0 (the drives span less than 8 °C) |" in out
    assert "None" not in out and "Undefined" not in out


@pytest.mark.parametrize(("language", "distance", "unit"), [("en", "mi", "Wh/mi"), ("da", "km", "Wh/km"), ("uk", "km", "Вт·год/км")])
async def test_the_unit_follows_home_assistant_and_the_language(hass: HomeAssistant, language: str, distance: str, unit: str) -> None:
    out = await _render(hass, language, distance, FIT, None)
    assert f"| {unit} | 250 |" in out


def _drive_chart(language: str, distance: str) -> dict:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    text = render_dashboard(const.build_config({**OPTIONS, "language": language}), "tesla", "entry1", existing, "DKK", distance)
    assert "@@" not in text
    for view in yaml.safe_load(text)["views"]:
        for card in _cards(view):
            if card.get("type") == "custom:cjp-chart-card" and "°C" in str((((card.get("apex_config") or {}).get("tooltip") or {}).get("x") or {}).get("formatter")):
                return card
    raise AssertionError("the chart of the drives is gone")


@pytest.mark.parametrize(("language", "distance", "units"), [("en", "km", ("km/kWh", "Wh/km")), ("en", "mi", ("Miles/kWh", "Wh/mi")), ("uk", "km", ("км/кВт·год", "Вт·год/км"))])
def test_the_chart_shows_the_average_in_wh_per_distance_on_an_axis_of_its_own(language: str, distance: str, units: tuple[str, str]) -> None:
    chart = _drive_chart(language, distance)
    axes = {axis["id"]: axis for axis in chart["yaxis"]}
    assert axes["wh"]["opposite"] is True and not axes["eff"].get("opposite")
    assert (axes["eff"]["apex_config"]["title"]["text"], axes["wh"]["apex_config"]["title"]["text"]) == units
    by_axis = {axis: [s for s in chart["series"] if s["yaxis_id"] == axis] for axis in axes}
    assert [len(by_axis["eff"]), len(by_axis["wh"])] == [2, 1]
    (wh,) = by_axis["wh"]
    assert wh["unit"].strip() == units[1] and wh["name"].endswith(f" · {units[1]}") and wh["stroke_width"] > 0 and "stroke_dash" not in wh
    # no point series in Wh: the slope label and the trend line of the card take the first point series, which is in the unit of the slope
    assert chart["apex_config"]["markers"]["size"] == [4, 0, 0] and [s["stroke_width"] == 0 for s in chart["series"]] == [True, False, False]
    # 1000 / the value, and nothing for a value that is missing, 0 or below
    assert "1000 /" in wh["data_generator"] and "km_per_kwh > 0" in wh["data_generator"]
    assert all("1000 /" not in s["data_generator"] for s in by_axis["eff"])


@pytest.mark.parametrize(("language", "distance", "units"), [("en", "km", ("km/kWh", "Wh/km")), ("en", "mi", ("Miles/kWh", "Wh/mi")), ("uk", "km", ("км/кВт·год", "Вт·год/км"))])
def test_the_tooltip_of_a_drive_gives_both_units(language: str, distance: str, units: tuple[str, str]) -> None:
    """One entry of tooltip.y per series: the drives show both, the two averages their own unit."""
    tooltip = _drive_chart(language, distance)["apex_config"]["tooltip"]["y"]
    assert len(tooltip) == 3 and tooltip[1] == {} and tooltip[2] == {}
    formatter = tooltip[0]["formatter"]
    assert formatter.lstrip().startswith("EVAL:function") and "1000 / value" in formatter and "value > 0" in formatter
    assert all(unit in formatter for unit in units)
