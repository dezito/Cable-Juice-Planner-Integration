"""The data handed to and returned from the engine worker."""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Snapshot:
    """Plain data collected on the event loop for one worker job."""

    now: datetime.datetime
    tz: Any
    settings: dict[str, Any] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)
    attributes: dict[str, dict] = field(default_factory=dict)
    platforms: dict[str, str | None] = field(default_factory=dict)
    units: dict[str, str | None] = field(default_factory=dict)
    # seconds since each entity last reported (HA last_reported: also when the value did not change); missing = unknown
    report_ages: dict[str, float] = field(default_factory=dict)
    buffers: dict[str, list] = field(default_factory=dict)
    statistics: dict[str, list] = field(default_factory=dict)
    price_data: dict | None = None
    # a trial of the prices (engine price_trial): the engine keeps its own prices, the snapshot is judged on a copy of the provider
    price_trial: bool = False
    # the scheduled price read: the stored prices as they were before the snapshot are kept for its comparison (price_update)
    compare_prices: bool = False
    forecast_dict: dict | None = None
    # normalised hourly solar forecast rows by entity id: Solcast's detailedHourly, or the rows of Forecast.Solar or Helios
    # Forecast in the same shape (utils/solar_forecast.py); the name stays for the debug exports that hold it
    solcast: dict[str, list] = field(default_factory=dict)
    # set when the job read a configured solar forecast: the platform of its sensor ("" = not known); None otherwise
    solar_source: str | None = None
    astral: Any = None  # astral.Observer
    site: dict | None = None  # load balancing, see engine/site
    # the car's charger is on a circuit of the site options, or that is not known: the circuit is never set to 0 A at a stop
    # (read from the site entry's options by the coordinator, so it does not depend on the site being loaded)
    circuit_linked: bool = True
    # whether the charger automation has steps that set the car's charge limit; None: not known (coordinator/status_states.py)
    car_limit_steps: bool | None = None
    # whether it has steps that set the charging current (None: not known)
    charger_amps_steps: bool | None = None
    # BattMind's option "the system limits export" (read from its entry by the coordinator): None without BattMind. The
    # curtailment test of the solar charging (control/curtailment.py) does not run when BattMind says it does not
    export_limited: bool | None = None
    # the entity registry id of the configured charger kWh meter (None: not known); a rename of the same sensor keeps its count
    charger_meter_registry_id: str | None = None
    # the charger is shared with other cars and this one is not on it (another one is, or none is chosen): the status and
    # cable entities in states already say unplugged, and what the charger measures is not this car's (charger_meter.py)
    charger_away: bool = False
    # a guest's car is plugged in on the charger this car was chosen last on: nothing is planned, learned or sent to the car;
    # the manual charging switches charge it (charger_unit.py)
    charger_guest: bool = False


@dataclass
class JobResult:
    """Everything a worker job wants the event loop to publish."""

    states: dict[str, Any] = field(default_factory=dict)
    attributes: dict[str, dict[str, Any]] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)
    setting_limits: dict[str, dict[str, float]] = field(default_factory=dict)
    events: list[tuple[str, dict]] = field(default_factory=list)
    notifications: list[tuple[str, str, str]] = field(default_factory=list)
    mobile_notifications: list[dict] = field(default_factory=list)
    live_updates: list[dict] = field(default_factory=list)  # the live notification of the charging, sent to the phones only (control/live_status.py)
    db_saves: dict[str, Any] = field(default_factory=dict)
    config_updates: dict[str, Any] = field(default_factory=dict)
    value: Any = None
    error: BaseException | None = None
    request_reload: bool = False
    site: dict | None = None  # reservation / request / urgent for the site
    # charger events for the repair "charger_not_following" (management/health_checks.py): "gave_up" or "no_rule"
    charger_problems: list[str] = field(default_factory=list)
    # whether the house consumption sensor includes the charger, for the repair "charger_outside_house_meter"
    # (engine/energy/meter_check.py charger_meter_verdict); None: not judged in this job
    charger_meter: dict[str, Any] | None = None
    # the car was on the charger and it was unplugged: on a shared charger the choice of car no longer holds
    charger_unplugged: bool = False
    # what is wrong by what the engine knows, for the problem sensor (control/fail_safe.py report_conditions, coordinator/problems.py):
    # condition -> True, False, or None when this job can't judge it; empty: not asked in this job
    conditions: dict[str, bool | None] = field(default_factory=dict)
    # the old charges counted in Wh (engine/history/wh_repair.py note_wh_history), for their repair: how many, the first and the last;
    # None: not judged in this job
    wh_history: dict[str, Any] | None = None
    worker_thread: str = ""
    duration: float = 0.0
