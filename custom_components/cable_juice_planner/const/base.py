from __future__ import annotations

DOMAIN = "cable_juice_planner"
MANUFACTURER = "dezito"
TITLE = "Cable Juice Planner"
# The pages with the AI prompts, linked from the first set-up page and the upgrade repairs ({ai_setup_url}, {ai_upgrade_url}
# in the translations: hassfest wants no URL in them).
DOCS_URL = "https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/docs/"
AI_SETUP_URL = DOCS_URL + "ai-setup.md"
AI_UPGRADE_URL = DOCS_URL + "ai-upgrade.md"

CONF_ENTITY_PREFIX = "entity_prefix"
DEFAULT_ENTITY_PREFIX = ""  # optional; entity ids are cjp_<prefix>_<key> (cjp_<key> without)
ENTITY_ID_PREFIX = "cjp"

# Price providers in priority order. For each hour the planner and the economy use the
# first configured provider that has a price, then fall back to the next one.
# the user's own tariff or sensor (the providers of published prices) before the estimates made with a VAT and a surcharge
PRICE_PROVIDER_PRIORITY = ("stromligning", "energidataservice", "octopus", "nordpool", "epexspot", "gespot", "energypriceforecast", "spotforecast", "elprognos", "wattcast")


def normalize_prefix(prefix: str | None) -> str:
    """User prefix without the fixed cjp_ (entries before version 2 stored it with it)."""
    prefix = (prefix or "").strip().lower()
    if prefix == ENTITY_ID_PREFIX:
        return ""
    if prefix.startswith(f"{ENTITY_ID_PREFIX}_"):
        return prefix[len(ENTITY_ID_PREFIX) + 1:]
    return prefix


def object_prefix(prefix: str | None) -> str:
    """cjp or cjp_<prefix>: the start of every entity id of an instance."""
    prefix = normalize_prefix(prefix)
    return f"{ENTITY_ID_PREFIX}_{prefix}" if prefix else ENTITY_ID_PREFIX


CONF_CAR_NAME = "name"


def instance_title(prefix: str | None, name: str | None = None) -> str:
    """Entry title and notification title: the car name, else the prefix."""
    label = (name or "").strip() or normalize_prefix(prefix)
    return f"Cable Juice Planner ({label})" if label else "Cable Juice Planner"


def sidebar_title(prefix: str | None, name: str | None = None) -> str:
    """Dashboard sidebar title: just the car name, else the prefix."""
    return (name or "").strip() or normalize_prefix(prefix) or "Cable Juice Planner"


def device_name(prefix: str | None, name: str | None = None) -> str:
    """Device of an instance: the car name (entities show as '<name> Overview')."""
    return (name or "").strip() or instance_title(prefix)

PLATFORMS = ["sensor", "binary_sensor", "switch", "number", "select", "time", "datetime", "button", "event"]

LEGACY_DB_FILES = {
    "charging_history": "{prefix}_charging_history_db.yaml",
    "power_values": "{prefix}_power_values_db.yaml",
    "solar_available": "{prefix}_solar_production_available_db.yaml",
    "kwh_avg_prices": "{prefix}_kwh_avg_prices_db.yaml",
    "drive_efficiency": "{prefix}_drive_efficiency_db.yaml",
    "km_kwh_efficiency": "{prefix}_km_kwh_efficiency_db.yaml",
}
# "runtime" holds state the PyScript version kept in sensor attributes (last odometer, ...)
# "charging_loss": the measured charging loss per power (engine/loss.py)
# "economy": the connection windows and their prices compared (engine/economy.py)
# "analysis": drives, departures and planned days (engine/analysis)
DB_NAMES = (*LEGACY_DB_FILES, "runtime", "charging_loss", "economy", "analysis")

STORAGE_VERSION = 1

POWER_VALUES_DB_VERSION = 1.0
SOLAR_PRODUCTION_AVAILABLE_DB_VERSION = 2.0
KWH_AVG_PRICES_DB_VERSION = 2.0

PRICE_ADDER_DAY_BETWEEN_DIVIDER = 30

# The money limits of the planner (the forecast adder, the tolerances of the economy, the rounding of prices) were
# chosen for prices in Danish kroner (about 1-3 per kWh). A config entry whose prices are in another currency stores
# prices.price_scale: how many of its units one krone is worth (EUR 0.134), so a limit of 0.01 kr becomes 0.00134 EUR.
# A missing or invalid value is 1.0 (kroner): an entry made before is unchanged. The rates are only rough, they set
# the order of magnitude of a limit and are never used to convert a price.
CURRENCY_PRICE_SCALE = {
    "DKK": 1.0,
    "SEK": 1.4,
    "NOK": 1.5,
    "EUR": 0.134,
    "GBP": 0.115,
    "CHF": 0.125,
    "PLN": 0.57,
    "RON": 0.67,
    "BGN": 0.26,
    "USD": 0.145,
    "CZK": 3.3,
    "HUF": 52.0,
    "ISK": 19.0,
    "UAH": 6.3,
    "JPY": 22.0,
    "KRW": 200.0,
    "IDR": 2300.0,
    "VND": 3600.0,
    "RSD": 15.5,
    "MKD": 8.5,
    "ALL": 13.0,
    "TRY": 6.5,
    "MDL": 2.6,
}
# Currencies worth much less than a krone (CZK, HUF, ISK, UAH) are in the table too: the amounts a user enters (fees,
# fixed prices, the public charging cost, the monthly price) have limits that are not scaled and are high enough for
# them. An unknown unit keeps the scale as it is. The scale is how many units of the currency one krone is worth, so the
# currencies worth much less than a krone are far above 1 (JPY, KRW, IDR and VND: tens to thousands); the rates are rough.
# Other currencies are not in the table yet: their entries keep the scale 1.0 (kroner), and the amounts they enter
# themselves still work.
# what a price sensor writes before the "/kWh" of its unit: the symbols and "kr" (kroner, in practice DKK)
CURRENCY_UNIT_ALIASES = {"KR": "DKK", "KR.": "DKK", "€": "EUR", "£": "GBP", "ZŁ": "PLN", "$": "USD", "KČ": "CZK", "FT": "HUF", "₴": "UAH", "₩": "KRW", "₫": "VND", "₺": "TRY"}
# the most the price forecast is corrected by (kroner per kWh, times the price scale), see engine/analysis
PRICE_CORRECTION_MAX = 0.5
# a stored scale outside this range is not a currency of the table (a hand edit, a damaged backup): kroner
PRICE_SCALE_RANGE = (0.01, 10000.0)
# a scale below this rounds prices to 3 decimals instead of 2 (EUR 0.134: a price of 0.134 would lose most of its precision)
PRICE_DECIMALS_SCALE_LIMIT = 0.5


def price_scale(config: dict) -> float:
    """prices.price_scale of the config: 1.0 (kroner) when it is missing, not a number or outside PRICE_SCALE_RANGE."""
    value = (config.get("prices") or {}).get("price_scale", 1.0)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and PRICE_SCALE_RANGE[0] <= value <= PRICE_SCALE_RANGE[1]:
        return float(value)
    return 1.0


def price_decimals(config: dict) -> int:
    """Decimals a per kWh price is rounded to: 2 for kroner, 3 for a currency worth much more (EUR, GBP)."""
    return 2 if price_scale(config) >= PRICE_DECIMALS_SCALE_LIMIT else 3


CHARGING_ALLOWED_AFTER_GOTO_TIME = -120  # minutes
# percent of the battery: a smaller shortfall before a departure is rounding or the cold weather margin, no reason to disturb
MIN_SHORTFALL_PERCENT = 2.0

SOLAR_PRODUCTION_TRIGGER = 500.0
POWERWALL_CHARGING_TRIGGER = 500.0
POWERWALL_DISCHARGING_TRIGGER = 500.0

# Solar charging goes from 1 to 3 phases only when the surplus has asked for it this long, and at least two planning
# intervals. The planning runs don't start on the same second every time, hence the early seconds
SOLAR_PHASE_UP_MIN_MINUTES = 10
SOLAR_PHASE_UP_EARLY_SECONDS = 30

# Solar curtailment probing (engine/control/curtailment.py): a system that limits its export cuts the sun to what the house
# uses, so the live surplus is 0 although the sun has room. The car charges at the lowest step to find out, then one step
# at a time. What the sun does not cover is bought or taken from the home battery, so every limit below bounds that.
CURTAILMENT_DAILY_WH = 500.0  # energy the failed tests may cost per day (estimated; user decision: 0.5 kWh)
CURTAILMENT_COVERED_W = 150.0  # the sun covers the load when what it does not cover is within this ...
CURTAILMENT_COVERED_SHARE = 0.15  # ... or this share of the car's draw, whichever is more ...
CURTAILMENT_COVERED_MAX_W = 200.0  # ... but never more than this (under one amp's step on 1 phase: a step bought whole is no success)
CURTAILMENT_RAMP_GRACE_SECONDS = 120  # the inverter's time to ramp up after a load: nothing is judged before it
# the notice "the car's level does not move" (engine/control/notices.py): the charger's kWh meter has counted this share of the battery
# (with the charging loss) and this long has passed with a charger that charges, and the car's own level has not changed. A car
# that reports only every 30-60 minutes (simulate_battery_level_while_charging exists for it) must never trigger it
LEVEL_STUCK_PERCENT = 10.0
LEVEL_STUCK_MINUTES = 120
# a car that reported itself this recently is alive, whatever its level shows
LEVEL_STUCK_ALIVE_MINUTES = 30
LEVEL_STUCK_REMEMBER_HOURS = 24
# the meter can not give more than this power: a jump of the meter beyond it (a lifetime meter that dipped and came back) is no charging
LEVEL_STUCK_MAX_KW = 25.0
CURTAILMENT_MIN_WINDOW_SECONDS = 60  # the least measured time a judgement needs after the grace
CURTAILMENT_MIN_DRAW_SHARE = 0.1  # a car that draws less than this share of its step has not started: nothing to judge
CURTAILMENT_MAX_PLAN_GAP_MINUTES = 15  # the plan runs at least this often (an event, or the cron interval): the longest between two judgements
CURTAILMENT_BATTERY_MAX_REPORT_SECONDS = 7200  # the home battery's level may sit unchanged at full for a while, but not for longer than this
CURTAILMENT_MAX_REPORT_SECONDS = 600  # a sensor that has not reported for this long is stale: no number, no test
CURTAILMENT_BATTERY_FULL_LEVEL = 95.0  # the home battery must be at least this full (the sun is cut when it can't take it)
CURTAILMENT_FORECAST_MARGIN = 1.2  # the forecast surplus of the hour must be this many times the lowest step
CURTAILMENT_COOLDOWN_MINUTES = (10, 20, 40, 60)  # after the 1st, 2nd, 3rd and later failed test of the day
CURTAILMENT_STEP_BLOCK_MINUTES = 15  # a step that bought power is not tried again for this long
CURTAILMENT_STEP_UP_MINUTES = 10  # the car runs this long on a step that works before the next one is tried

# Charging loss measurement: battery level that must be charged for a precise result
# (1% is ~0.75 kWh), the largest loss accepted, and how long to wait for a slow kWh meter
CHARGING_LOSS_MIN_BATTERY_LEVEL = 30.0
CHARGING_LOSS_MAX = -0.30
CHARGING_LOSS_METER_TIMEOUT = 30 * 60  # seconds

# Rolling history buffers (hours). Charger status and battery level are needed for 7
# days (peak battery level after the last plug in), power values for the 50 hour
# windows, everything else for get_state(try_history=True) and wake-up checks.
HISTORY_BUFFER_HOURS = 50
HISTORY_LONG_BUFFER_HOURS = 7 * 24 + 1
HISTORY_SHORT_BUFFER_HOURS = 25

def normalize_state(value):
    """A state to compare: text without surrounding blanks and in lower case (Complete, COMPLETE and complete are one
    state); anything else (None, a number) is returned as it is."""
    return value.strip().lower() if isinstance(value, str) else value


class StateSet(tuple):
    """The states that mean something (charging, done, plugged in ...): a tuple of lower case states where `in` ignores
    the case and surrounding blanks of what is looked up, and `+` gives a StateSet again. Charger and car integrations
    spell the same state differently (Complete, complete, completed), and a state that is not found has made the planner
    act on a car that was away from home. A plain tuple made from one (`(*A, *B)`) loses this: use `StateSet(*A, *B)`."""

    __slots__ = ()

    def __new__(cls, *states: str):
        return super().__new__(cls, (normalize_state(state) for state in states))

    def __getnewargs__(self):
        return tuple(self)  # copy and pickle give __new__ the states, not one tuple of them

    def __contains__(self, item) -> bool:
        return super().__contains__(normalize_state(item))

    def __add__(self, other):
        return StateSet(*self, *other)

    def __radd__(self, other):
        return StateSet(*other, *self)


ENTITY_UNAVAILABLE_STATES = (None, "unavailable", "unknown")
# The states of the charger integrations, read from their sources (strings.json / const.py / README): Easee, Zaptec, Ohme, Wallbox,
# myenergi, OpenEVSE, Peblar, Tesla Wall Connector, Tesla BLE. Only states that surely mean the one thing are listed; a state that
# can mean either (paused, suspended, sleeping, idle, occupied) or is a fault (error, faulted, unknown) is deliberately not: a
# status CJP does not know raises the repair, and a paused charger read as "ready" would be restarted. The ambiguous plugged-in states are in CHARGER_PLUGGED_UNKNOWN_STATUS below. Available and idle are in no set: Available is
# also the station-level OCPP status and idle is go-e or MQTT alike, so both stay unknown (the repair says so).
CHARGER_READY_STATUS = StateSet(
    "on", "connect", "connected", "ready", "ready_to_charge", "awaiting_authorization", "awaiting_start",
    "awaiting_load_balancing", "awaiting_smart_start", "awaiting_scheduled_start",  # Easee
    "plugged_in", "pending_approval",  # Ohme
    "connected_requesting",  # Zaptec
    "waiting_car",  # Tesla Wall Connector
    "waiting for car demand",  # Wallbox
    "ev connected", "waiting for ev",  # myenergi
)
# Plugged in, and the charger itself holds the charging back (its load balancing, a smart or scheduled start, an approval in
# its app). They are READY (the car is connected), but a restart of the charger (is_charging) can not release them, so it is
# not tried and the charger is not reported as not following the plan.
CHARGER_HELD_STATUS = StateSet(
    "awaiting_load_balancing", "awaiting_smart_start", "awaiting_scheduled_start",  # Easee
    "pending_approval",  # Ohme
)
CHARGER_NOT_READY_STATUS = StateSet(
    "off", "disconnect", "disconnected",
    "unplugged",  # Ohme
    "not_connected",  # OpenEVSE, Tesla Wall Connector
    "no_ev_connected",  # Peblar
    "ev disconnected",  # myenergi
)
CHARGER_COMPLETED_STATUS = StateSet(
    "completed", "complete", "charge_complete", "finished",  # complete: Tesla (Teslemetry, Tesla BLE), go-e
    "charging_finished",  # Tesla Wall Connector
    # not Zaptec connected_finished, not OCPP Finishing: each is also shown when the car is not full (see below)
)
# Plugged in, but the charger does not say whether the car charges or what holds the charge back: a Zaptec connected_finished is
# shown for a full car AND after a stop command (confirmed ambiguous); go-e wait_for_car is a car that has not started; OCPP 1.6
# Preparing is a car that has not started (2.0.1 shows it while charging too), SuspendedEV / SuspendedEVSE a pause by the car or the
# station, Finishing a session that ended with the cable still in. Plugged in (a plug-in and an unplug are seen), but never full or
# done: no learning, no "done" repair, and no restart (the charger would be restarted for a car that may simply be full). In load
# balancing the charger's measured power decides (site.py). Matching is case-insensitive, as for every set here.
CHARGER_PLUGGED_UNKNOWN_STATUS = StateSet(
    "connected_finished",  # Zaptec
    "wait_for_car",  # go-e (MQTT car state)
    "preparing", "suspendedev", "suspendedevse", "finishing",  # OCPP (connector status)
)
CHARGER_CHARGING_STATUS = StateSet(
    "charging",
    "connected_charging",  # Zaptec
    "charging_reduced",  # Tesla Wall Connector
    "boosting",  # myenergi
)
EV_PLUGGED_STATES = StateSet("on", "open", "plugged", "connect", "connected", "plugged_waiting_for_charge", "manual")
EV_UNPLUGGED_STATES = StateSet("off", "closed", "unplugged", "disconnect", "disconnected")

CHARGER_ACTION_STATES = ("charge", "stop")
EV_REQUEST_TYPES = ("wake_up", "preheat_start", "preheat_stop")

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

# Languages with runtime texts in texts/<language>.json
LANGUAGES = {
    "da": "Dansk",
    "en": "English",
    "en-GB": "English (UK)",
    "de": "Deutsch",
    "pl": "Polski",
    "uk": "Українська",
    "nl": "Nederlands",
    "sv": "Svenska",
    "nb": "Norsk bokmål",
    "fr": "Français",
    "fi": "Suomi",
    "es": "Español",
    "it": "Italiano",
}


def normalize_language(value: str | None, fallback: str = "en") -> str:
    """'da-DK' (PyScript config), 'en-GB' or 'da' -> a key of LANGUAGES."""
    token = str(value or "").replace("_", "-")
    if token in LANGUAGES:
        return token
    if token.lower() == "en-gb":
        return "en-GB"
    language = token.split("-")[0].lower()
    return language if language in LANGUAGES else fallback


# Symbol shown for hass.config.currency (ISO 4217); other currencies are shown with their code
CURRENCY_SYMBOLS = {
    "DKK": "kr",
    "SEK": "kr",
    "NOK": "kr",
    "ISK": "kr",
    "EUR": "€",
    "GBP": "£",
    "USD": "$",
    "PLN": "zł",
    "UAH": "₴",
    "CZK": "Kč",
    "HUF": "Ft",
}


def currency_symbol(currency: str | None) -> str | None:
    """'DKK' -> 'kr', 'CHF' -> 'CHF', None/'' -> None (the language's own valuta texts are used)."""
    if not currency:
        return None
    return CURRENCY_SYMBOLS.get(currency.upper(), currency.upper())


WEATHER_CONDITION_DICT = {
    "sunny": 100,
    "windy": 80,
    "windy-variant": 80,
    "partlycloudy": 60,
    "cloudy": 40,
    "rainy": 40,
    "pouring": 20,
    "lightning": 20,
    "lightning-rainy": 20,
    "snowy": 20,
    "snowy-rainy": 20,
    "clear-night": 0,
    "fog": 20,
    "hail": 0,
    "exceptional": 0,
}

CHARGING_TYPES = {
    "error": {"priority": 1, "emoji": "☠️", "group": "status"},
    "no_rule": {"priority": 2, "emoji": "⚠️", "group": "status"},
    "manual": {"priority": 3, "emoji": "🔌", "group": "charge"},
    # the charging method Always charge: chosen by the user, so neither manual charging nor a deviation
    "always": {"priority": 3.5, "emoji": "🔛", "group": "charge"},
    # an hour the user chose to charge in (engine/planner/hour_rules.py)
    "chosen_hour": {"priority": 3.7, "emoji": "👆", "group": "charge"},
    "low_battery": {"priority": 4, "emoji": "⛽", "group": "charge"},
    "battery_health": {"priority": 5, "emoji": "💯", "group": "charge"},
    "trip": {"priority": 6, "emoji": "🌍", "group": "drive"},
    "public_charging": {"priority": 6.5, "emoji": "🧾", "group": "charge"},
    "first_workday_preparation": {"priority": 7.0, "emoji": "1️⃣", "group": "workday"},
    "second_workday_preparation": {"priority": 7.1, "emoji": "2️⃣", "group": "workday"},
    "third_workday_preparation": {"priority": 7.2, "emoji": "3️⃣", "group": "workday"},
    "fourth_workday_preparation": {"priority": 7.3, "emoji": "4️⃣", "group": "workday"},
    "fifth_workday_preparation": {"priority": 7.4, "emoji": "5️⃣", "group": "workday"},
    "sixth_workday_preparation": {"priority": 7.5, "emoji": "6️⃣", "group": "workday"},
    "seventh_workday_preparation": {"priority": 7.6, "emoji": "7️⃣", "group": "workday"},
    "eighth_workday_preparation": {"priority": 7.7, "emoji": "8️⃣", "group": "workday"},
    "fill_up": {"priority": 8, "emoji": "📈", "group": "charge"},
    # Foresighted AI charging: the typical daily distance of a day without work
    "typical_distance": {"priority": 8.2, "emoji": "🚙", "group": "charge"},
    "smart": {"priority": 8.5, "emoji": "🎯", "group": "charge"},
    "under_min_avg_price": {"priority": 9.0, "emoji": "💵", "entity_name": "charge_very_cheap_battery_level", "group": "charge"},
    "half_min_avg_price": {"priority": 9.1, "emoji": "💶", "entity_name": "charge_ultra_cheap_battery_level", "group": "charge"},
    "grid_charging": {"priority": 10, "emoji": "⚡", "group": "charge"},
    "solar": {"priority": 11, "emoji": "☀️", "group": "charge"},
    "solar_corrected": {"priority": 11.1, "emoji": "🌤️", "group": "charge"},
    "powerwall": {"priority": 11.2, "emoji": "🛢️", "group": "charge"},
    "battery_stored": {"priority": 12, "emoji": "🔋", "group": "drive"},
    "charging_loss": {"priority": 95, "emoji": "🤖", "group": "charge"},
    "sunrise": {"priority": 96, "emoji": "🌅", "group": "info"},
    "sunset": {"priority": 97, "emoji": "🌇", "group": "info"},
    "goto": {"priority": 98, "emoji": "🚗", "group": "drive"},
    "homecoming": {"priority": 99, "emoji": "🏠", "group": "drive"},
    "battery_usage": {"priority": 100, "emoji": "📉", "group": "drive"},
    "distance": {"priority": 100.1, "emoji": "🛣️", "group": "drive"},
    "average": {"priority": 998, "emoji": "⌛", "group": "info"},
    "charging_problem": {"priority": 999, "emoji": "❗", "group": "status"},
    "charging_error": {"priority": 1000, "emoji": "❌", "group": "status"},
}

# the sections of the emoji description, in order
EMOJI_DESCRIPTION_GROUPS = ("charge", "workday", "drive", "status", "info")
