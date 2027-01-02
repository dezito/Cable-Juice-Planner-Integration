"""Charts with more than one visible y-axis name each axis; charts with one axis stay without a name.

The names are drawn by cjp-chart-card itself, above the plot (its own axis text), so the chart carries no
ApexCharts events; the names come from yaxis[].apex_config.title."""
from __future__ import annotations

import json
import re

import pytest
import yaml

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.management.dashboard_build import TEMPLATE_DIR, render_dashboard, template_text

from .dashboard_helpers import _own
from .engine_helpers import OPTIONS

TEXTS = TEMPLATE_DIR.parent / "texts"
KEYS = ("axis_price",)


def _nodes(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _nodes(item)


def _charts():
    content = yaml.safe_load(template_text({}))
    return [
        n for n in _nodes(content)
        if n.get("type") == "custom:cjp-chart-card" and isinstance(n.get("yaxis"), list) and all(isinstance(a, dict) for a in n["yaxis"])
    ]


def _visible(chart):
    return [axis for axis in chart["yaxis"] if axis.get("show", True) is not False]


def _title(axis):
    return (axis.get("apex_config") or {}).get("title")


def _events(chart):
    apex = chart.get("apex_config") or {}
    if not isinstance(apex, dict):  # a what-if chart takes all of it from a config-template-card variable
        return None
    return (apex.get("chart") or {}).get("events")


def test_every_visible_axis_of_a_chart_with_several_axes_has_a_name() -> None:
    several = [chart for chart in _charts() if len(_visible(chart)) > 1]
    assert len(several) == 3  # the price chart, the battery chart and the drives and temperature chart (km/kWh and Wh/km)
    for chart in several:
        for axis in _visible(chart):
            title = _title(axis)
            assert title and re.fullmatch(r"@@\w+@@|%|kWh", title["text"]) and set(title) <= {"text", "style"}, axis
        assert all(_title(axis) is None for axis in chart["yaxis"] if axis not in _visible(chart))


def test_charts_with_one_visible_axis_have_no_name() -> None:
    for chart in _charts():
        if len(_visible(chart)) <= 1:
            assert all(_title(axis) is None for axis in chart["yaxis"])
            assert not _events(chart)


def test_no_chart_carries_apexcharts_events() -> None:
    """The card draws the names itself: ApexCharts events (which it does not run) would only be dead configuration."""
    assert all(_events(chart) is None for chart in _charts())


def test_the_charts_keep_their_height() -> None:
    heights = [((chart.get("apex_config") or {}).get("chart") or {}).get("height") for chart in _charts() if len(_visible(chart)) > 1]
    assert heights.count("300px") == 2  # the price chart and the drives and temperature chart


def _series(chart, axis):
    return [series for series in chart["series"] if series.get("yaxis_id") == axis["id"]]


def test_an_axis_named_by_a_unit_shows_the_unit_of_its_series() -> None:
    named = []
    for chart in _charts():
        shared = chart.get("all_series_config", {}).get("unit")
        for axis in chart["yaxis"]:
            title = _title(axis)
            if title and title["text"] in ("kWh", "@@distance@@"):
                assert {series.get("unit", shared) for series in _series(chart, axis)} == {title["text"]}, axis
                named.append(axis["id"])
    assert sorted(named) == ["charge", "distance", "solar"]


def test_the_axis_names_hold_only_the_text_the_card_draws() -> None:
    """The card draws a name as its text above the plot, in its series' colour when title.style.color gives one (the
    battery chart, a user decision): it reads no rotation or font, so none is written."""
    for chart in _charts():
        for axis in chart["yaxis"]:
            if _title(axis):
                assert set(_title(axis)) <= {"text", "style"}, axis
                assert set(_title(axis).get("style", {"color": "#000"})) == {"color"}, axis


def test_every_language_has_short_axis_names() -> None:
    files = sorted(TEXTS.glob("*.json"))
    assert len(files) == 13
    for path in files:
        texts = json.loads(path.read_text(encoding="utf-8"))["dashboard"]
        for key in KEYS:
            value = texts[key]
            assert value and len(value) <= 10 and not set(value) & set("'\""), (path.name, key, value)


def test_the_distance_axis_is_named_by_the_unit_of_the_car() -> None:
    """km or mi, like the series on that axis: never a fixed word."""
    axes = [axis for chart in _charts() for axis in chart["yaxis"] if axis.get("id") == "distance"]
    assert [_title(axis)["text"] for axis in axes] == ["@@distance@@"]


# one render per unit: the title and the series use the same placeholder, so the languages can not differ on their own
@pytest.mark.parametrize(("language", "distance", "unit"), [("da", None, "km"), ("en", "mi", "mi"), ("uk", None, "км")])
def test_the_distance_axis_shows_the_same_unit_as_its_series(language: str, distance: str | None, unit: str) -> None:
    config = const.build_config({**OPTIONS, "language": language})
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    content = yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing, distance=distance))
    chart = next(
        n for n in _nodes(content)
        if n.get("type") == "custom:cjp-chart-card" and isinstance(n.get("yaxis"), list)
        and any(axis.get("id") == "distance" for axis in n["yaxis"] if isinstance(axis, dict))
    )
    series = next(series["unit"] for series in chart["series"] if series.get("yaxis_id") == "distance")
    titles = {axis["id"]: _title(axis)["text"] for axis in chart["yaxis"]}
    assert titles["distance"] == series == unit
    assert titles["level"] == "%"  # the rendering fills in {placeholders} and leaves the percent sign alone


def test_an_axis_title_colour_is_the_colour_of_its_series() -> None:
    """The battery chart's axis names are coloured like their series (a user decision); a colour without a series of that
    colour on the axis would mislead."""
    coloured = 0
    for chart in _charts():
        for axis in chart["yaxis"]:
            colour = ((_title(axis) or {}).get("style") or {}).get("color")
            if colour:
                coloured += 1
                assert colour in {series.get("color") for series in chart["series"] if isinstance(series, dict) and series.get("yaxis_id") == axis.get("id")}, axis
    assert coloured == 3
