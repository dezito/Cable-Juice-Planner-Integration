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
# Charger entries (Cable Juice Planner 2.0). This version does not set them up; it only has to tell them apart, so that a
# setup that went back from 2.0 keeps working: its car entries run as before and the charger entries are left untouched
# --------------------------------------------------------------------------- #
CONF_CHARGER_UNIT = "charger_unit"  # entry data: this entry is a charger (2.0)


def is_charger_entry(entry) -> bool:
    return bool(entry.data.get(CONF_CHARGER_UNIT))


def is_car_entry(entry) -> bool:
    """Neither the grid connection nor a charger."""
    return not entry.data.get(CONF_SITE) and not entry.data.get(CONF_CHARGER_UNIT)
