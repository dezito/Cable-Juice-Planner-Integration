"""Timings and keys shared by the coordinator modules."""
import datetime

from ..const import CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS, CHARGER_PLUGGED_UNKNOWN_STATUS, CHARGER_READY_STATUS, StateSet

STATISTICS_REFRESH_SECONDS = 300
SETTINGS_DEBOUNCE_SECONDS = 5
UNLOAD_SAVE_SECONDS = 10  # the most the unload waits for the databases a job could not save
# a price entity's data changed: the check of the change waits until the burst is over, at most PRICE_CHANGE_DEBOUNCE_MAX_SECONDS
# after its first change; a check (and so a plan) of the trigger runs at most once per PRICE_CHANGE_MIN_INTERVAL_SECONDS
PRICE_CHANGE_DEBOUNCE_SECONDS = 30
PRICE_CHANGE_DEBOUNCE_MAX_SECONDS = 120
PRICE_CHANGE_MIN_INTERVAL_SECONDS = 300
CHARGING_LOSS_STATISTICS_DAYS = 730  # the most long-term statistics read for the charging loss
CHARGING_LOSS_STATISTICS_CHUNK_DAYS = 30
# charger states with the car plugged in (a connection window for the economy)
CONNECTED_STATUS = StateSet(*CHARGER_READY_STATUS, *CHARGER_CHARGING_STATUS, *CHARGER_COMPLETED_STATUS, *CHARGER_PLUGGED_UNKNOWN_STATUS)
FORECAST_TIMEOUT = 30
PUBLIC_CHARGING_COST_DELAY = 60
BATTERY_LEVEL_WAIT = datetime.timedelta(minutes=30)

# Settings with their own trigger (as the PyScript state triggers)
CHARGE_TRIGGER_KEYS = ("allow_manual_charging_now", "allow_manual_charging_solar", "calculate_charging_loss")
TRIP_KEYS = ("trip_charge_procent", "trip_range_needed", "trip_date_time", "trip_homecoming_date_time")
TRIP_CLEARED = {"trip_charge_procent": 0.0, "trip_range_needed": 0.0, "trip_date_time": None, "trip_homecoming_date_time": None}  # the trip reset
