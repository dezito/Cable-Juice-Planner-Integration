"""Energy units: the rule for the readers of an energy meter (the charger's kWh meter and its lifetime meter).

A meter is read in its own unit and given in kWh. No unit is kWh, as it always was; kWh and Wh are known in the ways they are written. The factors are those of Home Assistant's
EnergyConverter (kept the same by tests/test_charger_meter_units.py; this module imports nothing from Home Assistant, so the
engine can use it). A unit that is no energy gives no value instead of a guess, like a power sensor's (utils/power.py); the
repair entity_units names such a sensor.
"""
from __future__ import annotations

import re
from typing import Any

_FACTORS_TO_KWH: dict[str, float] = {
    "Wh": 0.001, "kWh": 1.0, "MWh": 1000.0, "GWh": 1e6, "TWh": 1e9, "mWh": 1e-6,
    "J": 1 / 3.6e6, "kJ": 1 / 3600, "MJ": 1 / 3.6, "GJ": 1000 / 3.6,
    "cal": 4.184 / 3.6e6, "kcal": 4.184 / 3600, "Mcal": 4.184 / 3.6, "Gcal": 4184 / 3.6,
    "thm": 105.4804 / 3.6,
}

ENERGY_UNITS: tuple[str, ...] = tuple(_FACTORS_TO_KWH)

# kWh and Wh without separators and case, also in Cyrillic (Russian and Bulgarian "ч", Ukrainian "год"): they can only mean one thing.
# Not the other prefixes (mwh is MWh or mWh), and nothing with a slash (kW/h)
_SPELLINGS: dict[str, float] = {"kwh": 1.0, "wh": 0.001, "квтч": 1.0, "квтгод": 1.0, "втч": 0.001, "втгод": 0.001}
_SEPARATORS = re.compile(r"[\s·⋅∙•*.\-]")


def energy_factor_to_kwh(unit: Any) -> float | None:
    """The factor that brings a value in this unit to kWh, None when the unit is no energy.

    No unit (None or "") is kWh. The case counts (MWh is not mWh), except for a spelling of kWh or Wh, which can only mean one
    thing (a template sensor's kwh, kW·h, кВт·ч)."""
    if unit is None:
        return 1.0
    if not isinstance(unit, str):
        return None
    unit = unit.strip()
    if not unit:
        return 1.0
    return _FACTORS_TO_KWH.get(unit, _SPELLINGS.get(_SEPARATORS.sub("", unit).casefold()))


def energy_unit_of(factor: float) -> str:
    """The unit with this factor, "" when there is none."""
    return next((unit for unit, value in _FACTORS_TO_KWH.items() if value == factor), "")


def statistic_energy_factor_to_kwh(statistic_unit: Any) -> float | None:
    """The factor that brings a value of statistics_during_period(..., units={"energy": "kWh"}) to kWh.

    statistic_unit: the unit the statistic was recorded in (get_metadata: "unit_of_measurement"). Home Assistant has converted a
    statistic in one of its energy units to kWh already: it is never converted again. Any other comes in its own unit."""
    return 1.0 if statistic_unit in _FACTORS_TO_KWH else energy_factor_to_kwh(statistic_unit)
