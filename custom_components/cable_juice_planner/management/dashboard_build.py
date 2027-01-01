"""Generated sidebar dashboard: the bundled template mapped onto one instance.

The template (dashboard/cable_juice_planner.yaml) is written for the entities of the
integration with the prefix ``cjp`` and the author's car, charger, price and solar
entities. The price chart, one for every price integration, is a file of its own
(dashboard/price_chart.yaml) that the template includes with a ``# @include`` line.
At setup it is rewritten for this config entry:

* own entities ``<platform>.cjp_*`` -> ``<platform>.cjp_<prefix>_*``
* external entities (charger, car, Energi Data Service, Strømligning, Solcast) -> the
  configured ones; extra car entities (frunk, sentry mode, ...) are derived from the
  name of the car's battery level entity
* with the simulated battery level (number.cjp_battery_level with a car integration), conditions
  on the car's battery level use it instead and the virtual EV section is named after it
* settings the configuration doesn't use are removed (preheating without the car's climate
  entity, the min. charge limit without its charge limit entity: ``hidden_settings()``)
* cards bound to an entity that does not exist are removed, and a heading left
  without settings below it, a section left without cards and a group heading of the analysis or the settings left
  without sections; without a car also the analysis headings, with their cards, that only show its data
  and the What-if scenarios that replay recorded drives (A, B, no solar)
* ``@@key@@`` placeholders -> ``dashboard.key`` of texts/<language>.json
* live sensors for the cards (``live``: the battery level the plan uses, the charger power, the outdoor temperature),
  the status card's simulated gauge (hero) while the simulation is on, the buy sensor of the plan chart (its cheapest hours' unit),
  and the debug tab (only with the debug switch)

The result is written to .storage and served as a Lovelace dashboard that can be edited in
the UI: once the user saves it, the saved copy is shown instead of the generated one until
it is reset (reset_dashboard button, or deleting the config in the raw configuration editor).
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import yaml

from homeassistant.components import frontend
from homeassistant.components.lovelace import dashboard as lovelace_dashboard
from homeassistant.components.lovelace.const import LOVELACE_DATA, MODE_STORAGE
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.json import cached_json_fragment, json_fragment
from homeassistant.helpers.storage import Store

from ..const import CHARGING_METHOD_FREMSYNET, CHARGING_METHOD_WEEKLY, CHARGING_METHODS, CONF_CAR_NAME, DOMAIN, ENTITY_ID_PREFIX, PRICE_CORRECTION_MAX, WEEKDAYS, dashboard_icon, hidden_settings, is_battery_simulation_enabled, is_company_car, is_ev_configured, is_public_charging_configured, normalize_language, normalize_prefix, object_prefix, price_scale, sidebar_title
from ..utils.formatting import load_texts
from ..utils.solar_forecast import KEY_SEMANTICS
from ..prices import price_chart_provider_name, price_dashboard_entities
from ..prices.dashboard import CHART_ENTITY

_LOGGER = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).parent.parent / "dashboard"

_INCLUDE = re.compile(r"^(?P<indent> *)# @include (?P<name>\S+) *$", re.MULTILINE)
_OWN_ENTITY = re.compile(r"\b(sensor|binary_sensor|switch|number|select|text|button|time|datetime|event)\.cjp_")
_ENTITY_ID = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
_PLACEHOLDER = re.compile(r"@@(\w+)@@")
_SOLCAST_DAYS = ("tomorrow", "day_3", "day_4", "day_5", "day_6", "day_7")
_CAR = "mcqueen"
_CAR_EXTRAS = (
    "binary_sensor.mcqueen_doors_windows",
    "binary_sensor.mcqueen_status",
    "cover.mcqueen_frunk",
    "cover.mcqueen_trunk",
    "sensor.mcqueen_inside_temperature",
    "sensor.mcqueen_outside_temperature",
    "switch.mcqueen_sentry_mode",
)
_DROP = object()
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
# the integration's own cards (frontend/cjp-cards.js) the template uses; built-in types are accepted too
HEADING_CARD = "custom:cjp-heading-card"
MARKDOWN_CARD = "custom:cjp-markdown-card"
STATUS_CARD = "custom:cjp-status-card"
DEBUG_BOOLEAN = "input_boolean.dezito_show_debug_button"
# the cards and styles of earlier versions: a saved copy of the dashboard that still has one needs a reset (repair)
OLD_CARD_MARKERS = ("custom:apexcharts-card", "custom:config-template-card", "custom:timer-bar-card")
DASHBOARD_ISSUE = "dashboard_custom_old_cards"
# the x axis quantity of a chart (live_axis in the template) -> the live sensor the card reads for it
LIVE_AXES = {"soc": "soc", "power": "charger_power", "temp": "temp"}


def _is_heading(node: Any) -> bool:
    return isinstance(node, dict) and node.get("type") in (HEADING_CARD, "heading")


def _is_markdown(node: Any) -> bool:
    return isinstance(node, dict) and node.get("type") in (MARKDOWN_CARD, "markdown")


def dashboard_url(prefix: str) -> str:
    """Frontend url of the dashboard (Lovelace requires a '-' in it)."""
    prefix = normalize_prefix(prefix)
    return f"cjp-{prefix.replace('_', '-')}" if prefix else "cjp-planner"


def dashboard_file(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(".storage", f"{DOMAIN}.{entry_id}.dashboard.yaml"))


def custom_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The user's edited copy of the dashboard."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.dashboard_custom")


class CJPDashboard(lovelace_dashboard.LovelaceYAML):
    """The generated YAML file, but editable: the frontend only offers editing in storage mode."""

    def __init__(
        self, hass: HomeAssistant, url_path: str, config: dict[str, Any], store: Store[dict[str, Any]], custom: dict[str, Any] | None,
        *, entry_id: str, name: str,
    ) -> None:
        super().__init__(hass, url_path, config)
        self._store = store
        self._custom = custom
        self._entry_id = entry_id
        self._name = name
        self._custom_json: json_fragment | None = None

    @property
    def mode(self) -> str:
        return MODE_STORAGE

    @property
    def customized(self) -> bool:
        return self._custom is not None

    async def async_get_info(self) -> dict[str, Any]:
        info = await super().async_get_info()
        return {**info, "mode": self.mode}

    async def async_load(self, force: bool) -> dict[str, Any]:
        if self._custom is not None:
            return self._custom
        return await super().async_load(force)

    async def async_json(self, force: bool) -> json_fragment:
        if self._custom is not None:
            if self._custom_json is None:
                self._custom_json = cached_json_fragment(self._custom)
            return self._custom_json
        return await super().async_json(force)

    async def async_save(self, config: dict[str, Any]) -> None:
        self._custom = config
        self._custom_json = None
        await self._store.async_save({"config": config})
        _async_check_custom_copy(self.hass, self._entry_id, self._name, config)
        self._config_updated()

    async def async_delete(self) -> None:
        """Back to the generated dashboard."""
        self._custom = None
        self._custom_json = None
        await self._store.async_remove()
        ir.async_delete_issue(self.hass, DOMAIN, dashboard_issue_id(self._entry_id))
        self._config_updated()


def template_file(config: dict[str, Any]) -> Path:
    """One template for every configuration: the cards of a missing car/solar/... are removed."""
    return TEMPLATE_DIR / "cable_juice_planner.yaml"


def expand_includes(text: str, directory: Path = TEMPLATE_DIR) -> str:
    """Replace every ``# @include <file>`` line by the lines of directory/<file>, indented like the marker.

    The price chart is such a file, dashboard/price_chart.yaml. A missing file raises: a card must never vanish silently.
    """

    def expand(match: re.Match[str]) -> str:
        lines = (directory / match["name"]).read_text(encoding="utf-8").removesuffix("\n").split("\n")
        return "\n".join(f"{match['indent']}{line}" if line else "" for line in lines)

    return _INCLUDE.sub(expand, text)


def template_text(config: dict[str, Any]) -> str:
    """The dashboard template with its included files (blocking file I/O). Everything reads the template through this."""
    return expand_includes(template_file(config).read_text(encoding="utf-8"))


def _car_base(config: dict[str, Any]) -> str:
    """'sensor.tesla_battery_level' -> 'tesla' (object id without the battery suffix)."""
    battery = config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"]
    object_id = battery.split(".", 1)[1] if "." in battery else ""
    for suffix in ("_usable_battery_level", "_battery_level", "_battery"):
        if object_id.endswith(suffix):
            return object_id[: -len(suffix)]
    return ""


def external_entities(config: dict[str, Any], forecast_platform: str | None = None) -> dict[str, str]:
    """Template entity id -> configured entity id ("" = not configured).

    forecast_platform: the integration of the solar forecast sensor (entity registry), None when unknown.
    """
    prices = config["prices"]["entity_ids"]
    charger = config["charger"]["entity_ids"]
    ev = config["ev_car"]["entity_ids"]
    mapping = {
        "sensor.bil_lader_status": charger["status_entity_id"],
        "sensor.bil_lader_power": charger["charger_power_entity_id"],
        "sensor.bil_lader_2_status": charger["status_entity_id"],
        "sensor.bil_lader_2_power": charger["charger_power_entity_id"],
        "sensor.mcqueen_battery_level": ev["usable_battery_level_entity_id"],
        "sensor.mcqueen_odometer": ev["odometer_entity_id"],
        "binary_sensor.mcqueen_charge_cable": ev["charge_cable_entity_id"],
        "cover.mcqueen_charge_port_door": ev["charge_port_door_entity_id"],
        "device_tracker.mcqueen_location": ev["location_entity_id"],
        "climate.mcqueen_climate": ev["climate_entity_id"],
        "number.mcqueen_charge_limit": ev["charging_limit_entity_id"],
        **price_dashboard_entities(prices),
    }
    base = _car_base(config)
    for entity_id in _CAR_EXTRAS:
        mapping[entity_id] = entity_id.replace(_CAR, base, 1) if base else ""
    # Solcast: forecast_today plus the per-day sensors next to it. The price charts read their detailedHourly, which
    # Forecast.Solar and Helios Forecast don't have (and Forecast.Solar's energy_production_today would match the
    # _today rule): with those the Solcast entities stay unmapped, so the charts show no solar forecast
    forecast = config["solar"]["entity_ids"]["forecast_entity_id"] if forecast_platform not in KEY_SEMANTICS else ""
    solcast_base = forecast[: -len("today")] if forecast.endswith("_today") else ""
    mapping["sensor.solcast_pv_forecast_forecast_today"] = forecast
    for day in _SOLCAST_DAYS:
        mapping[f"sensor.solcast_pv_forecast_forecast_{day}"] = f"{solcast_base}{day}" if solcast_base else ""
    return mapping


def _own_missing(missing: set[str]) -> set[str]:
    """The missing entities of the integration (markdown texts are checked for these)."""
    return {entity_id for entity_id in missing if ".cjp_" in entity_id}


def _prune(node: Any, missing: set[str]) -> Any:
    """Remove cards/series/list items bound to a missing entity, and containers left empty."""
    if isinstance(node, list):
        items = []
        for item in node:
            if isinstance(item, str) and item in missing:
                continue
            item = _prune(item, missing)
            if item is not _DROP:
                items.append(item)
        return items
    if isinstance(node, dict):
        if node.get("entity") in missing:
            return _DROP
        # a text that shows an entity that does not exist (e.g. the car's analysis without a car)
        # (read more texts look for the help of several entities and show nothing when they are missing)
        content = str(node.get("content", ""))
        if _is_markdown(node) and "@@read_more@@" not in content and any(entity_id in content for entity_id in _own_missing(missing)):
            return _DROP
        # (also visibility: without its entity the card must not end up always visible)
        if any(isinstance(cond, dict) and cond.get("entity") in missing for key in ("conditions", "visibility") for cond in node.get(key) or ()):
            return _DROP
        result = {}
        for key, value in node.items():
            pruned = _prune(value, missing)
            if pruned is _DROP:  # e.g. the single `card:` of a conditional
                return _DROP
            # "conditions": an and/or left without conditions would always be true
            if isinstance(value, list) and value and not pruned and key in ("cards", "series", "entities", "sections", "badges", "chips", "conditions"):
                return _DROP
            result[key] = pruned
        return result
    return node


def _drop_sections(node: Any, headings: tuple[str, ...]) -> Any:
    """Remove the sections (grids) with one of the headings."""
    if isinstance(node, list):
        return [_drop_sections(item, headings) for item in node if not (
            isinstance(item, dict) and item.get("type") == "grid"
            and any(isinstance(card, dict) and card.get("heading") in headings for card in item.get("cards") or ())
        )]
    if isinstance(node, dict):
        return {key: _drop_sections(value, headings) for key, value in node.items()}
    return node


def _drop_empty_headings(node: Any) -> Any:
    """In a section: a heading with nothing but read more texts or fixed explanations left below it is removed with them."""
    if isinstance(node, list):
        return [_drop_empty_headings(item) for item in node]
    if not isinstance(node, dict):
        return node
    node = {key: _drop_empty_headings(value) for key, value in node.items()}
    cards = node.get("cards")
    if node.get("type") == "grid" and isinstance(cards, list) and any(_is_heading(card) for card in cards):
        kept: list = []
        block: list = []
        for card in [*cards, {"type": HEADING_CARD}]:
            if _is_heading(card):
                # only read more or fixed explanations left: nothing to show under the heading
                read_more_only = all(
                    _is_markdown(c) and ("@@read_more@@" in str(c.get("content", "")) or "{" not in str(c.get("content", "")))
                    for c in block[1:]
                )
                # (a group heading stands alone on purpose: _drop_empty_groups removes it)
                if not block or not _is_heading(block[0]) or block[0].get("heading_style") == "title" or not read_more_only:
                    kept.extend(block)
                block = [card]
            else:
                block.append(card)
        node["cards"] = kept
    return node


def _drop_empty_sections(node: Any) -> Any:
    """Remove the sections (grids) left without cards (a heading and its read more removed with the rest)."""
    if isinstance(node, list):
        items = [_drop_empty_sections(item) for item in node]
        return [item for item in items if not (isinstance(item, dict) and item.get("type") == "grid" and item.get("cards") == [])]
    if isinstance(node, dict):
        return {key: _drop_empty_sections(value) for key, value in node.items()}
    return node


def _is_group_heading(item: Any) -> bool:
    """A full-width section with only a title heading: the heading of a group of sections (analysis and settings view)."""
    cards = item.get("cards") if isinstance(item, dict) else None
    return (
        isinstance(item, dict) and item.get("type") == "grid" and item.get("column_span") == 4
        and isinstance(cards, list) and len(cards) == 1 and isinstance(cards[0], dict)
        and _is_heading(cards[0]) and cards[0].get("heading_style") == "title"
    )


def _starts_history(item: Any) -> bool:
    """The history graphs end the last group: they are sections without any heading (or, with a heading of their own, one
    with the icon mdi:chart-line)."""
    if not isinstance(item, dict) or item.get("type") != "grid":
        return False
    cards = [card for card in item.get("cards") or () if isinstance(card, dict)]
    headings = [card for card in cards if _is_heading(card)]
    return not headings or any(card.get("icon") == "mdi:chart-line" for card in headings)


def _drop_empty_groups(node: Any) -> Any:
    """In the analysis and settings view: a group heading with no section below it (before the next group, the history
    graphs of the analysis or the end) is removed."""
    if isinstance(node, list):
        return [_drop_empty_groups(item) for item in node]
    if not isinstance(node, dict):
        return node
    node = {key: _drop_empty_groups(value) for key, value in node.items()}
    sections = node.get("sections")
    if node.get("path") in ("analysis", "settings") and isinstance(sections, list):
        history_ends = node["path"] == "analysis"  # only the analysis has history graphs after its last group
        node["sections"] = [
            item for index, item in enumerate(sections)
            if not (_is_group_heading(item) and (
                index + 1 >= len(sections) or _is_group_heading(sections[index + 1]) or (history_ends and _starts_history(sections[index + 1]))
            ))
        ]
    return node


def _drop_block(node: Any, heading: str) -> Any:
    """Remove a heading and the cards under it, up to the next heading of its section (a section left without cards goes
    too)."""
    if isinstance(node, list):
        return [item for item in (_drop_block(item, heading) for item in node) if item is not _DROP]
    if not isinstance(node, dict):
        return node
    node = {key: _drop_block(value, heading) for key, value in node.items()}
    cards = node.get("cards")
    if node.get("type") == "grid" and isinstance(cards, list):
        kept, dropping = [], False
        for card in cards:
            if _is_heading(card):
                dropping = card.get("heading") == heading
            if not dropping:
                kept.append(card)
        if cards and not kept:
            return _DROP  # a section that held only that block goes with it
        node["cards"] = kept
    return node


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
    texts["dashboard.report_version"] = json.loads((Path(__file__).parent.parent / "manifest.json").read_text(encoding="utf-8"))["version"]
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


def _write_if_changed(path: Path, content: str) -> bool:
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def dashboard_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{DASHBOARD_ISSUE}"


def uses_old_cards(config: dict[str, Any]) -> bool:
    """A saved copy that names a card or a style of an earlier version (the generated dashboard has none)."""
    text = json.dumps(config, ensure_ascii=False)
    return any(marker in text for marker in OLD_CARD_MARKERS)


@callback
def _async_check_custom_copy(hass: HomeAssistant, entry_id: str, name: str, config: dict[str, Any] | None) -> None:
    """Raise the repair while the saved copy of the dashboard uses cards of earlier versions, delete it once the copy is
    clean or the dashboard is reset. It only informs: a fix would drop the user's edits. Re-raising keeps an Ignore."""
    issue_id = dashboard_issue_id(entry_id)
    if config is not None and uses_old_cards(config):
        if hass.config_entries.async_get_entry(entry_id) is None:
            return  # the entry is being removed: Home Assistant would never clear a repair raised now
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=entry_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=DASHBOARD_ISSUE,
            translation_placeholders={"name": name},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_setup_dashboard(hass: HomeAssistant, entry: ConfigEntry, config: dict[str, Any], prefix: str) -> None:
    """Render the dashboard and add it to the sidebar until the entry unloads."""
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None:
        _LOGGER.warning("Lovelace is not loaded, the Cable Juice Planner dashboard is not available")
        return
    url_path = dashboard_url(prefix)
    existing_dashboard = lovelace.dashboards.get(url_path)
    if existing_dashboard is not None and not isinstance(existing_dashboard, CJPDashboard):
        _LOGGER.warning("A dashboard already uses /%s, the Cable Juice Planner dashboard is not added", url_path)
        return

    path = dashboard_file(hass, entry.entry_id)
    existing = set(hass.states.async_entity_ids())
    existing.update(entity.entity_id for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id))
    # the select of the charger the car is on is always there (unavailable while the car has one charger, and the status card
    # leaves its row out then): its row is always built
    existing.add(f"select.{object_prefix(prefix)}_charger")
    forecast_entity = config["solar"]["entity_ids"]["forecast_entity_id"]
    forecast_entry = er.async_get(hass).async_get(forecast_entity) if forecast_entity else None
    forecast_platform = forecast_entry.platform if forecast_entry else None

    def _render() -> bool:
        return _write_if_changed(
            path,
            render_dashboard(
                config, prefix, entry.entry_id, existing, hass.config.currency, str(hass.config.units.length_unit), forecast_platform
            ),
        )

    try:
        changed = await hass.async_add_executor_job(_render)
    except (OSError, yaml.YAMLError) as err:
        _LOGGER.error("Could not create the Cable Juice Planner dashboard: %s", err)
        return

    store = custom_store(hass, entry.entry_id)
    stored = await store.async_load()
    _async_check_custom_copy(hass, entry.entry_id, entry.title, stored["config"] if stored else None)
    title = sidebar_title(prefix, entry.data.get(CONF_CAR_NAME))
    icon = dashboard_icon(config.get("dashboard_icon"))
    cjp_dashboard = CJPDashboard(
        hass,
        url_path,
        {"mode": MODE_STORAGE, "filename": str(path), "title": title, "icon": icon, "show_in_sidebar": True, "require_admin": False},
        store,
        stored["config"] if stored else None,
        entry_id=entry.entry_id,
        name=entry.title,
    )
    lovelace.dashboards[url_path] = cjp_dashboard
    frontend.async_register_built_in_panel(
        hass,
        "lovelace",
        frontend_url_path=url_path,
        sidebar_title=title,
        sidebar_icon=icon,
        require_admin=False,
        config={"mode": MODE_STORAGE},
        update=existing_dashboard is not None,
    )
    _LOGGER.info("Dashboard available at /%s%s", url_path, " (edited in the UI)" if cjp_dashboard.customized else " (updated)" if changed else "")

    @callback
    def _remove() -> None:
        if lovelace.dashboards.get(url_path) is cjp_dashboard:
            lovelace.dashboards.pop(url_path)
            frontend.async_remove_panel(hass, url_path)

    entry.async_on_unload(_remove)


async def async_reset_dashboard(hass: HomeAssistant, prefix: str) -> None:
    """Drop the user's edits: the generated dashboard is shown again."""
    lovelace = hass.data.get(LOVELACE_DATA)
    dashboard = lovelace.dashboards.get(dashboard_url(prefix)) if lovelace else None
    if isinstance(dashboard, CJPDashboard):
        await dashboard.async_delete()


async def async_remove_dashboard_file(hass: HomeAssistant, entry_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, dashboard_issue_id(entry_id))
    await hass.async_add_executor_job(dashboard_file(hass, entry_id).unlink, True)
    await custom_store(hass, entry_id).async_remove()
