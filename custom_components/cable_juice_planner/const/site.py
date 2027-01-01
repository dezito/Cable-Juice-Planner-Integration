from __future__ import annotations

from typing import Any

# --------------------------------------------------------------------------- #
# Site (shared grid connection): load balancing between the cars
# --------------------------------------------------------------------------- #
CONF_SITE = "site"
SITE_TITLE = "Cable Juice Planner – el-tilslutning"
# charger L1/L2/L3 -> grid phase index
PHASE_ORDERS: dict[str, tuple[int, int, int]] = {
    "L1-L2-L3": (0, 1, 2),
    "L2-L3-L1": (1, 2, 0),
    "L3-L1-L2": (2, 0, 1),
}
SITE_DEFAULTS: dict[str, Any] = {
    "fuse_l1": 25.0,
    "fuse_l2": 25.0,
    "fuse_l3": 25.0,
    "margin": 1.0,
    "voltage": 230.0,
    "phase_l1_entity_id": "",
    "phase_l2_entity_id": "",
    "phase_l3_entity_id": "",
    "grid_power_entity_id": "",  # the total power at the main meter: only to check the phase sensors with (_check_grid_power)
    "urgent_trip_hours": 12,
    # island operation: a binary sensor that is on while the grid is there; an explicit off replaces the fuse by offgrid_limit (A
    # per phase, 0 = no island limit): what the cars may draw, the house already taken off it. BattMind's main fuse sets them too
    # (SITE_BATTMIND_FIELDS)
    "grid_available_entity_id": "",
    "offgrid_limit": 0.0,
}
SITE_FIELDS = list(SITE_DEFAULTS)
# what BattMind's main fuse sets while it protects it (utils/battmind.py): the site's page leaves them out then, and keeps
# the site's own values for when it no longer does
SITE_BATTMIND_FIELDS = (
    "fuse_l1", "fuse_l2", "fuse_l3", "margin", "voltage", "phase_l1_entity_id", "phase_l2_entity_id", "phase_l3_entity_id",
    "grid_available_entity_id", "offgrid_limit",
)
# BattMind's main fuse protection (CJPSite.home_battery_share, the priority is set on BattMind's main fuse):
# battery_first: the battery may take what the cars draw; urgent_cars_first: urgent cars ahead of it, the rest behind;
# cars_first: every car ahead of it
HOME_BATTERY_PRIORITIES = ("battery_first", "urgent_cars_first", "cars_first")
DEFAULT_HOME_BATTERY_PRIORITY = "battery_first"
# chargers sharing one circuit limit (e.g. an Easee master): lists of HA device ids in the
# site options, chosen on each car's load balancing page
CONF_CIRCUITS = "circuits"
CONF_CIRCUIT = "site_circuit"
# the car's charger entities; their devices tell which charger the car uses
CIRCUIT_ENTITY_KEYS = (
    "status_entity_id",
    "charger_power_entity_id",
    "kwh_meter_entity_id",
    "lifetime_kwh_meter_entity_id",
    "enabled_entity_id",
    "cable_connected_entity_id",
)
SITE_HOURS_AHEAD = 24 * 8
SITE_SENSORS = ("site_available_l1", "site_available_l2", "site_available_l3", "site_house_l1", "site_house_l2", "site_house_l3")
# The rest of the site's entities, the same keys as BattMind's main fuse, but not always the same meaning (see docs/load-balancing.md; site_grid_l1..3 is the current at the
# main meter, house and cars together, as in BattMind; site_house_l1..3 is the house without the cars): site_status, site_load (% of the main
# fuse on the busiest phase), site_members (cars behind the fuse) and site_allocated (W the cars are given now: their requests on
# the voltage), and the binary sensor site_islanded. The numbers that need the phase sensors are unavailable without a fresh
# measurement, never 0 and never the fuse. The six SITE_SENSORS keep their ids and values (unique ids are stored)
# The current at the main meter per phase (the phase sensors as they are: the house and the cars together, A): what the main fuse
# carries. Unavailable without a fresh reading on every phase and while islanded, never 0 and never the fuse
SITE_GRID_SENSORS = ("site_grid_l1", "site_grid_l2", "site_grid_l3")
SITE_STATUS_KEY = "site_status"
SITE_LOAD_KEY = "site_load"
SITE_MEMBERS_KEY = "site_members"
SITE_ALLOCATED_KEY = "site_allocated"
# W BattMind's batteries that charge from the grid may take now (BattMind's own site_allocated, read from its main fuse; unavailable
# without it, or while one of them has no limit yet)
SITE_BATTERIES_ALLOCATED_KEY = "site_batteries_allocated"
SITE_INFO_SENSORS = (SITE_STATUS_KEY, SITE_LOAD_KEY, SITE_MEMBERS_KEY, SITE_ALLOCATED_KEY, SITE_BATTERIES_ALLOCATED_KEY)
SITE_ISLANDED_KEY = "site_islanded"
# active: the phase sensors measure (the overload check protects the fuse); no_sensors: the site has no phase sensors (the chargers'
# power sensors are the measurement); no_measurement: it has, and one has no fresh number in a unit that is a current, a power or an
# apparent power; overloaded: a phase carries more than its main fuse; islanded: the grid is gone and the island limit counts
SITE_STATUSES = ("active", "no_sensors", "no_measurement", "overloaded", "islanded")
SIGNAL_SITE_UPDATE = "cable_juice_planner_site_update"

# --------------------------------------------------------------------------- #
# Charger entries (charger_unit.py)
# --------------------------------------------------------------------------- #
CONF_CHARGER_UNIT = "charger_unit"  # entry data: this entry is a charger
CONF_CHARGER_NUMBER = "number"
CONF_CHARGER_ENTITIES = "entities"  # kept in data, never in options: other code reads the options of car entries
CONF_CHARGER_LIMITS = "limits"  # only the limits that are set (keys of CHARGER_LIMIT_KEYS)
CONF_CHARGER_SETTINGS = "settings"  # charger data: the CHARGER_SHARED_KEYS a car on it had, for a car moved to it
CONF_NO_CAR = "no_car"  # charger data: the user said its one car, which has other chargers too, is not what is plugged in
CONF_CHARGERS = "chargers"  # car entry data: the entry ids of its chargers
CONF_DEFAULT_CHARGER = "default_charger"  # the one the user chose; also where the car is, unless CONF_CURRENT_CHARGER says else
CONF_CURRENT_CHARGER = "current_charger"  # car entry data: another of its chargers, whose sensors and limits it has now
CONF_NEEDS_CHARGER = "needs_charger"  # car entry data: not linked yet
CONF_ACTIVE_CAR = "active_car"  # charger entry data: the car chosen as plugged in, on a charger several cars use
CONF_ACTIVE_CAR_AUTO = "active_car_auto"  # charger entry data: that choice was found from the car's cable sensor
CONF_ACTIVE_CAR_METHOD = "active_car_method"  # charger entry data: how that choice was made (METHOD_*)
CONF_CHOSEN_AT = "chosen_at"  # charger entry data: when the user chose a car while nothing was plugged in (ISO time)
CONF_GUEST = "guest_charging"  # charger entry data: a guest's car is plugged in; CONF_ACTIVE_CAR is the last chosen car, whose manual switches decide
CONF_GUEST_MOVED = "guest_moved_from"  # charger entry data: [{"car", "since", "until", "to"}] cars that handed the guest over: their guest charge goes to the last one
CONF_LAST_CAR = "last_car"  # charger entry data: the car that was chosen last (not as a guest): the guest charges as that car
NOTIFY_BUTTONS = 3  # the answer buttons of the question "which car?": the Android companion app shows at most 3 actions
CONF_FIND_CAR_AUTO = "find_car_auto"  # charger entry data: choose the car from the cars' own reports, the trial charge and the log
# how the car on a charger was chosen: the user, the cable sensor of the car, the only car there is, the trial charge, the log
METHOD_MANUAL = "manual"
METHOD_PLUG_SENSOR = "plug_sensor"
METHOD_ONLY_CANDIDATE = "only_candidate"
METHOD_TRIAL_CHARGE = "trial_charge"
METHOD_HISTORY = "history"
METHOD_EXCLUDED = "excluded"  # the only car that tells nothing of itself, the others reported being away after the plug-in
METHOD_GUEST = "guest"  # the user said a guest's car is plugged in
CAR_NONE = "none"  # the option of the charger's select: no car chosen
CAR_GUEST = "guest"  # the option of the charger's select: a guest's car, charged by the last chosen car's manual switches
# what a car publishes for the charger (the user's charger automation reads it): on a charger several cars use, every one
# of them publishes the active car's. The charge limit and the requests to the car are not here: they are each car's own
CHARGER_PHASE_SENSORS = ("charger_phase_1_amps", "charger_phase_2_amps", "charger_phase_3_amps", "charging_watts")
CHARGER_FACING_SENSORS = ("charger_action", *CHARGER_PHASE_SENSORS)
CHARGER_FACING_ATTRIBUTES = (
    "charger_enabled", "stop_request", "mode", "plan_failed", "updated", "site_limited", "site_available", "circuit_chargers",
    "phase_1_amps", "phase_2_amps", "phase_3_amps", "circuit_phase_1_amps", "circuit_phase_2_amps", "circuit_phase_3_amps",
)
# the repair of a car whose share of the load balancing cannot be told (coordinator/data.py)
ISSUE_SITE_SHARE_UNKNOWN = "site_share_unknown"
# the sensors that identify a physical charger
CHARGER_KEY_FIELDS = ("status_entity_id", "charger_power_entity_id", "kwh_meter_entity_id", "lifetime_kwh_meter_entity_id")
SIGNAL_CHARGER_LINKS = "cable_juice_planner_charger_links"
# the question "which car is plugged in?" opened or closed, or a charger was plugged in or unplugged: only what shows it (the
# Chargers sensor and the charger select of the cars) listens
SIGNAL_CHARGER_QUESTION = "cable_juice_planner_charger_question"
CONF_CHOSEN_CHARGER = "chosen_charger"  # a field of the choose charger page, not an option
CONF_OTHER_CHARGERS = "other_chargers"  # the same: further chargers the car can use
CHARGER_KEEP = "keep"  # a car without a charger link: change nothing about which charger it has
# settings of the physical charger that each car keeps in its options; the charger's pages change them for all its cars
CHARGER_SPEC_SHARED_KEYS = ("power_voltage", "close_circuit_on_stop", "charger_in_house_meter")
CHARGER_BALANCING_SHARED_KEYS = ("site_phase_order", "charger_in_phase_meter")  # only with a grid connection
CHARGER_SHARED_KEYS = (*CHARGER_SPEC_SHARED_KEYS, *CHARGER_BALANCING_SHARED_KEYS)
# what a car linked to a charger still has on its own charger pages
CAR_SPEC_KEYS = ("charging_phases", "charging_max_amp", "charging_loss")
CAR_BALANCING_KEYS = ("site_priority",)
# a switch the cars of a charger disagree on: left as each car has it unless the user picks a value
SWITCH_KEEP, SWITCH_ON, SWITCH_OFF = "keep", "on", "off"


def is_charger_entry(entry) -> bool:
    return bool(entry.data.get(CONF_CHARGER_UNIT))


def is_car_entry(entry) -> bool:
    """Neither the grid connection nor a charger."""
    return not entry.data.get(CONF_SITE) and not entry.data.get(CONF_CHARGER_UNIT)
