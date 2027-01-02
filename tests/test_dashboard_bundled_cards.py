"""The generated dashboard uses only the integration's own cards (frontend/cjp-cards.js) and Home Assistant's built-in cards.

Also: the charging rule card is gone and the status card takes its place, the charging history takes the place the status
card had, the debug tab is only there with the debug switch, and the live sensors of the cards come from the config entry.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard, uses_old_cards
from custom_components.cable_juice_planner.prices.dashboard import price_dashboard_entities
from custom_components.cable_juice_planner.prices.factory import PROVIDER_CLASSES

from .dashboard_helpers import _cards, _own
from .engine_helpers import OPTIONS

ROOT = Path(__file__).resolve().parents[1]
CARDS_JS = ROOT / "custom_components" / "cable_juice_planner" / "frontend" / "cjp-cards.js"
LANGUAGES = ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"]
# Home Assistant's own cards the generated dashboard may use (no heading card: every heading is the integration's)
BUILT_IN = {"sections", "grid", "entities", "entity", "conditional", "vertical-stack", "horizontal-stack", "button"}
DEBUG_SWITCH = "input_boolean.dezito_show_debug_button"
OUTDOOR = "sensor.outdoor_temperature"


def _defined_types() -> set[str]:
    """Every custom:cjp-* type the bundled JavaScript defines: the elements of its defs array and the view strategy."""
    js = CARDS_JS.read_text(encoding="utf-8")
    defs = re.search(r"^const defs = \[\[(.*?)\]\]\.concat", js, re.S | re.M)
    assert defs, "the defs array of cjp-cards.js"
    names = set(re.findall(r"\$\{P\}-([a-z-]+)", defs.group(1)))
    return {f"custom:cjp-{name}" for name in names}


def _virtual_options() -> dict[str, Any]:
    """The options of a virtual car: no car integration, so every car entity is blank (the car's own entities are gone)."""
    return {**OPTIONS, **{key: "" for key in const.build_config(OPTIONS)["ev_car"]["entity_ids"]}}


def _existing(car: bool, debug: bool, *, extra: tuple[str, ...] = ()) -> set[str]:
    existing = _own("tesla") | {"sensor.charger_status", "sensor.price", "sensor.charger_power", *extra}
    if car:
        existing.add("sensor.ev_battery_level")
    if debug:
        existing.add(DEBUG_SWITCH)
    return existing


def _render(language: str, car: bool, debug: bool, options: dict[str, Any] | None = None, extra: tuple[str, ...] = ()) -> str:
    base = OPTIONS if car else _virtual_options()
    config = const.build_config({**base, "language": language, **(options or {})})
    return render_dashboard(config, "tesla", "entry1", _existing(car, debug, extra=extra))


def _views(text: str) -> list[dict[str, Any]]:
    return yaml.safe_load(text)["views"]


def _types(node: Any) -> list[str]:
    """The types of the cards: the sections of a view, the cards of a section or stack, the card of a conditional and the
    badges (not the types inside a card's configuration, such as the series of a chart)."""
    found: list[str] = []

    def visit(item: Any) -> None:
        if isinstance(item, list):
            for element in item:
                visit(element)
        elif isinstance(item, dict):
            for key, value in item.items():
                if key in ("sections", "cards", "badges") and isinstance(value, list):
                    for card in value:
                        if isinstance(card, dict) and isinstance(card.get("type"), str):
                            found.append(card["type"])
                        visit(card)
                elif key == "card" and isinstance(value, dict):
                    if isinstance(value.get("type"), str):
                        found.append(value["type"])
                    visit(value)
                else:
                    visit(value)

    visit(node)
    return found


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(("car", "debug"), [(True, False), (True, True), (False, False), (False, True)])
def test_the_dashboard_uses_only_the_bundled_cards_and_built_in_types(language: str, car: bool, debug: bool) -> None:
    text = _render(language, car, debug)
    dashboard = yaml.safe_load(text)
    custom = {name for name in _types(dashboard) if name.startswith("custom:")}
    assert custom, "the dashboard has cards of the integration"
    assert custom <= _defined_types() | {"custom:cjp-effects"}, custom - _defined_types()
    assert set(_types(dashboard)) - custom <= BUILT_IN, set(_types(dashboard)) - custom - BUILT_IN
    assert "heading" not in _types(dashboard)  # every heading is the integration's heading card
    assert "markdown" not in _types(dashboard)  # every markdown card is the integration's markdown card
    assert "card_mod" not in text  # no card styling by a third-party card
    assert "@@" not in text
    assert not uses_old_cards(dashboard)  # the generated dashboard never raises the saved-copy repair


def test_the_bundled_js_defines_every_element_the_dashboard_names() -> None:
    """The type names the template uses are the element names cjp-cards.js registers (the defs array, the strategy)."""
    names = _defined_types()
    assert {
        "custom:cjp-chart-card", "custom:cjp-template-card", "custom:cjp-status-card", "custom:cjp-heading-card",
        "custom:cjp-markdown-card", "custom:cjp-effects", "custom:cjp-effects-panel", "custom:cjp-demo-card",
    } <= names


@pytest.mark.parametrize(("car", "language"), [(True, "da"), (False, "en")])
def test_the_debug_tab_only_with_the_debug_switch(car: bool, language: str) -> None:
    without = _views(_render(language, car, False))
    with_switch = _views(_render(language, car, True))
    assert [view["path"] for view in without] == ["overview", "settings", "analysis", "what-if"]
    assert [view["path"] for view in with_switch] == [view["path"] for view in without] + ["effekter"]
    assert with_switch[-1]["strategy"] == {"type": "custom:cjp-effects"}
    assert with_switch[-1]["title"] == "Effekter" and with_switch[-1]["icon"] == "mdi:creation"
    assert not any("strategy" in view for view in without)
    assert "input_boolean.dezito_show_debug_button" in yaml.dump(with_switch[0]["badges"])  # the debug badge is with it


def test_the_charging_rule_card_is_gone_and_the_status_card_takes_its_place() -> None:
    overview, *_ = _views(_render("da", True, False))
    rule = "sensor.cjp_tesla_current_charging_rule"
    assert not [row for card in _cards(overview) if card.get("type") == "entities" for row in card["entities"] if row.get("entity") == rule]
    assert not [card for card in _cards(overview) if card.get("type") == "custom:mushroom-entity-card"]
    # the overview section after the price chart: the status card first (where the rule card was), then the forced charging
    # and the overview; the charging history is the first card of the section the status card had
    first, *_ = overview["sections"][1]["cards"]
    assert first["type"] == "custom:cjp-status-card"
    # a Read more only where the overview had one before the port: none under the status card
    assert not any(card.get("type") == "custom:cjp-markdown-card" and "<details>" in str(card.get("content", ""))
                   for card in overview["sections"][1]["cards"])
    assert not any("charging_history" in str(card.get("content", "")) for card in overview["sections"][1]["cards"])
    history = overview["sections"][2]["cards"][0]
    assert history["type"] in ("markdown", "custom:cjp-markdown-card")
    assert history["content"] == "{{ state_attr('sensor.cjp_tesla_charging_history', 'history') }}"


def test_the_status_card_lists_the_status_entities_without_the_old_options() -> None:
    overview, *_ = _views(_render("da", True, False))
    status = overview["sections"][1]["cards"][0]
    assert status["entities"][0]["entity"] == "sensor.ev_battery_level"
    assert "state_color" not in status and "show_header_toggle" not in status
    assert "card_mod" not in status
    # the charger the car is plugged in on: a row of the status card (the select exists for a car with several chargers; the
    # dashboard is built with its id as existing, async_setup_dashboard adds it, the card hides a row without a state)
    with_select, *_ = _views(_render("da", True, False, extra=("select.cjp_tesla_charger",)))
    shown = [row["entity"] for row in with_select["sections"][1]["cards"][0]["entities"]]
    assert shown[shown.index("sensor.charger_status") + 1] == "select.cjp_tesla_charger"


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_overview_says_that_the_car_is_being_found_or_waits_for_a_choice_and_hides_the_charger_row_of_a_one_charger_car(language: str) -> None:
    overview, *_ = _views(_render(language, True, False, extra=("select.cjp_tesla_charger", "sensor.cjp_tesla_chargers")))
    cards = overview["sections"][1]["cards"]
    status, line = cards[0], cards[1]
    # the select is unavailable for a car with one charger: the row is left out then (the bundled card knows the option)
    row = next(row for row in status["entities"] if row["entity"] == "select.cjp_tesla_charger")
    assert row["hide_unavailable"] is True and "hide_unavailable" in CARDS_JS.read_text(encoding="utf-8")
    # right under the status: the car is being found (a charger waits for the cars to report), or which car is plugged in
    assert line["type"] == "custom:cjp-markdown-card"
    content = line["content"]
    assert "'finding_car_on'" in content and "'choose_car_on'" in content and "sensor.cjp_tesla_chargers" in content
    assert "@@" not in content and "\n\n{% endif %}" in content  # a paragraph of its own for each line


def _charts_with_live(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    return [card for card in _cards(analysis) if card.get("type") == "custom:cjp-chart-card" and "live" in card]


def test_the_live_sensors_come_from_the_config_entry() -> None:
    config = const.build_config({**OPTIONS, "language": "da", "outdoor_temp_entity_id": OUTDOOR})
    battery = config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"]
    text = render_dashboard(config, "tesla", "entry1", _existing(True, False, extra=(OUTDOOR,)))
    overview, _settings, analysis, _ = yaml.safe_load(text)["views"]
    status = overview["sections"][1]["cards"][0]
    assert "live" not in status and "price_sensor" not in status  # the status card reads no live sensor
    assert "live_axis" not in text
    # the analysis charts with a quantity on the x axis: battery level (%), charger power (kW), outdoor temperature (°C)
    assert sorted(tuple(sorted(card["live"])) for card in _charts_with_live(analysis)) == [
        ("charger_power",), ("charger_power",), ("soc",), ("temp",)
    ]
    soc = next(card for card in _charts_with_live(analysis) if "soc" in card["live"])
    assert soc["live"] == {"soc": battery}
    assert next(card for card in _charts_with_live(analysis) if "temp" in card["live"])["live"] == {"temp": OUTDOOR}


def test_without_an_outdoor_sensor_the_temperature_chart_reads_the_weather() -> None:
    _overview, _settings, analysis, _ = _views(_render("da", True, False))
    assert sorted(tuple(sorted(card["live"])) for card in _charts_with_live(analysis)) == [("charger_power",), ("charger_power",), ("soc",)]


def test_the_simulated_battery_level_is_the_live_level_while_it_is_on() -> None:
    simulated = "number.cjp_tesla_battery_level"
    text = _render("da", True, False, {"simulate_battery_level_while_charging": True}, extra=(simulated,))
    overview, _settings, analysis, _ = yaml.safe_load(text)["views"]
    # with the simulation on, the status card's gauge is the simulated level the plan uses
    assert overview["sections"][1]["cards"][0]["hero"] == simulated
    assert "hero" not in _views(_render("da", True, False))[0]["sections"][1]["cards"][0]
    soc = [card for card in _charts_with_live(analysis) if "soc" in card["live"]]
    assert [card["live"]["soc"] for card in soc] == [simulated]


def test_a_live_sensor_that_does_not_exist_is_left_out() -> None:
    config = const.build_config({**OPTIONS, "language": "da"})
    existing = _existing(True, False)
    existing.discard("sensor.charger_power")
    dashboard = yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing))
    status = dashboard["views"][0]["sections"][1]["cards"][0]
    assert "live" not in status
    assert all("charger_power" not in card["live"] for card in _charts_with_live(dashboard["views"][2]))


def test_a_virtual_car_takes_its_own_battery_level_number_as_the_live_level() -> None:
    """Without a car integration the level is the virtual car's number: the status card and the battery level chart."""
    own_level = "number.cjp_tesla_battery_level"
    config = const.build_config({**_virtual_options(), "language": "en"})
    existing = _own("tesla") | {"sensor.charger_status", "sensor.charger_power", "sensor.price", own_level}
    text = render_dashboard(config, "tesla", "entry1", existing)
    dashboard = yaml.safe_load(text)
    status = next(card for card in _cards(dashboard) if card.get("type") == "custom:cjp-status-card")
    assert [row["entity"] for row in status["entities"]][0] == own_level  # the gauge: the only battery level left
    analysis = next(view for view in dashboard["views"] if view["path"] == "analysis")
    assert [card["live"]["soc"] for card in _charts_with_live(analysis) if "soc" in card["live"]] == [own_level]
    assert "sensor.ev_battery_level" not in text


@pytest.mark.parametrize("provider", sorted(PROVIDER_CLASSES))
def test_each_price_integration_gets_the_bundled_cards_and_built_in_types_only(provider: str) -> None:
    buy = f"sensor.my_{provider}_buy"
    options = {**OPTIONS, "language": "en", **{cls.buy_key: "" for cls in PROVIDER_CLASSES.values()}, PROVIDER_CLASSES[provider].buy_key: buy}
    text = render_dashboard(const.build_config(options), "tesla", "entry1", _existing(True, True, extra=(buy,)))
    dashboard = yaml.safe_load(text)
    custom = {name for name in _types(dashboard) if name.startswith("custom:")}
    assert custom <= _defined_types() and set(_types(dashboard)) - custom <= BUILT_IN
    assert buy in text  # the one price chart reads this provider's buy sensor
    assert "card_mod" not in text and not uses_old_cards(dashboard)


def test_the_plan_chart_names_the_price_sensor_for_its_cheapest_hours_unit() -> None:
    """The battery chart with the plan boxes takes the unit of its cheapest hours from the price sensor of the dashboard."""
    config = const.build_config({**OPTIONS, "language": "da"})
    buy = price_dashboard_entities(config["prices"]["entity_ids"])["sensor.price_chart_provider"]
    chart = yaml.safe_load(render_dashboard(config, "tesla", "entry1", _existing(True, False) | {buy}))["views"][0]["sections"][0]["cards"][0]
    assert chart["type"] == "custom:cjp-chart-card" and chart["price_sensor"] == buy
    without = yaml.safe_load(render_dashboard(config, "tesla", "entry1", _existing(True, False) - {buy}))["views"][0]["sections"][0]["cards"][0]
    assert "price_sensor" not in without and "sensor.price_chart_provider" not in yaml.dump(without)


def test_the_capacity_chart_has_no_projection_effect_and_the_others_keep_theirs() -> None:
    analysis = next(view for view in _views(_render("da", True, False)) if view["path"] == "analysis")
    capacity = next(card for card in _cards(analysis) if card.get("type") == "custom:cjp-chart-card" and card.get("effects_off"))
    assert capacity["effects_off"] == ["projection"] and capacity.get("zoom") is None
    assert sum(1 for card in _cards(analysis) if card.get("type") == "custom:cjp-chart-card" and "effects_off" in card) == 1


def test_no_chart_sets_an_apexcharts_option_the_card_ignores() -> None:
    """The keys the card does not read (ApexCharts-only options) are gone from every chart of the dashboard."""
    dead = {"shared", "intersect", "followCursor", "fixed", "custom", "fill_raw", "offset_in_name", "standard_format",
            "loading", "in_brush", "rotate"}  # (style: only an axis title colour, see test_dashboard_axis_names)
    for text in (_render("da", True, False), _render("en", False, False)):
        for card in _cards(yaml.safe_load(text)):
            if card.get("type") in ("custom:cjp-chart-card", "custom:cjp-template-card"):
                names = set()
                for node in _cards(card):
                    names |= {key for key in node if isinstance(key, str)}
                assert not dead & names, sorted(dead & names)


def test_the_status_card_reads_no_tooltip_or_chart_option() -> None:
    overview, *_ = _views(_render("da", True, False))
    status = overview["sections"][1]["cards"][0]
    assert status["type"] == "custom:cjp-status-card" and "apex_config" not in status and "price_sensor" not in status


def test_the_analysis_charts_carry_analysis_true_and_the_overview_charts_do_not() -> None:
    overview, _settings, analysis, _ = _views(_render("da", True, False))
    charts = [card for card in _cards(analysis) if card.get("type") == "custom:cjp-chart-card"]
    assert len(charts) >= 10
    assert all(card.get("analysis") is True for card in charts)
    assert not any(card.get("analysis") for card in _cards(overview) if card.get("type") == "custom:cjp-chart-card")


def test_the_debug_badge_is_the_built_in_entity_badge_and_needs_the_switch() -> None:
    overview, *_ = _views(_render("da", True, True))
    badge = next(badge for badge in overview["badges"] if badge.get("entity") == DEBUG_SWITCH)
    assert badge["type"] == "entity" and badge["icon"] == "mdi:mushroom" and badge["name"] and "@@" not in badge["name"]
    assert badge["tap_action"] == {
        "action": "perform-action", "perform_action": "cable_juice_planner.debug_info", "data": {"config_entry_id": "entry1"},
    }
    assert badge["visibility"] == [{"condition": "state", "entity": DEBUG_SWITCH, "state": "on"}]
    without, *_ = _views(_render("da", True, False))
    assert [b.get("entity") for b in without["badges"]] == ["button.cjp_tesla_enforce_planning"]
    assert "mushroom-template-badge" not in yaml.dump(overview)
