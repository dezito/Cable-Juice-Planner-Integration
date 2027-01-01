from __future__ import annotations

import datetime
from typing import Any
from .base import WEEKDAYS

# --------------------------------------------------------------------------- #
# Settings entities (the former input_* helpers)
# --------------------------------------------------------------------------- #
# "requires": ev / no_ev / public_charging (car + location) / virtual_battery_level / solar / powerwall /
# powerwall_level -> the entity is only created for that configuration (like init() pruned DEFAULT_ENTITIES).
# "config": path in CONFIG with the initial value (the PyScript version wrote these
# from the config file into the helpers at every start).
# Values are restored on restart and migrated once from input_*.<legacy prefix>_<key>.

SWITCH_SETTINGS: dict[str, dict[str, Any]] = {
    "forced_charging_daily_battery_level": {"default": False},
    "allow_manual_charging_now": {"default": False},
    "allow_manual_charging_solar": {"default": False},
    "solar_charging": {"default": True, "requires": "solar"},
    # solar charging goes from 1 to 3 phases only when the surplus lasts (damp_solar_phases); on by default (user decision)
    "solar_phase_damping": {"default": True, "requires": "solar"},
    # solar charging waits before a stop for too little surplus (can buy grid power) and before the start after it; on by
    # default (user decision)
    "solar_start_stop_damping": {"default": True, "requires": "solar"},
    "cheap_grid_charging": {"default": False},
    "learn_driving_distance": {"default": True, "requires": "ev"},
    "workplan_charging": {"default": False},
    # off: the plan counts on no driving on the days without work (on by default: that is what it always did)
    "offday_driving": {"default": True},
    # nothing from the grid between quiet_hours_start and quiet_hours_end (engine/planner/hour_rules.py)
    "quiet_hours": {"default": False},
    # as few of them as it takes when a departure would not be reached without them; on by default (user decision)
    "quiet_hours_charge_when_needed": {"default": True},
    # the plan uses the earlier of the entered and the learned departure and the later homecoming (engine/workplan.py)
    "learn_departure_time": {"default": False},
    # the plan's driving at the forecast outdoor temperature, never more km/kWh than learned (engine/temperature_efficiency.py)
    "temperature_efficiency": {"default": True, "requires": "ev"},
    "trip_preheat": {"default": False},
    **{f"workday_{day}": {"default": False} for day in WEEKDAYS},
    **{f"preheat_{day}": {"default": False} for day in WEEKDAYS},
    "calculate_charging_loss": {"default": False},
    # the plan uses the continuously measured charging loss instead of the configured one
    "use_measured_charging_loss": {"default": False, "requires": "ev"},
    # also without a car integration (the virtual EV has its own learner, engine/soc_power.py)
    "learn_soc_charge_power": {"default": True},
    "powerwall_discharge_above_needed": {
        "default": False,
        "requires": "powerwall_level",
    },
    # correct the price forecast with its measured bias (engine/analysis)
    "price_forecast_correction": {"default": True},
    # the house consumption and km/kWh use the forecast type that hit best lately (engine/analysis)
    "auto_forecast_type": {"default": True},
    # What-if smart charging days when what_if_day_selection is "selected": the day the car leaves
    **{f"what_if_day_{day}": {"default": False} for day in WEEKDAYS},
}


def _level(
    default: float, config: str | None = None, icon_min: int = 10
) -> dict[str, Any]:
    return {
        "min": icon_min,
        "max": 100,
        "step": 5,
        "mode": "box",
        "unit": "%",
        "default": default,
        "config": config,
    }


def _distance(config: str) -> dict[str, Any]:
    return {
        "min": 0,
        "max": 500,
        "step": 5,
        "mode": "box",
        "unit": "{distance}",
        "default": 50.0,
        "config": config,
    }


NUMBER_SETTINGS: dict[str, dict[str, Any]] = {
    "preheat_minutes_before": {
        "min": 0,
        "max": 60,
        "step": 5,
        "mode": "slider",
        "unit": "min",
        "default": 0.0,
    },
    "typical_daily_distance": _distance(
        "ev_car.typical_daily_distance_non_working_day"
    ),
    **{
        f"workday_distance_needed_{day}": _distance(
            f"ev_car.workday_distance_needed_{day}"
        )
        for day in WEEKDAYS
    },
    "min_daily_battery_level": _level(30.0, "ev_car.min_daily_battery_level"),
    "min_trip_battery_level": _level(25.0, "ev_car.min_trip_battery_level"),
    "min_charge_limit_battery_level": _level(
        50.0, "ev_car.min_charge_limit_battery_level"
    ),
    "max_recommended_charge_limit_battery_level": _level(
        90.0, "ev_car.max_recommended_charge_limit_battery_level"
    ),
    "very_cheap_grid_charging_max_battery_level": _level(
        70.0, "ev_car.very_cheap_grid_charging_max_battery_level"
    ),
    "ultra_cheap_grid_charging_max_battery_level": _level(
        90.0, "ev_car.ultra_cheap_grid_charging_max_battery_level"
    ),
    # without a car integration the battery level the user enters, with one and
    # simulate_battery_level_while_charging the simulated level (engine/battery.py)
    "battery_level": {
        "min": 0,
        "max": 100,
        "step": 1,
        "mode": "box",
        "unit": "%",
        "default": 0.0,
        "requires": "virtual_battery_level",
    },
    "completed_battery_level": {
        "min": 0,
        "max": 100,
        "step": 1,
        "mode": "box",
        "unit": "%",
        "default": 100.0,
        "requires": "no_ev",
    },
    "estimated_total_range": {
        "min": 0,
        "max": 1000,
        "step": 1,
        "mode": "box",
        "unit": "{distance}",
        "default": 0.0,
        "requires": "no_ev",
    },
    "trip_charge_procent": {
        "min": 0,
        "max": 100,
        "step": 5,
        "mode": "slider",
        "unit": "%",
        "default": 0.0,
    },
    "trip_range_needed": {
        "min": 0,
        "max": 1000,
        "step": 5,
        "mode": "slider",
        "unit": "{distance}",
        "default": 0.0,
    },
    "full_charge_recommended": {
        "min": 0,
        "max": 60,
        "step": 1,
        "mode": "slider",
        "unit": "d",
        "default": 0.0,
    },
    "ev_charge_after_powerwall_battery_level": {
        "min": 0,
        "max": 100,
        "step": 1,
        "mode": "slider",
        "unit": "%",
        "default": 0.0,
        "config": "solar.ev_charge_after_powerwall_battery_level",
        "requires": "powerwall_level",
    },
    "public_charging_session_cost": {
        "min": -2,
        # an amount the user enters in their own currency (never scaled): high enough for JPY, KRW, HUF, IDR, VND ...
        "max": 1000000000,
        "step": 0.01,
        "mode": "box",
        "unit": "{valuta}",
        "default": 0.0,
        "requires": "public_charging",
    },
    # 0 disables the Economy comparison with an ideal all-inclusive monthly charging fee
    "subscription_monthly_price": {
        "min": 0,
        # an amount the user enters in their own currency (never scaled): high enough for JPY, KRW, HUF, IDR, VND ...
        "max": 1000000000,
        "step": 0.01,
        "mode": "box",
        "unit": "{valuta}",
        "default": 0.0,
    },
    # What-if Scenario A: the period and the battery level at the first plug-in (0 = read it from Home Assistant's history).
    # Its target is what_if_max_recommended_battery_level below (shared with Scenario B)
    "what_if_days": {
        "min": 7,
        "max": 365,
        "step": 1,
        "mode": "box",
        "unit": "d",
        "default": 30.0,
    },
    "what_if_start_battery_level": {
        "min": 0,
        "max": 100,
        "step": 1,
        "mode": "box",
        "unit": "%",
        "default": 0.0,
    },
    # What-if Scenario B: the alternative daily homecoming reserve and maximum recommended level (0 = the live setting);
    # the maximum is also the level Smart and charging at once charge to in Scenario A
    "what_if_min_daily_battery_level": {
        "min": 0,
        "max": 100,
        "step": 5,
        "mode": "box",
        "unit": "%",
        "default": 0.0,
    },
    "what_if_max_recommended_battery_level": {
        "min": 0,
        "max": 100,
        "step": 5,
        "mode": "box",
        "unit": "%",
        "default": 0.0,
    },
}

# the What-if settings only feed a simulation: changing one must not recalculate the live plan
WHAT_IF_SETTING_KEYS = (
    "what_if_days",
    "what_if_start_battery_level",
    "what_if_day_selection",
    "what_if_min_daily_battery_level",
    "what_if_max_recommended_battery_level",
    *(f"what_if_day_{day}" for day in WEEKDAYS),
)

FORECAST_TYPE_OPTIONS = ["Average", "EMA (Exponential Moving Average)", "Trend"]
# The charging method: how the plan fills the battery when no other rule (trip, solar, manual ...) needs it. The one source
# of truth (the fill_up switch of the versions before it is gone: the migration in __init__.py). In the order of the
# dashboard and the texts.
CHARGING_METHOD_FREMSYNET = "fremsynet"  # the price forecasts over the coming days (the default, the plan before the methods)
CHARGING_METHOD_SMART = "smart"  # to the maximum recommended level in the cheapest hours before the next departure
CHARGING_METHOD_WEEKLY = "weekly"  # optimal weekly charging
CHARGING_METHOD_ALWAYS = "always"  # charge whenever plugged in, to the max recommended level, whatever the price
CHARGING_METHOD_OFF = (
    "off"  # charge nothing (only the manual charging switches still charge)
)
# the methods the plan books hours for; with the two others it books none (the control decides alone)
PLANNING_METHODS = [
    CHARGING_METHOD_FREMSYNET,
    CHARGING_METHOD_SMART,
    CHARGING_METHOD_WEEKLY,
]
CHARGING_METHODS = [*PLANNING_METHODS, CHARGING_METHOD_ALWAYS, CHARGING_METHOD_OFF]
DEFAULT_CHARGING_METHOD = CHARGING_METHOD_FREMSYNET
# Smart charges to the maximum recommended level before the next departure: the earliest of the work plan's and the trip's
# departure and this local time of day (also the time the What-if's smart charger is ready by without a work plan)
SMART_DEFAULT_DEPARTURE_TIME = datetime.time(7)
# the select settings that are shown with the charging rules, not as configuration
PRIMARY_SELECT_SETTINGS = ("charging_method",)
SELECT_SETTINGS: dict[str, dict[str, Any]] = {
    "charging_method": {
        "options": CHARGING_METHODS,
        "default": DEFAULT_CHARGING_METHOD,
    },
    "forecast_type": {
        "options": FORECAST_TYPE_OPTIONS,
        "default": "EMA (Exponential Moving Average)",
    },
    # the days Scenario A charges "smart" on; the others are charged immediately in both calculations
    "what_if_day_selection": {
        "options": ["all", "work_plan", "monday_friday", "weekend", "selected"],
        "default": "all",
    },
}

TIME_SETTINGS: dict[str, dict[str, Any]] = {
    **{f"workday_departure_{day}": {"default": "07:00:00"} for day in WEEKDAYS},
    **{f"workday_homecoming_{day}": {"default": "16:00:00"} for day in WEEKDAYS},
    # the quiet hours (switch quiet_hours): the same time in both is none, never the whole day
    "quiet_hours_start": {"default": "17:00:00"},
    "quiet_hours_end": {"default": "21:00:00"},
}

# None = "not set" (the PyScript version used 1900-01-01 00:00 = resetDatetime())
DATETIME_SETTINGS: dict[str, dict[str, Any]] = {
    "trip_date_time": {},
    "trip_homecoming_date_time": {},
}

# run_what_if: the What-if view's Scenario A (daily smart charging to the maximum recommended level)
# run_what_if_settings: its Scenario B (the daily homecoming reserve and maximum recommended level)
# run_what_if_no_solar: its Scenario D (the planned charging from the grid only, no solar)
BUTTON_KEYS = (
    "enforce_planning",
    "trip_reset",
    "run_what_if",
    "run_what_if_settings",
    "run_what_if_no_solar",
)
# only with a car integration (the charging loss is measured with its battery level)
EV_BUTTON_KEYS = ("recalculate_charging_loss",)
VIRTUAL_BUTTON_KEYS = ("reset_charging_curve",)  # only without a car integration

# Output sensors: key -> (unit, device_class, state_class, requires)
# the test of the user's charger automation: the switch that runs it and the status of the last run
CHARGER_TEST_RUN_SWITCH = "charger_test_run"
CHARGER_TEST_STATUSES = ("idle", "running", "done", "stopped", "failed")

SENSOR_DEFS: dict[str, tuple[str | None, str | None, str | None, str | None]] = {
    "current_charging_rule": (None, None, None, None),
    "charger_action": (None, "enum", None, None),
    "charging_limit": ("%", None, "measurement", None),
    "charger_phase_1_amps": ("A", "current", "measurement", None),
    "charger_phase_2_amps": ("A", "current", "measurement", None),
    "charger_phase_3_amps": ("A", "current", "measurement", None),
    "charging_watts": ("W", "power", "measurement", None),
    "overview": (None, None, None, None),
    "charging_history": (None, None, None, None),
    # the charge going on or the last one (engine/history/this_charge.py). No state class: it starts again with every charge, and the
    # charger's own meter is the one for the Energy dashboard
    "this_charge": ("kWh", "energy", None, None),
    # what this month's charging at home is reimbursed with, this month and the one before in the attributes (engine/history/company_car.py)
    "company_car_report": ("{valuta}", None, None, "company_car"),
    "emoji_description": (None, None, None, None),
    "kwh_cost_price": ("{valuta_kwh}", None, "measurement", None),
    "charge_very_cheap_battery_level": ("%", None, "measurement", None),
    "charge_ultra_cheap_battery_level": ("%", None, "measurement", None),
    "solar_over_production_current_hour": ("W", "power", "measurement", "solar"),
    "solar_charged_percentage": ("%", None, "measurement", "solar"),
    "drive_efficiency": ("%", None, "measurement", "ev"),
    "km_per_kwh": ("{distance}/kWh", None, "measurement", "ev"),
    "estimated_range": ("{distance}", "distance", "measurement", "ev"),
    "drive_efficiency_last_battery_level": ("%", None, None, None),
    "drive_efficiency_last_odometer": ("{distance}", "distance", None, "ev"),
    "kwh_charged_by_solar": ("kWh", "energy", "total_increasing", "solar"),
    # set by the integration when the battery was full (was a settable datetime / input_datetime)
    "last_full_charge": (None, "timestamp", None, None),
    # the measured charging loss at the max charging power, the model in the attributes
    "charging_loss_model": ("%", None, None, "ev"),
    "soc_charging_power_model": (None, None, None, None),
    # this month's saving compared with daily charging, the months in the attributes
    "economy": ("{valuta}", None, None, None),
    # the share of the last 30 departures with the required battery level, the analysis in the attributes
    # (also without a car: the price forecast, house consumption forecast and planned days)
    "analysis": ("%", None, None, None),
    # the adjusted cost difference of the latest What-if Scenario A (smart minus immediate), the result in the attributes
    "what_if": ("{valuta}", None, None, None),
    # the adjusted cost difference of the latest What-if Scenario B (alternative settings minus current settings)
    "what_if_settings": ("{valuta}", None, None, None),
    # the solar advantage of the completed months in What-if Scenario D (grid cost of the EV's solar energy minus its sell value)
    "what_if_solar": ("{valuta}", None, None, None),
    # the difference vs plan of the latest What-if without solar (the recorded cost minus the recorded energy at the planned
    # price per kWh; positive: the recorded charging cost more). It is not the value of the solar energy.
    "what_if_no_solar": ("{valuta}", None, None, None),
}
# Sensor states kept across restarts (the PyScript helpers were input_numbers or
# template sensors that kept their state while PyScript reloaded)
# entry.data: the last full charge of the removed datetime entity, read once at startup
MIGRATED_LAST_FULL_CHARGE = "migrated_last_full_charge"
# the charging method the removed fill_up switch gives (weekly when it was on): set by the migration, applied by the select once
MIGRATED_CHARGING_METHOD = "migrated_charging_method"
FILL_UP_REMOVED_ISSUE = "fill_up_removed"  # the switch was on: the method is weekly now
FILL_UP_UNUSED_ISSUE = "fill_up_removed_used"  # it was off, but an automation uses it

# the problem sensor (binary_sensor.<prefix>_problem, coordinator/problems.py)
PROBLEM_KEY = "problem"

PERSISTENT_SENSOR_KEYS = (
    "kwh_charged_by_solar",
    "drive_efficiency_last_battery_level",
    "drive_efficiency_last_odometer",
    "last_full_charge",
)
