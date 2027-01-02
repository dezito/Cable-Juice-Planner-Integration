"""Health checks: repairs for what Cable Juice Planner needs and for what has gone wrong with it (one per car or battery).

The watcher only reads. It never calls a service and never changes a device, the configuration or automations.yaml. A repair
is raised when something is wrong and removed only when it is positively fixed. Whatever can't be judged yet (before Home
Assistant has started, a state that is unavailable or unknown, an automations.yaml that can't be read) leaves the repair as it
is: Home Assistant keeps an "Ignore" while the repair stays, and a repair that is deleted and raised again opens again.

The repairs (the keys of "issues" in strings.json):
- entities_missing: a configured entity is disabled, or neither in the entity registry nor in the states.
- entity_units: a power, battery level or kWh meter sensor has a unit that the code can't read.
- blueprint_automation_lost: the automation made from a charger blueprint (the earlier one, or the charger's or the car's of the new
  ones) was seen running, and is now off or gone.
- charger_status_unknown: the charger's status is a value CJP does not know, and it has been held for a while.
- charger_not_following: the charger repeatedly did not follow the plan (the restarts gave up, or it charged without a rule).
- power_without_unit: a power sensor without a unit whose values look like kW (read as W it is 1000 times too small).
- battery_level_fraction: a battery level sensor whose values look like a share (0..1), not a percentage.
- price_unit_scale: a price sensor in a subunit of its currency (øre, ct), per MWh or per Wh (the repair converts nothing; the providers do not use the prices of the price sensors they recognise as wrong).
- consumption_frozen: the house consumption power sensor has shown the same value for FROZEN_AFTER or longer (the plan uses it for
  the house). Only that sensor is judged: the others (solar, battery flow, charger power) are legitimately 0 for hours.
- charger_outside_house_meter: the house consumption looks not to include this car's charger while the option
  charger_in_house_meter says it does (the charger is then subtracted from a house that never had it). The engine judges it
  from the stored hours (engine/energy/meter_check.py, JobResult.charger_meter); the option set to False removes it.
- price_missing: no price (real or forecast) from any configured price provider for the current hour, for PRICE_MISSING_HOURS hours or more (checked hourly; an hour whose Energi Data Service tariffs are lost is not judged). The planner uses the price history meanwhile; the repair goes when the hour has a price again.
- circuit_zero_on_stop: the option close_circuit_on_stop is on, so every stop sets the circuit limit to 0 A. Information only, so it is
  not forgotten when another charger is added to the circuit later (CJP cannot see a charger that is not linked); the option
  turned off removes it.

The three value repairs are judged by management/value_checks.py (the same file as in BattMind): from the state, and from the
history of the last few days, read at most once per VALUE_RECHECK. They are only raised and removed here, never fixed. The
sensors flagged by the two scale repairs (and their highest value) are kept in the health store once their list is known
(every sensor judged in one check, read intact from the store, or no repair and no store yet), so a restart keeps the repair
until they are judged fine.
The price repair asks the price provider (price_problems).

The state that must survive a restart is in a store of its own (not in the backups). Removing the entry deletes the repairs
(management/dependency_checks.py remove_issues) and the store (async_remove_health_store).
"""
from .common import (
    HEALTH_ISSUES,
    ISSUE_BATTERY_FRACTION,
    ISSUE_BLUEPRINT,
    ISSUE_CHARGER_OUTSIDE_METER,
    ISSUE_CIRCUIT_ZERO,
    ISSUE_CONSUMPTION_FROZEN,
    ISSUE_MISSING,
    ISSUE_NOT_FOLLOWING,
    ISSUE_POWER_UNIT,
    ISSUE_PRICE_MISSING,
    ISSUE_PRICE_SCALE,
    ISSUE_STATUS,
    ISSUE_UNITS,
    _local,
)
from .consumption import FROZEN_AFTER
from .units import CHARGER_BLUEPRINT_UPDATE_ISSUE, _energy_unit_ok, _power_unit_ok
from .watcher import (
    KNOWN_STATUS,
    NOT_FOLLOWING_EVENTS,
    PRICE_MISSING_HOURS,
    RECHECK_DELAY,
    STATUS_RECHECK_DELAY,
    STATUS_UNKNOWN_DAYS,
    async_remove_health_store,
    HealthWatcher,
    store_key,
)

__all__ = [
    "CHARGER_BLUEPRINT_UPDATE_ISSUE",
    "FROZEN_AFTER",
    "HEALTH_ISSUES",
    "ISSUE_BATTERY_FRACTION",
    "ISSUE_BLUEPRINT",
    "ISSUE_CHARGER_OUTSIDE_METER",
    "ISSUE_CIRCUIT_ZERO",
    "ISSUE_CONSUMPTION_FROZEN",
    "ISSUE_MISSING",
    "ISSUE_NOT_FOLLOWING",
    "ISSUE_POWER_UNIT",
    "ISSUE_PRICE_MISSING",
    "ISSUE_PRICE_SCALE",
    "ISSUE_STATUS",
    "ISSUE_UNITS",
    "KNOWN_STATUS",
    "NOT_FOLLOWING_EVENTS",
    "PRICE_MISSING_HOURS",
    "RECHECK_DELAY",
    "STATUS_RECHECK_DELAY",
    "STATUS_UNKNOWN_DAYS",
    "async_remove_health_store",
    "_energy_unit_ok",
    "HealthWatcher",
    "_local",
    "_power_unit_ok",
    "store_key",
]
