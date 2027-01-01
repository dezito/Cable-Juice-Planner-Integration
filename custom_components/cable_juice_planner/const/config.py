from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from ..utils.helpers import get_dict_value_with_path, set_dict_value_with_path

# Sidebar icon of the generated dashboard: "<set>:<name>", e.g. mdi:ev-station
DEFAULT_DASHBOARD_ICON = "mdi:ev-station"
DASHBOARD_ICON_RE = re.compile(r"^[a-z0-9_-]+:[a-z0-9_-]+$")


def dashboard_icon(value: Any) -> str:
    """The sidebar icon to use: value when it is a valid icon name, otherwise the default."""
    icon = value.strip() if isinstance(value, str) else ""
    return icon if DASHBOARD_ICON_RE.match(icon) else DEFAULT_DASHBOARD_ICON


# Same nested layout as <prefix>_config.yaml in the PyScript version, so the ported
# algorithm reads CONFIG["charger"]["charging_max_amp"] etc. unchanged. Values the
# dashboard changes at runtime are entities (see the *_SETTINGS dicts below); their
# defaults stay here because the algorithm falls back to them.
DEFAULT_CONFIG: dict[str, Any] = {
    "charger": {
        "entity_ids": {
            "status_entity_id": "",
            "charger_power_entity_id": "",
            "kwh_meter_entity_id": "",
            "lifetime_kwh_meter_entity_id": "",
            "enabled_entity_id": "",
            "cable_connected_entity_id": "",
        },
        "power_voltage": 230.0,
        "charging_phases": 3.0,
        "charging_max_amp": 16.0,
        "charging_loss": -0.05,
        # the user says this charger is alone on its circuit: a stop then sets the circuit limit to 0 A as well (Easee resets
        # the charger's own limit to max at every plug-in, but not the circuit's). Off: the circuit stays open at a stop
        "close_circuit_on_stop": False,
    },
    "cron_interval": 5,
    "dashboard": True,
    "dashboard_icon": DEFAULT_DASHBOARD_ICON,
    "database": {
        # 8 weeks: the consumption forecast reads the same weekday's rows of an hour once there are enough (utils/consumption_history.py)
        "power_values_db_data_to_save": 56,
        "solar_available_db_data_to_save": 10,
        "kwh_avg_prices_db_data_to_save": 15,
        "drive_efficiency_db_data_to_save": 15,
        "km_kwh_efficiency_db_data_to_save": 15,
        "charging_history_db_data_to_save": 12,
    },
    "enable_diagnostic_file_log": False,
    "ev_car": {
        "entity_ids": {
            "climate_entity_id": "",
            "odometer_entity_id": "",
            "estimated_battery_range_entity_id": "",
            "usable_battery_level_entity_id": "",
            "charge_port_door_entity_id": "",
            "charge_cable_entity_id": "",
            "charging_limit_entity_id": "",
            "location_entity_id": "",
            "last_update_entity_id": "",
        },
        # battery level rises with the charger's kWh meter between the car's slow updates (engine/battery.py)
        "simulate_battery_level_while_charging": False,
        # read the car's cable and location sensor again when a plug-in is seen on a shared charger (charger_unit.py)
        "reread_at_plugin": False,
        "battery_size": 75.0,
        "min_daily_battery_level": 30.0,
        "min_trip_battery_level": 25.0,
        "min_charge_limit_battery_level": 50.0,
        "max_recommended_charge_limit_battery_level": 90.0,
        "very_cheap_grid_charging_max_battery_level": 70.0,
        "ultra_cheap_grid_charging_max_battery_level": 90.0,
        "typical_daily_distance_non_working_day": 50.0,
        "workday_distance_needed_monday": 50.0,
        "workday_distance_needed_tuesday": 50.0,
        "workday_distance_needed_wednesday": 50.0,
        "workday_distance_needed_thursday": 50.0,
        "workday_distance_needed_friday": 50.0,
        "workday_distance_needed_saturday": 50.0,
        "workday_distance_needed_sunday": 50.0,
        "last_charging_hour_before_departure_buffer": 2,
        # at most this many kWh from the charger's kWh meter from plug-in to unplug; 0 = no limit (engine/control/connection_kwh.py)
        "max_kwh_per_charge": 0.0,
        # the most fewer, longer charging blocks may cost extra per charge, in the user's own currency (never scaled; 0 = off,
        # engine/planner/blocks.py)
        "fewer_starts_max_cost": 0.0,
        # a company car whose charging at home is reimbursed, per kWh in the user's own currency (never scaled); 0: off (engine/history/company_car.py)
        "company_car_rate": 0.0,
    },
    "forecast": {
        "entity_ids": {
            "hourly_service_entity_id": "",
            "daily_service_entity_id": "",
            "outdoor_temp_entity_id": "",
        }
    },
    "home": {
        "entity_ids": {
            "power_consumption_entity_id": "",
            "powerwall_watt_flow_entity_id": "",
            "powerwall_battery_level_entity_id": "",
            "ignore_consumption_from_entity_ids": [],
        },
        "power_consumption_entity_id_include_powerwall_charging": False,
        "power_consumption_entity_id_include_powerwall_discharging": False,
        "invert_powerwall_watt_flow_entity_id": False,
        # also leave out the power of the chargers of the other cars (found at start, see utils/chargers.py)
        "ignore_cjp_chargers": True,
        # the house consumption sensor includes this car's charger (it is then subtracted). False: the charger is on its own
        # meter, so its power is added to the house consumption instead (engine/energy/power.py), and the other cars and
        # BattMind don't subtract it either (utils/chargers.py, BattMind utils/cjp.py)
        "charger_in_house_meter": True,
        # the chargers of the cars behind this one, also when they are not added automatically (set by the coordinator, not an
        # option): the only left-out sensors that are checked for a hung reading (engine/energy/power.py)
        "charger_entity_ids": [],
    },
    "language": "da",
    "notification": {
        "efficiency_on_cable_plug_in": True,
        "preheating": True,
        "departure_readiness": True,
        "notify_charger_offline": True,
        "notify_cheap_power": True,
        "notify_manual_expensive": True,
        "notify_monthly_summary": True,
        "notify_site_limit": True,
        "notify_battery_full": True,
        # the car's own level does not change although the charger counted a good part of the battery (a notice only; user decision: on)
        "notify_level_stuck": True,
        "notify_charging_loss": True,
        # one live notification (iPhone Live Activity / Android Live Update) for the charging; on by default (user decision), like the
        # other notifications. Only sent to the Companion App services, so a setup without one sends nothing
        "notify_live_status": True,
    },
    "notify_list": [],
    "prices": {
        "entity_ids": {
            "energidataservice_buy_entity_id": "",
            "energidataservice_sell_entity_id": "",
            "energypriceforecast_buy_entity_id": "",
            "energypriceforecast_sell_entity_id": "",
            "spotforecast_buy_entity_id": "",
            "elprognos_buy_entity_id": "",
            "wattcast_buy_entity_id": "",
            "wattcast_forecast_entity_id": "",
            "epexspot_buy_entity_id": "",
            "epexspot_sell_entity_id": "",
            "gespot_buy_entity_id": "",
            "octopus_buy_entity_id": "",
            "octopus_buy_next_day_entity_id": "",
            "octopus_sell_entity_id": "",
            "octopus_sell_next_day_entity_id": "",
            "nordpool_buy_entity_id": "",
            "nordpool_sell_entity_id": "",
            "stromligning_buy_current_price": "",
            "stromligning_buy_tomorrow_available": "",
            "stromligning_buy_forecasts": "",
            "stromligning_sell_current_price": "",
            "stromligning_sell_tomorrow_available": "",
            "stromligning_sell_forecasts": "",
            "stromligning_sell_distribution": "",
            "stromligning_sell_electricity_tax": "",
            "stromligning_sell_nettariff": "",
            "stromligning_sell_systemtariff": "",
            "stromligning_sell_surcharge": "",
        },
        "refund": 0.0,
        "sell_fee": 0.03,
        # the VAT (%) and the surcharge per kWh (grid fee, taxes, margin) added to the wholesale price of the spot forecast providers:
        # none by default, a buy price without them would be too low, so they must be set
        "spot_vat": None,
        "spot_surcharge": None,
        "country": "DK",  # ISO 3166-1 alpha-2: the country of the prices (the country page of the flow and General); Denmark for entries from before it
        # not a page of the flow: set when the entry is made from the unit of the price sensors (const/base.py price_scale)
        "price_scale": 1.0,
    },
    "solar": {
        "entity_ids": {
            "production_entity_id": "",
            "forecast_entity_id": "",
        },
        "solarpower_use_before_minutes": 15,
        "max_to_current_hour": False,
        "allow_grid_charging_above_solar_available": -100.0,
        "charging_single_phase_min_amp": 6.0,
        "charging_single_phase_max_amp": 16.0,
        "charging_three_phase_min_amp": 5.0,
        "production_price": -1.0,
        "ev_charge_after_powerwall_battery_level": 0.0,
        "powerwall_battery_size": 10.0,
        "inverter_discharging_power_limit": 5000.0,
        "powerwall_charging_power_limit": 5000.0,
        "powerwall_discharging_power": 5000.0,
        "enable_selling_during_expensive_hours": True,
        # the system limits its export (zero export or a cap): the sun can be cut to the load, the car is tested on it (control/curtailment.py).
        # BattMind's option of the same name is the master when it is installed (user decision: a fixed setup, so only here, off by default)
        "export_limited": False,
    },
    # load balancing with the other cars of the site (only used when a site entry exists)
    "site": {
        "priority": 1,
        "phase_order": "L1-L2-L3",
        # whether the site's phase sensors measure this car's charger. False: the charger is on its own meter, so the phase
        # sensors do not include it; load balancing adds its draw to the measured phases (never less protection)
        "charger_in_phase_meter": True,
    },
}

# Old path -> new path in the PyScript config (applied on import)
CONFIG_KEYS_RENAMING = {
    "home.ignore_consumption_from_entity_id": "home.ignore_consumption_from_entity_ids",
    "ev_car.daily_drive_distance": "ev_car.typical_daily_distance_non_working_day",
    "charger.entity_ids.dynamic_circuit_limit": "charger.entity_ids.dynamic_circuit_limit_entity_id",
    "prices.entity_ids.power_prices_entity_id": "prices.entity_ids.energidataservice_buy_entity_id",
    # the PyScript key of the charger power sensor was misspelled
    "charger.entity_ids.power_consumtion_entity_id": "charger.entity_ids.charger_power_entity_id",
}

# Config flow option key -> path in DEFAULT_CONFIG
OPTION_PATHS: dict[str, str] = {
    "language": "language",
    # charger
    "status_entity_id": "charger.entity_ids.status_entity_id",
    "charger_power_entity_id": "charger.entity_ids.charger_power_entity_id",
    "kwh_meter_entity_id": "charger.entity_ids.kwh_meter_entity_id",
    "lifetime_kwh_meter_entity_id": "charger.entity_ids.lifetime_kwh_meter_entity_id",
    "enabled_entity_id": "charger.entity_ids.enabled_entity_id",
    "cable_connected_entity_id": "charger.entity_ids.cable_connected_entity_id",
    "power_voltage": "charger.power_voltage",
    "charging_phases": "charger.charging_phases",
    "charging_max_amp": "charger.charging_max_amp",
    "charging_loss": "charger.charging_loss",
    "close_circuit_on_stop": "charger.close_circuit_on_stop",
    # ev
    "usable_battery_level_entity_id": "ev_car.entity_ids.usable_battery_level_entity_id",
    "simulate_battery_level_while_charging": "ev_car.simulate_battery_level_while_charging",
    "estimated_battery_range_entity_id": "ev_car.entity_ids.estimated_battery_range_entity_id",
    "odometer_entity_id": "ev_car.entity_ids.odometer_entity_id",
    "charge_port_door_entity_id": "ev_car.entity_ids.charge_port_door_entity_id",
    "charge_cable_entity_id": "ev_car.entity_ids.charge_cable_entity_id",
    "charging_limit_entity_id": "ev_car.entity_ids.charging_limit_entity_id",
    "location_entity_id": "ev_car.entity_ids.location_entity_id",
    "last_update_entity_id": "ev_car.entity_ids.last_update_entity_id",
    "reread_at_plugin": "ev_car.reread_at_plugin",
    "climate_entity_id": "ev_car.entity_ids.climate_entity_id",
    "battery_size": "ev_car.battery_size",
    "last_charging_hour_before_departure_buffer": "ev_car.last_charging_hour_before_departure_buffer",
    "max_kwh_per_charge": "ev_car.max_kwh_per_charge",
    "fewer_starts_max_cost": "ev_car.fewer_starts_max_cost",
    "company_car_rate": "ev_car.company_car_rate",
    # home
    "power_consumption_entity_id": "home.entity_ids.power_consumption_entity_id",
    "power_consumption_entity_id_include_powerwall_charging": "home.power_consumption_entity_id_include_powerwall_charging",
    "power_consumption_entity_id_include_powerwall_discharging": "home.power_consumption_entity_id_include_powerwall_discharging",
    "ignore_consumption_from_entity_ids": "home.entity_ids.ignore_consumption_from_entity_ids",
    "ignore_cjp_chargers": "home.ignore_cjp_chargers",
    "charger_in_house_meter": "home.charger_in_house_meter",
    "powerwall_watt_flow_entity_id": "home.entity_ids.powerwall_watt_flow_entity_id",
    "invert_powerwall_watt_flow_entity_id": "home.invert_powerwall_watt_flow_entity_id",
    "powerwall_battery_level_entity_id": "home.entity_ids.powerwall_battery_level_entity_id",
    "powerwall_battery_size": "solar.powerwall_battery_size",
    "powerwall_charging_power_limit": "solar.powerwall_charging_power_limit",
    "powerwall_discharging_power": "solar.powerwall_discharging_power",
    # prices
    "energidataservice_buy_entity_id": "prices.entity_ids.energidataservice_buy_entity_id",
    "energidataservice_sell_entity_id": "prices.entity_ids.energidataservice_sell_entity_id",
    "energypriceforecast_buy_entity_id": "prices.entity_ids.energypriceforecast_buy_entity_id",
    "energypriceforecast_sell_entity_id": "prices.entity_ids.energypriceforecast_sell_entity_id",
    "spotforecast_buy_entity_id": "prices.entity_ids.spotforecast_buy_entity_id",
    "elprognos_buy_entity_id": "prices.entity_ids.elprognos_buy_entity_id",
    "wattcast_buy_entity_id": "prices.entity_ids.wattcast_buy_entity_id",
    "wattcast_forecast_entity_id": "prices.entity_ids.wattcast_forecast_entity_id",
    "epexspot_buy_entity_id": "prices.entity_ids.epexspot_buy_entity_id",
    "epexspot_sell_entity_id": "prices.entity_ids.epexspot_sell_entity_id",
    "gespot_buy_entity_id": "prices.entity_ids.gespot_buy_entity_id",
    "octopus_buy_entity_id": "prices.entity_ids.octopus_buy_entity_id",
    "octopus_buy_next_day_entity_id": "prices.entity_ids.octopus_buy_next_day_entity_id",
    "octopus_sell_entity_id": "prices.entity_ids.octopus_sell_entity_id",
    "octopus_sell_next_day_entity_id": "prices.entity_ids.octopus_sell_next_day_entity_id",
    "nordpool_buy_entity_id": "prices.entity_ids.nordpool_buy_entity_id",
    "nordpool_sell_entity_id": "prices.entity_ids.nordpool_sell_entity_id",
    "stromligning_buy_current_price": "prices.entity_ids.stromligning_buy_current_price",
    "stromligning_buy_tomorrow_available": "prices.entity_ids.stromligning_buy_tomorrow_available",
    "stromligning_buy_forecasts": "prices.entity_ids.stromligning_buy_forecasts",
    "stromligning_sell_current_price": "prices.entity_ids.stromligning_sell_current_price",
    "stromligning_sell_tomorrow_available": "prices.entity_ids.stromligning_sell_tomorrow_available",
    "stromligning_sell_forecasts": "prices.entity_ids.stromligning_sell_forecasts",
    "stromligning_sell_distribution": "prices.entity_ids.stromligning_sell_distribution",
    "stromligning_sell_electricity_tax": "prices.entity_ids.stromligning_sell_electricity_tax",
    "stromligning_sell_nettariff": "prices.entity_ids.stromligning_sell_nettariff",
    "stromligning_sell_systemtariff": "prices.entity_ids.stromligning_sell_systemtariff",
    "stromligning_sell_surcharge": "prices.entity_ids.stromligning_sell_surcharge",
    "refund": "prices.refund",
    "spot_vat": "prices.spot_vat",
    "spot_surcharge": "prices.spot_surcharge",
    "sell_fee": "prices.sell_fee",
    "price_country": "prices.country",
    "price_scale": "prices.price_scale",
    # solar
    "production_entity_id": "solar.entity_ids.production_entity_id",
    "forecast_entity_id": "solar.entity_ids.forecast_entity_id",
    "inverter_discharging_power_limit": "solar.inverter_discharging_power_limit",
    "enable_selling_during_expensive_hours": "solar.enable_selling_during_expensive_hours",
    "solar_export_limited": "solar.export_limited",
    "solar_sell_fixed_price": "solar.production_price",
    "solarpower_use_before_minutes": "solar.solarpower_use_before_minutes",
    "max_to_current_hour": "solar.max_to_current_hour",
    "allow_grid_charging_above_solar_available": "solar.allow_grid_charging_above_solar_available",
    "charging_single_phase_min_amp": "solar.charging_single_phase_min_amp",
    "charging_single_phase_max_amp": "solar.charging_single_phase_max_amp",
    "charging_three_phase_min_amp": "solar.charging_three_phase_min_amp",
    # weather
    "hourly_service_entity_id": "forecast.entity_ids.hourly_service_entity_id",
    "daily_service_entity_id": "forecast.entity_ids.daily_service_entity_id",
    "outdoor_temp_entity_id": "forecast.entity_ids.outdoor_temp_entity_id",
    # notifications
    "notify_list": "notify_list",
    "efficiency_on_cable_plug_in": "notification.efficiency_on_cable_plug_in",
    "preheating": "notification.preheating",
    "departure_readiness": "notification.departure_readiness",
    "notify_charger_offline": "notification.notify_charger_offline",
    "notify_cheap_power": "notification.notify_cheap_power",
    "notify_manual_expensive": "notification.notify_manual_expensive",
    "notify_monthly_summary": "notification.notify_monthly_summary",
    "notify_site_limit": "notification.notify_site_limit",
    "notify_battery_full": "notification.notify_battery_full",
    "notify_level_stuck": "notification.notify_level_stuck",
    "notify_charging_loss": "notification.notify_charging_loss",
    "notify_live_status": "notification.notify_live_status",
    # advanced / database
    "cron_interval": "cron_interval",
    "dashboard": "dashboard",
    "dashboard_icon": "dashboard_icon",
    "enable_diagnostic_file_log": "enable_diagnostic_file_log",
    "site_priority": "site.priority",
    "site_phase_order": "site.phase_order",
    "charger_in_phase_meter": "site.charger_in_phase_meter",
    "power_values_db_data_to_save": "database.power_values_db_data_to_save",
    "solar_available_db_data_to_save": "database.solar_available_db_data_to_save",
    "kwh_avg_prices_db_data_to_save": "database.kwh_avg_prices_db_data_to_save",
    "drive_efficiency_db_data_to_save": "database.drive_efficiency_db_data_to_save",
    "km_kwh_efficiency_db_data_to_save": "database.km_kwh_efficiency_db_data_to_save",
    "charging_history_db_data_to_save": "database.charging_history_db_data_to_save",
}

# Config/options flow pages: step id -> option keys shown on that page
FLOW_STEPS: dict[str, list[str]] = {
    "general": ["language", "price_country", "dashboard_icon"],
    "charger": [
        "status_entity_id",
        "charger_power_entity_id",
        "kwh_meter_entity_id",
        "lifetime_kwh_meter_entity_id",
        "enabled_entity_id",
        "cable_connected_entity_id",
    ],
    "charger_specs": ["power_voltage", "charging_phases", "charging_max_amp", "charging_loss", "close_circuit_on_stop"],
    "load_balancing": ["site_priority", "site_phase_order", "charger_in_phase_meter"],
    "ev": [
        "usable_battery_level_entity_id",
        "simulate_battery_level_while_charging",
        "estimated_battery_range_entity_id",
        "odometer_entity_id",
        "charge_port_door_entity_id",
        "charge_cable_entity_id",
        "charging_limit_entity_id",
        "location_entity_id",
        "last_update_entity_id",
        "reread_at_plugin",
        "climate_entity_id",
    ],
    "ev_specs": ["battery_size", "last_charging_hour_before_departure_buffer", "max_kwh_per_charge", "fewer_starts_max_cost", "company_car_rate"],
    "home": [
        "power_consumption_entity_id",
        "ignore_consumption_from_entity_ids",
        "charger_in_house_meter",
        "ignore_cjp_chargers",
    ],
    "powerwall": [
        "powerwall_watt_flow_entity_id",
        "powerwall_battery_level_entity_id",
        "powerwall_battery_size",
        "powerwall_charging_power_limit",
        "powerwall_discharging_power",
    ],
    # suggested from the recorder after the battery and the consumption sensors were chosen (flow/detection.py)
    "detection_review": [
        "invert_powerwall_watt_flow_entity_id",
        "power_consumption_entity_id_include_powerwall_charging",
        "power_consumption_entity_id_include_powerwall_discharging",
    ],
    "prices_energidataservice": ["energidataservice_buy_entity_id", "energidataservice_sell_entity_id"],
    "prices_energypriceforecast": ["energypriceforecast_buy_entity_id", "energypriceforecast_sell_entity_id"],
    "prices_spotforecast": ["spotforecast_buy_entity_id"],
    "prices_elprognos": ["elprognos_buy_entity_id"],
    "prices_wattcast": ["wattcast_buy_entity_id", "wattcast_forecast_entity_id"],
    "prices_epexspot": ["epexspot_buy_entity_id", "epexspot_sell_entity_id"],
    "prices_gespot": ["gespot_buy_entity_id"],
    "prices_octopus": ["octopus_buy_entity_id", "octopus_buy_next_day_entity_id", "octopus_sell_entity_id", "octopus_sell_next_day_entity_id"],
    "prices_nordpool": ["nordpool_buy_entity_id", "nordpool_sell_entity_id"],
    "prices_stromligning": [
        "stromligning_buy_current_price",
        "stromligning_buy_tomorrow_available",
        "stromligning_buy_forecasts",
        "stromligning_sell_current_price",
        "stromligning_sell_tomorrow_available",
        "stromligning_sell_forecasts",
    ],
    "prices_stromligning_tariffs": [
        "stromligning_sell_distribution",
        "stromligning_sell_electricity_tax",
        "stromligning_sell_nettariff",
        "stromligning_sell_systemtariff",
        "stromligning_sell_surcharge",
    ],
    "price_fees": ["refund", "sell_fee"],
    "solar": ["production_entity_id", "forecast_entity_id", "inverter_discharging_power_limit", "enable_selling_during_expensive_hours", "solar_export_limited", "solar_sell_fixed_price"],
    "solar_charging": [
        "solarpower_use_before_minutes",
        "max_to_current_hour",
        "allow_grid_charging_above_solar_available",
        "charging_single_phase_min_amp",
        "charging_single_phase_max_amp",
        "charging_three_phase_min_amp",
    ],
    "weather": ["hourly_service_entity_id", "daily_service_entity_id", "outdoor_temp_entity_id"],
    "notifications": [
        "notify_list", "efficiency_on_cable_plug_in", "preheating", "departure_readiness", "notify_charger_offline", "notify_cheap_power",
        "notify_manual_expensive", "notify_monthly_summary", "notify_site_limit", "notify_battery_full", "notify_level_stuck", "notify_charging_loss", "notify_live_status",
    ],
    "advanced": ["cron_interval", "dashboard", "enable_diagnostic_file_log"],
    "database": [
        "power_values_db_data_to_save",
        "solar_available_db_data_to_save",
        "kwh_avg_prices_db_data_to_save",
        "drive_efficiency_db_data_to_save",
        "km_kwh_efficiency_db_data_to_save",
        "charging_history_db_data_to_save",
    ],
}

PRICE_PROVIDER_KEYS: dict[str, list[str]] = {
    "energidataservice": FLOW_STEPS["prices_energidataservice"],
    "energypriceforecast": FLOW_STEPS["prices_energypriceforecast"],
    "spotforecast": FLOW_STEPS["prices_spotforecast"],
    "elprognos": FLOW_STEPS["prices_elprognos"],
    "wattcast": FLOW_STEPS["prices_wattcast"],
    "epexspot": FLOW_STEPS["prices_epexspot"],
    "gespot": FLOW_STEPS["prices_gespot"],
    "octopus": FLOW_STEPS["prices_octopus"],
    "nordpool": FLOW_STEPS["prices_nordpool"],
    "stromligning": FLOW_STEPS["prices_stromligning"] + FLOW_STEPS["prices_stromligning_tariffs"],
}

# Options flow menu -> pages walked through in order
OPTIONS_MENU: dict[str, list[str]] = {
    "general": ["general"],
    "charger": ["charger", "charger_specs", "load_balancing"],
    "ev": ["ev", "ev_specs"],
    "home": ["home", "powerwall", "detection_review"],
    "prices": ["price_provider", "prices_energidataservice", "prices_energypriceforecast", "prices_spotforecast", "prices_elprognos", "prices_wattcast", "prices_epexspot", "prices_gespot", "prices_octopus", "prices_nordpool", "prices_stromligning", "prices_stromligning_tariffs", "price_fees"],
    "solar": ["solar_forecast_source", "solar", "solar_charging", "weather"],
    "notifications": ["notifications"],
    "advanced": ["advanced", "database"],
}

# Option keys holding a number that can be left empty: empty is off (0)
EMPTY_IS_OFF_KEYS = {"company_car_rate"}
# Option keys holding a list of entity ids / services
LIST_OPTION_KEYS = {"ignore_consumption_from_entity_ids", "notify_list"}
# Option keys holding a single entity id ("" when not configured)
ENTITY_OPTION_KEYS = {key for key, path in OPTION_PATHS.items() if ".entity_ids." in path} - LIST_OPTION_KEYS


def default_options() -> dict[str, Any]:
    """Flat option dict with the default value for every config flow key."""
    return {key: deepcopy(get_dict_value_with_path(DEFAULT_CONFIG, path)) for key, path in OPTION_PATHS.items()}


# Options that no longer exist; old backups and stored options may still hold them
REMOVED_OPTION_KEYS = ("testing_mode", "co2_entity_id")


def strip_removed_options(options: dict[str, Any]) -> dict[str, Any]:
    """The options without the keys of removed settings (they are never read, so they would only linger)."""
    return {key: value for key, value in options.items() if key not in REMOVED_OPTION_KEYS}


# Options that were renamed (old name -> new name); old backups and not yet migrated entries still use the old name
RENAMED_OPTION_KEYS = {"power_consumtion_entity_id": "charger_power_entity_id"}


def upgrade_options(options: dict[str, Any]) -> dict[str, Any]:
    """Stored options (an entry, a backup) in the current form: removed options dropped, renamed ones under the new name.

    If both names are there, the new one wins, unless it is empty (the form defaults are an empty string).
    """
    upgraded = strip_removed_options(options)
    for old, new in RENAMED_OPTION_KEYS.items():
        if old in upgraded:
            value = upgraded.pop(old)
            if upgraded.get(new) in (None, ""):
                upgraded[new] = value
    return upgraded


# The entry minor version (and "options_version" of a backup) from which a stored consumption history length is the user's:
# before it, 15 was the default and becomes 56 (the forecast reads the same weekday; user decision: a 15 chosen on purpose
# cannot be told from it). Not in upgrade_options(), which runs on every save: a 15 set after the upgrade is never changed.
HISTORY_DAYS_VERSION = 8
OLD_POWER_VALUES_DAYS = 15


def upgrade_history_days(options: dict[str, Any], version: int) -> dict[str, Any]:
    """Options stored before HISTORY_DAYS_VERSION (version: the minor version they were stored with) with the old default
    consumption history of 15 days: 56 days."""
    options = dict(options)
    key = "power_values_db_data_to_save"
    if version < HISTORY_DAYS_VERSION and options.get(key) == OLD_POWER_VALUES_DAYS:
        options[key] = DEFAULT_CONFIG["database"][key]
    return options


def build_config(options: dict[str, Any]) -> dict[str, Any]:
    """Build the nested CONFIG dict from flat config entry options."""
    config = deepcopy(DEFAULT_CONFIG)
    for key, path in OPTION_PATHS.items():
        if key in options and options[key] is not None:
            set_dict_value_with_path(config, path, deepcopy(options[key]))
    # the car's own values, never above the limits of its charger: the one place the two meet, every reader of
    # CONFIG["charger"] gets the result
    for key, limit_key in CHARGER_LIMIT_KEYS.items():
        config["charger"][key] = limited_by_charger(config["charger"][key], options.get(limit_key))
    return config


# car option -> the copy of its default charger's limit (charger_unit.py writes it, absent: the charger sets no limit)
CHARGER_LIMIT_KEYS = {"charging_phases": "charger_limit_phases", "charging_max_amp": "charger_limit_max_amp"}


def limited_by_charger(value, limit):
    """value, lowered to the charger's limit when it has one. A missing or unusable limit changes nothing."""
    try:
        number = float(limit)
        return min(value, type(value)(number)) if number > 0 else value
    except (TypeError, ValueError, OverflowError):
        return value


def is_charger_configured(config: dict) -> bool:
    ids = config["charger"]["entity_ids"]
    return bool(ids["kwh_meter_entity_id"] and ids["lifetime_kwh_meter_entity_id"] and ids["charger_power_entity_id"] and ids["status_entity_id"])


def is_solar_configured(config: dict) -> bool:
    return bool(config["solar"]["entity_ids"]["production_entity_id"])


def is_powerwall_configured(config: dict) -> bool:
    return bool(config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"])


def is_ev_configured(config: dict) -> bool:
    ids = config["ev_car"]["entity_ids"]
    return bool(ids["odometer_entity_id"] and ids["estimated_battery_range_entity_id"] and ids["usable_battery_level_entity_id"])


def is_public_charging_configured(config: dict) -> bool:
    """Public charging is only detected with the car's location (the charger can't tell home from away)."""
    return is_ev_configured(config) and bool(config["ev_car"]["entity_ids"]["location_entity_id"].strip())


def is_company_car(config: dict) -> bool:
    """A rate per kWh is set for the charging at home (engine/history/company_car.py)."""
    rate = config["ev_car"].get("company_car_rate")
    return isinstance(rate, (int, float)) and rate > 0


def hidden_settings(config: dict) -> tuple[str, ...]:
    """Number settings the dashboard and the help texts leave out for this configuration.

    min_charge_limit_battery_level only limits the car's charge limit entity (the max
    recommended limit stays: the plan charges up to it with or without that entity).
    """
    return () if config["ev_car"]["entity_ids"]["charging_limit_entity_id"] else ("min_charge_limit_battery_level",)


def is_battery_simulation_enabled(config: dict) -> bool:
    return is_ev_configured(config) and bool(config["ev_car"].get("simulate_battery_level_while_charging"))
