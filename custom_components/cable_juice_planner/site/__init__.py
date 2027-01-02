"""Site: the grid connection shared by several Cable Juice Planner instances.

The site config entry holds the main fuse per phase, an optional current (or power)
sensor per phase and how soon a trip makes a car urgent. Every car instance registers
here and asks for its capacity before each job (event loop, no I/O):

* order: urgent cars first (battery under the daily minimum or a trip soon), then the
  fixed priority of the instance, then the prefix
* planned capacity per hour = fuse - margin - forecast house current (hour of day mean
  of the last week, without the cars) - reservations of the cars ahead
* live capacity = fuse - margin - house current now - what the cars ahead draw now (without phase
  sensors from their charger power sensors; without a reading, or just after a raise, what they were given)

Phases are grid phases here; every car maps its charger L1/L2/L3 onto them with its
phase order. When a car ahead changes its plan, the cars behind it are recalculated.
An overloaded phase immediately limits the last charging car: measured by the phase sensors, or
without them the sum of the chargers' power sensors.

Circuits: chargers sharing one circuit limit (e.g. Easee chargers behind a master) are
lists of HA devices in the site options. A car belongs to a circuit through the devices
of its charger entities. Every car of a circuit publishes the circuit limit as the sum of
what the circuit's cars charge with per grid phase, and the first charging car decides
1 or 3 phases for the cars behind it (the circuit limit switches the phases of all).
"""
from __future__ import annotations

from .allocation import charger_devices, circuit_of, update_circuits
from .common import FORECAST_DAYS, RAMP_UP, SITE_RELEASE_SECONDS, STALE_CHECK_SECONDS
from .forecast import FORECAST_UNITS
from .issues import (
    FUSE_MIN_HOURS,
    FUSE_OVER_FACTOR,
    FUSE_OVER_HOURS,
    ISSUE_FUSE_EXCEEDED,
    ISSUE_GRID_POWER,
    ISSUE_PHASE_UNITS,
    battmind_issue_id,
    fuse_issue_id,
    fuse_over_lines,
    grid_power_issue_id,
    phase_units_issue_id,
)
from .measurements import HELD_CHECK_SECONDS, SHOWN_SECONDS, STALE_SECONDS
from .overload import OVERLOAD_THROTTLE
from .phase_meter import ISSUE_PHASE_METER_EXTRA, ISSUE_PHASE_METER_MISSING, phase_meter_issue_id
from .site import SITE_GRID_OFF, CJPSite, _device_by_identifier

__all__ = [
    "FORECAST_DAYS",
    "FORECAST_UNITS",
    "FUSE_MIN_HOURS",
    "FUSE_OVER_FACTOR",
    "FUSE_OVER_HOURS",
    "HELD_CHECK_SECONDS",
    "ISSUE_FUSE_EXCEEDED",
    "ISSUE_GRID_POWER",
    "ISSUE_PHASE_METER_EXTRA",
    "ISSUE_PHASE_METER_MISSING",
    "ISSUE_PHASE_UNITS",
    "OVERLOAD_THROTTLE",
    "RAMP_UP",
    "SHOWN_SECONDS",
    "SITE_GRID_OFF",
    "SITE_RELEASE_SECONDS",
    "STALE_CHECK_SECONDS",
    "STALE_SECONDS",
    "CJPSite",
    "battmind_issue_id",
    "charger_devices",
    "circuit_of",
    "fuse_issue_id",
    "fuse_over_lines",
    "grid_power_issue_id",
    "phase_meter_issue_id",
    "phase_units_issue_id",
    "update_circuits",
    "_device_by_identifier",
]
