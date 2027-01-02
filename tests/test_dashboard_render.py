"""The generated dashboard: entities mapped to the instance, the template put together, the texts in every language."""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
import yaml
from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.management.dashboard_build import TEMPLATE_DIR, expand_includes, render_dashboard, template_text
from custom_components.cable_juice_planner.prices.factory import PROVIDER_CLASSES
from custom_components.cable_juice_planner.entity import help_values
from custom_components.cable_juice_planner.utils.formatting import (
    format_analysis_help_text,
    format_help_text,
    load_texts,
)

from .dashboard_helpers import _cards, _own
from .engine_helpers import OPTIONS


@pytest.mark.parametrize(
    ("platform", "forecast"),
    [("forecast_solar", "sensor.energy_production_today"), ("helios_forecast", "sensor.helios_forecast_power_now")],
)
def test_the_solcast_entities_are_not_mapped_to_another_forecast_integration(platform: str, forecast: str) -> None:
    """The price charts read Solcast's detailedHourly. Forecast.Solar's energy_production_today would match the _today
    rule and Helios' power_now has no such attribute: with those the Solcast entities stay unmapped (no solar forecast in
    the charts, as without a forecast)."""
    from custom_components.cable_juice_planner.management.dashboard_build import _drop_block, external_entities

    options = {**OPTIONS, "language": "da", "production_entity_id": "sensor.solar"}
    config = const.build_config({**options, "forecast_entity_id": forecast})
    solcast = {key: value for key, value in external_entities(config, platform).items() if key.startswith("sensor.solcast_pv_forecast_forecast_")}
    assert len(solcast) == 7 and set(solcast.values()) == {""}
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.price", forecast, "sensor.energy_production_tomorrow"}
    content = render_dashboard(config, "tesla", "entry1", existing, forecast_platform=platform)
    assert forecast not in content and "sensor.energy_production_tomorrow" not in content
    # but for the check of the solar forecast, which is only there with a forecast
    without = render_dashboard(const.build_config({**options, "forecast_entity_id": ""}), "tesla", "entry1", existing)
    heading = load_texts("da")["dashboard.section_solar_check"]
    assert heading in content and heading not in without
    assert _drop_block(yaml.safe_load(content), heading) == yaml.safe_load(without)
    # a Solcast sensor, and a sensor whose integration is unknown, are mapped as before
    solcast_config = const.build_config({**options, "forecast_entity_id": "sensor.my_solcast_today"})
    mapping = external_entities(solcast_config, "solcast_solar")
    assert mapping["sensor.solcast_pv_forecast_forecast_today"] == "sensor.my_solcast_today"
    assert mapping["sensor.solcast_pv_forecast_forecast_day_3"] == "sensor.my_solcast_day_3"
    assert external_entities(solcast_config) == mapping
    assert "sensor.my_solcast_day_3" in render_dashboard(solcast_config, "tesla", "entry1", existing, forecast_platform="solcast_solar")


def test_currency_follows_home_assistant() -> None:
    texts = load_texts("en", "DKK")
    assert (texts["ui.common.valuta"], texts["ui.common.valuta_kwh"], texts["ui.common.valuta_distance"]) == ("kr", "kr/kWh", "kr/mi")
    assert load_texts("da", "EUR")["ui.common.valuta_distance"] == "€/km"
    assert "{other_cost}€ ({other_per_kwh}€/kWh)" in load_texts("da", "EUR")["ui.cheap_grid_charge_hours.departure_plan.comparison_summary"]
    config = const.build_config({**OPTIONS, "language": "da"})
    text = render_dashboard(config, "tesla", "entry1", _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.price"}, "EUR")
    assert "€/kWh" in text and "kr/kWh" not in text and "{valuta" not in text


def test_no_price_chart_takes_the_sell_fee_off_again() -> None:
    """The chart draws the plan's sell price (price_chart of the plan entity), which has the sell fee off already."""
    text = (TEMPLATE_DIR / "price_chart.yaml").read_text(encoding="utf-8")
    assert "sell_fee_value" not in text and "sellFee" not in text


def test_the_template_includes_the_one_price_chart_once() -> None:
    """One chart file for every price integration, and each integration has its own name for it."""
    main = (TEMPLATE_DIR / "cable_juice_planner.yaml").read_text(encoding="utf-8")
    assert main.count("# @include price_chart.yaml") == 1 and main.count("# @include") == 1  # twice would draw the chart twice
    assert not list((TEMPLATE_DIR / "prices").glob("*.yaml"))
    names = [cls.display_name for cls in PROVIDER_CLASSES.values()]
    assert all(names) and len(set(names)) == len(names)


def test_the_expanded_template_has_the_price_chart_and_no_marker_left() -> None:
    text = template_text({})
    assert "@include" not in text
    # exactly one chart stack: its first card is the "integration is down" notice
    stacks = [card for card in _cards(yaml.safe_load(text)["views"]) if card.get("type") == "vertical-stack"]
    first_entities = [
        (stack["cards"][0].get("conditions") or [{}])[0].get("entity") for stack in stacks if stack["cards"] and stack["cards"][0].get("type") == "conditional"
    ]
    assert first_entities.count("sensor.price_chart_provider") == 1


def test_an_include_is_indented_like_its_marker_and_a_missing_file_raises(tmp_path) -> None:
    (tmp_path / "x.yaml").write_text("- a: 1\n  b: |\n    one\n\n    two\n", encoding="utf-8")
    assert expand_includes("k:\n    # @include x.yaml\nz: 1\n", tmp_path) == "k:\n    - a: 1\n      b: |\n        one\n\n        two\nz: 1\n"
    with pytest.raises(FileNotFoundError):
        expand_includes("k:\n    # @include missing.yaml\n", tmp_path)


def test_distance_follows_home_assistant() -> None:
    metric = load_texts("en", "GBP", "km")
    assert (metric["ui.common.distance_type"], metric["ui.common.distance_kwh"], metric["ui.common.valuta_distance"]) == ("km", "km/kWh", "£/km")
    assert "{distance" not in metric["dashboard.forecast_avg_km"] and "km/kWh" in metric["dashboard.forecast_avg_km"]
    assert load_texts("da", "DKK", "mi")["ui.common.wh_distance"] == "Wh/mi"
    assert load_texts("uk", None, "km")["ui.common.distance_type"] == "км"
    config = const.build_config({**OPTIONS, "language": "da"})
    text = render_dashboard(config, "tesla", "entry1", _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.price"}, "DKK", "mi")
    assert "mi/kWh" in text and "km/kWh" not in text and "{distance" not in text


def test_every_language_has_every_text() -> None:
    """A key missing in a language (and in English, the fallback) is shown as the raw key."""
    import json
    from pathlib import Path

    def flat(data: dict, prefix: str = "") -> set[str]:
        keys: set[str] = set()
        for key, value in data.items():
            keys |= flat(value, f"{prefix}{key}.") if isinstance(value, dict) else {f"{prefix}{key}"}
        return keys

    folder = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner" / "texts"
    keys = {path.stem: flat(json.loads(path.read_text(encoding="utf-8"))) for path in folder.glob("*.json")}
    every = set().union(*keys.values())
    assert {language: sorted(every - found) for language, found in keys.items() if every - found} == {}


def test_preheating_has_its_own_help() -> None:
    """The preheat minutes moved out of the battery levels, so each read more covers its own rows."""
    from custom_components.cable_juice_planner.const.help import ENTITY_HELP_GROUPS

    assert ENTITY_HELP_GROUPS["preheat_minutes_before"] == ENTITY_HELP_GROUPS["preheat_monday"] == "preheat"
    assert ENTITY_HELP_GROUPS["max_recommended_charge_limit_battery_level"] == "battery_levels"
    for language in ("da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"):
        texts = load_texts(language)
        assert "{preheat_minutes_before}" in texts["entity_help.preheat"], language
        assert "{preheat_minutes_before}" not in texts["entity_help.battery_levels"], language


def test_solar_read_more_has_the_table_style_of_overview_and_analysis() -> None:
    """The solar steps table in "Read more" gets the same table style as the tables on Overview and Analysis."""
    options = {**OPTIONS, "language": "da", "production_entity_id": "sensor.solar"}
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.solar", "switch.cjp_tesla_solar_charging"}
    views = yaml.safe_load(render_dashboard(const.build_config(options), "tesla", "entry1", existing))["views"]
    cards = [card for view in views for card in _cards(view) if card.get("type") in ("markdown", "custom:cjp-markdown-card")]
    solar = next(card for card in cards if "solar_help" in card["content"])
    overview = next(card for card in cards if "sensor.cjp_tesla_overview" in card["content"])
    # the table style is the markdown card's own (no card-mod): both are the same card
    assert solar["type"] == overview["type"] == "custom:cjp-markdown-card"
    assert "card_mod" not in solar and "card_mod" not in overview


def test_entity_help_uses_spaced_bold_italic_labels() -> None:
    text = format_help_text(
        "Group overview.\n• Charging: Uses surplus.\n  • Current target: Follows house consumption."
    )

    assert text == (
        "Group overview.\n\n"
        "***Charging***\nUses surplus.\n\n"
        "***Current target***\nFollows house consumption."
    )
    assert format_help_text("Overview. **First metric**: one. **Second metric**: two.") == (
        "Overview.\n\n***First metric***\none.\n\n***Second metric***\ntwo."
    )
    assert format_analysis_help_text("*First point. Second point.*") == "First point.\nSecond point."
    assert format_analysis_help_text(
        "*Hver aften kl. 23:59 gemmes planen. Gns.: gennemsnitspris. Ved bilen med kravet: dagens kørsel.*"
    ) == (
        "Hver aften kl. 23:59 gemmes planen.\n"
        "**Gns.**: gennemsnitspris.\n"
        "Ved bilen med kravet:\n"
        "Dagens kørsel."
    )
    economy = format_analysis_help_text(
        "*Gns.: gennemsnitspris. Daglig: billigst frem til afgang. Laveste: billigste timer. "
        "Score: tæt på laveste. kr/km: al ladning inkl. offentlig divideret med kørte km. "
        "Sammenligningen findes kun i kendte perioder.*"
    )
    assert economy == (
        "**Gns.**: gennemsnitspris.\n"
        "**Daglig**: billigst frem til afgang.\n"
        "**Laveste**: billigste timer.\n"
        "**Score**: tæt på laveste.\n"
        "**kr/km**: al ladning inkl. offentlig divideret med kørte km.\n"
        "Sammenligningen findes kun i kendte perioder."
    )
    assert format_analysis_help_text("Ready; next point.") == "Ready;\nNext point."
    assert load_texts("da")["dashboard.economy_explain"].startswith("**Betalt**:")
    assert "**Sparet**: " in load_texts("da")["dashboard.economy_explain"]
    assert "***Solcelleproduktion til rådighed***\n" in load_texts("da")["entity_help.solar_charging"]
    # a bullet with a label becomes its own bold-italic line
    assert "***Batteriniveau og ladegrænse***\n" in format_analysis_help_text("* **Batteriniveau og ladegrænse**: de sidste 48 timer.")


@pytest.mark.parametrize("language", ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
def test_learned_distance_explanation_keeps_its_labels_in_every_language(language: str) -> None:
    """The semicolons of the text must not split a label or lower its case: each label is its own bold-italic line."""
    texts = load_texts(language, "GBP", "km")
    lines = format_analysis_help_text(texts["dashboard.learn_distance_explain"]).split("\n")
    for key in ("learn_distance_entered", "learn_distance_learned", "learn_distance_days"):
        label = texts[f"dashboard.{key}"].split(" (")[0]
        assert f"***{label}***" in lines, (language, label, lines)


@pytest.mark.parametrize("language", ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
def test_price_forecast_explanation_covers_the_correction(language: str) -> None:
    """The Read more of the price forecast names the Correction and Worst hour columns and the corrected series."""
    texts = load_texts(language, "GBP", "km")
    explain = texts["dashboard.price_forecast_explain"]
    for key in ("correction", "worst_hour"):
        assert texts[f"dashboard.{key}"] in explain, (language, key)
    assert texts["dashboard.price_forecast_corrected"] in explain, language
    assert "£/" in explain and "{valuta" not in explain, language  # the currency placeholder is filled in


@pytest.mark.parametrize(("language", "kroner", "euro"), [("da", "±0,50 kr/kWh", "±0,067 €/kWh"), ("en", "±0.50 kr/kWh", "±0.067 €/kWh")])
def test_the_correction_limit_in_the_help_texts_is_in_the_currency_of_the_prices(language: str, kroner: str, euro: str) -> None:
    """0.50 kroner, or the same limit in a currency worth 0.134 krone (the price scale), written like the language does."""
    assert kroner in load_texts(language, "DKK", "km")["dashboard.price_forecast_explain"]
    assert euro in load_texts(language, "EUR", "km", 0.5 * 0.134)["dashboard.price_forecast_explain"]
    assert euro in load_texts(language, "EUR", "km", 0.5 * 0.134)["entity_help.price_forecast"]
    for text in load_texts(language, "EUR", "km", 0.067).values():
        assert "{price_correction_max}" not in text


def _raw_texts(language: str) -> dict[str, str]:
    import json
    from pathlib import Path

    path = Path(const.__file__).parent.parent / "texts" / f"{language}.json"
    flat: dict[str, str] = {}

    def walk(node: dict, prefix: str = "") -> None:
        for key, value in node.items():
            if isinstance(value, dict):
                walk(value, f"{prefix}{key}.")
            else:
                flat[f"{prefix}{key}"] = value

    walk(json.loads(path.read_text(encoding="utf-8")))
    return flat


@pytest.mark.parametrize("language", ["da", "de", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
def test_texts_have_the_same_keys_and_placeholders_in_every_language(language: str) -> None:
    english, other = _raw_texts("en"), _raw_texts(language)
    assert set(other) == set(english), language
    def placeholders(text: str) -> set[str]:
        # {valuta...} and {distance...} are filled in from the unit settings, a language may write its own unit instead
        return {name for name in re.findall(r"\{([a-z_0-9]+)\}", text) if not name.startswith(("valuta", "distance"))}

    mismatched = {
        key: (sorted(placeholders(english[key])), sorted(placeholders(other[key])))
        for key in english
        if placeholders(english[key]) != placeholders(other[key])
    }
    assert not mismatched, (language, mismatched)


@pytest.mark.parametrize("language", ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
def test_economy_score_column_is_translated_and_explained(language: str) -> None:
    """The Score column of the economy table is a text of its own and the Read more names it with the same word."""
    source = template_text({})
    assert "| Score |" not in source and " · Score " not in source and "@@economy_score@@" in source
    texts = load_texts(language, "GBP", "km")
    assert f"**{texts['dashboard.economy_score']}**:" in texts["dashboard.economy_explain"], language


DEAD_KEYS = (
    "ui.set_charging_rule.hour_limit", "ui.set_charging_rule.day_limit", "ui.validation_procedure.entity_ids_missing",
    "ui.init.file_created_message", "ui.init.add_entities", "ui.init.yaml_file_created", "ui.init.restart_required",
    "ui.init.error_loading", "ui.init.renamed_to", "ui.init.config_renamed_keys", "ui.init.entities_renamed",
    "ui.init.deprecated_keys_title", "ui.init.deprecated_keys_in", "ui.init.remove_these_keys", "ui.init.config_updated",
    "ui.init.entities_package_updated", "ui.init.first_run_warning", "ui.init.loading_config",
    "ui.init.config_validation_failed", "ui.init.charger_not_configured",
    "ui.charging_history_combine_and_set.public_charing_total", "ui.ready_to_charge.cable_connected_ev_not_updated",
    "ui.is_charging.charger_control_restart_count", "ui.startup.almost_ready", "ui.startup.call_all_entities",
)


@pytest.mark.parametrize("language", ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
def test_dead_keys_are_not_reintroduced(language: str) -> None:
    """Keys of the PyScript configuration messages and the typo key of the public charging total are gone."""
    texts = load_texts(language)
    assert not [key for key in DEAD_KEYS if key in texts], language
    assert texts["ui.charging_history_combine_and_set.public_charging_total"], language


def test_entity_help_uses_current_number_states(hass: HomeAssistant) -> None:
    hass.states.async_set("number.cjp_tesla_min_daily_battery_level", "37.0")
    hass.states.async_set("number.cjp_tesla_typical_daily_distance", "62.5")
    coordinator = SimpleNamespace(
        hass=hass,
        object_prefix="cjp_tesla",
        data={"min_daily_battery_level": 30.0},
        settings={"typical_daily_distance": 50.0},
    )

    rendered = (
        "{min_daily_battery_level} % / {typical_daily_distance} km"
        .format_map(help_values(coordinator))
    )

    assert rendered == "37 % / 62.5 km"


async def test_entity_help_updates_when_number_state_changes(hass: HomeAssistant, loaded_entry) -> None:
    entity_id = "number.cjp_test_min_daily_battery_level"
    help_entity_id = "select.cjp_test_charging_method"

    for value in (41, 47):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
        )
        await hass.async_block_till_done()
        assert f"{value} %" in hass.states.get(help_entity_id).attributes["help"]


@pytest.mark.parametrize("template", sorted(path.name for path in TEMPLATE_DIR.glob("*.yaml")))
def test_every_read_more_body_is_markdown(template: str) -> None:
    """A blank line after </summary>: without it the body is part of the HTML block and its markdown is not rendered."""
    text = expand_includes((TEMPLATE_DIR / template).read_text(encoding="utf-8"))
    contents = [node["content"] for node in _cards(yaml.safe_load(text)) if isinstance(node.get("content"), str)]
    assert [content[:80] for content in contents if re.search(r"</summary>\n(?!\n)", content)] == []
