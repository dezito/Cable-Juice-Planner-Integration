"""The replay of Scenario D: the planned charging with the grid only (no solar)."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from .models import PolicyResult, ReplayInput, Window, _ModelError, _finite
from .run import CONSERVATION_TOLERANCE_KWH, _conservation, _enough_priced, _run, _slots, _validate, _with_estimated_prices
from .settings import SETTINGS_MODEL_VERSION, CjpSettings, settings_target, _gap_needs

# ---------------------------------------------------------------------------- #
# Scenario D: the planned charging with the grid only (no solar), for the period
# ---------------------------------------------------------------------------- #
#
# The same modelled policy as Scenario B for ONE set of settings (the current ones): every connection
# is charged, in the cheapest hours, from the grid to the level the next recorded drive needs plus the
# reserve, capped at the maximum. Solar is not used at all, which is what "no solar" means here: all
# energy is bought at the grid price. Missing prices and an unknown starting level are handled like in
# the other replays (an estimated price, a calibrating first connection).

PLAN_NOTES = (
    "modelled_policy",
    "last_connection_left_out",
)


@dataclass
class PlanResult:
    status: str  # ok | unavailable
    reason: str | None
    model_version: int = SETTINGS_MODEL_VERSION
    plan: PolicyResult | None = None
    settings: CjpSettings | None = None
    targets: list[float] = field(default_factory=list)
    windows_total: int = 0
    windows_replayed: int = 0
    average_price: float | None = None
    max_conservation_error_kwh: float = 0.0
    notes: tuple[str, ...] = PLAN_NOTES
    warnings: tuple[str, ...] = ()
    provenance: Mapping[str, str] = field(default_factory=dict)
    method: str = "strict"
    estimated_windows: int = 0
    price_estimate: float | None = None
    calibrated_start: bool = False


def replay_plan(data: ReplayInput, settings: CjpSettings) -> PlanResult:
    """Replay the planned grid-only charging of one set of settings. Never raises for bad data: it reports why."""
    ordered = sorted(data.windows, key=lambda w: w.start)
    provenance = dict(data.provenance)
    usable_max = settings.maximum if _finite(settings.maximum) and settings.maximum > 0 else 100.0
    reason = _validate(replace(data, target_soc=usable_max, smart_weekdays=None))
    if reason is None and not (_finite(settings.reserve) and 0.0 <= settings.reserve <= 100.0 and _finite(settings.maximum) and 0.0 < settings.maximum <= 100.0):
        reason = "invalid_settings"
    if reason is None and len(ordered) < (3 if data.start_soc is None else 2):
        reason = "too_few_windows"
    if reason is not None:
        return PlanResult(status="unavailable", reason=reason, windows_total=len(ordered), provenance=provenance)
    try:
        return _replay_plan(replace(data, smart_weekdays=None), ordered, settings, provenance)
    except _ModelError as err:
        return PlanResult(status="unavailable", reason=err.reason, windows_total=len(ordered), provenance=provenance)


def _replay_plan(data: ReplayInput, ordered: list[Window], settings: CjpSettings, provenance: dict[str, str]) -> PlanResult:
    needs = _gap_needs(data, ordered)
    candidates = ordered[:-1]
    measured = data
    data, price_fill, fully_priced = _with_estimated_prices(data, candidates)
    if not fully_priced and (price_fill is None or not _enough_priced(measured, candidates)):
        return PlanResult(status="unavailable", reason="missing_prices", windows_total=len(ordered), provenance=provenance, warnings=measured.warnings)
    targets = [settings_target(need, settings) for need in needs]
    plan, stop, _, count = _run(data, "planned", candidates, targets, ordered[-1].start, targets[0])
    if count == 0:
        return PlanResult(status="unavailable", reason=stop or "no_windows", windows_total=len(ordered), provenance=provenance)
    compared = ordered[:count]
    weighted = [(slot.price, slot.hours) for w in compared for slot in _slots(w, measured.prices) if slot.price is not None]
    hours = sum(h for _, h in weighted)
    average = sum(p * h for p, h in weighted) / hours if hours > 0 else None
    error = _conservation(data, plan)
    if not error <= CONSERVATION_TOLERANCE_KWH:
        return PlanResult(
            status="unavailable", reason="energy_conservation", windows_total=len(ordered), provenance=provenance, max_conservation_error_kwh=error,
        )
    estimated_windows, calibrated = plan.estimated_windows, plan.calibrated
    return PlanResult(
        status="ok",
        reason=None,
        plan=plan,
        settings=settings,
        targets=targets[:count],
        windows_total=len(ordered),
        windows_replayed=count,
        average_price=average,
        max_conservation_error_kwh=error,
        warnings=(*data.warnings, *(("start_level_unknown_calibrated",) if calibrated else ())),
        provenance=provenance,
        method="estimated" if estimated_windows or calibrated else "strict",
        estimated_windows=estimated_windows,
        price_estimate=price_fill,
        calibrated_start=calibrated,
    )
