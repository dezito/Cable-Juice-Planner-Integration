"""What several parts of the site use: times, charger statuses, units and the time a sensor last reported."""
from __future__ import annotations

import datetime
from typing import Any

from ..utils.power import reactive_unit

# A reload (a changed site option) unloads the site and sets it up again at once. What the cars were given is handed over to the
# new site, and they are only calculated without a site (full current) when none has come back after SITE_RELEASE_SECONDS.
SITE_RELEASE_SECONDS = 30
RAMP_UP = 120  # s after a car ahead got more current, before what it doesn't draw goes to the cars behind; also what home_battery_share keeps free for a car behind the battery
SHOWN_DEADBAND = 0.5  # A: a draw that varies by this much is standby use and noise, not a car that starts
OVERDRAW_SHARE = 0.1  # charger power up to this share above what it was given is the voltage, not an overdraw
STALE_CHECK_SECONDS = 30  # how often the overload check runs without a sensor event (a sensor that went stale)
FORECAST_DAYS = 7


def _reported(state: Any) -> datetime.datetime | None:
    """When the sensor last reported (also an unchanged value); None without a state."""
    if state is None:
        return None
    return getattr(state, "last_reported", None) or state.last_updated


def _energy_unit(unit) -> bool:
    """Whether Home Assistant keeps statistics in this unit as energy (Wh, kWh, GJ ...): load balancing never reads them as a
    power."""
    from homeassistant.util.unit_conversion import EnergyConverter  # noqa: PLC0415

    return isinstance(unit, str) and unit in EnergyConverter.VALID_UNITS


def _unreadable_phase_unit(unit) -> bool:
    """Whether a phase sensor in this unit is no measurement: an energy (Wh, kWh ...) is no current, a reactive power or
    energy (var, kvar, kvarh ...) only part of it (read as amps, kvar was too low). The repair ISSUE_PHASE_UNITS names it."""
    return _energy_unit(unit) or reactive_unit(unit)
