"""Selectors, schema building and validation of the config flow pages."""
from __future__ import annotations

from copy import deepcopy
from typing import Any
import re

import voluptuous as vol

from homeassistant import data_entry_flow
from homeassistant.helpers import selector

from ..const import DASHBOARD_ICON_RE, DEFAULT_DASHBOARD_ICON, PHASE_ORDERS, SITE_BATTMIND_FIELDS, SITE_DEFAULTS, SITE_FIELDS, CONFIG_KEYS_RENAMING, EMPTY_IS_OFF_KEYS, ENTITY_OPTION_KEYS, LANGUAGES, LIST_OPTION_KEYS, NUMBER_SETTINGS, OPTION_PATHS, currency_symbol, dashboard_icon, default_options, normalize_language, upgrade_history_days
from ..utils.helpers import delete_dict_key_with_path, get_dict_value_with_path, set_dict_value_with_path
from ..utils.solar_forecast import KEY_SEMANTICS
from ..utils.solcast import SOLCAST_PLATFORM


PREFIX_RE = re.compile(r"^(?:[a-z][a-z0-9_]{0,40})?$")  # optional, entity ids are cjp_<prefix>_*
RESERVED_PREFIXES = {"site"}  # sensor.cjp_site_* belong to the shared grid connection
CHARGER_PREFIX_RE = re.compile(r"^charger_\d+$")  # sensor.cjp_charger_<n>_* belong to charger <n> (new cars only)
IMPORT_NONE = "none"
BACKUP_EXPORT = "export"
CRON_INTERVALS = ["1", "2", "3", "4", "5", "6", "10", "12", "15", "20", "30"]
PRICE_PROVIDERS = ["energidataservice", "stromligning", "energypriceforecast", "spotforecast", "elprognos", "wattcast", "epexspot", "gespot", "octopus", "nordpool"]
# the names of the providers (proper names, not translated): the price provider page lists the ones a country does not have
PRICE_PROVIDER_NAMES = {
    "energidataservice": "Energi Data Service",
    "stromligning": "Strømligning",
    "energypriceforecast": "Energy Price Forecast",
    "spotforecast": "Spot Forecast",
    "elprognos": "Elprisprognos",
    "wattcast": "Wattcast",
    "epexspot": "EPEX Spot",
    "gespot": "GE-Spot",
    "octopus": "Octopus Energy",
    "nordpool": "Nord Pool",
}
# a provider not confirmed in the country is listed under this value, translated as its name with 🧪
UNCONFIRMED_SUFFIX = "_unconfirmed"


def provider_of(value: str) -> str:
    """The provider name of a value of the price provider list."""
    return value.removesuffix(UNCONFIRMED_SUFFIX)


class ProviderSelector(selector.SelectSelector):
    """The list of price providers (or solar forecast sources): a value is the name, with UNCONFIRMED_SUFFIX where it is not
    confirmed (a price provider per country, a solar source in general).

    The frontend takes the label of a choice from the translation of its value, in the user's own language, and the same
    provider can be confirmed in one country and not in another. A plain provider name is accepted too and becomes the
    listed value; only provider_of() of a value is stored."""

    def __call__(self, data: Any) -> Any:
        listed = {provider_of(value): value for value in self.config["options"]}
        if isinstance(data, str):
            data = listed.get(data, data)
        elif isinstance(data, list):
            data = [listed.get(value, value) if isinstance(value, str) else value for value in data]
        return super().__call__(data)


# the providers of wholesale prices: the VAT and the surcharge on the fee page are for them
SPOT_PRICE_PROVIDERS = ("spotforecast", "elprognos", "wattcast")
ENERGIDATASERVICE_URL = "https://github.com/MTrab/energidataservice"  # {eds_url} in the step descriptions
EV_REQUIRED = ("usable_battery_level_entity_id", "estimated_battery_range_entity_id", "odometer_entity_id")
CONFIG_FLOW_STEPS = [
    "choose_charger",  # only shown when a charger exists
    "charger_device",  # only shown when a device is recognised as a charger
    "charger",
    "charger_specs",
    "load_balancing",
    "ev",
    "ev_specs",
    "home",
    "powerwall",
    "detection_review",
    "country",
    "price_provider",
    "prices_energidataservice",
    "prices_energypriceforecast",
    "prices_spotforecast",
    "prices_elprognos",
    "prices_wattcast",
    "prices_epexspot",
    "prices_gespot",
    "prices_octopus",
    "prices_nordpool",
    "prices_stromligning",
    "prices_stromligning_tariffs",
    "price_fees",
    "solar_forecast_source",
    "solar",
    "solar_charging",
    "weather",
    "notifications",
    "advanced",
    "database",
]


def forecast_selector(source: str) -> selector.EntitySelector:
    """The picker of the forecast sensor of one source."""
    return _entity("sensor", integration=source)


def _entity(
    domain: str | list[str],
    *,
    device_class: str | list[str] | None = None,
    integration: str | tuple[str, ...] | None = None,
    multiple: bool = False,
) -> selector.EntitySelector:
    """Entity picker limited to the relevant entities (domain + device class or integration).

    Several integrations give one filter each: the picker offers an entity that matches any of them.
    """
    entity_filter: dict[str, Any] = {"domain": domain}
    if device_class:
        entity_filter["device_class"] = device_class
    integrations = (integration,) if isinstance(integration, str) else integration or ()
    filters = [{**entity_filter, "integration": name} for name in integrations] or [entity_filter]
    return selector.EntitySelector(selector.EntitySelectorConfig(filter=filters, multiple=multiple))


# the most a fee, refund or fixed sell price can be per kWh, in any currency: currencies worth much less than a krone have
# prices of tens (HUF, ISK, CZK, UAH) to thousands (IDR, VND) per kWh
MAX_PRICE_PER_KWH = 100_000


def _number(minimum: float, maximum: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    config: dict[str, Any] = {"min": minimum, "max": maximum, "step": step, "mode": selector.NumberSelectorMode.BOX}
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(selector.NumberSelectorConfig(**config))


BOOLEAN = selector.BooleanSelector()
SELECTORS: dict[str, Any] = {
    "price_country": selector.CountrySelector(),
    "language": selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[selector.SelectOptionDict(value=code, label=label) for code, label in LANGUAGES.items()],
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    ),
    # charger
    "status_entity_id": _entity("sensor"),
    "charger_power_entity_id": _entity("sensor", device_class="power"),
    "kwh_meter_entity_id": _entity("sensor", device_class="energy"),
    "lifetime_kwh_meter_entity_id": _entity("sensor", device_class="energy"),
    "enabled_entity_id": _entity(["switch", "binary_sensor", "input_boolean"]),
    "cable_connected_entity_id": _entity(["binary_sensor", "sensor"]),
    "power_voltage": _number(100, 480, 1, "V"),
    "charging_phases": _number(1, 3, 1),
    "charging_max_amp": _number(6, 80, 1, "A"),
    # shown in % (0 or a loss), stored as a fraction (-5 % -> -0.05) like ev.py
    "charging_loss": _number(-50, 0, 0.1, "%"),
    "close_circuit_on_stop": BOOLEAN,
    # load balancing (only shown when a site entry exists)
    "site_priority": _number(1, 10, 1),
    "site_phase_order": selector.SelectSelector(selector.SelectSelectorConfig(options=list(PHASE_ORDERS), mode=selector.SelectSelectorMode.DROPDOWN)),
    "charger_in_phase_meter": BOOLEAN,
    # car
    "usable_battery_level_entity_id": _entity("sensor", device_class="battery"),
    "simulate_battery_level_while_charging": BOOLEAN,
    "estimated_battery_range_entity_id": _entity("sensor", device_class="distance"),
    "odometer_entity_id": _entity("sensor", device_class="distance"),
    "charge_port_door_entity_id": _entity(["cover", "binary_sensor", "sensor", "lock"]),
    "charge_cable_entity_id": _entity(["binary_sensor", "sensor"]),
    "charging_limit_entity_id": _entity(["number", "sensor"]),
    "location_entity_id": _entity(["device_tracker", "person"]),
    "last_update_entity_id": _entity("sensor", device_class="timestamp"),
    "reread_at_plugin": BOOLEAN,
    "climate_entity_id": _entity(["climate", "switch", "button", "input_boolean", "input_button"]),
    "battery_size": _number(1, 250, 0.1, "kWh"),
    "last_charging_hour_before_departure_buffer": _number(0, 12, 1, "h"),
    # 0 = no limit; the count and the stop are in engine/control/connection_kwh.py
    "max_kwh_per_charge": _number(0, 1000, 0.1, "kWh"),
    # an amount in the user's own currency (never scaled); 0 = off (engine/planner/blocks.py)
    "fewer_starts_max_cost": _number(0, 1_000_000, 0.01, "{valuta}"),
    "company_car_rate": _number(0, MAX_PRICE_PER_KWH, 0.001, "{valuta_kwh}"),
    # home / home battery
    "power_consumption_entity_id": _entity("sensor", device_class="power"),
    "power_consumption_entity_id_include_powerwall_charging": BOOLEAN,
    "power_consumption_entity_id_include_powerwall_discharging": BOOLEAN,
    "ignore_consumption_from_entity_ids": _entity("sensor", device_class="power", multiple=True),
    "ignore_cjp_chargers": BOOLEAN,
    "charger_in_house_meter": BOOLEAN,
    "powerwall_watt_flow_entity_id": _entity("sensor", device_class="power"),
    "invert_powerwall_watt_flow_entity_id": BOOLEAN,
    "powerwall_battery_level_entity_id": _entity("sensor", device_class="battery"),
    "powerwall_battery_size": _number(0.1, 1000, 0.1, "kWh"),
    "powerwall_charging_power_limit": _number(100, 100000, 100, "W"),
    "powerwall_discharging_power": _number(100, 100000, 100, "W"),
    # prices (only entities from the price integrations)
    "energidataservice_buy_entity_id": _entity("sensor", integration="energidataservice"),
    "energidataservice_sell_entity_id": _entity("sensor", integration="energidataservice"),
    "energypriceforecast_buy_entity_id": _entity("sensor", integration="energypriceforecast"),
    "energypriceforecast_sell_entity_id": _entity("sensor", integration="energypriceforecast"),
    "spotforecast_buy_entity_id": _entity("sensor", integration="spot_forecast"),
    "elprognos_buy_entity_id": _entity("sensor", integration="elprisprognos"),
    "wattcast_buy_entity_id": _entity("sensor", integration="wattcast"),
    "wattcast_forecast_entity_id": _entity("sensor", integration="wattcast"),
    "epexspot_buy_entity_id": _entity("sensor", integration="epex_spot"),
    "epexspot_sell_entity_id": _entity("sensor", integration="epex_spot"),
    "gespot_buy_entity_id": _entity("sensor", integration="ge_spot"),
    "octopus_buy_entity_id": _entity("event", integration="octopus_energy"),
    "octopus_buy_next_day_entity_id": _entity("event", integration="octopus_energy"),
    "octopus_sell_entity_id": _entity("event", integration="octopus_energy"),
    "octopus_sell_next_day_entity_id": _entity("event", integration="octopus_energy"),
    "nordpool_buy_entity_id": _entity("sensor", integration="nordpool"),
    "nordpool_sell_entity_id": _entity("sensor", integration="nordpool"),
    "stromligning_buy_current_price": _entity("sensor", integration="stromligning"),
    "stromligning_buy_tomorrow_available": _entity("binary_sensor", integration="stromligning"),
    "stromligning_buy_forecasts": _entity("sensor", integration="stromligning"),
    "stromligning_sell_current_price": _entity("sensor", integration="stromligning"),
    "stromligning_sell_tomorrow_available": _entity("binary_sensor", integration="stromligning"),
    "stromligning_sell_forecasts": _entity("sensor", integration="stromligning"),
    "stromligning_sell_distribution": _entity("sensor", integration="stromligning"),
    "stromligning_sell_electricity_tax": _entity("sensor", integration="stromligning"),
    "stromligning_sell_nettariff": _entity("sensor", integration="stromligning"),
    "stromligning_sell_systemtariff": _entity("sensor", integration="stromligning"),
    "stromligning_sell_surcharge": _entity("sensor", integration="stromligning"),
    # per kWh amounts the user enters in their own currency (never scaled)
    "refund": _number(0, MAX_PRICE_PER_KWH, 0.001, "{valuta_kwh}"),
    "sell_fee": _number(0, MAX_PRICE_PER_KWH, 0.001, "{valuta_kwh}"),
    "spot_vat": _number(0, 50, 0.1, "%"),
    "spot_surcharge": _number(0, MAX_PRICE_PER_KWH, 0.001, "{valuta_kwh}"),
    # solar / weather
    "production_entity_id": _entity("sensor", device_class="power"),
    # Solcast (its detailedHourly), or Forecast.Solar / Helios Forecast (their solar forecast for the Energy dashboard)
    "forecast_entity_id": _entity("sensor", integration=(SOLCAST_PLATFORM, *KEY_SEMANTICS)),
    "inverter_discharging_power_limit": _number(100, 100000, 100, "W"),
    "enable_selling_during_expensive_hours": BOOLEAN,
    "solar_export_limited": BOOLEAN,
    # -1 = use the hourly sell price
    "solar_sell_fixed_price": _number(-1, MAX_PRICE_PER_KWH, 0.01, "{valuta_kwh}"),
    "solarpower_use_before_minutes": _number(0, 180, 1, "min"),
    "max_to_current_hour": BOOLEAN,
    "allow_grid_charging_above_solar_available": _number(-10000, 10000, 10, "W"),
    "charging_single_phase_min_amp": _number(0, 32, 1, "A"),
    "charging_single_phase_max_amp": _number(0, 32, 1, "A"),
    "charging_three_phase_min_amp": _number(0, 32, 1, "A"),
    "hourly_service_entity_id": _entity("weather"),
    "daily_service_entity_id": _entity("weather"),
    "outdoor_temp_entity_id": _entity("sensor", device_class="temperature"),
    # notifications
    "efficiency_on_cable_plug_in": BOOLEAN,
    "preheating": BOOLEAN,
    "departure_readiness": BOOLEAN,
    "notify_charger_offline": BOOLEAN,
    "notify_cheap_power": BOOLEAN,
    "notify_manual_expensive": BOOLEAN,
    "notify_monthly_summary": BOOLEAN,
    "notify_site_limit": BOOLEAN,
    "notify_battery_full": BOOLEAN,
    "notify_level_stuck": BOOLEAN,
    "notify_charging_loss": BOOLEAN,
    "notify_live_status": BOOLEAN,
    # advanced / database
    "cron_interval": selector.SelectSelector(selector.SelectSelectorConfig(options=CRON_INTERVALS, mode=selector.SelectSelectorMode.DROPDOWN)),
    "dashboard": BOOLEAN,
    "dashboard_icon": selector.IconSelector(selector.IconSelectorConfig(placeholder=DEFAULT_DASHBOARD_ICON)),
    "enable_diagnostic_file_log": BOOLEAN,
    "power_values_db_data_to_save": _number(1, 100, 1, "d"),
    "solar_available_db_data_to_save": _number(1, 100, 1),
    "kwh_avg_prices_db_data_to_save": _number(1, 100, 1, "d"),
    "drive_efficiency_db_data_to_save": _number(1, 100, 1),
    "km_kwh_efficiency_db_data_to_save": _number(1, 100, 1),
    "charging_history_db_data_to_save": _number(1, 60, 1),
}
REQUIRED_KEYS = {
    "language",
    "price_country",
    "site_priority",
    "site_phase_order",
    "status_entity_id",
    "charger_power_entity_id",
    "kwh_meter_entity_id",
    "lifetime_kwh_meter_entity_id",
    "power_voltage",
    "charging_phases",
    "charging_max_amp",
    "charging_loss",
    "battery_size",
    "last_charging_hour_before_departure_buffer",
    "max_kwh_per_charge",
    "fewer_starts_max_cost",
    "powerwall_battery_size",
    "powerwall_charging_power_limit",
    "powerwall_discharging_power",
    "energidataservice_buy_entity_id",
    "energypriceforecast_buy_entity_id",
    "energypriceforecast_sell_entity_id",
    "spotforecast_buy_entity_id",
    "elprognos_buy_entity_id",
    "wattcast_buy_entity_id",
    "wattcast_forecast_entity_id",
    "epexspot_buy_entity_id",
    "epexspot_sell_entity_id",
    "gespot_buy_entity_id",
    "octopus_buy_entity_id",
    "octopus_buy_next_day_entity_id",
    "nordpool_buy_entity_id",
    "nordpool_sell_entity_id",
    "spot_vat",
    "spot_surcharge",
    "stromligning_buy_current_price",
    "refund",
    "sell_fee",
    "inverter_discharging_power_limit",
    "solar_sell_fixed_price",
    "solarpower_use_before_minutes",
    "allow_grid_charging_above_solar_available",
    "charging_single_phase_min_amp",
    "charging_single_phase_max_amp",
    "charging_three_phase_min_amp",
    "cron_interval",
    "power_values_db_data_to_save",
    "solar_available_db_data_to_save",
    "kwh_avg_prices_db_data_to_save",
    "drive_efficiency_db_data_to_save",
    "km_kwh_efficiency_db_data_to_save",
    "charging_history_db_data_to_save",
}
# a field shown only while a field of the same page has a value (Home Assistant 2026.11+); a hidden field is left out of
# the submitted form and keeps its saved value. The home battery's size and power only count with its power sensor (its
# level sensor stays shown: it is used without the power sensor too).
_HOME_BATTERY = {"field": "powerwall_watt_flow_entity_id", "operator": "exists"}
VISIBLE: dict[str, Any] = {
    "powerwall_battery_size": _HOME_BATTERY,
    "powerwall_charging_power_limit": _HOME_BATTERY,
    "powerwall_discharging_power": _HOME_BATTERY,
}
INT_KEYS = {
    "cron_interval",
    "site_priority",
    "last_charging_hour_before_departure_buffer",
    "solarpower_use_before_minutes",
    "power_values_db_data_to_save",
    "solar_available_db_data_to_save",
    "kwh_avg_prices_db_data_to_save",
    "drive_efficiency_db_data_to_save",
    "km_kwh_efficiency_db_data_to_save",
    "charging_history_db_data_to_save",
}


def _form_value(key: str, value: Any) -> Any:
    if key == "charging_loss":
        return round(min(float(value or 0.0), 0.0) * 100, 1)
    if key == "cron_interval":
        return str(int(value)) if value not in (None, "") else "5"
    if key in LIST_OPTION_KEYS:
        return list(value or [])
    return value


def _selector(key: str, currency: str | None) -> Any:
    """SELECTORS[key] with {valuta} and {valuta_kwh} in the unit replaced by the currency of Home Assistant."""
    field = SELECTORS[key]
    if isinstance(field, selector.NumberSelector) and "{valuta" in str(field.config.get("unit_of_measurement")):
        symbol = currency_symbol(currency) or "kr"
        unit = field.config["unit_of_measurement"].replace("{valuta_kwh}", f"{symbol}/kWh").replace("{valuta}", symbol)
        return selector.NumberSelector(selector.NumberSelectorConfig(**{**field.config, "unit_of_measurement": unit}))
    return field


def build_schema(
    keys: list[str], values: dict[str, Any], notify_services: list[str] | None = None, currency: str | None = None
) -> vol.Schema:
    schema: dict[Any, Any] = {}
    for key in keys:
        value = _form_value(key, values.get(key))
        if key == "notify_list":
            options = sorted({*(notify_services or []), *value})
            schema[vol.Optional(key, description={"suggested_value": value})] = selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, multiple=True, custom_value=True, mode=selector.SelectSelectorMode.DROPDOWN)
            )
        elif key in ENTITY_OPTION_KEYS:
            marker = vol.Required if key in REQUIRED_KEYS else vol.Optional
            schema[marker(key, description={"suggested_value": value or None})] = _selector(key, currency)
        elif key in LIST_OPTION_KEYS:
            schema[vol.Optional(key, description={"suggested_value": value})] = _selector(key, currency)
        elif key in EMPTY_IS_OFF_KEYS:
            schema[vol.Optional(key, description={"suggested_value": value or None})] = _selector(key, currency)
        elif key in REQUIRED_KEYS:
            # no value yet (the VAT and the surcharge of the wholesale prices have none to suggest): a required field without a default
            schema[vol.Required(key) if value is None else vol.Required(key, default=value)] = _selector(key, currency)
        elif key == "dashboard_icon":
            # no default: a cleared field is left out by the frontend, and a default would bring back the old icon
            schema[vol.Optional(key, description={"suggested_value": value or dashboard_icon(None)})] = _selector(key, currency)
        else:
            schema[vol.Optional(key, default=bool(value))] = _selector(key, currency)
    conditions = _conditions(keys)
    return vol.Schema(
        {(_with_visibility(marker, conditions[str(marker)]) if str(marker) in conditions else marker): field for marker, field in schema.items()}
    )


def _conditions(keys: list[str]) -> dict[str, Any]:
    """The visible conditions of the page's fields whose controlling field is on the same page (on another page the
    condition would read the controlling field as empty and hide the field)."""
    return {key: VISIBLE[key] for key in keys if key in VISIBLE and VISIBLE[key]["field"] in keys}


def _with_visibility(marker: Any, condition: Any) -> Any:
    """The same marker with a visible condition (the markers of homeassistant.data_entry_flow take one)."""
    cls = data_entry_flow.Required if isinstance(marker, vol.Required) else data_entry_flow.Optional
    return cls(marker.schema, default=marker.default, description=marker.description, visible=condition)


def hidden_fields(keys: list[str], user_input: dict[str, Any]) -> set[str]:
    """The page's fields that Home Assistant hid for this input and left out of it: they keep their saved value. The
    conditions are evaluated as Home Assistant does (equal to a value, or exists: neither missing nor empty); their
    controlling fields have no condition of their own."""
    hidden = set()
    for key, condition in _conditions(keys).items():
        value = user_input.get(condition["field"])
        shown = value not in (None, "") if condition.get("operator") == "exists" else value == condition["value"]
        if not shown:
            hidden.add(key)
    return hidden


def normalize_input(keys: list[str], user_input: dict[str, Any]) -> dict[str, Any]:
    """Convert form values to option values (cleared optional entities become ''); a hidden field is left out, so its
    saved value is kept."""
    result: dict[str, Any] = {}
    hidden = hidden_fields(keys, user_input)
    for key in keys:
        if key in hidden:
            continue
        value = user_input.get(key)
        if key in ENTITY_OPTION_KEYS:
            result[key] = value or ""
        elif key in LIST_OPTION_KEYS:
            result[key] = [item for item in (value or []) if item]
        elif key == "charging_loss":
            result[key] = round(min(float(value or 0.0), 0.0) / 100, 4)
        elif key in INT_KEYS:
            result[key] = int(float(value))
        elif key in EMPTY_IS_OFF_KEYS:
            result[key] = float(value or 0.0)
        elif key == "dashboard_icon":
            # a cleared field means the default icon; an invalid name is kept so validate_step can reject it
            result[key] = str(value or "").strip() or dashboard_icon(None)
        elif SELECTORS.get(key) is BOOLEAN:
            result[key] = bool(value)
        elif isinstance(value, (int, float)):
            result[key] = float(value)
        else:
            result[key] = value
    return result


def validate_step(step: str, values: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    if "dashboard_icon" in values and not DASHBOARD_ICON_RE.match(values["dashboard_icon"]):
        errors["dashboard_icon"] = "invalid_icon"
    if step == "ev":
        configured = [key for key in EV_REQUIRED if values.get(key)]
        if configured and len(configured) != len(EV_REQUIRED):
            errors["base"] = "ev_incomplete"
        elif values.get("simulate_battery_level_while_charging") and not configured:
            # the simulation corrects itself with the car's battery level
            errors["simulate_battery_level_while_charging"] = "simulation_needs_ev"
    if step == "solar" and values.get("forecast_entity_id") and not values.get("production_entity_id"):
        errors["production_entity_id"] = "production_required"
    if step == "solar_charging" and values["charging_single_phase_min_amp"] > values["charging_single_phase_max_amp"]:
        errors["charging_single_phase_min_amp"] = "min_above_max"
    return errors


def options_from_legacy(legacy: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Flatten a PyScript <prefix>_config.yaml into config entry options + initial entity values."""
    legacy = deepcopy(legacy)
    for old_path, new_path in CONFIG_KEYS_RENAMING.items():
        value = get_dict_value_with_path(legacy, old_path)
        if value is not None:
            set_dict_value_with_path(legacy, new_path, value)
            delete_dict_key_with_path(legacy, old_path)
    options = default_options()
    for key, path in OPTION_PATHS.items():
        value = get_dict_value_with_path(legacy, path)
        if value is None:
            continue
        if key in ENTITY_OPTION_KEYS:
            options[key] = value or ""
        elif key in LIST_OPTION_KEYS:
            options[key] = [e for e in value if e] if isinstance(value, list) else []
        elif key in INT_KEYS:
            options[key] = int(value)
        else:
            options[key] = value
    options["language"] = normalize_language(options.get("language"), "da")
    if str(options.get("cron_interval")) not in CRON_INTERVALS:
        options["cron_interval"] = 5
    # the PyScript configuration is older than every entry version: its 15 days of consumption history become 56
    options = upgrade_history_days(options, 0)
    settings = {}
    for key, info in NUMBER_SETTINGS.items():
        if info.get("config") and isinstance(value := get_dict_value_with_path(legacy, info["config"]), (int, float)):
            settings[key] = value
    return options, settings


SITE_SELECTORS: dict[str, Any] = {
    "fuse_l1": _number(6, 400, 1, "A"),
    "fuse_l2": _number(6, 400, 1, "A"),
    "fuse_l3": _number(6, 400, 1, "A"),
    "margin": _number(0, 20, 0.5, "A"),
    "voltage": _number(100, 480, 1, "V"),
    "phase_l1_entity_id": _entity("sensor", device_class=["current", "power", "apparent_power"]),
    "phase_l2_entity_id": _entity("sensor", device_class=["current", "power", "apparent_power"]),
    "phase_l3_entity_id": _entity("sensor", device_class=["current", "power", "apparent_power"]),
    "grid_power_entity_id": _entity("sensor", device_class="power"),
    "urgent_trip_hours": _number(0, 72, 1, "h"),
    "grid_available_entity_id": _entity("binary_sensor"),
    "offgrid_limit": _number(0, 400, 1, "A"),
}


def site_schema(values: dict[str, Any], battmind: bool = False) -> vol.Schema:
    """The site's page; battmind: BattMind's main fuse sets the fuses, margin, voltage and phase sensors (left out)."""
    schema: dict[Any, Any] = {}
    for key in SITE_FIELDS:
        if battmind and key in SITE_BATTMIND_FIELDS:
            continue
        if key.endswith("_entity_id"):
            schema[vol.Optional(key, description={"suggested_value": values.get(key) or None})] = SITE_SELECTORS[key]
        else:
            schema[vol.Required(key, default=values.get(key, SITE_DEFAULTS[key]))] = SITE_SELECTORS[key]
    return vol.Schema(schema)


def site_options(user_input: dict[str, Any], kept: dict[str, Any] | None = None) -> dict[str, Any]:
    """The site's options from its page. kept: only for the page without what BattMind's main fuse sets (site_battmind):
    those fields keep their values from there (the options so far, or BattMind's when the site is added), so the site has
    its own again when BattMind no longer protects the main fuse. On the full page a field left out is empty (a cleared
    phase sensor is not sent)."""
    kept = kept or {}
    options: dict[str, Any] = {}
    for key in SITE_FIELDS:
        value = kept.get(key) if key in SITE_BATTMIND_FIELDS and key in kept else user_input.get(key)
        if key.endswith("_entity_id"):
            options[key] = str(value or "").strip()
        elif key == "urgent_trip_hours":
            options[key] = int(float(value if value is not None else SITE_DEFAULTS[key]))
        else:
            options[key] = float(value if value is not None else SITE_DEFAULTS[key])
    return options

