"""The generated dashboard: the layout, the settings and the analysis."""
from __future__ import annotations

import re

import yaml
from jinja2 import Environment
from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard, template_text
from custom_components.cable_juice_planner.utils.formatting import load_texts

from .dashboard_helpers import _analysis_groups, _block, _cards, _own, _sections_of, _settings_sections
from .engine_helpers import OPTIONS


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
