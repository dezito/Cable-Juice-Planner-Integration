"""What a replay is given and what it gives: the connections, the events between them and the results, without any calculation."""
from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

REPLAY_MODEL_VERSION = 9
HOUR = 3600.0

# Scenario A with CJP's own recorded charging: three calculations over the same connections, drives and prices.
RECORDED_NOTES = (
    "booked_cost",
    "smart_hindsight_prices",
    "energy_balanced_to_cjp",
)
# Warnings and notes that no calculation gives any more: a result saved before that still carries them, and no card has a text for them.
REMOVED_WARNINGS = frozenset({
    "prices_legacy_unverified", "prices_from_price_history", "prices_dst_hour_copied", "public_charge_without_drive",
    "connections_estimated_from_battery_statistics", "events_inside_windows", "prices_estimated_windows", "levels_approximate",
    "recorded_energy_short", "recorded_solar_share", "recorded_days_split", "recorded_prices_estimated_lean_cjp",
    "recorded_path_short", "recorded_path_cut", "recorded_sessions_outside_connections",
})


REMOVED_NOTES = frozenset({
    "hindsight", "recorded_charging", "site_limits_not_replayed", "standby_not_modelled", "smart_planned_departure",
    "demand_from_recorded_drives", "extra_top_ups_not_modelled", "forced_low_battery_charging_not_modelled", "solar_not_modelled",
    "grid_buy_price_only", "grid_only_no_solar",
})


def drop_removed_codes(saved: dict[str, Any]) -> bool:
    """Take the warnings, notes and fields that no longer exist out of a saved result. True when something was taken out."""
    changed = saved.pop("price_sources", None) is not None  # (what each price entity gave: no longer published)
    for key, removed in (("warnings", REMOVED_WARNINGS), ("notes", REMOVED_NOTES)):
        values = saved.get(key)
        if isinstance(values, list) and removed.intersection(values):
            saved[key] = [value for value in values if value not in removed]
            changed = True
    return changed


LossFactor = Callable[[float], float]
"""kWh from the charger = kWh into the battery * (1 + factor(kw))."""
PowerCap = Callable[[int, float, float, float], float]
"""(phases, soc_start, soc_end, base_kw) -> the kW the car accepts across that SOC range."""


class WhatIfCancelled(Exception):
    """A running calculation was stopped (the integration is unloaded; raised by ReplayInput.on_window, it passes through replay())."""


def _no_cap(phases: int, soc_start: float, soc_end: float, base_kw: float) -> float:
    return base_kw


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class _ModelError(Exception):
    """A loss or power model returned something that cannot be charged with."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Window:
    """Connected at the charger from start to end (the unplug time is the departure).

    weekday: the local weekday (Monday = 0) of the departure, for the day selection.
    """

    start: float
    end: float
    weekday: int | None = None
    derived: bool = False  # estimated (from the battery level statistics, see derive.py, or modelled from the work plan), not measured
    modelled: bool = False  # of those: modelled from the work plan (see modelled.py)
    deadline: float | None = None
    """The planned departure inside the connection (the work plan, or 07:00 with Smart or Optimal weekly charging): the modelled "smart" charges
    before it, like a charger that is told a departure time and does not know when the car really leaves."""


@dataclass(frozen=True)
class Recorded:
    """What CJP itself charged in one connection (its charging history), for the "CJP" column of scenario A.

    cost: what CJP booked for it: one price per session, with solar and the home battery at CJP's own value. Smart and
    charging at once are grid only, so part of a difference to them can be the solar (local_kwh says how much)."""

    kwh: float  # from the charger: grid + local energy, without public charging
    percent: float  # battery percent charged (CJP's recorded percentage)
    cost: float
    local_kwh: float = 0.0


@dataclass(frozen=True)
class Event:
    """Something that moves the SOC while the car is away from the charger.

    kind "drive" (the only kind): soc_percent is the SOC used (>= 0).
    """

    ts: float
    kind: str
    soc_percent: float = 0.0


@dataclass(frozen=True)
class ReplayInput:
    windows: tuple[Window, ...]
    events: tuple[Event, ...]
    prices: Mapping[float, float]
    battery_kwh: float
    max_kw: float
    phases: int
    start_soc: float | None
    target_soc: float
    loss_factor: LossFactor
    power_cap: PowerCap = _no_cap
    provenance: Mapping[str, str] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()  # data the adapter had to leave out or could not verify
    estimated_hours: frozenset[float] = frozenset()  # (internal) hours whose price was estimated, see _with_estimated_prices
    smart_weekdays: frozenset[int] | None = None
    """None: smart on every window. Otherwise only on windows whose departure weekday is in
    the set; the other windows are charged immediately by both policies, so the result differs
    only on the selected days."""
    arrival_reserve: float | None = None
    """Scenario A: the level the car should come home with (CJP's minimum daily level): the goal CJP's recorded charging is judged by."""
    on_window: Callable[[int, int], None] | None = None
    """Called before each connection of the planned policy with (connections done, connections in all). It reports the
    progress and may raise to stop the replay (a stop is not an error of the data, so it is not caught here)."""
    recorded: Mapping[float, Recorded] | None = None
    """Scenario A: what CJP charged in each connection (keyed by the connection's start). With it the replay has three
    calculations: CJP's own recorded charging, "smart" and "asap" (replayed from the level the car comes home with)."""
    end_soc: float | None = None
    """The battery level at the last connection's unplug, read like the starting level. With it the energy CJP bought
    that no recorded drive explains (small trips, standby drain) is added as driving in all three calculations, so they
    deliver the same energy. Without it the three are not balanced and no adjusted difference is given."""
    start_levels: Mapping[float, float] = field(default_factory=dict)
    """The battery level at the start of connections that were estimated from the battery statistics (by their start)."""
    end_levels: Mapping[float, float] = field(default_factory=dict)
    """And at their end (by their start): the unplug time of an estimated connection is an estimate, a level read there is not."""
    may_calibrate: bool = False
    """Scenario A, a stretch after a gap in the data: without a known start level its first connection only brings the three
    to a common level, instead of the calculation being refused."""


@dataclass
class WindowResult:
    start: float
    end: float
    soc_in: float
    soc_out: float
    charged_kwh: float = 0.0  # into the battery
    grid_kwh: float = 0.0  # from the charger
    cost: float = 0.0
    unmet_target_kwh: float = 0.0  # battery kWh missing to the target at unplug
    drive_shortfall_kwh: float = 0.0  # driving after this window that the battery could not cover
    estimated: bool = False  # a price in this connection was estimated (see _with_estimated_prices)
    calibrated: bool = False  # the level before this connection was unknown: it only brings the car to a common level
    derived: bool = False  # the connection itself was estimated (from the battery level statistics or modelled from the work plan)
    modelled: bool = False  # of those: modelled from the work plan
    segment: int = 0  # the stretch of connections without a gap (scenario A) this connection belongs to

    @property
    def loss_kwh(self) -> float:
        return self.grid_kwh - self.charged_kwh


@dataclass
class PolicyResult:
    name: str
    windows: list[WindowResult] = field(default_factory=list)
    start_soc: float = 0.0
    final_soc: float = 0.0
    end_soc: float = 0.0
    lowest_soc: float = 0.0
    driven_percent: float = 0.0
    calibrated: bool = False  # the starting level was unknown (see _run)
    finals: list[float] = field(default_factory=list)  # the level at the last unplug of each stretch (scenario A with gaps)

    @property
    def estimated_cost(self) -> float:
        return sum(w.cost for w in self.windows if w.estimated)

    @property
    def estimated_windows(self) -> int:
        return sum(1 for w in self.windows if w.estimated)

    @property
    def charged_kwh(self) -> float:
        return sum(w.charged_kwh for w in self.windows)

    @property
    def grid_kwh(self) -> float:
        return sum(w.grid_kwh for w in self.windows)

    @property
    def loss_kwh(self) -> float:
        return sum(w.loss_kwh for w in self.windows)

    @property
    def cost(self) -> float:
        return sum(w.cost for w in self.windows)

    @property
    def unmet_target_kwh(self) -> float:
        return sum(w.unmet_target_kwh for w in self.windows)

    @property
    def unmet_driving_kwh(self) -> float:
        return sum(w.drive_shortfall_kwh for w in self.windows)

    @property
    def targets_met(self) -> int:
        return sum(1 for w in self.windows if w.unmet_target_kwh <= 1e-6)


@dataclass
class ReplayResult:
    status: str  # ok | partial | unavailable
    reason: str | None
    model_version: int = REPLAY_MODEL_VERSION
    smart: PolicyResult | None = None
    asap: PolicyResult | None = None
    windows_total: int = 0
    windows_replayed: int = 0
    stopped_at: float | None = None
    average_price: float | None = None
    max_conservation_error_kwh: float = 0.0
    notes: tuple[str, ...] = RECORDED_NOTES
    warnings: tuple[str, ...] = ()
    provenance: Mapping[str, str] = field(default_factory=dict)
    ignored_events: int = 0  # drives that were not replayed (see warnings)
    comparable: bool = False
    comparable_reason: str | None = None
    difference: dict[str, float] | None = None  # smart minus asap; negative cost is better
    method: str = "strict"  # "strict": measured data only; "estimated": some prices or the starting level were estimated
    estimated_windows: int = 0
    price_estimate: float | None = None  # the price used for the hours without one (the average of the priced hours)
    calibrated_start: bool = False
    cjp: PolicyResult | None = None  # scenario A: what CJP itself charged (smart and asap are replayed)
    differences: dict[str, dict[str, float | None]] | None = None  # scenario A: cjp_asap, cjp_smart and smart_asap (first minus second)
    energy: dict[str, float | None] | None = None  # scenario A: the energy balance (gap, charged and driven percent, end level)
    unit_prices: dict[str, Any] | None = None  # scenario A: the average price per kWh of the three and CJP's kWh at the others' price
    priced_hours: float = 0.0  # scenario A: the hours behind average_price (to combine the stretches)
    segments: int = 1  # scenario A: the stretches of connections without a gap that were compared
    skipped_segments: list[tuple[int, str]] = field(default_factory=list)  # (stretch, why) of those that could not be replayed
    parts: list[Any] = field(default_factory=list)  # scenario A with more than one stretch: the result of each
