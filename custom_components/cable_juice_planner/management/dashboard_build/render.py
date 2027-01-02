"""The dashboard of one instance as YAML: its entities, texts and live sensors put into the template."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from homeassistant.const import __version__ as HA_VERSION

from ...const import CHARGING_METHOD_FREMSYNET, CHARGING_METHOD_WEEKLY, CHARGING_METHODS, ENTITY_ID_PREFIX, PRICE_CORRECTION_MAX, WEEKDAYS, hidden_settings, is_battery_simulation_enabled, is_company_car, is_ev_configured, is_public_charging_configured, normalize_language, object_prefix, price_scale
from ...utils.formatting import load_texts
from ...prices import price_chart_provider_name
from ...prices.dashboard import CHART_ENTITY
from .template import STATUS_CARD, external_entities, template_text
from .prune import _drop_block, _drop_empty_groups, _drop_empty_headings, _drop_empty_sections, _drop_sections, _is_heading, _prune

_OWN_ENTITY = re.compile(r"\b(sensor|binary_sensor|switch|number|select|text|button|time|datetime|event)\.cjp_")
_ENTITY_ID = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_PLACEHOLDER = re.compile(r"@@(\w+)@@")
PREHEAT_ENTITIES = (("switch", "trip_preheat"), ("number", "preheat_minutes_before"), *(("switch", f"preheat_{day}") for day in WEEKDAYS))
# analysis headings whose cards only show the car's data (sensor.cjp_analysis also exists without a car)
EV_SECTIONS = (
    "@@section_drive_temperature@@", "@@section_departures@@", "@@section_learn_distance@@",
    "@@section_capacity@@", "@@section_loss@@",
)
# What-if scenarios A, B and the no-solar plan replay the connections between recorded drives. Without a car integration
# (virtual EV) no drive is ever recorded or derived, so they never give a result: left out of the view.
# The solar scenario (D) and the fixed monthly price do not use drives and stay.
EV_WHAT_IF_SECTIONS = ("@@what_if_a_title@@", "@@what_if_b_title@@", "@@what_if_ns_title@@")
# What-if Scenario A names its CJP column after the charging method chosen now (user decision). Only these methods give
# the plain name: Smart and Always charge are compared columns of their own, and Do not charge books nothing itself, so
# those keep CJP in front of the name. The column always shows what CJP booked, also under earlier methods.
WHAT_IF_OWN_METHODS = (CHARGING_METHOD_FREMSYNET, CHARGING_METHOD_WEEKLY)
DEBUG_BOOLEAN = "input_boolean.dezito_show_debug_button"
# the x axis quantity of a chart (live_axis in the template) -> the live sensor the card reads for it
LIVE_AXES = {"soc": "soc", "power": "charger_power", "temp": "temp"}


def _translate(node: Any, texts: dict[str, str]) -> Any:
    """Replace @@key@@ in every string with the dashboard text of the language (the key if missing)."""
    if isinstance(node, list):
        return [_translate(item, texts) for item in node]
    if isinstance(node, dict):
        return {key: _translate(value, texts) for key, value in node.items()}
    if isinstance(node, str) and "@@" in node:
        return _PLACEHOLDER.sub(lambda match: texts.get(f"dashboard.{match.group(1)}", match.group(1)), node)
    return node


def _condition_entity(node: Any, old: str, new: str) -> Any:
    """Conditions (not cards) on old use new instead."""
    if isinstance(node, list):
        return [_condition_entity(item, old, new) for item in node]
    if isinstance(node, dict):
        if "condition" in node and node.get("entity") == old:
            node = {**node, "entity": new}
        return {key: _condition_entity(value, old, new) for key, value in node.items()}
    return node


def _rename_heading(node: Any, old: str, new: str, icon: str) -> Any:
    if isinstance(node, list):
        return [_rename_heading(item, old, new, icon) for item in node]
    if isinstance(node, dict):
        if _is_heading(node) and node.get("heading") == old:
            return {**node, "heading": new, "icon": icon}
        return {key: _rename_heading(value, old, new, icon) for key, value in node.items()}
    return node


def live_sensors(config: dict[str, Any], own: str, existing: set[str]) -> dict[str, str]:
    """The sensors the cards read for their live markers: the battery level the plan uses (the simulated one while
    the battery level simulation is on), the charger power and the outdoor temperature. Only configured sensors that exist."""
    # the level the plan uses: the simulated one while the simulation is on; else the car's; a virtual car (no car
    # integration) has only its own battery level number
    simulated = f"number.{own}_battery_level"
    ev = config["ev_car"]["entity_ids"]
    if is_battery_simulation_enabled(config) and simulated in existing:
        soc = simulated
    elif is_ev_configured(config):
        soc = ev["usable_battery_level_entity_id"]
    else:
        soc = simulated
    candidates = {
        "soc": soc,
        "charger_power": config["charger"]["entity_ids"]["charger_power_entity_id"],
        "temp": config["forecast"]["entity_ids"]["outdoor_temp_entity_id"],
    }
    return {key: entity for key, entity in candidates.items() if entity and entity in existing}


def apply_live(node: Any, live: dict[str, str], existing: set[str], hero: str | None = None) -> Any:
    """The sensors of the cards: a chart whose x axis is a quantity (live_axis in the template) gets the one sensor it
    reads for that axis. The status card's gauge is the simulated battery level while the simulation is on (hero);
    a chart's price_sensor (the buy sensor of the price integration) gives its cheapest hours their unit, and is
    dropped when it does not exist."""
    if isinstance(node, list):
        return [apply_live(item, live, existing, hero) for item in node]
    if not isinstance(node, dict):
        return node
    node = {key: apply_live(value, live, existing, hero) for key, value in node.items()}
    axis = node.pop("live_axis", None)
    if node.get("type") == STATUS_CARD and hero:
        node["hero"] = hero
    if "price_sensor" in node:
        price = node["price_sensor"]
        if price in (None, CHART_ENTITY) or price not in existing:  # no price integration: the placeholder stays unmapped
            node.pop("price_sensor", None)
    if axis in LIVE_AXES and LIVE_AXES[axis] in live:
        node["live"] = {LIVE_AXES[axis]: live[LIVE_AXES[axis]]}
    return node


def _referenced_entities(node: Any, found: set[str]) -> set[str]:
    """Entity ids used as `entity:` (cards, conditions) or as list items."""
    if isinstance(node, list):
        for item in node:
            if isinstance(item, str) and _ENTITY_ID.match(item):
                found.add(item)
            else:
                _referenced_entities(item, found)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == "entity" and isinstance(value, str) and _ENTITY_ID.match(value):
                found.add(value)
            else:
                _referenced_entities(value, found)
    return found


class _Dumper(yaml.SafeDumper):
    """Keep the JavaScript/Jinja templates readable: multi-line strings as literal blocks."""


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _represent_str)


def _replace(text: str, replace: dict[str, str]) -> str:
    if not replace:
        return text
    pattern = re.compile(r"(?<![\w.])(" + "|".join(map(re.escape, sorted(replace, key=len, reverse=True))) + r")(?!\w)")
    return pattern.sub(lambda match: replace[match.group(1)], text)


def render_dashboard(
    config: dict[str, Any], prefix: str, entry_id: str, existing: set[str], currency: str | None = None, distance: str | None = None,
    forecast_platform: str | None = None,
) -> str:
    """Build the dashboard YAML for one instance (blocking file I/O).

    prefix: the user's prefix (entity ids cjp_<prefix>_*)
    existing: entity ids that exist in Home Assistant (incl. the own entities)
    forecast_platform: the integration of the solar forecast sensor (see external_entities)
    """
    own = object_prefix(prefix)
    mapping = external_entities(config, forecast_platform)
    text = template_text(config).replace("__ENTRY_ID__", entry_id)
    replace = {source: target for source, target in mapping.items() if target and source != target}
    text = _replace(text, replace)
    if own != ENTITY_ID_PREFIX:
        text = _OWN_ENTITY.sub(lambda match: f"{match.group(1)}.{own}_", text)
    template = yaml.safe_load(text)
    simulated = f"number.{own}_battery_level"
    if is_battery_simulation_enabled(config) and simulated in existing:
        # the virtual battery level is the simulated one: the forced charging card follows the level
        # the plan uses, and its settings section is named after it
        template = _condition_entity(template, config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"], simulated)
        template = _rename_heading(template, "@@section_virtual_ev@@", "@@section_simulated_battery@@", "mdi:battery-sync")
    simulated = f"number.{own}_battery_level"
    hero = simulated if is_battery_simulation_enabled(config) and simulated in existing else None
    template = apply_live(template, live_sensors(config, own, existing), existing, hero)
    unconfigured ={source for source, target in mapping.items() if not target}
    missing = {entity_id for entity_id in _referenced_entities(template, set()) if entity_id not in existing} | unconfigured
    if not (is_ev_configured(config) and config["ev_car"]["entity_ids"]["climate_entity_id"]):
        # preheating needs the car integration and its climate entity
        missing |= {f"{platform}.{own}_{key}" for platform, key in PREHEAT_ENTITIES}
    # e.g. the min. charge limit without the car's charge limit entity
    missing |= {f"number.{own}_{key}" for key in hidden_settings(config)}
    if not is_public_charging_configured(config):
        # public charging needs the car's location: its card goes (also while the old entities are still registered)
        missing |= {f"binary_sensor.{own}_public_charging_session_done", f"number.{own}_public_charging_session_cost"}
    if not is_company_car(config):
        # no rate for a company car: its card goes (also while the old entities are still registered)
        missing |= {f"sensor.{own}_company_car_report", f"button.{own}_export_company_car_report"}
    if not is_ev_configured(config):
        # the wanted car limit is only published with a car integration (the entity is always created)
        missing.add(f"sensor.{own}_charging_limit")
        # an analysis section can hold several headings, so only the car's blocks go; a What-if scenario is a whole section
        for heading in EV_SECTIONS:
            template = _drop_block(template, heading)
        template = _drop_sections(template, EV_WHAT_IF_SECTIONS)
    if not config["solar"]["entity_ids"]["forecast_entity_id"]:
        template = _drop_block(template, "@@section_solar_check@@")
    texts = load_texts(normalize_language(config.get("language")), currency, distance, PRICE_CORRECTION_MAX * price_scale(config))
    # the link to the price provider report fills them in
    texts["dashboard.report_version"] = json.loads((Path(__file__).parent.parent.parent / "manifest.json").read_text(encoding="utf-8"))["version"]
    texts["dashboard.report_ha_version"] = HA_VERSION
    # one price chart for every price integration: it names the one whose buy sensor it watches
    texts["dashboard.price_provider"] = price_chart_provider_name(config["prices"]["entity_ids"])
    # the CJP column of What-if Scenario A by the charging method chosen now; the dashboard picks one at render time
    methods = "ui.cheap_grid_charge_hours.departure_plan.method"
    for method in CHARGING_METHODS:
        name = texts[f"{methods}.{method}"]
        texts[f"dashboard.what_if_cjp_{method}"] = name if method in WHAT_IF_OWN_METHODS else f"{texts['dashboard.what_if_col_cjp']} ({name})"
    if abs(config["prices"].get("refund", 0.0)):
        # the buy prices of the chart have it off (price_chart_rows); without a refund the label does not name one
        texts["dashboard.incl_taxes"] = texts["dashboard.incl_taxes_less_refund"]
    if not is_ev_configured(config):
        texts["dashboard.history_battery"] = texts["dashboard.history_battery_virtual"]
        # the virtual EV's charging curve is learned its own way (engine/soc_power.py)
        texts["dashboard.soc_power_explain"] = texts["dashboard.soc_power_virtual_explain"]
        texts["dashboard.soc_power_samples"] = texts["dashboard.soc_power_samples_virtual"]
        texts["dashboard.soc_power_tapers"] = texts["dashboard.soc_power_tapers_virtual"]
    template = _translate(_drop_empty_groups(_drop_empty_sections(_drop_empty_headings(_prune(template, missing)))), texts)
    if DEBUG_BOOLEAN in existing:
        # the debug tab: every effect and state on demo data (frontend/cjp-cards.js); the developer's own switch only
        template["views"].append({"title": "Effekter", "path": "effekter", "icon": "mdi:creation", "strategy": {"type": "custom:cjp-effects"}})
    return yaml.dump(template, Dumper=_Dumper, allow_unicode=True, sort_keys=False, width=1000)
