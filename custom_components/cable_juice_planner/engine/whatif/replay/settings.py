"""The replay of Scenario B: two sets of CJP settings over the same history."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from .models import PolicyResult, ReplayInput, Window, _ModelError, _finite
from .run import (
    COMPARE_TOLERANCE_KWH,
    CONSERVATION_TOLERANCE_KWH,
    EPS,
    _conservation,
    _difference,
    _enough_priced,
    _in_gap,
    _run,
    _slots,
    _validate,
    _with_estimated_prices,
)

# ---------------------------------------------------------------------------- #
# Scenario B: two sets of CJP settings replayed over the same history
# ---------------------------------------------------------------------------- #
#
# A deliberately small, modelled policy (it is not CJP's planner, only its main planning rule):
# at every plug-in the car is charged, in the cheapest hours
# of the connection, to the level that covers the drive that follows plus the daily homecoming
# reserve, but never above the maximum recommended level (a drive that needs more than that level
# is still covered, as CJP lifts the limit for a trip). The next drive is the recorded one, so this
# is a hindsight replay with perfect knowledge of the demand. It is what the two settings do in
# CJP's planning rule "needed for work + minimum daily level, capped at the maximum"; the planner's
# other rules (cheap-hour top-ups, solar, forced charging below the reserve) are not modelled.

SETTINGS_MODEL_VERSION = 2

SETTINGS_NOTES = (
    "modelled_policy",
    "settings_history_not_stored",
    "last_connection_left_out",
)


@dataclass(frozen=True)
class CjpSettings:
    """The two CJP settings that shape the daily charging level, in battery percent."""

    reserve: float  # min_daily_battery_level: the level the car should still have when it comes home
    maximum: float  # max_recommended_charge_limit_battery_level


def settings_target(need: float, settings: CjpSettings) -> float:
    """The level to leave a connection with: the next drive's need plus the reserve, capped at the maximum.

    A need above the maximum is still covered (the cap never goes below the need).
    """
    return min(100.0, need + settings.reserve, max(settings.maximum, need))


@dataclass
class SettingsResult:
    status: str  # ok | partial | unavailable
    reason: str | None
    model_version: int = SETTINGS_MODEL_VERSION
    baseline: PolicyResult | None = None
    alternative: PolicyResult | None = None
    baseline_settings: CjpSettings | None = None
    alternative_settings: CjpSettings | None = None
    targets: dict[str, list[float]] = field(default_factory=dict)
    windows_total: int = 0
    windows_replayed: int = 0
    stopped_at: float | None = None
    average_price: float | None = None
    max_conservation_error_kwh: float = 0.0
    notes: tuple[str, ...] = SETTINGS_NOTES
    warnings: tuple[str, ...] = ()
    provenance: Mapping[str, str] = field(default_factory=dict)
    ignored_events: int = 0
    comparable: bool = False
    comparable_reason: str | None = None
    difference: dict[str, float] | None = None  # alternative minus baseline; negative cost is cheaper
    method: str = "strict"
    estimated_windows: int = 0
    price_estimate: float | None = None
    calibrated_start: bool = False


def _validate_settings(baseline: CjpSettings, alternative: CjpSettings) -> str | None:
    for settings in (baseline, alternative):
        if not (_finite(settings.reserve) and 0.0 <= settings.reserve <= 100.0):
            return "invalid_settings"
        if not (_finite(settings.maximum) and 0.0 < settings.maximum <= 100.0):
            return "invalid_settings"
    if baseline == alternative:
        return "no_change"
    return None


def _gap_needs(data: ReplayInput, ordered: list[Window]) -> list[float]:
    """The battery percent the recorded drives after each window (up to the next one) use; the last window has no next one."""
    events = sorted(data.events, key=lambda e: e.ts)
    taken: set[int] = set()  # the same assignment as _run: a drive belongs to one gap
    needs = []
    for index, window in enumerate(ordered[:-1]):
        need = 0.0
        for position, event in enumerate(events):
            if position not in taken and _in_gap(event, window, ordered[index + 1].start):
                taken.add(position)
                if event.kind == "drive":
                    need += event.soc_percent
        needs.append(need)
    return needs


def replay_settings(data: ReplayInput, baseline: CjpSettings, alternative: CjpSettings) -> SettingsResult:
    """Replay two settings over the same demand. Never raises for bad data: it reports why.

    data.target_soc and data.smart_weekdays are not used (the targets come from the settings).
    """
    ordered = sorted(data.windows, key=lambda w: w.start)
    provenance = dict(data.provenance)
    usable_max = baseline.maximum if _finite(baseline.maximum) and baseline.maximum > 0 else 100.0
    reason = _validate(replace(data, target_soc=usable_max, smart_weekdays=None))
    if reason is None:
        reason = _validate_settings(baseline, alternative)
    if reason is None and len(ordered) < (3 if data.start_soc is None else 2):
        reason = "too_few_windows"  # the demand after the last connection is unknown (and the first one may only calibrate)
    if reason is not None:
        return SettingsResult(status="unavailable", reason=reason, windows_total=len(ordered), provenance=provenance)
    try:
        return _replay_settings(replace(data, smart_weekdays=None), ordered, baseline, alternative, provenance)
    except _ModelError as err:
        return SettingsResult(status="unavailable", reason=err.reason, windows_total=len(ordered), provenance=provenance)


def _replay_settings(
    data: ReplayInput, ordered: list[Window], baseline: CjpSettings, alternative: CjpSettings, provenance: dict[str, str]
) -> SettingsResult:
    needs = _gap_needs(data, ordered)
    candidates = ordered[:-1]  # the last connection's following drive is unknown
    measured = data
    data, price_fill, fully_priced = _with_estimated_prices(data, candidates)
    if not fully_priced and (price_fill is None or not _enough_priced(measured, candidates)):
        return SettingsResult(
            status="unavailable", reason="missing_prices", windows_total=len(ordered), provenance=provenance,
            warnings=measured.warnings,
        )
    base_targets = [settings_target(need, baseline) for need in needs]
    alt_targets = [settings_target(need, alternative) for need in needs]
    # an unknown starting level: the first connection brings both settings to the same level (the current setting's)
    calibrate_to = base_targets[0]
    base, base_stop, base_at, base_n = _run(data, "baseline", candidates, base_targets, ordered[-1].start, calibrate_to)
    alt, alt_stop, alt_at, alt_n = _run(data, "alternative", candidates, alt_targets, ordered[-1].start, calibrate_to)

    count = min(base_n, alt_n)
    stop, stopped = (base_stop, base_at) if base_n <= alt_n else (alt_stop, alt_at)
    if count == 0:
        return SettingsResult(status="unavailable", reason=stop or "no_windows", windows_total=len(ordered), provenance=provenance)
    if count < len(candidates):
        base, _, _, _ = _run(data, "baseline", candidates[:count], base_targets[:count], ordered[count].start, calibrate_to)
        alt, _, _, _ = _run(data, "alternative", candidates[:count], alt_targets[:count], ordered[count].start, calibrate_to)

    compared = ordered[:count]
    weighted = [(slot.price, slot.hours) for w in compared for slot in _slots(w, measured.prices) if slot.price is not None]
    hours = sum(h for _, h in weighted)
    average = sum(p * h for p, h in weighted) / hours if hours > 0 else None

    # the drives of every compared gap are used (the last one as the need only); the rest are not
    used = sum(1 for e in data.events if any(_in_gap(e, w, ordered[i + 1].start) for i, w in enumerate(compared)))
    estimated_windows = base.estimated_windows
    calibrated = base.calibrated
    warnings = (*data.warnings, *(("start_level_unknown_calibrated",) if calibrated else ()))

    error = max(_conservation(data, base), _conservation(data, alt))
    complete = count == len(candidates)
    result = SettingsResult(
        status="ok" if complete else "partial",
        reason=None if complete else stop,
        baseline=base,
        alternative=alt,
        baseline_settings=baseline,
        alternative_settings=alternative,
        targets={"baseline": base_targets[:count], "alternative": alt_targets[:count]},
        windows_total=len(ordered),
        windows_replayed=count,
        stopped_at=None if complete else stopped,
        average_price=average,
        max_conservation_error_kwh=error,
        warnings=warnings,
        provenance=provenance,
        ignored_events=len(data.events) - used,
        method="estimated" if estimated_windows or calibrated else "strict",
        estimated_windows=estimated_windows,
        price_estimate=price_fill,
        calibrated_start=calibrated,
    )
    if not error <= CONSERVATION_TOLERANCE_KWH:
        return SettingsResult(
            status="unavailable", reason="energy_conservation", windows_total=len(ordered), provenance=provenance,
            max_conservation_error_kwh=error,
        )

    # the settings aim at different levels by design, so only what must be delivered is compared:
    # a setting that covers less of the driving must not look cheaper for it
    if abs(base.unmet_driving_kwh - alt.unmet_driving_kwh) > COMPARE_TOLERANCE_KWH:
        result.comparable_reason = "unmet_driving_differs"
    elif average is None:
        result.comparable_reason = "no_prices"
    else:
        result.comparable = True
        # The settings differ mainly in the level the car ends with, which was bought once, in the cheap hours.
        # Valuing that energy at the period average would turn the cheap purchase into a gain for the higher
        # reserve, so it is valued at what the policy that holds it actually paid per kWh from the charger.
        holder = alt if alt.final_soc >= base.final_soc else base
        paid = holder.cost / holder.grid_kwh if holder.grid_kwh > EPS else average
        result.difference = _difference(data, alt, base, average, paid)
    return result
