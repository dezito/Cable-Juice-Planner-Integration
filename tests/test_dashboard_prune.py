"""The generated dashboard: what is left out of it when the instance has no entities for it."""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
import yaml
from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard
from custom_components.cable_juice_planner.utils.formatting import load_texts

from .dashboard_helpers import _analysis_groups, _block, _cards, _own, _settings_sections
from .engine_helpers import OPTIONS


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


def _kinds(cards: list) -> list[str]:
    """The kinds of cards: the integration's own cards by their kind, and both markdown cards (built-in or the integration's) as markdown."""
    names = {"custom:cjp-heading-card": "heading", "custom:cjp-chart-card": "chart", "custom:cjp-markdown-card": "markdown", "markdown": "markdown"}
    return [names[card["type"]] for card in cards]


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
