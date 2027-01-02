"""The bundled dashboard template with its included files, and the entities it is written for."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ...utils.solar_forecast import KEY_SEMANTICS
from ...prices import price_dashboard_entities

TEMPLATE_DIR = Path(__file__).parent.parent.parent / "dashboard"

_INCLUDE = re.compile(r"^(?P<indent> *)# @include (?P<name>\S+) *$", re.MULTILINE)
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
# the integration's own cards (frontend/cjp-cards.js) the template uses; built-in types are accepted too
HEADING_CARD = "custom:cjp-heading-card"
MARKDOWN_CARD = "custom:cjp-markdown-card"
STATUS_CARD = "custom:cjp-status-card"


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
