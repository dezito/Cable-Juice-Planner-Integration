"""The generated dashboard: entities mapped to the instance, missing cards removed, texts translated."""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
import yaml
from jinja2 import Environment
from homeassistant.components.lovelace.const import LOVELACE_DATA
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

from .conftest import (
    MOCK_OPTIONS,
    OBJECT_PREFIX,
    async_setup,
    async_unload_and_join,
    make_entry,
    set_source_states,
)
from .test_engine import OPTIONS


def _own(prefix: str) -> set[str]:
    own = const.object_prefix(prefix)
    ids = {f"switch.{own}_{key}" for key, info in const.SWITCH_SETTINGS.items() if info.get("requires") in (None, "ev")}
    ids |= {f"number.{own}_{key}" for key, info in const.NUMBER_SETTINGS.items() if info.get("requires") in (None, "ev", "public_charging")}
    ids |= {f"sensor.{own}_{key}" for key, info in const.SENSOR_DEFS.items() if info[3] in (None, "ev")}
    ids |= {f"time.{own}_{key}" for key in const.TIME_SETTINGS} | {f"datetime.{own}_{key}" for key in const.DATETIME_SETTINGS}
    ids |= {f"select.{own}_{key}" for key in const.SELECT_SETTINGS} | {f"button.{own}_{key}" for key in (*const.BUTTON_KEYS, *const.EV_BUTTON_KEYS)}
    return ids


def _cards(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _cards(value)
    elif isinstance(node, list):
        for item in node:
            yield from _cards(item)


def _block(view: dict, key: str, value: str) -> list[dict]:
    """The heading with this key (e.g. "heading" or "icon") and the cards under it, up to the next heading of its
    section: a section can hold several headings."""
    for section in view["sections"]:
        cards = section["cards"]
        starts = [index for index, card in enumerate(cards) if card.get("type") == "custom:cjp-heading-card"]
        for start, stop in zip(starts, [*starts[1:], len(cards)]):
            if cards[start].get(key) == value:
                return cards[start:stop]
    raise AssertionError(f"no heading with {key} {value}")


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


async def test_the_dashboard_setup_reads_the_integration_of_the_forecast_sensor(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """async_setup_dashboard looks the forecast sensor up in the entity registry (on the event loop) and hands its
    platform to the render in the executor."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.cable_juice_planner.management import dashboard_build

    er.async_get(hass).async_get_or_create("sensor", "forecast_solar", "plane_today", suggested_object_id="energy_production_today")
    seen: list[str | None] = []
    monkeypatch.setattr(dashboard_build, "render_dashboard", lambda *args, **kwargs: seen.append(args[6] if len(args) > 6 else kwargs.get("forecast_platform")) or "")
    monkeypatch.setattr(dashboard_build, "_write_if_changed", lambda path, content: False)
    hass.data[LOVELACE_DATA] = SimpleNamespace(dashboards={})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.energy_production_today"})
    entry.add_to_hass(hass)
    config = const.build_config(dict(entry.options))
    await dashboard_build.async_setup_dashboard(hass, entry, config, "test")
    assert seen == ["forecast_solar"]


async def test_the_dashboard_setup_builds_the_row_of_the_cars_charger_select(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """The select of the charger the car is on exists only for a car with several chargers and comes and goes without a new
    dashboard: its row is always built (the status card shows a row only while the entity has a state)."""
    from custom_components.cable_juice_planner.management import dashboard_build

    seen: list[set[str]] = []
    monkeypatch.setattr(dashboard_build, "render_dashboard", lambda config, prefix, entry_id, existing, *args: seen.append(set(existing)) or "")
    monkeypatch.setattr(dashboard_build, "_write_if_changed", lambda path, content: False)
    hass.data[LOVELACE_DATA] = SimpleNamespace(dashboards={})
    entry = make_entry()
    entry.add_to_hass(hass)
    await dashboard_build.async_setup_dashboard(hass, entry, const.build_config(dict(entry.options)), "test")
    assert "select.cjp_test_charger" in seen[0] and hass.states.get("select.cjp_test_charger") is None


def test_dashboard_for_a_car_without_solar() -> None:
    config = const.build_config({**OPTIONS, "language": "da"})
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.price"}
    text = render_dashboard(config, "tesla", "entry1", existing)
    assert "@@" not in text
    assert "cjp_tesla_charging_method" in text and "select.cjp_charging_method" not in text
    assert "fill_up" not in text, "the fill_up switch is gone and is not on the dashboard"
    assert "sensor.ev_battery_level" in text
    dashboard = yaml.safe_load(text)
    assert [view["title"] for view in dashboard["views"]] == ["Oversigt", "Indstillinger", "Analyse", "What-if"]
    headings = [card["heading"] for card in _cards(dashboard) if card.get("type") == "custom:cjp-heading-card"]
    # no solar, no virtual car: their sections are gone with their headings
    assert "Sol og husbatteri" not in headings and "Virtuel elbil" not in headings
    assert "Arbejdsplan" in headings and "Billig strøm" in headings
    # the overview markdown is shown as the integration writes it
    contents = [card.get("content") for card in _cards(dashboard) if card.get("type") in ("markdown", "custom:cjp-markdown-card")]
    assert "{{ state_attr('sensor.cjp_tesla_overview', 'overview') }}" in contents
    # the debug info badge depends on the owner's input_boolean, so it is removed without it
    assert "cable_juice_planner.debug_info" not in text
    with_debug = render_dashboard(config, "tesla", "entry1", existing | {"input_boolean.dezito_show_debug_button"})
    assert "config_entry_id: entry1" in with_debug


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


def _kinds(cards: list) -> list[str]:
    """The kinds of cards: the integration's own cards by their kind, and both markdown cards (built-in or the integration's) as markdown."""
    names = {"custom:cjp-heading-card": "heading", "custom:cjp-chart-card": "chart", "custom:cjp-markdown-card": "markdown", "markdown": "markdown"}
    return [names[card["type"]] for card in cards]


def test_dashboard_layout() -> None:
    config = const.build_config({**OPTIONS, "language": "da"})
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "binary_sensor.cjp_tesla_public_charging_session_done"}
    overview, settings, *_ = yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing))["views"]
    headings = lambda view: [card["heading"] for card in _cards(view) if card.get("type") == "custom:cjp-heading-card"]  # noqa: E731
    # the charging history takes the place the status card had below the trip's section: the status card is on top,
    # the overview follows the forced charging, and the history starts the next section
    contents = [card.get("content") for card in _cards(overview) if card.get("type") in ("markdown", "custom:cjp-markdown-card")]
    overview_index = contents.index("{{ state_attr('sensor.cjp_tesla_overview', 'overview') }}")
    assert contents[overview_index + 1] == "{{ state_attr('sensor.cjp_tesla_charging_history', 'history') }}"
    assert overview["sections"][1]["cards"][0]["type"] == "custom:cjp-status-card"
    # no rule twice in the settings: the modes with their own section are only there
    settings_ids = [row["entity"] for card in _cards(settings) if card.get("type") == "entities" for row in card["entities"] if "entity" in row]
    # manual and forced charging are only on the overview
    assert not {"switch.cjp_tesla_allow_manual_charging_now", "switch.cjp_tesla_forced_charging_daily_battery_level"} & set(settings_ids)
    assert settings_ids.count("switch.cjp_tesla_workplan_charging") == 1
    assert settings_ids.count("select.cjp_tesla_charging_method") == 1
    assert "switch.cjp_tesla_fill_up" not in settings_ids  # (the removed switch)
    # manual charging also on the overview, with a description
    overview_ids = [row["entity"] for card in _cards(overview) if card.get("type") == "entities" for row in card["entities"] if "entity" in row]
    assert {"switch.cjp_tesla_allow_manual_charging_now", "switch.cjp_tesla_allow_manual_charging_solar"} <= set(overview_ids)
    assert "Manuel ladning" in headings(overview)
    # status above the trip, manual charging below the trip, before the emoji description
    trip_section = next(section for section in overview["sections"] if "Manuel ladning" in headings(section))
    assert headings(trip_section)[:1] == ["Tur"]
    assert "emoji_description" in trip_section["cards"][-1].get("content", "")
    # the battery chart: the planned km per day, not the battery level history
    chart = next(card for card in _cards(overview) if card.get("type") == "custom:cjp-chart-card")
    assert [series.get("yaxis_id") for series in chart["series"]] == ["distance", "level", "charge"]
    for series in chart["series"]:
        generator = series["data_generator"]
        assert "const flow = entity.attributes.battery_forecast || [];" in generator
        assert "return flow.map(" in generator
    assert "sum + Number(d.km)" in chart["series"][0]["data_generator"]
    # public charging only while a session waits for its cost
    conditional = next(card for card in _cards(overview) if card.get("type") == "conditional" and "Offentlig ladning" in headings(card))
    assert conditional["conditions"] == [{"condition": "state", "entity": "binary_sensor.cjp_tesla_public_charging_session_done", "state": "on"}]
    # the queue: how many are waiting and which session the cost is for
    queue = next(card["content"] for card in _cards(conditional) if card.get("type") in ("markdown", "custom:cjp-markdown-card") and "public_charging_session'" in card.get("content", ""))
    assert "sessions | length > 1" in queue and "sessions[0].start_battery_level" in queue
    assert "@@" not in queue


def test_public_charging_only_with_a_location() -> None:
    """Without the car's location the public charging card goes, also while the old entities are still registered."""
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "binary_sensor.cjp_tesla_public_charging_session_done"}
    with_location = render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing)
    without = render_dashboard(const.build_config({**OPTIONS, "language": "da", "location_entity_id": ""}), "tesla", "entry1", existing)
    for entity_id in ("binary_sensor.cjp_tesla_public_charging_session_done", "number.cjp_tesla_public_charging_session_cost"):
        assert entity_id in with_location
        assert entity_id not in without
    overview = yaml.safe_load(without)["views"][0]
    assert "Offentlig ladning" not in [card.get("heading") for card in _cards(overview)]


def test_preheat_only_with_a_climate_entity() -> None:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "climate.tesla_climate"}
    without = render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing)
    assert "preheat" not in without
    with_climate = render_dashboard(const.build_config({**OPTIONS, "language": "da", "climate_entity_id": "climate.tesla_climate"}), "tesla", "entry1", existing)
    for entity_id in ("switch.cjp_tesla_trip_preheat", "switch.cjp_tesla_preheat_monday", "number.cjp_tesla_preheat_minutes_before"):
        assert entity_id in with_climate


def test_min_charge_limit_only_with_a_charge_limit_entity() -> None:
    """Without "Car charge limit" the min. charge limit is hidden; the max. recommended limit stays (the plan uses it)."""
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "number.ev_charge_limit"}
    with_limit = render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing)
    assert "number.cjp_tesla_min_charge_limit_battery_level" in with_limit
    without = render_dashboard(const.build_config({**OPTIONS, "language": "da", "charging_limit_entity_id": ""}), "tesla", "entry1", existing)
    assert "number.cjp_tesla_min_charge_limit_battery_level" not in without
    assert "entity: number.cjp_tesla_max_recommended_charge_limit_battery_level" in without
    # the section's read more still finds its help
    assert "state_attr('number.cjp_tesla_max_recommended_charge_limit_battery_level', 'help')" in without


def test_the_wanted_charge_limit_only_with_a_car_integration() -> None:
    """A virtual EV never gets a value for the wanted car limit: no card, and the battery history does not name it."""
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    with_car = render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing)
    assert "sensor.cjp_tesla_charging_limit" in with_car
    assert "Batteriniveau og ladegrænse" in with_car
    # also without "Car charge limit": the sensor has a value the user's automation can set in the car
    no_limit_entity = render_dashboard(const.build_config({**OPTIONS, "language": "da", "charging_limit_entity_id": ""}), "tesla", "entry1", existing)
    assert "sensor.cjp_tesla_charging_limit" in no_limit_entity
    virtual_config = const.build_config({**OPTIONS, "language": "da", "usable_battery_level_entity_id": "", "charging_limit_entity_id": ""})
    virtual = render_dashboard(virtual_config, "tesla", "entry1", existing | {"number.cjp_tesla_battery_level"})
    assert "sensor.cjp_tesla_charging_limit" not in virtual
    assert "Batteriniveau og ladegrænse" not in virtual
    assert "title: Batteriniveau\n" in virtual
    assert "number.cjp_tesla_battery_level" in virtual
    assert "@@" not in virtual


async def test_help_leaves_out_the_min_charge_limit_without_its_entity(hass: HomeAssistant) -> None:
    from custom_components.cable_juice_planner.entity import CJPEntity

    def help_text(charging_limit: str) -> str:
        config = const.build_config({**OPTIONS, "language": "da", "charging_limit_entity_id": charging_limit})
        coordinator = SimpleNamespace(
            hass=hass, object_prefix="cjp_tesla", data={}, settings={}, config=config,
            texts=load_texts("da"), entry=SimpleNamespace(entry_id="entry1"), prefix="tesla", car_name=None,
        )
        return CJPEntity(coordinator, "number", "min_daily_battery_level").help_attributes()["help"]

    assert "minimale ladegrænse" in help_text("number.ev_charge_limit")
    without = help_text("")
    assert "minimale ladegrænse" not in without and "maks. anbefalede ladegrænse" in without and "\n\n\n" not in without


def test_forced_charging_shown_when_relevant() -> None:
    """Only while the battery level is under the daily minimum."""
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    overview = yaml.safe_load(render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing))["views"][0]
    card = next(c for c in _cards(overview) if c.get("type") == "conditional" and "forced_charging_daily_battery_level" in yaml.dump(c["card"]))
    branches = card["conditions"][0]["conditions"]
    # the car's battery level; the virtual car's branch is removed with its entity (an empty "and" would always be true)
    assert len(branches) == 1
    assert [c["entity"] for c in branches[0]["conditions"]] == ["sensor.ev_battery_level"] * 2
    assert branches[0]["conditions"][0]["below"] == "number.cjp_tesla_min_daily_battery_level"


def test_simulated_battery_level_on_the_dashboard() -> None:
    """With the simulation the virtual battery level is the simulated one: next to the car's, in the history and its own settings section."""
    config = const.build_config({**OPTIONS, "language": "da", "simulate_battery_level_while_charging": True})
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "number.cjp_tesla_battery_level"}
    dashboard = yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing))
    overview, settings, *_ = dashboard["views"]
    status = next(card for card in _cards(overview) if card.get("type") == "custom:cjp-status-card" and any(row.get("entity") == "sensor.ev_battery_level" for row in card["entities"]))
    assert [row["entity"] for row in status["entities"]][:2] == ["sensor.ev_battery_level", "number.cjp_tesla_battery_level"]
    graph = next(card for card in _cards(dashboard) if card.get("type") == "custom:cjp-chart-card" and any(row.get("entity") == "sensor.ev_battery_level" for row in card.get("entities", [])))
    assert "number.cjp_tesla_battery_level" in [row["entity"] for row in graph["entities"]]
    # forced charging follows the level the plan uses
    forced = next(c for c in _cards(overview) if c.get("type") == "conditional" and "forced_charging_daily_battery_level" in yaml.dump(c["card"]))
    assert {c["entity"] for branch in forced["conditions"][0]["conditions"] for c in branch["conditions"]} == {"number.cjp_tesla_battery_level"}
    # the virtual car section is named after the simulation, with its read more (only the battery level is left in it)
    headings = [card["heading"] for card in _cards(settings) if card.get("type") == "custom:cjp-heading-card"]
    assert "Simuleret batteriniveau" in headings and "Virtuel elbil" not in headings
    contents = [card["content"] for card in _cards(settings) if card.get("type") in ("markdown", "custom:cjp-markdown-card")]
    assert any("state_attr('number.cjp_tesla_battery_level', 'help')" in content for content in contents)


def test_settings_read_more_includes_each_help_group() -> None:
    options = {
        **OPTIONS,
        "language": "da",
        "production_entity_id": "sensor.solar",
        "powerwall_battery_level_entity_id": "sensor.powerwall_battery",
    }
    existing = _own("tesla") | {
        "sensor.ev_battery_level",
        "sensor.charger_status",
        "sensor.solar",
        "sensor.powerwall_battery",
        "switch.cjp_tesla_solar_charging",
        "switch.cjp_tesla_powerwall_discharge_above_needed",
        "number.cjp_tesla_ev_charge_after_powerwall_battery_level",
    }
    settings = yaml.safe_load(render_dashboard(const.build_config(options), "tesla", "entry1", existing))["views"][1]
    contents = [card["content"] for card in _cards(settings) if card.get("type") in ("markdown", "custom:cjp-markdown-card")]
    cheap_help = next(content for content in contents if "limits_help" in content)
    solar_help = next(content for content in contents if "{{ solar_help }}" in content)
    powerwall_help = next(content for content in contents if "{{ powerwall_help }}" in content)

    assert "state_attr('switch.cjp_tesla_cheap_grid_charging', 'help')" in cheap_help
    assert "state_attr('sensor.cjp_tesla_charge_very_cheap_battery_level', 'help')" in cheap_help
    assert "{{ ns.limits_help }}" in cheap_help and "{{ ns.targets_help }}" in cheap_help
    learn_help = next(content for content in contents if "learn_help" in content)
    assert "state_attr('switch.cjp_tesla_learn_driving_distance', 'help')" in learn_help
    assert "ns.learn_help" in learn_help
    # solar and the home battery each have their own section and their own read more
    assert "state_attr('switch.cjp_tesla_solar_charging', 'help')" in solar_help
    assert "powerwall" not in solar_help
    assert "state_attr('number.cjp_tesla_ev_charge_after_powerwall_battery_level', 'help')" in powerwall_help
    assert "solar_charging" not in powerwall_help


def test_learning_and_forecast_settings_have_their_own_sections() -> None:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    switch = "switch.cjp_tesla_learn_driving_distance"

    for language in ("da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"):
        text = render_dashboard(const.build_config({**OPTIONS, "language": language}), "tesla", "entry1", existing)
        assert "@@" not in text, language
        settings = yaml.safe_load(text)["views"][1]
        sections = _sections_of(settings)
        workplan = next(ids for ids in sections.values() if "switch.cjp_tesla_workplan_charging" in ids)
        texts = load_texts(language, "GBP", "km")
        learning = sections[texts["dashboard.section_learning"]]
        forecasts = sections[texts["dashboard.section_forecast_settings"]]

        assert switch not in workplan and "switch.cjp_tesla_learn_departure_time" not in workplan, language
        assert learning == [
            switch, "switch.cjp_tesla_learn_departure_time", "switch.cjp_tesla_temperature_efficiency",
            "switch.cjp_tesla_learn_soc_charge_power",
        ], language
        assert forecasts == [
            "switch.cjp_tesla_auto_forecast_type", "select.cjp_tesla_forecast_type", "switch.cjp_tesla_price_forecast_correction",
        ], language
        assert "learned_distance" not in texts["entity_help.workplan"], language

        attributes = {
            ("switch.cjp_tesla_learn_driving_distance", "help"): "learn-help",
            ("switch.cjp_tesla_learn_departure_time", "help"): "departure-help",
            ("switch.cjp_tesla_temperature_efficiency", "help"): "temperature-help",
            ("switch.cjp_tesla_learn_soc_charge_power", "help"): "soc-help",
            ("switch.cjp_tesla_auto_forecast_type", "help"): "forecast-help",
            ("select.cjp_tesla_forecast_type", "description"): "forecast-type-description",
            ("switch.cjp_tesla_price_forecast_correction", "help"): "price-help",
        }
        # each read more has the help of exactly its own rows, in their order
        for key, expected in (
            ("section_learning", ["learn-help", "---", "departure-help", "---", "temperature-help", "---", "soc-help"]),
            ("section_forecast_settings", ["forecast-help", "forecast-type-description", "---", "price-help"]),
        ):
            block = _block(settings, "heading", texts[f"dashboard.{key}"])
            read_more = next(card["content"] for card in block if card.get("type") in ("markdown", "custom:cjp-markdown-card"))
            rendered_read_more = Environment().from_string(read_more).render(
                state_attr=lambda entity, attribute: attributes.get((entity, attribute))
            )
            words = rendered_read_more.split()
            assert [word for word in words if word in attributes.values() or word == "---"] == expected, (language, key)


def test_the_settings_page_is_compact_with_the_work_week_side_by_side() -> None:
    """Like the analysis: a full-width heading for each group, one section for each topic beneath it, the most important
    first. The work plan takes the full width at the top of its group, so no section stands beside the tall week and leaves
    a gap: its week is in four cards next to each other."""
    view = yaml.safe_load(template_text({}))
    settings = next(item for item in (view["views"] if isinstance(view, dict) else view) if item["path"] == "settings")
    assert settings["max_columns"] == 4
    assert "dense_section_placement" not in settings  # dense placement pulls a section into a gap above its group heading
    layout = [
        (part.get("column_span", 1), [card["heading"].strip("@") for card in part["cards"] if card["type"] == "custom:cjp-heading-card"])
        for part in settings["sections"]
    ]
    assert layout == [
        (4, ["group_settings_charging"]),
        (4, ["section_workplan"]), (1, ["section_charging_method"]), (1, ["section_quiet_hours"]), (1, ["section_preheat"]),
        (1, ["section_cheap"]),
        (1, ["section_solar"]), (1, ["section_powerwall"]), (1, ["section_full_charge"]),
        (4, ["group_settings_car"]),
        (1, ["section_battery_levels"]), (1, ["section_virtual_ev"]), (1, ["section_charging_loss"]), (1, ["section_learning"]),
        (1, ["section_forecast_settings"]),
        (4, ["group_settings_help"]),
        (1, ["section_chargers"]), (1, ["section_charger_test"]), (1, ["section_price_check"]), (1, ["section_solar_check"]), (1, ["section_problem"]),
    ]
    rows = {
        part["cards"][0]["heading"].strip("@").removeprefix("section_"):
            [row["entity"].split(".cjp_")[1] for card in part["cards"] if card["type"] == "entities" for row in card["entities"] if "entity" in row]
        for part in settings["sections"] if part["cards"][0].get("heading_style") != "title"
    }
    del rows["workplan"]  # checked card by card below
    assert rows == {
        "charging_method": ["charging_method", "offday_driving", "typical_daily_distance"],
        "quiet_hours": ["quiet_hours", "quiet_hours_start", "quiet_hours_end", "quiet_hours_charge_when_needed"],
        "chargers": ["chargers"],
        "preheat": ["preheat_minutes_before"],
        "cheap": [
            "cheap_grid_charging", "very_cheap_grid_charging_max_battery_level", "ultra_cheap_grid_charging_max_battery_level",
            "charge_very_cheap_battery_level", "charge_ultra_cheap_battery_level",
        ],
        "solar": ["solar_charging", "solar_phase_damping", "solar_start_stop_damping", "solar_over_production_current_hour"],
        "powerwall": ["ev_charge_after_powerwall_battery_level", "powerwall_discharge_above_needed"],
        "full_charge": ["full_charge_recommended", "last_full_charge"],
        "battery_levels": [
            "min_daily_battery_level", "min_trip_battery_level", "min_charge_limit_battery_level",
            "max_recommended_charge_limit_battery_level",
        ],
        "virtual_ev": ["battery_level", "completed_battery_level", "estimated_total_range"],
        "charging_loss": ["calculate_charging_loss", "use_measured_charging_loss"],
        "learning": ["learn_driving_distance", "learn_departure_time", "temperature_efficiency", "learn_soc_charge_power"],
        "forecast_settings": ["auto_forecast_type", "forecast_type", "price_forecast_correction"],
        "charger_test": ["charger_test_run", "charger_test"],
        "price_check": [],
        "solar_check": [],
        "problem": ["export_debug", "export_history", "export_company_car_report"],
    }
    workplan = next(part for part in settings["sections"] if part["cards"][0]["heading"] == "@@section_workplan@@")
    switch, *week = [card for card in workplan["cards"] if card["type"] == "entities"]
    assert [row["entity"] for row in switch["entities"]] == ["switch.cjp_workplan_charging"]
    assert switch["grid_options"] == {"columns": "full", "rows": "auto"}
    # 12 of the section's columns each: four, three, two or one beside each other as the screen narrows
    for card, days in zip(week, (("monday", "tuesday"), ("wednesday", "thursday"), ("friday", "saturday"), ("sunday",)), strict=True):
        assert card["grid_options"] == {"columns": 12, "rows": "auto"}
        assert [row["label"] for row in card["entities"] if row.get("type") == "section"] == [f"@@{day}@@" for day in days]
        assert [row["entity"] for row in card["entities"] if "entity" in row] == [
            entity
            for day in days
            for entity in (f"switch.cjp_workday_{day}", f"time.cjp_workday_departure_{day}", f"time.cjp_workday_homecoming_{day}",
                           f"number.cjp_workday_distance_needed_{day}", f"switch.cjp_preheat_{day}")
        ]


def _settings_sections(options: dict, existing: set[str]) -> dict[str, list[str]]:
    """Section heading -> entity ids of the Settings view."""
    return _sections_of(yaml.safe_load(render_dashboard(const.build_config(options), "tesla", "entry1", existing))["views"][1])


def _sections_of(settings: dict) -> dict[str, list[str]]:
    sections = {}
    for grid in (card for card in _cards(settings) if card.get("type") == "grid"):
        heading = None
        for card in grid["cards"]:
            if card.get("type") == "custom:cjp-heading-card":
                heading = card["heading"]
            elif card.get("type") == "entities":
                sections.setdefault(heading, []).extend(row if isinstance(row, str) else row["entity"] for row in card["entities"] if isinstance(row, str) or "entity" in row)
    return sections


def test_home_battery_settings_have_their_own_section() -> None:
    options = {
        **OPTIONS,
        "language": "en",
        "production_entity_id": "sensor.solar",
        "powerwall_battery_level_entity_id": "sensor.powerwall_battery",
    }
    existing = _own("tesla") | {
        "sensor.ev_battery_level", "sensor.charger_status", "sensor.solar", "sensor.powerwall_battery",
        "switch.cjp_tesla_solar_charging", "switch.cjp_tesla_solar_phase_damping", "switch.cjp_tesla_solar_start_stop_damping",
        "sensor.cjp_tesla_solar_over_production_current_hour",
        "switch.cjp_tesla_powerwall_discharge_above_needed",
        "number.cjp_tesla_ev_charge_after_powerwall_battery_level",
    }
    sections = _settings_sections(options, existing)
    assert sections["Solar"] == [
        "switch.cjp_tesla_solar_charging", "switch.cjp_tesla_solar_phase_damping", "switch.cjp_tesla_solar_start_stop_damping",
        "sensor.cjp_tesla_solar_over_production_current_hour",
    ]
    assert sections["Home battery"] == [
        "number.cjp_tesla_ev_charge_after_powerwall_battery_level",
        "switch.cjp_tesla_powerwall_discharge_above_needed",
    ]


def test_no_home_battery_section_without_a_home_battery() -> None:
    """Without a configured home battery its entities do not exist: neither the section nor its read more is left."""
    options = {**OPTIONS, "language": "en", "production_entity_id": "sensor.solar"}
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.solar", "switch.cjp_tesla_solar_charging"}
    settings = yaml.safe_load(render_dashboard(const.build_config(options), "tesla", "entry1", existing))["views"][1]
    sections = _settings_sections(options, existing)
    assert "Solar" in sections and "Home battery" not in sections
    assert "powerwall" not in yaml.safe_dump(settings)


@pytest.mark.parametrize(("climate", "car"), [("", True), ("climate.tesla_climate", True), ("", False)])
def test_settings_without_extras_leave_no_empty_section(climate: str, car: bool) -> None:
    """No solar, no home battery and no solar forecast: their sections go, and preheating only stays with a climate entity.
    No section is left without cards or with only its read more, and every group still has a section."""
    options = {**OPTIONS, "language": "en", "climate_entity_id": climate, "forecast_entity_id": ""}
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "climate.tesla_climate"}
    if not car:  # a virtual EV: the settings that need a car integration are not created
        options |= {"usable_battery_level_entity_id": "", "charging_limit_entity_id": ""}
        existing -= {f"switch.cjp_tesla_{key}" for key, info in const.SWITCH_SETTINGS.items() if info.get("requires") == "ev"}
        existing |= {f"number.cjp_tesla_{key}" for key, info in const.NUMBER_SETTINGS.items() if info.get("requires") == "no_ev"}
    existing -= {f"switch.cjp_tesla_{key}" for key in ("solar_charging", "solar_phase_damping", "solar_start_stop_damping")}
    existing -= {"sensor.cjp_tesla_solar_over_production_current_hour"}
    settings = yaml.safe_load(render_dashboard(const.build_config(options), "tesla", "entry1", existing))["views"][1]
    headings = []
    for section in settings["sections"]:
        cards = section["cards"]
        assert cards and cards[0]["type"] == "custom:cjp-heading-card", section
        headings.append(cards[0]["heading"])
        if section.get("column_span") != 4:
            assert any(card["type"] != "custom:cjp-heading-card" and "<details><summary>Read more" not in card.get("content", "") for card in cards), cards[0]
    assert ("Preheating" in headings) is bool(climate)
    assert ("Virtual EV" in headings) is not car
    assert {"Learning", "Charging loss", "Forecasts"} <= set(headings)
    assert not {"Solar", "Home battery", "Solar forecast check"} & set(headings)
    assert [h for h in headings if h in ("Charging rules", "Car, learning and forecasts", "Test, checks and help")] == [
        "Charging rules", "Car, learning and forecasts", "Test, checks and help",
    ]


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


def test_analysis_sections_include_controls_for_their_graphs() -> None:
    options = {**OPTIONS, "language": "da"}
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.eds"}
    dashboard = yaml.safe_load(render_dashboard(const.build_config(options), "tesla", "entry1", existing))

    def section_entities(title: str) -> set[str]:
        """The entities under this heading (not those of other headings in the same section)."""
        return {node["entity"] for node in _cards(_block(dashboard["views"][2], "heading", title)) if isinstance(node.get("entity"), str)}

    assert "switch.cjp_tesla_workplan_charging" not in section_entities("Klar til afgang")
    assert "switch.cjp_tesla_price_forecast_correction" in section_entities("Prisprognose")
    assert "select.cjp_tesla_forecast_type" in section_entities("Prognosens træfsikkerhed")
    assert "switch.cjp_tesla_auto_forecast_type" in section_entities("Prognosens træfsikkerhed")
    assert "switch.cjp_tesla_calculate_charging_loss" not in section_entities("Ladetab pr. effekt")
    assert "switch.cjp_tesla_use_measured_charging_loss" in section_entities("Ladetab pr. effekt")
    assert "button.cjp_tesla_recalculate_charging_loss" in section_entities("Ladetab pr. effekt")


def _price_charts(options: dict) -> list[str]:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.eds", "sensor.sl_price"}
    overview = yaml.safe_load(render_dashboard(const.build_config({**OPTIONS, "language": "da", **options}), "tesla", "entry1", existing))["views"][0]
    return [s["entity"] for c in _cards(overview) if c.get("type") == "custom:cjp-chart-card" for s in c["series"][:1] if s.get("yaxis_id") == "price"]


def test_one_price_chart_stromligning_preferred() -> None:
    assert _price_charts({"energidataservice_buy_entity_id": "sensor.eds"}) == ["sensor.eds"]
    both = _price_charts({"energidataservice_buy_entity_id": "sensor.eds", "stromligning_buy_current_price": "sensor.sl_price"})
    assert both == ["sensor.sl_price"]


def test_price_chart_tooltip_series_share_one_timeline() -> None:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.eds", "sensor.sl_price"}
    for options in (
        {"energidataservice_buy_entity_id": "sensor.eds"},
        {"stromligning_buy_current_price": "sensor.sl_price"},
    ):
        overview = yaml.safe_load(render_dashboard(const.build_config({**OPTIONS, "language": "en", **options}), "tesla", "entry1", existing))["views"][0]
        chart = next(card for card in _cards(overview) if card.get("type") == "custom:cjp-chart-card" and card.get("series", [{}])[0].get("yaxis_id") == "price")
        assert chart["apex_config"]["tooltip"]["enabledOnSeries"] == [0, 1, 2, 4]  # the one tooltip option the card reads
        assert not {"custom", "followCursor", "fixed", "shared", "intersect"} & set(chart["apex_config"]["tooltip"])
        for index in (0, 1, 2, 4):
            generator = chart["series"][index]["data_generator"]
            assert "const times = [...new Set(" in generator
            assert "return times.map(time =>" in generator
        buy, _sell, solar = chart["series"][:3]
        assert "const hourKey = value =>" in buy["data_generator"]
        assert "hourlyValues" in buy["data_generator"]
        assert "return times.map(time => [time, solarByHour.get(hourKey(time)) || 0]);" in solar["data_generator"]
        planned = chart["series"][4]
        assert "const times = [...new Set(" in planned["data_generator"]
        assert "return times.map(time =>" in planned["data_generator"]
        assert planned["curve"] == "stepline"
        assert "data.push([start, 0]" not in planned["data_generator"]


def test_no_chart_sets_a_tooltip_option_the_card_ignores() -> None:
    config = const.build_config({**OPTIONS, "language": "en"})
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.price"}
    content = yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing))
    # the charts with series (the history graphs have their own tooltip in the card)
    charts = [card for card in _cards(content) if card.get("type") == "custom:cjp-chart-card" and "series" in card]
    assert charts
    for chart in charts:
        # the card draws its own tooltip: ApexCharts' shared, intersect, follow-cursor and custom options are not read
        tooltip = (chart.get("apex_config") or {}).get("tooltip") or {}
        assert not {"shared", "intersect", "followCursor", "fixed", "custom"} & set(tooltip), chart


def test_price_forecast_chart_series_share_the_same_hours() -> None:
    config = const.build_config({**OPTIONS, "language": "en"})
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    content = yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing))
    chart = next(card for card in _cards(content) if card.get("graph_span") == "6d")
    assert len(chart["series"]) == 9
    for series in chart["series"]:
        generator = series["data_generator"]
        assert "const hours = ((entity.attributes.price_forecast || {}).hours || []);" in generator
        assert "return hours.map(h =>" in generator
        assert ".filter(" not in generator


def test_capacity_chart_series_share_the_same_months() -> None:
    config = const.build_config({**OPTIONS, "language": "en"})
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    content = yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing))
    chart = next(card for card in _cards(content) if card.get("graph_span") == "1095d")
    assert [series["name"] for series in chart["series"]] == ["> 7 kW", "4-7 kW", "2,5-4 kW", "< 2,5 kW"]
    for series in chart["series"]:
        generator = series["data_generator"]
        assert "const months = [...new Set(rows.map(m => m.month))].sort();" in generator
        assert "return months.map(month =>" in generator
        assert "values.has(month) ? values.get(month) : null" in generator


def test_charging_loss_section_on_analysis() -> None:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    text = render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing)
    assert "@@" not in text
    analysis = yaml.safe_load(text)["views"][2]
    assert "Ladetab pr. effekt" in [c["heading"] for c in _cards(analysis) if c.get("type") == "custom:cjp-heading-card"]
    charts = [c for c in _cards(analysis) if c.get("type") == "custom:cjp-chart-card" and c.get("graph_span") == "12h"]
    # the loss by charging power (measurements and model) and what it is made of (fixed use + percentage loss)
    assert len(charts) == 2 and all(s["entity"] == "sensor.cjp_tesla_charging_loss_model" for c in charts for s in c["series"])
    assert [c["header"]["title"] for c in charts] == ["Tab mod ladeeffekt", "Hvad tabet består af"]
    assert charts[1]["stacked"] is True and [s["name"] for s in charts[1]["series"]] == ["Procentvist tab", "Fast forbrug"]
    buttons = [row["entity"] for c in _cards(analysis) if c.get("type") == "entities" for row in c["entities"]]
    assert "button.cjp_tesla_recalculate_charging_loss" in buttons
    assert "switch.cjp_tesla_calculate_charging_loss" not in buttons
    analysis_help = "\n".join(
        card.get("content", "") for card in _cards(analysis) if card.get("type") in ("markdown", "custom:cjp-markdown-card")
    )
    assert "Brug målt ladetab" not in analysis_help
    # without a car integration there is no loss to measure: the section is gone. The charging curve is learned there too,
    # with its own explanation
    assert "button.cjp_tesla_reset_charging_curve" not in buttons  # with a car integration the entity does not exist
    no_ev_entities = (_own("tesla") | {"button.cjp_tesla_reset_charging_curve"}) - {
        "sensor.cjp_tesla_charging_loss_model",
        "button.cjp_tesla_recalculate_charging_loss",
        "switch.cjp_tesla_use_measured_charging_loss",
    }
    no_ev_config = const.build_config({**OPTIONS, "language": "da", "usable_battery_level_entity_id": ""})
    no_ev_text = render_dashboard(no_ev_config, "tesla", "entry1", no_ev_entities)
    no_ev = yaml.safe_load(no_ev_text)
    assert "Ladetab pr. effekt" not in [c.get("heading") for c in _cards(no_ev["views"][2])]
    assert "Ladeeffekt efter batteriniveau" in [c.get("heading") for c in _cards(no_ev["views"][2])]
    assert "switch.cjp_tesla_learn_soc_charge_power" in no_ev_text
    assert "Uden en bilintegration lærer CJP" in no_ev_text and "↘️" in no_ev_text
    assert "button.cjp_tesla_reset_charging_curve" in [
        row["entity"] for c in _cards(no_ev["views"][2]) if c.get("type") == "entities" for row in c["entities"]
    ]
    assert "Knappen Nulstil ladekurven" in no_ev_text  # the "Read more" covers the button
    assert "stabile timetal" not in no_ev_text
    assert "Uden en bilintegration lærer CJP" not in text


def test_what_if_scenarios_that_need_drives_are_left_out_without_a_car() -> None:
    """A virtual EV records no drives, so the scenarios that replay them could only answer "no drive recorded"."""
    texts = load_texts("en")
    needing_drives = [texts[f"dashboard.what_if_{key}_title"] for key in ("a", "b", "ns")]
    kept = [texts["dashboard.what_if_d_title"], texts["dashboard.economy_subscription_title"]]
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}

    def render(**options) -> dict:
        config = const.build_config({**OPTIONS, "language": "en", **options})
        return yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing))

    def what_if(dashboard: dict) -> dict:
        return next(view for view in dashboard["views"] if view.get("path") == "what-if")

    with_car = what_if(render())
    headings = [card.get("heading") for card in _cards(with_car) if card.get("type") == "custom:cjp-heading-card"]
    assert all(heading in headings for heading in [*needing_drives, *kept])

    virtual = what_if(render(usable_battery_level_entity_id=""))
    headings = [card.get("heading") for card in _cards(virtual) if card.get("type") == "custom:cjp-heading-card"]
    assert not any(heading in headings for heading in needing_drives)
    assert all(heading in headings for heading in kept)
    dumped = yaml.safe_dump(virtual)
    for entity in ("what_if", "what_if_settings", "what_if_no_solar"):
        assert not re.search(rf"sensor\.cjp_tesla_{entity}(?!\w)", dumped), entity
    assert re.search(r"sensor\.cjp_tesla_what_if_solar(?!\w)", dumped)


def test_soc_power_section_on_analysis() -> None:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    text = render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing)
    analysis = yaml.safe_load(text)["views"][2]
    explanation, switch, table, chart = _block(analysis, "heading", "Ladeeffekt efter batteriniveau")[1:]

    assert any(e["entity"] == "switch.cjp_learn_soc_charge_power" or e["entity"].endswith("learn_soc_charge_power") for e in switch["entities"])

    assert "Grafen og tabellen" in explanation["content"]
    assert "styrer ikke laderen" in explanation["content"]
    assert "row.sample_sessions" in table["content"]
    assert "row.sessions" in table["content"]
    assert "row.cap_kw" in table["content"]
    assert [series["name"] for series in chart["series"]] == ["1 fase", "3 faser", "1 fase, målt", "3 faser, målt"]
    assert "Status: " in table["content"] and "row.observed_kw" in table["content"]
    assert chart["apex_config"]["markers"]["size"] > 0  # a single learned level is a point, not a line
    assert " %'" in chart["apex_config"]["xaxis"]["labels"]["formatter"]
    assert " %'" in chart["apex_config"]["tooltip"]["x"]["formatter"]


def test_economy_section_on_analysis() -> None:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    text = render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing)
    assert "@@" not in text
    analysis = yaml.safe_load(text)["views"][2]
    headings = [c["heading"] for c in _cards(analysis) if c.get("type") == "custom:cjp-heading-card"]
    assert headings[:2] == ["Resultater og plan", "Økonomi"]  # (the group heading first)
    charts = [c for c in _cards(analysis) if c.get("type") == "custom:cjp-chart-card" and "series" in c and c["series"][0]["entity"] == "sensor.cjp_tesla_economy"]
    assert len(charts) == 2
    # the simulated subscription comparison lives on the What-if view, not under Economy
    analysis_text = yaml.safe_dump(analysis, allow_unicode=True)
    assert "subscription_monthly_price" not in analysis_text and "subscription_total" not in analysis_text
    assert "abonnementet ville have været billigere" not in analysis_text


def test_what_if_view_holds_the_subscription_comparison() -> None:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    text = render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing)
    assert "@@" not in text
    view = yaml.safe_load(text)["views"][3]
    assert view["path"] == "what-if" and view["title"] == "What-if" and view["icon"] == "mdi:flask-outline"
    headings = [c["heading"] for c in _cards(view) if c.get("type") == "custom:cjp-heading-card"]
    assert headings == ["CJP mod Smart og Lad altid", "Reserve og maksimalt niveau", "Uden sol: planlagt fra nettet", "Bilens solenergi erstattet af nettet", "Fast månedlig ladepris"]
    entities = [row["entity"] for c in _cards(view) if c.get("type") == "entities" for row in c["entities"]]
    assert entities == [
        "number.cjp_tesla_what_if_days", "number.cjp_tesla_what_if_max_recommended_battery_level",
        "number.cjp_tesla_what_if_start_battery_level", "select.cjp_tesla_what_if_day_selection",
        *(f"switch.cjp_tesla_what_if_day_{day}" for day in const.WEEKDAYS),
        "button.cjp_tesla_run_what_if",
        "number.cjp_tesla_what_if_days", "number.cjp_tesla_what_if_start_battery_level",
        "number.cjp_tesla_what_if_min_daily_battery_level", "number.cjp_tesla_what_if_max_recommended_battery_level",
        "button.cjp_tesla_run_what_if_settings",
        "number.cjp_tesla_what_if_days", "number.cjp_tesla_what_if_start_battery_level", "button.cjp_tesla_run_what_if_no_solar",
        "number.cjp_tesla_subscription_monthly_price",
    ]
    markdown = "\n".join(c.get("content", "") for c in _cards(view) if c.get("type") in ("markdown", "custom:cjp-markdown-card"))
    # Read more covers the simulated nature, the price field, completed months and the recorded-history limit
    assert "ændrer aldrig den aktuelle plan" in markdown
    assert "0 slår det fra" in markdown and "0 slår sammenligningen fra" in markdown
    assert "Kun afsluttede måneder sammenlignes" in markdown
    assert "manglende historik kan gøre månedsomkostningen for lav" in markdown
    assert "indtast ikke hele prisen på flere biler" in markdown
    # the table
    assert "Fast månedlig ladepris" in markdown
    assert "En positiv forskel betyder, at abonnementet ville have været billigere." in markdown
    assert "Kun sessioner registreret i CJP indgår" in markdown
    assert "subscription_total" in markdown and "subscription_saving" in markdown
    assert "Indtast en fast månedlig ladepris ovenfor" in markdown


def test_what_if_subscription_template_branches() -> None:
    """Run the What-if table template for: off, on without months, current month only, completed months."""
    import re
    from types import SimpleNamespace

    from jinja2 import Environment

    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    view = yaml.safe_load(render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing))["views"][3]
    template = next(c["content"] for c in _cards(view) if c.get("type") in ("markdown", "custom:cjp-markdown-card") and "subscription_total" in c.get("content", ""))
    sensor = re.search(r"states\.sensor\.(\w+)\.attributes", template).group(1)

    def render(attributes: dict) -> str:
        states = SimpleNamespace(sensor=SimpleNamespace(**{sensor: SimpleNamespace(attributes=attributes)}))
        return Environment().from_string(template).render(states=states)

    off = {"subscription_total": {"enabled": False}, "months": []}
    assert "Indtast en fast månedlig ladepris ovenfor" in render(off)
    assert "Indtast en fast månedlig ladepris ovenfor" in render({})  # attributes missing
    on_empty = render({"subscription_total": {"enabled": True, "comparable_months": 0}, "months": []})
    assert "ingen registrerede ladeforløb" in on_empty and "Indtast en fast" not in on_empty

    current_only = render({
        "subscription_total": {"enabled": True, "comparable_months": 0},
        "months": [{"month": "2026-11", "cost": 12.4, "subscription_status": "current"}],
    })
    assert "Indeværende måned er ikke afsluttet" in current_only and "Sammenlignelige måneder" not in current_only

    full = render({
        "subscription_total": {"enabled": True, "comparable_months": 1, "recorded_cost": 150.0, "price": 100.0, "saving": 50.0},
        "months": [
            {"month": "2026-11", "cost": 12.4, "subscription_status": "current"},
            {"month": "2026-10", "cost": 150.0, "subscription_status": "recorded", "subscription_recorded_cost": 150.0, "subscription_price": 100.0, "subscription_saving": 50.0},
            {"month": "2026-09", "cost": None, "subscription_status": "incomplete"},
        ],
    })
    assert re.search(r"\| \*\*2026-10\*\* \| 150\.00 kr \| 100\.00 kr \| 50\.00 kr \|", full)  # money has two decimals
    assert "Ufuldstændig ladehistorik" in full
    assert "Sammenlignelige måneder (1):" in full


def test_analysis_sections() -> None:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    text = render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing)
    assert "@@" not in text
    headings = [c["heading"] for c in _cards(yaml.safe_load(text)["views"][2]) if c.get("type") == "custom:cjp-heading-card"]
    for heading in ("Ladeeffekt efter batteriniveau", "Kørsel og temperatur", "Klar til afgang", "Lært kørselsafstand", "Planlagt mod faktisk ladet", "Batterikapacitet"):
        assert heading in headings


def test_learned_distance_section_shows_weekday_names() -> None:
    """Entered against learned distance per weekday name (not dates), plus the typical daily distance."""
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    analysis = yaml.safe_load(render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing))["views"][2]
    cards = _block(analysis, "heading", "Lært kørselsafstand")
    table = cards[2]["content"]
    for day in ("Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag", "Typisk daglig afstand"):
        assert day in table
    assert "number.cjp_tesla_workday_distance_needed_" in table and "number.cjp_tesla_typical_daily_distance" in table
    assert "switch.cjp_tesla_learn_driving_distance" in table and "'learned_distance'" in table
    assert "Indtastet (km)" in table and "Lært (km)" in table
    assert "**Dage**: antal målte dage" in cards[1]["content"]


def test_analysis_sections_without_a_car() -> None:
    """The price and house consumption forecasts and the plan need no car; the drives and departures do."""
    no_ev_entities = {f"sensor.cjp_tesla_{key}" for key, info in const.SENSOR_DEFS.items() if info[3] == "ev"}
    existing = (_own("tesla") - no_ev_entities) | {"sensor.charger_status", "sensor.eds"}
    config = const.build_config({**OPTIONS, "language": "da", "usable_battery_level_entity_id": "", "energidataservice_buy_entity_id": "sensor.eds"})
    analysis = yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing))["views"][2]
    headings = [c["heading"] for c in _cards(analysis) if c.get("type") == "custom:cjp-heading-card"]
    # also the headings that share a section with one that needs the car stay
    for heading in ("Prisprognose", "Prognosens træfsikkerhed", "Planlagt mod faktisk ladet", "Lært afgang og hjemkomst", "Ladeeffekt efter batteriniveau"):
        assert heading in headings
    for heading in ("Kørsel og temperatur", "Klar til afgang", "Lært kørselsafstand", "Batterikapacitet", "Ladetab pr. effekt"):
        assert heading not in headings
    # and their cards stay with them, without the cards of the removed heading
    planned = _block(analysis, "heading", "Planlagt mod faktisk ladet")
    assert _kinds(planned) == ["heading", "markdown", "markdown", "chart"]
    assert _kinds(_block(analysis, "heading", "Lært afgang og hjemkomst")) == ["heading", "markdown", "markdown"]
    dumped = yaml.safe_dump(analysis, allow_unicode=True)
    assert "a.departures" not in dumped and "learned_distance" not in dumped and "capacity_months" not in dumped
    contents = [c.get("content", "") for c in _cards(analysis) if c.get("type") in ("markdown", "custom:cjp-markdown-card")]
    assert any("attributes.forecast or {}" in content and "Husets forbrug pr. time i kWh" in content for content in contents)


def _analysis_groups(dashboard: dict) -> list[tuple[str, list[str]]]:
    """The analysis view as (group heading, [section headings]); the History has its own heading and closes the last group."""
    view = next(view for view in dashboard["views"] if view["path"] == "analysis")
    assert "dense_section_placement" not in view  # dense placement could pull a section above its group heading
    groups: list[tuple[str, list[str]]] = []
    for section in view["sections"]:
        cards = section.get("cards") or []
        headings = [card for card in cards if card.get("type") == "custom:cjp-heading-card"]
        if len(cards) == 1 and headings and headings[0].get("heading_style") == "title":
            assert section["column_span"] == 4
            groups.append((headings[0]["heading"], []))
        elif not headings:  # the History: its heading and Read more are dropped as empty (as before), the graphs stay
            if groups[-1][0] != "Historik":
                groups.append(("Historik", []))
        else:
            groups[-1][1].extend(card["heading"] for card in headings)  # a section can hold several
    return groups


def test_the_analysis_sections_are_grouped_under_full_width_headings() -> None:
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    dashboard = yaml.safe_load(render_dashboard(const.build_config({**OPTIONS, "language": "da"}), "tesla", "entry1", existing))
    assert [view["path"] for view in dashboard["views"]] == ["overview", "settings", "analysis", "what-if"]
    assert [group for group in _analysis_groups(dashboard) if group[0] != "Historik"] == [
        ("Resultater og plan", ["Økonomi", "Planlagt mod faktisk ladet", "Klar til afgang"]),
        ("Kørsel og læring", ["Kørsel og temperatur", "Lært kørselsafstand", "Lært afgang og hjemkomst"]),
        ("Prognoser", ["Prisprognose", "Prognosens træfsikkerhed"]),
        ("Bilens batteri", ["Ladetab pr. effekt", "Ladeeffekt efter batteriniveau", "Batterikapacitet"]),
    ]


def test_the_analysis_page_has_the_layout_for_a_pc_screen() -> None:
    """The layout the user made: related headings share a section; the history graphs are two columns side by side."""
    view = yaml.safe_load(template_text({}))
    analysis = next(item for item in (view["views"] if isinstance(view, dict) else view) if item["path"] == "analysis")
    layout = [
        (part.get("column_span", 1), [
            (card["heading"] if card["type"] == "custom:cjp-heading-card" else card["title"]).strip("@").removeprefix("section_")
            for card in part["cards"] if card["type"] == "custom:cjp-heading-card" or (card["type"] == "custom:cjp-chart-card" and "entities" in card)
        ])
        for part in analysis["sections"]
    ]
    assert layout == [
        (4, ["group_results_plan"]),
        (2, ["economy"]),
        (2, ["planned", "departures"]),
        (4, ["group_driving"]),
        (2, ["drive_temperature"]),
        (2, ["learn_distance", "learn_departure"]),
        (4, ["group_forecasts"]),
        (2, ["price_forecast"]),
        (2, ["forecast"]),
        (4, ["group_car_battery"]),
        (2, ["loss"]),
        (2, ["soc_power", "capacity"]),
        (2, ["history_efficiency"]),
        (2, ["history_battery", "history_solar"]),
    ]


def test_the_car_battery_group_keeps_only_the_charging_curve_without_a_car() -> None:
    """A group heading never stands alone: without a car integration only the charging curve is left in the battery group."""
    no_ev_entities = {f"sensor.cjp_tesla_{key}" for key, info in const.SENSOR_DEFS.items() if info[3] == "ev"} | {
        "sensor.cjp_tesla_charging_loss_model",
        "button.cjp_tesla_recalculate_charging_loss",
        "switch.cjp_tesla_use_measured_charging_loss",
    }
    config = const.build_config({**OPTIONS, "language": "da", "usable_battery_level_entity_id": "", "energidataservice_buy_entity_id": "sensor.eds"})
    for existing in (
        (_own("tesla") - no_ev_entities) | {"sensor.charger_status", "sensor.eds"},
        # the car integration was removed afterwards: its entities can stay registered
        _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.eds"},
    ):
        groups = _analysis_groups(yaml.safe_load(render_dashboard(config, "tesla", "entry1", existing)))
        # in both cases only the car's headings go, not those that share a section with them
        assert [group for group in groups if group[0] != "Historik"] == [
            ("Resultater og plan", ["Økonomi", "Planlagt mod faktisk ladet"]),
            ("Kørsel og læring", ["Lært afgang og hjemkomst"]),
            ("Prognoser", ["Prisprognose", "Prognosens træfsikkerhed"]),
            ("Bilens batteri", ["Ladeeffekt efter batteriniveau"]),
        ]


async def test_sidebar_dashboard_can_be_edited_and_reset(hass: HomeAssistant, hass_ws_client, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "dashboard": True})
    await async_setup(hass, entry)
    client = await hass_ws_client(hass)

    async def command(message: dict) -> dict:
        await client.send_json_auto_id({"url_path": "cjp-test", **message})
        response = await client.receive_json()
        assert response["success"], response
        return response["result"]

    generated = await command({"type": "lovelace/config"})
    assert generated["views"]
    # storage mode: the frontend offers the edit UI and the raw configuration editor
    panel = hass.data["frontend_panels"]["cjp-test"]
    assert panel.config == {"mode": "storage"}

    await command({"type": "lovelace/config/save", "config": {"views": [{"title": "Mine"}]}})
    assert await command({"type": "lovelace/config"}) == {"views": [{"title": "Mine"}]}

    # the edits survive a reload, the generated dashboard is not shown over them
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await command({"type": "lovelace/config"}) == {"views": [{"title": "Mine"}]}

    await hass.services.async_call("button", "press", {"entity_id": f"button.{OBJECT_PREFIX}_reset_dashboard"}, blocking=True)
    assert await command({"type": "lovelace/config"}) == generated
    await async_unload_and_join(hass, entry)


async def test_sidebar_icon_follows_the_dashboard_icon_option(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "dashboard": True})
    await async_setup(hass, entry)
    # no choice yet: the default icon
    assert hass.data["frontend_panels"]["cjp-test"].sidebar_icon == "mdi:ev-station"

    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard_icon": "mdi:car-electric"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data["frontend_panels"]["cjp-test"].sidebar_icon == "mdi:car-electric"
    assert hass.data[LOVELACE_DATA].dashboards["cjp-test"].config["icon"] == "mdi:car-electric"

    # a stored value that is not an icon name falls back to the default instead of breaking the sidebar
    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard_icon": "not an icon"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data["frontend_panels"]["cjp-test"].sidebar_icon == "mdi:ev-station"
    await async_unload_and_join(hass, entry)


def _group(title: str) -> dict:
    return {"type": "grid", "column_span": 4, "cards": [{"type": "custom:cjp-heading-card", "heading": title, "heading_style": "title"}]}


def _section(title: str, icon: str = "mdi:x") -> dict:
    return {"type": "grid", "column_span": 2, "cards": [{"type": "custom:cjp-heading-card", "heading": title, "icon": icon}, {"type": "markdown", "content": "x"}]}


def test_a_group_heading_never_stands_alone() -> None:
    """Without a section below it (before the next group or the History) the group heading goes; other views are left alone."""
    from custom_components.cable_juice_planner.management.dashboard_build import _drop_empty_groups

    history = _section("History", "mdi:chart-line")
    graphs = {"type": "grid", "cards": [{"type": "custom:cjp-chart-card", "entities": []}]}  # (a History whose heading was dropped as empty)
    sections = [_group("A"), _section("a1"), _group("B"), _group("C"), _section("c1"), _group("D"), history, _group("E")]
    kept = _drop_empty_groups({"views": [{"path": "analysis", "sections": sections}]})["views"][0]["sections"]
    assert [s["cards"][0]["heading"] for s in kept] == ["A", "a1", "C", "c1", "History"]
    kept = _drop_empty_groups({"path": "analysis", "sections": [_group("A"), _section("a1"), _group("B"), graphs]})["sections"]
    assert [s["cards"][0].get("heading") for s in kept] == ["A", "a1", None]
    # the settings: also a group left without sections goes; there is no History, so a section without a heading stays
    settings = {"path": "settings", "sections": [_group("A"), _section("a1"), _group("B"), _group("C"), graphs, _group("D")]}
    kept = _drop_empty_groups(settings)["sections"]
    assert [s["cards"][0].get("heading") for s in kept] == ["A", "a1", "C", None]
    other = {"path": "what-if", "sections": [_group("A"), _group("B")]}
    assert _drop_empty_groups(other) == other


@pytest.mark.parametrize("template", sorted(path.name for path in TEMPLATE_DIR.glob("*.yaml")))
def test_every_read_more_body_is_markdown(template: str) -> None:
    """A blank line after </summary>: without it the body is part of the HTML block and its markdown is not rendered."""
    text = expand_includes((TEMPLATE_DIR / template).read_text(encoding="utf-8"))
    contents = [node["content"] for node in _cards(yaml.safe_load(text)) if isinstance(node.get("content"), str)]
    assert [content[:80] for content in contents if re.search(r"</summary>\n(?!\n)", content)] == []


def _weekday_forecast() -> dict:
    """A published consumption forecast: the last 7 and 30 days, and the 7 weekdays with Wednesday not recorded."""
    def errors(ema: float) -> dict:
        return {"days": 8, "hours": 192, "actual": 0.5, **{
            kind: {"mae": mae, "bias": 0.01, "relative": 0.1, "forecast": 0.5}
            for kind, mae in (("ema", ema), ("trend", 0.2), ("average", 0.3))
        }}
    weekdays = [{"weekday": 2, "days": 0} if day == 2 else {"weekday": day, **errors(0.1), "best": "ema"} for day in range(7)]
    return {"selected": "ema", "best": "ema", "manual": "ema", "auto": False, "auto_waiting": False, "auto_min_days": 7,
            "last_7": errors(0.1), "last_30": errors(0.1), "weekday_days": 56, "weekdays": weekdays}


def _weekday_rows(out: str) -> list[str]:
    """The 7 rows of the weekday table: after the intro that names its 56 days."""
    lines = out.splitlines()
    intro = next(number for number, line in enumerate(lines) if " 56 " in line)
    start = next(number for number in range(intro, len(lines)) if lines[number].startswith("|:---|"))
    return lines[start + 1:start + 8]


async def test_forecast_accuracy_by_weekday_renders_in_every_language(hass: HomeAssistant) -> None:
    """The weekday table under the house consumption renders in every language, Monday first, a weekday without a
    measurement as dashes; it is shown also when the last 30 days have no measurement."""
    from homeassistant.helpers.template import Template  # noqa: PLC0415

    from custom_components.cable_juice_planner.utils.formatting import load_texts  # noqa: PLC0415

    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    for language in ("da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"):
        text = render_dashboard(const.build_config({**OPTIONS, "language": language}), "tesla", "entry1", existing)
        content = next(card["content"] for card in _cards(yaml.safe_load(text)) if "c.weekdays" in str(card.get("content", "")))
        sensor = re.search(r"states\.(sensor\.\w+)\.attributes\.forecast", content).group(1)
        texts = {key.removeprefix("dashboard."): value for key, value in load_texts(language).items() if key.startswith("dashboard.")}
        forecast = {"selected": "ema", "auto": False, "auto_min_days": 7, "auto_min_drives": 10, "drives": {"all": None}}
        hass.states.async_set(sensor, "0", {"forecast": {**forecast, "consumption": _weekday_forecast()}})
        out = Template(content, hass).async_render(parse_result=False)
        assert "@@" not in out, language
        rows = _weekday_rows(out)
        assert [row.split(" | ")[0] for row in rows] == ["| " + texts[day] for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")], language
        assert rows[0] == f"| {texts['monday']} | 8 | 0.5 | ⭐ 0.1 | 0.2 | 0.3 |", language
        assert rows[2] == f"| {texts['wednesday']} | 0 | – | – | – | – |", language
        consumption = {**_weekday_forecast(), "last_7": None, "last_30": None}
        hass.states.async_set(sensor, "0", {"forecast": {**forecast, "consumption": consumption}})
        out = Template(content, hass).async_render(parse_result=False)
        assert len(_weekday_rows(out)) == 7 and texts["forecast_consumption_intro"] not in out, language
        # nothing measured at all (every weekday 0 days, no drives): the info line, no empty weekday table
        consumption = {**consumption, "weekdays": [{"weekday": day, "days": 0} for day in range(7)]}
        hass.states.async_set(sensor, "0", {"forecast": {**forecast, "consumption": consumption}})
        out = Template(content, hass).async_render(parse_result=False)
        assert texts["forecast_no_data"].split("{")[0] in out and texts["weekday"] not in out, language


def _replay_forecast() -> dict:
    """A stored replay (engine/analysis/backtest.py): EMA has a skill against yesterday, trend a negative one, average none."""
    def measures(mae: float, skill: float | None) -> dict:
        return {"mae": mae, "rmse": mae * 2, "bias": -0.01, "skill_yesterday": skill, "skill_last_week": None}
    return {"date": "2026-12-18", "n": 40, "days": 12, "min_history": 7,
            "kinds": {"ema": measures(0.007, 0.25), "trend": measures(0.009, -0.1), "average": measures(0.008, None)},
            "baselines": {"yesterday": {"mae": 0.01, "rmse": 0.02, "bias": 0.0}, "last_week": {"mae": 0.011, "rmse": 0.022, "bias": 0.0}}}


async def test_the_replay_table_renders_in_every_language_with_dashes_and_no_gaps(hass: HomeAssistant) -> None:
    """The replay table under the house consumption: MAE, RMSE, the skills and the two naive rows as one table (no blank line
    inside it), a missing figure as a dash; absent without a stored replay."""
    from homeassistant.helpers.template import Template  # noqa: PLC0415

    from custom_components.cable_juice_planner.utils.formatting import load_texts  # noqa: PLC0415

    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    for language in ("da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"):
        text = render_dashboard(const.build_config({**OPTIONS, "language": language}), "tesla", "entry1", existing)
        content = next(card["content"] for card in _cards(yaml.safe_load(text)) if "c.backtest" in str(card.get("content", "")))
        sensor = re.search(r"states\.(sensor\.\w+)\.attributes\.forecast", content).group(1)
        texts = {key.removeprefix("dashboard."): value for key, value in load_texts(language).items() if key.startswith("dashboard.")}
        forecast = {"selected": "ema", "auto": False, "auto_min_days": 7, "auto_min_drives": 10, "drives": {"all": None}}
        hass.states.async_set(sensor, "0", {"forecast": {**forecast, "consumption": {**_weekday_forecast(), "backtest": _replay_forecast()}}})
        out = Template(content, hass).async_render(parse_result=False)
        assert "@@" not in out and "{{" not in out, language
        lines = out.splitlines()
        head = next(number for number, line in enumerate(lines) if texts["forecast_backtest_intro"] in line)
        assert lines[head] == f"**{texts['forecast_backtest_intro']}** (12 {texts['days']}, 40 {texts['hours']})", language
        start = next(number for number in range(head, len(lines)) if lines[number].startswith("|:---|"))
        rows = lines[start + 1:start + 6]
        assert all(row.startswith("| ") for row in rows), language  # contiguous: no blank line between the five rows
        assert rows[0] == "| EMA | 0.007 | 0.014 | 0.25 | – |", language
        assert rows[1] == "| Trend | 0.009 | 0.018 | -0.1 | – |", language
        assert rows[2] == f"| {texts['forecast_average']} | 0.008 | 0.016 | – | – |", language
        assert rows[3] == f"| {texts['forecast_naive_yesterday']} | 0.01 | 0.02 | – | – |", language
        assert rows[4] == f"| {texts['forecast_naive_week']} | 0.011 | 0.022 | – | – |", language
        assert texts["forecast_backtest_note"] in out, language
        consumption = {**_weekday_forecast(), "backtest": None}
        hass.states.async_set(sensor, "0", {"forecast": {**forecast, "consumption": consumption}})
        out = Template(content, hass).async_render(parse_result=False)
        assert texts["forecast_backtest_intro"] not in out and texts["forecast_naive_week"] not in out, language

async def test_the_replay_card_shows_on_its_own_and_not_at_zero_hours(hass: HomeAssistant) -> None:
    """The replay alone (no running figures, the first day after a backfill) shows its table; with zero hours it is hidden, and with the
    running figures present it is hidden at zero hours too (the no-data line only when nothing at all is shown)."""
    from homeassistant.helpers.template import Template  # noqa: PLC0415

    from custom_components.cable_juice_planner.utils.formatting import load_texts  # noqa: PLC0415

    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    text = render_dashboard(const.build_config({**OPTIONS, "language": "en"}), "tesla", "entry1", existing)
    content = next(card["content"] for card in _cards(yaml.safe_load(text)) if "c.backtest" in str(card.get("content", "")))
    sensor = re.search(r"states\.(sensor\.\w+)\.attributes\.forecast", content).group(1)
    texts = {key.removeprefix("dashboard."): value for key, value in load_texts("en").items() if key.startswith("dashboard.")}
    forecast = {"selected": "ema", "auto": False, "auto_min_days": 7, "auto_min_drives": 10, "drives": {"all": None}}
    empty = {"selected": "ema", "best": None, "auto_waiting": False, "weekday_days": 56, "weekdays": [{"weekday": day, "days": 0} for day in range(7)]}

    def render(consumption: dict) -> str:
        hass.states.async_set(sensor, "0", {"forecast": {**forecast, "consumption": consumption}})
        return Template(content, hass).async_render(parse_result=False)

    alone = render({**empty, "last_7": None, "last_30": None, "backtest": _replay_forecast()})
    assert texts["forecast_backtest_intro"] in alone and texts["forecast_no_data"].split("{")[0] not in alone
    zero = render({**empty, "last_7": None, "last_30": None, "backtest": {**_replay_forecast(), "n": 0}})
    assert texts["forecast_backtest_intro"] not in zero and texts["forecast_no_data"].split("{")[0] in zero
    weekdays_zero = render({**_weekday_forecast(), "backtest": {**_replay_forecast(), "n": 0}})
    assert texts["forecast_backtest_intro"] not in weekdays_zero

def test_forecast_accuracy_has_a_chart_per_day_and_one_per_weekday_monday_first() -> None:
    """Like BattMind: the house consumption forecast's error per day (the last 30 days in a 31-day window) and per weekday, the weekday labels counted
    from the chart's own start (where the generators put the points), a tick a day."""
    existing = _own("tesla") | {"sensor.ev_battery_level", "sensor.charger_status"}
    content = yaml.safe_load(render_dashboard(const.build_config({**OPTIONS, "language": "en"}), "tesla", "entry1", existing))
    charts = {card.get("header", {}).get("title"): card for card in _cards(content) if card.get("type") == "custom:cjp-chart-card"}
    daily = charts["House consumption: average error per hour and day"]
    weekday = charts["House consumption: average error per hour by weekday"]
    assert (daily["graph_span"], daily["span"], weekday["graph_span"], weekday["span"]) == ("31d", {"end": "day"}, "8d", {"end": "day"})
    for chart in (daily, weekday):
        assert chart["analysis"] is True and "effects_off" not in chart
        assert [series["name"] for series in chart["series"]] == ["EMA", "Trend", "Average"]
        assert all(series["entity"].startswith("sensor.cjp_tesla") for series in chart["series"])
    for series, kind in zip(daily["series"], ("ema", "trend", "average")):
        assert ".consumption || {}).days || [])" in series["data_generator"] and f"d.{kind}]" in series["data_generator"]
    for series, kind in zip(weekday["series"], ("ema", "trend", "average")):
        generator = series["data_generator"]
        assert ".consumption || {}).weekdays || [])" in generator and f".filter(d => d.{kind}).map(d =>" in generator and f"d.{kind}.mae]" in generator
        assert "day.setDate(day.getDate() - 6 + d.weekday)" in generator
    names = "['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']"
    for formatter in (weekday["apex_config"]["xaxis"]["labels"]["formatter"], weekday["apex_config"]["tooltip"]["x"]["formatter"]):
        assert names in formatter and "opts.w.globals.minX" in formatter
    assert weekday["apex_config"]["xaxis"]["tickAmount"] == 8 and weekday["all_series_config"]["type"] == "column"
