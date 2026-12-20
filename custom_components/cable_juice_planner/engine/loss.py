"""Charging loss per charging power, measured continuously (engine part).

A segment runs from one change of the car's battery level to a later one (e.g. 55 % ->
60 %), so the battery side is exact: the level changes by whole percents. The energy
from the charger is the kWh meter, interpolated to the times of those changes. A
segment is only used while charging power stays above the minimum and phases stay the
same, and only once both the meter and the battery level have reported after it.

Older charging (beyond the recorder's raw history) comes from the hourly long-term
statistics: runs of hours with charging power throughout. Variable charging power is
expected when solar surplus controls the charger. These measurements count half.

The model, fitted over all segments:

    lost kWh = P0 * hours + c(phases) * kWh from the charger

P0: what the car uses while it charges (electronics, battery management), the same for
1 and 3 phases. c: the loss of the car's charger. The share lost at a power P is
P0 / P + c, so a low power (solar on 1 phase) loses the most. kWh per % uses the
configured battery size; a wrong size only moves the loss, the plan stays consistent.
"""
from __future__ import annotations

import datetime
import logging
import math
import statistics
from typing import Any

from ..const import CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS
from .history.history import NUM_POINTS
from .soc_power import (
    VIRTUAL_DONE_DRAW_MINUTES,
    VIRTUAL_DONE_ENDS,
    VIRTUAL_DONE_LOOKBACK_MINUTES,
    VIRTUAL_DONE_MIN_CHARGING_MINUTES,
    VIRTUAL_DONE_MIN_KW,
    VIRTUAL_SOC_POWER_MIN_KW,
    add_pending_virtual_sample,
    add_virtual_sample,
    build_soc_power_model,
    build_virtual_soc_power_model,
    merge_power_segments,
    merge_statistics_segments,
    virtual_done_fits,
    virtual_samples_from_done,
)

_LOGGER = logging.getLogger(__name__)

LOSS_GROUPS = ((0.0, 2.5, "< 2,5 kW"), (2.5, 4.0, "2,5-4 kW"), (4.0, 7.0, "4-7 kW"), (7.0, 100.0, "> 7 kW"))
LOSS_GROUP_SIZE = 10  # newest segments kept per power group
LOSS_MIN_SOC_DELTA = 5.0  # % per segment: the car reports its level with a delay, short segments are noisy
LOSS_MAX_SEGMENT_HOURS = 8.0
LOSS_MIN_POWER = 1000.0  # W: below this it is not charging
LOSS_MAX_LOW_POWER_SAMPLES = 0.1  # isolated recorder outliers are ignored; sustained dips break a segment
LOSS_OUTLIER_MIN_SEGMENTS = 6
LOSS_OUTLIER_MAX_FRACTION = 0.2
LOSS_OUTLIER_MIN_RESIDUAL = 0.05
LOSS_METER_MAX_GAP = 20 * 60  # s between the meter readings around a change of the battery level
LOSS_POWER_MAX_GAP = 15 * 60  # s without a power value inside a segment
LOSS_STATISTICS_WEIGHT = 0.5
LOSS_STATISTICS_POWER_MIN_SOC_DELTA = 3.0  # % between two hourly means for the charging power by battery level
LOSS_SEGMENT_VERSION = 2
SOC_POWER_STATISTICS_VERSION = 1
LOSS_SHARE_LIMITS = (-0.3, 0.6)  # a wrong battery size moves the loss, so the limits are wide
CAPACITY_MONTHS = 36
LOSS_THREE_PHASE_MIN_KW = 3.8  # above the most 1 phase can give (16 A * 230 V = 3.7 kW)
LOSS_PHASE_POWER_MARGIN = 1.15  # measured power above commanded phases x current x voltage by more than this: phases not observed
VIRTUAL_SETTLE_MINUTES = 2  # a virtual EV is measured only this long after full current and charging began (its ramp)

Series = list[tuple[float, float]]  # (timestamp, value)


def _group(kw: float) -> str:
    return next(name for low, high, name in LOSS_GROUPS if low <= kw < high)


def _value_at(series: Series, ts: float, max_gap: float) -> float | None:
    """Linear interpolation between the readings around ts (None when they are too far apart)."""
    for (t1, v1), (t2, v2) in zip(series, series[1:]):
        if t1 <= ts <= t2:
            if t2 - t1 > max_gap and ts not in (t1, t2):
                return None
            return v1 if t2 == t1 else v1 + (v2 - v1) * (ts - t1) / (t2 - t1)
    return None


def _state_at(series: Series, ts: float) -> float | None:
    """The value in force at ts (a step series)."""
    value = None
    for t, v in series:
        if t > ts:
            break
        value = v
    return value


def _phase_count(phase_series: list[Series], ts_from: float, ts_to: float) -> int | None:
    """Phases with current during [ts_from, ts_to], None when unknown or changing."""
    if not phase_series or not all(phase_series):
        return None
    counts = set()
    times = sorted({ts_from, *(t for series in phase_series for t, _ in series if ts_from < t < ts_to)})
    for ts in times:
        values = [_state_at(series, ts) for series in phase_series]
        if any(v is None for v in values):
            return None
        counts.add(sum(1 for v in values if v > 0))
    return counts.pop() if len(counts) == 1 else None


def _commanded_amps(phase_series: list[Series], ts_from: float, ts_to: float) -> float | None:
    """The highest phase current CJP commanded, averaged over the window by time. None when unknown."""
    if not phase_series or not all(phase_series) or ts_to <= ts_from:
        return None
    times = sorted({ts_from, ts_to, *(t for series in phase_series for t, _ in series if ts_from < t < ts_to)})
    total = 0.0
    for start, end in zip(times, times[1:]):
        values = [_state_at(series, start) for series in phase_series]
        if any(v is None for v in values):
            return None
        total += max(values) * (end - start)
    return total / (ts_to - ts_from)


def _infer_phases(kw: float, configured: int) -> int:
    return 3 if configured >= 3 and kw > LOSS_THREE_PHASE_MIN_KW else 1


def _power_continuous(power: list[tuple[float, float, float, float]], ts_from: float, ts_to: float) -> bool:
    """power: (start, mean, min, max) of 5 minute statistics or of single readings."""
    inside = [row for row in power if ts_from - 300 < row[0] < ts_to]
    if not inside:
        return False
    starts = [ts_from, *(row[0] for row in inside if row[0] > ts_from), ts_to]
    if max(b - a for a, b in zip(starts, starts[1:])) > LOSS_POWER_MAX_GAP:
        return False
    low_power = [
        index for index, row in enumerate(power)
        if ts_from - 300 < row[0] < ts_to and row[1] < LOSS_MIN_POWER
    ]
    max_low_power = max(1, int(len(inside) * LOSS_MAX_LOW_POWER_SAMPLES))
    if len(low_power) > max_low_power:
        return False
    return all(
        (index == 0 or power[index - 1][1] >= LOSS_MIN_POWER)
        and (index == len(power) - 1 or power[index + 1][1] >= LOSS_MIN_POWER)
        for index in low_power
    )


def _segment(
    start: float,
    end: float,
    kwh_in: float,
    soc_delta: float,
    battery_size: float,
    phases: int,
    source: str,
    soc_start: float,
    soc_end: float,
    phase_observed: bool,
    power_min_w: float | None = None,
    power_max_w: float | None = None,
) -> dict | None:
    hours = (end - start) / 3600
    if kwh_in <= 0.0 or hours <= 0.0:
        return None
    kwh_battery = battery_size * soc_delta / 100
    share = 1 - kwh_battery / kwh_in
    if not LOSS_SHARE_LIMITS[0] <= share <= LOSS_SHARE_LIMITS[1]:
        return None
    kw = kwh_in / hours
    return {
        "start": start,
        "end": end,
        "hours": round(hours, 4),
        "kwh": round(kwh_in, 3),
        "kwh_battery": round(kwh_battery, 3),
        "soc_delta": round(soc_delta, 1),
        "soc_start": round(soc_start, 1),
        "soc_end": round(soc_end, 1),
        "kw": round(kw, 3),
        "phases": phases,
        "phase_observed": phase_observed,
        "loss": round(share, 4),
        "source": source,
        "group": _group(kw),
        **({"power_min_w": power_min_w, "power_max_w": power_max_w} if power_min_w is not None and power_max_w is not None else {}),
    }


def find_segments(
    soc: Series, meter: Series, power, phase_series: list[Series], battery_size: float, configured_phases: int, source: str = "history",
    voltage: float | None = None,
) -> list[dict]:
    """Segments from changes of the battery level in raw history (sorted series).

    The phases are those CJP commanded (phase_series), and only observed when the measured power agrees with them: with the
    grid voltage given, a segment whose power is more than LOSS_PHASE_POWER_MARGIN above what the commanded current on the
    commanded phases can give (the charger charged by itself, or on more phases or current than commanded) is not observed.
    Less power than commanded is a taper, which is exactly what is learned, and stays observed."""
    # only real changes are anchors: the first reading is the level from before
    ticks: Series = [(ts, value) for (_, previous), (ts, value) in zip(soc, soc[1:]) if value != previous]
    last_meter = meter[-1][0] if meter else 0.0
    last_soc = soc[-1][0] if soc else 0.0
    segments = []
    i = 0
    while i < len(ticks) - 1:
        t_a, v_a = ticks[i]
        kwh_a = _value_at(meter, t_a, LOSS_METER_MAX_GAP)
        best = None
        for j in range(i + 1, len(ticks)):
            t_b, v_b = ticks[j]
            if v_b <= ticks[j - 1][1] or t_b - t_a > LOSS_MAX_SEGMENT_HOURS * 3600:
                break
            # both entities must have reported after the end of the segment
            if t_b >= last_meter or t_b >= last_soc:
                break
            if kwh_a is None or not _power_continuous(power, t_a, t_b):
                break
            kwh_b = _value_at(meter, t_b, LOSS_METER_MAX_GAP)
            if kwh_b is not None and kwh_b > kwh_a:
                best = (j, kwh_b)
        if best is None:
            i += 1
            continue
        j, kwh_b = best
        t_b, v_b = ticks[j]
        if v_b - v_a >= LOSS_MIN_SOC_DELTA:
            phases = _phase_count(phase_series, t_a, t_b)
            phase_observed = phases is not None and phases > 0
            if phase_observed and voltage:
                amps = _commanded_amps(phase_series, t_a, t_b)
                measured_kw = (kwh_b - kwh_a) / ((t_b - t_a) / 3600)
                if amps is None or measured_kw > phases * amps * voltage / 1000 * LOSS_PHASE_POWER_MARGIN:
                    phase_observed = False
            if not phase_observed:
                phases = _infer_phases((kwh_b - kwh_a) / ((t_b - t_a) / 3600), configured_phases)
            observed_power = [row for row in power if t_a - 300 < row[0] < t_b]
            power_min_w = min((row[2] for row in observed_power), default=None)
            power_max_w = max((row[3] for row in observed_power), default=None)
            if (segment := _segment(
                t_a, t_b, kwh_b - kwh_a, v_b - v_a, battery_size, phases, source,
                v_a, v_b, phase_observed, power_min_w, power_max_w,
            )) is not None:
                segments.append(segment)
            i = j
        else:
            i += 1
    return segments


def find_statistics_segments(hours: list[dict], battery_size: float, configured_phases: int) -> list[dict]:
    """Segments from runs of hours with charging power throughout (hourly statistics).

    hours: {"start", "power_mean", "power_min", "power_max", "kwh" (meter change), "soc" (mean)}
    The mean battery level is the level at the middle of the hour, so from the middle of the
    first to the middle of the last hour: half of the first and last hour's kWh plus the rest.
    """
    def charging(hour):
        mean = hour.get("power_mean") or 0.0
        return (
            mean >= LOSS_MIN_POWER
            and (hour.get("kwh") or 0.0) > 0.0 and hour.get("soc") is not None
        )

    segments = []
    run: list[dict] = []
    for hour in [*sorted(hours, key=lambda h: h["start"]), None]:
        same = (
            hour is not None and charging(hour) and run and hour["start"] - run[-1]["start"] == 3600
        )
        if same:
            run.append(hour)
            continue
        if len(run) >= 3:
            soc_delta = run[-1]["soc"] - run[0]["soc"]
            kwh = run[0]["kwh"] / 2 + sum(h["kwh"] for h in run[1:-1]) + run[-1]["kwh"] / 2
            start, end = run[0]["start"] + 1800, run[-1]["start"] + 1800
            if soc_delta >= LOSS_MIN_SOC_DELTA:
                phases = _infer_phases(kwh / ((end - start) / 3600), configured_phases)
                if (segment := _segment(
                    start, end, kwh, soc_delta, battery_size, phases, "statistics",
                    run[0]["soc"], run[-1]["soc"], False,
                )) is not None:
                    segments.append(segment)
        run = [hour] if hour is not None and charging(hour) else []
    return segments


def find_statistics_power_segments(hours: list[dict], battery_size: float, configured_phases: int) -> list[dict]:
    """Hour pairs of steady charging, for the charging power by battery level (soc_power).

    hours as in find_statistics_segments. The mean level is the level at the middle of the
    hour, so a segment runs from the middle of one hour to the middle of the next, with half
    of each hour's kWh. An hour that is not steady (it started or stopped, or the power
    changed) is left out. The hourly statistics have no phases: they are known from the
    power only when the charger has 1 phase, or above what 1 phase can give; a lower power
    on a 3 phase charger is ambiguous and left out.
    """
    def steady(hour):
        return (
            (hour.get("power_min") or 0.0) >= LOSS_MIN_POWER
            and (hour.get("kwh") or 0.0) > 0.0
            and hour.get("soc") is not None
        )

    segments = []
    ordered = sorted(hours, key=lambda h: h["start"])
    for first, second in zip(ordered, ordered[1:]):
        if second["start"] - first["start"] != 3600 or not steady(first) or not steady(second):
            continue
        soc_delta = second["soc"] - first["soc"]
        if soc_delta < LOSS_STATISTICS_POWER_MIN_SOC_DELTA:
            continue
        kwh = (first["kwh"] + second["kwh"]) / 2
        if configured_phases >= 3:
            if kwh <= LOSS_THREE_PHASE_MIN_KW:
                continue
            phases = 3
        else:
            phases = 1
        if (segment := _segment(
            first["start"] + 1800, second["start"] + 1800, kwh, soc_delta, battery_size, phases, "statistics",
            first["soc"], second["soc"], False,
            min(first["power_min"], second["power_min"]), max(first.get("power_max") or 0.0, second.get("power_max") or 0.0),
        )) is not None:
            segments.append(segment)
    return segments


def merge_segments(old: list[dict], new: list[dict]) -> list[dict]:
    """Add new segments (the same charging found again is skipped), newest LOSS_GROUP_SIZE per group."""
    merged = list(old)
    for segment in new:
        if not any(seg["start"] < segment["end"] and segment["start"] < seg["end"] for seg in merged):
            merged.append(segment)
    kept = []
    for _, _, name in LOSS_GROUPS:
        group = sorted((s for s in merged if s["group"] == name), key=lambda s: s["start"], reverse=True)
        kept += group[:LOSS_GROUP_SIZE]
    return sorted(kept, key=lambda s: s["start"])


def _solve(matrix: list[list[float]], vector: list[float]) -> list[float] | None:
    """Gaussian elimination for the small normal equations (None when singular)."""
    n = len(vector)
    a = [row[:] + [vector[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-9:
            return None
        a[col], a[pivot] = a[pivot], a[col]
        for r in range(n):
            if r != col:
                factor = a[r][col] / a[col][col]
                a[r] = [x - factor * y for x, y in zip(a[r], a[col])]
    return [a[i][n] / a[i][i] for i in range(n)]


def _fit_model(segments: list[dict], fallback_share: float) -> dict:
    """P0 (kW) and c per phase count by non-negative weighted least squares."""
    if not segments:
        return {"status": "no_data", "p0": 0.0, "c": {1: fallback_share, 3: fallback_share}}
    weight = lambda s: LOSS_STATISTICS_WEIGHT if s["source"] == "statistics" else 1.0  # noqa: E731
    lost = lambda s: s["kwh"] - s["kwh_battery"]  # noqa: E731
    if len({s["group"] for s in segments}) < 2:
        share = sum(weight(s) * lost(s) for s in segments) / sum(weight(s) * s["kwh"] for s in segments)
        return {"status": "one_group", "p0": 0.0, "c": {1: share, 3: share}}

    phases = sorted({s["phases"] for s in segments})

    def solve_non_negative():
        columns = ["p0", *phases]
        rows = []
        for s in segments:
            features = [s["hours"]] + [s["kwh"] if s["phases"] == ph else 0.0 for ph in phases]
            rows.append((features, lost(s), weight(s)))
        size = len(columns)
        matrix = [[sum(w * f[i] * f[j] for f, _, w in rows) for j in range(size)] for i in range(size)]
        vector = [sum(w * f[i] * y for f, y, w in rows) for i in range(size)]

        # There are only a few phase coefficients. Try every active set and keep the
        # least-squares solution with all coefficients >= 0. When one reaches zero,
        # the others are fitted again instead of retaining a biased P0.
        best: tuple[float, list[float]] | None = None
        for mask in range(1 << size):
            active = [i for i in range(size) if mask & (1 << i)]
            values = [0.0] * size
            if active:
                solution = _solve(
                    [[matrix[i][j] for j in active] for i in active],
                    [vector[i] for i in active],
                )
                if solution is None or any(value < -1e-9 for value in solution):
                    continue
                for index, value in zip(active, solution):
                    values[index] = max(value, 0.0)
            error = sum(w * (y - sum(x * value for x, value in zip(f, values))) ** 2 for f, y, w in rows)
            if best is None or error < best[0]:
                best = (error, values)
        return dict(zip(columns, best[1] if best else [0.0] * size))

    result = solve_non_negative()
    c = {ph: result[ph] for ph in phases}
    for ph in (1, 3):
        c.setdefault(ph, c[phases[0]])
    return {"status": "model", "p0": result["p0"], "c": c}


def _outlier_segments(segments: list[dict]) -> tuple[list[dict], list[dict]]:
    """Exclude clear, isolated deviations from robust per-phase loss curves."""
    if len(segments) < LOSS_OUTLIER_MIN_SEGMENTS:
        return segments, []

    indices = set()
    for phases in {s["phases"] for s in segments}:
        phase_indices = [i for i, s in enumerate(segments) if s["phases"] == phases]
        if len(phase_indices) < 3:
            continue
        points = [(1 / segments[i]["kw"], segments[i]["loss"]) for i in phase_indices]
        slopes = [
            (y2 - y1) / (x2 - x1)
            for index, (x1, y1) in enumerate(points)
            for x2, y2 in points[index + 1:]
            if x2 != x1
        ]
        slope = statistics.median(slopes) if slopes else 0.0
        intercept = statistics.median(y - slope * x for x, y in points)
        residuals = [y - (slope * x + intercept) for x, y in points]
        center = statistics.median(residuals)
        mad = statistics.median(abs(residual - center) for residual in residuals)
        threshold = max(LOSS_OUTLIER_MIN_RESIDUAL, 3.5 * 1.4826 * mad)
        indices.update(
            segment_index for segment_index, residual in zip(phase_indices, residuals)
            if abs(residual - center) > threshold
        )

    max_outliers = max(1, int(len(segments) * LOSS_OUTLIER_MAX_FRACTION))
    if not indices or len(indices) > max_outliers or len(segments) - len(indices) < LOSS_OUTLIER_MIN_SEGMENTS - 1:
        return segments, []
    return (
        [segment for i, segment in enumerate(segments) if i not in indices],
        [segment for i, segment in enumerate(segments) if i in indices],
    )


def fit_model(segments: list[dict], fallback_share: float) -> dict:
    """Fit the loss model, ignoring a few isolated measurements far from its curve.

    status: no_data (the configured loss), one_group (one measured loss for every power)
    or model (P0 and c fitted, needs segments in at least two power groups).
    """
    accepted, _ = _outlier_segments(segments)
    return _fit_model(accepted, fallback_share)


def loss_share(model: dict, kw: float, phases: int) -> float:
    """The share of the energy from the charger that is lost at kw."""
    return (model["p0"] / kw if kw > 0 else 0.0) + model["c"][3 if phases >= 3 else 1]


class Loss:
    """The measured charging loss per power (database charging_loss)."""

    def load_charging_loss_db(self, database) -> None:
        self.charging_loss_db = database if isinstance(database, dict) and isinstance(database.get("segments"), list) else {"segments": [], "backfilled": False}
        if self.charging_loss_db.get("segment_version") != LOSS_SEGMENT_VERSION:
            self.charging_loss_db.update(segments=[], backfilled=False, segment_version=LOSS_SEGMENT_VERSION)
            self.mark_dirty("charging_loss")
        self.charging_loss_db.setdefault("soc_power_segments", [])
        self.charging_loss_db.setdefault("soc_power_statistics", [])
        self.charging_loss_db.setdefault("virtual_soc_power_charges", [])
        self.charging_loss_db.setdefault("virtual_soc_power_pending", [])
        self.charging_loss_db.setdefault("virtual_charge_end_kw", [])
        self._rebuild_soc_power_model()

    def _rebuild_soc_power_model(self) -> None:
        # the two never mix: a virtual EV's level is counted from the charger meter, not the car's
        if not self.is_ev_configured():
            self.soc_power_model = build_virtual_soc_power_model(self.charging_loss_db.get("virtual_soc_power_charges", []))
            return
        self.soc_power_model = build_soc_power_model([
            *self.charging_loss_db.get("soc_power_segments", []),
            *self.charging_loss_db.get("soc_power_statistics", []),
        ])

    def record_virtual_charge_power(self) -> None:
        """Every cron without a car integration: what the car drew in the last cron interval while CJP asked for full
        current, kept until the charger is done and the level it was at is known. Never stops the rest of the cron."""
        try:
            self._record_virtual_charge_power()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Charging power by battery level: could not record the virtual EV's charging power")

    def _watch_virtual_charge_meter(self) -> None:
        """Every cron while measurements wait: a meter that is lower than the last time (it started over) can't tell how
        much was charged after them."""
        pending = self.charging_loss_db.get("virtual_soc_power_pending")
        if not pending:
            return
        meter = self.charger_meter_kwh()
        if meter is None:
            return
        if meter < pending[-1].get("meter_seen", pending[-1]["meter"]) - 0.001:
            self.drop_virtual_charge_power()
        elif meter > pending[-1].get("meter_seen", pending[-1]["meter"]):
            pending[-1] = {**pending[-1], "meter_seen": round(meter, 4)}
            self.mark_dirty("charging_loss")

    def _record_virtual_charge_power(self) -> None:
        if self.is_ev_configured() or self.charger_guest():
            return
        self._watch_virtual_charge_meter()
        if self.charger_action != "charge" or self.charger_hold_active():
            return
        interval = min(int(self.config["cron_interval"]), 15)  # as the planner runs (coordinator/events.py)
        # full current, and charging, since a while before the interval: the car ramps up after both, and solar steps, load
        # balancing and the charger test are no limit of the car (a minute of slack: the cron is not to the second)
        settled = interval + VIRTUAL_SETTLE_MINUTES
        full = self._minutes_since(self.full_current_since)
        released = self._minutes_since(self._charger_test_released_at)
        if full is None or full < settled - 1 or (released is not None and released < settled):
            return
        meter = self.charger_meter_kwh()
        if meter is None:
            return
        charger = self.config["charger"]["entity_ids"]
        status_id, power_id = charger["status_entity_id"], charger["charger_power_entity_id"]
        now = self.now()
        start = now - datetime.timedelta(minutes=interval)
        if self.get_state(status_id, try_history=False, error_state="unavailable") not in CHARGER_CHARGING_STATUS:
            return
        statuses = self.history.get_values(status_id, now - datetime.timedelta(minutes=settled), now, error_state=[])
        if not statuses or any(value not in CHARGER_CHARGING_STATUS for value in statuses):
            return
        if not self.is_entity_configured(power_id) or not self._charger_power_readable(power_id):
            return
        if self.get_state(power_id, float_type=True, try_history=False, error_state=None) is None:
            return
        # a reading under the minimum is a start, a stop or the trickle at the very end: no measurement
        watts = self.history.get_values(power_id, start, now, float_type=True, convert_to="W", error_state=[])
        if not watts or not all(watt >= VIRTUAL_SOC_POWER_MIN_KW * 1000 for watt in watts):
            return
        phases = sum(1 for amps in self.current_charging_amps if amps > 0)
        timestamp = self._snap.now.timestamp()
        sample = {
            "time": timestamp,
            "hours": round(interval / 60, 4),
            "kw": round(sum(watts) / len(watts) / 1000, 3),
            "commanded_kw": round(sum(self.current_charging_amps) * self.config["charger"]["power_voltage"] / 1000, 3),
            "phases": 3 if phases >= 3 else 1,
            "meter": round(meter, 4),
        }
        self.charging_loss_db["virtual_soc_power_pending"] = add_pending_virtual_sample(
            self.charging_loss_db.get("virtual_soc_power_pending", []), sample, timestamp
        )
        self.mark_dirty("charging_loss")

    def judge_virtual_charge_done(self) -> tuple[bool, bool]:
        """A virtual EV's charger reports done: (is the car full, may the charge be learned from).

        The charger must have been charging for VIRTUAL_DONE_MIN_CHARGING_MINUTES since it last started (a done a few
        seconds after a start is not the car being full), the car must have drawn power for VIRTUAL_DONE_DRAW_MINUTES in
        the last VIRTUAL_DONE_LOOKBACK_MINUTES, and the last of that must fit how the car ends a charge
        (virtual_done_fits). The power is read from when the car last drew, not from now: the charger's done, and this job,
        can come minutes later. A power that can't be read can't be judged: the car counts as full, as before, and nothing
        is learned. Never stops the status handling.
        """
        try:
            return self._judge_virtual_charge_done()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Charging power by battery level: could not judge the virtual EV's finished charge")
            return True, False

    def _judge_virtual_charge_done(self) -> tuple[bool, bool]:
        power_id = self.config["charger"]["entity_ids"]["charger_power_entity_id"]
        if not self.is_entity_configured(power_id) or not self._charger_power_readable(power_id):
            return True, False
        now = self.now()
        lookback = VIRTUAL_DONE_LOOKBACK_MINUTES
        # evenly spaced points, each holding the power at its time
        watts = self.history.get_values(power_id, now - datetime.timedelta(minutes=lookback), now, float_type=True, convert_to="W", error_state=[])
        if not watts:
            return True, False
        charged = self._minutes_charged_before_done(now - datetime.timedelta(minutes=lookback), now)
        if charged is not None and charged < VIRTUAL_DONE_MIN_CHARGING_MINUTES:
            _LOGGER.info("The charger reports done %.1f minutes after it started charging: the car does not count as full", charged)
            return False, False
        minutes_each = lookback / (NUM_POINTS - 1)
        drawing = [watt / 1000 for watt in watts if watt >= VIRTUAL_DONE_MIN_KW * 1000]
        needed = math.ceil(VIRTUAL_DONE_DRAW_MINUTES / minutes_each) - 1  # a point of slack at the edges
        if len(drawing) < needed:
            _LOGGER.info("The charger reports done, but the car has hardly drawn anything: it does not count as full")
            return False, False
        end_kw = sum(drawing[-needed:]) / needed
        ends = list(self.charging_loss_db.get("virtual_charge_end_kw", []))
        fits = virtual_done_fits(ends, end_kw)
        # every end after real charging is remembered, also one that did not fit: a wrong first impression corrects itself
        if not self.charger_hold_active():
            self.charging_loss_db["virtual_charge_end_kw"] = [*ends, round(end_kw, 3)][-VIRTUAL_DONE_ENDS:]
            self.mark_dirty("charging_loss")
        if not fits:
            _LOGGER.info("The charger reports done after ending at %.2f kW, not how this car ends a charge: it does not count as full", end_kw)
        return fits, fits

    def _minutes_charged_before_done(self, start: datetime.datetime, now: datetime.datetime) -> float | None:
        """How long the charger had been charging, without a break, when it reported done. None when the history does not
        show it."""
        status_id = self.config["charger"]["entity_ids"]["status_entity_id"]
        rows = self.history.get_values(status_id, start, now, include_timestamps=True, error_state={})
        done, since = now, None
        for moment, value in sorted(rows.items(), reverse=True):
            if since is None and value in CHARGER_COMPLETED_STATUS:
                done = moment
            elif value in CHARGER_CHARGING_STATUS:
                since = moment
            else:
                break
        return None if since is None else (done - since).total_seconds() / 60

    def reset_virtual_charging_curve(self) -> None:
        """button reset_charging_curve: forget everything the virtual EV's charging curve was learned from."""
        self.charging_loss_db.update(virtual_soc_power_charges=[], virtual_soc_power_pending=[], virtual_charge_end_kw=[])
        self.mark_dirty("charging_loss")
        self._rebuild_soc_power_model()
        self.publish_soc_power_model()

    def complete_virtual_charge_power(self) -> None:
        """The charger is done while CJP asked for charge: the car is at the completed level, so the waiting measurements
        get the level they were taken at. Never stops the handling of the status."""
        try:
            self._complete_virtual_charge_power()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Charging power by battery level: could not learn from the virtual EV's finished charge")

    def _complete_virtual_charge_power(self) -> None:
        self._watch_virtual_charge_meter()
        pending = self.charging_loss_db.get("virtual_soc_power_pending", [])
        if self.is_ev_configured() or not pending or self.charger_action != "charge" or self.charger_hold_active() or self.charger_meter_pending():
            return
        meter = self.charger_meter_kwh()
        if meter is None:
            return
        timestamp = self._snap.now.timestamp()
        learned = virtual_samples_from_done(
            pending, meter, min(self.get_completed_battery_level(), 100.0), self.percentage_to_kwh(1.0, include_charging_loss=True), timestamp
        )
        self.charging_loss_db["virtual_soc_power_pending"] = []
        samples = self.charging_loss_db.get("virtual_soc_power_charges", [])
        for sample in learned:
            samples = add_virtual_sample(samples, sample, timestamp)
        self.charging_loss_db["virtual_soc_power_charges"] = samples
        _LOGGER.debug("Charging power by battery level: %s of %s measurements learned from a finished charge", len(learned), len(pending))
        self.mark_dirty("charging_loss")
        self._rebuild_soc_power_model()
        self.publish_soc_power_model()

    def drop_virtual_charge_power(self) -> None:
        """Unplugged before the charger was done: the levels of the waiting measurements stay unknown."""
        if self.charging_loss_db.get("virtual_soc_power_pending"):
            self.charging_loss_db["virtual_soc_power_pending"] = []
            self.mark_dirty("charging_loss")

    def soc_power_statistics_read(self) -> bool:
        return self.charging_loss_db.get("soc_power_statistics_version") == SOC_POWER_STATISTICS_VERSION

    def _fallback_loss_share(self) -> float:
        loss = abs(self.config["charger"]["charging_loss"])  # kWh from the charger = kWh in the car * (1 + loss)
        return loss / (1 + loss)

    def charging_loss_update(self, data: dict) -> dict | None:
        """data from the coordinator: raw history (soc, meter, power, phases) and/or hourly statistics.

        Returns the segments per power group, so the coordinator knows which groups still
        need older statistics. backfill=True marks the history as read.
        """
        if not self.is_ev_configured():
            return None
        battery_size = float(self.config["ev_car"]["battery_size"])
        configured = int(self.config["charger"]["charging_phases"])
        found = []
        if data.get("soc") and data.get("meter"):
            voltage = float(self.config["charger"]["power_voltage"]) or None
            found += find_segments(
                data["soc"], data["meter"], data.get("power") or [], data.get("phases") or [], battery_size, configured,
                data.get("source", "history"), voltage,
            )
        if data.get("hours"):
            found += find_statistics_segments(data["hours"], battery_size, configured)
        if data.get("soc") and data.get("meter"):
            power_segments = merge_power_segments(
                self.charging_loss_db.get("soc_power_segments", []),
                found,
                min(data["soc"][0][0], data["meter"][0][0]),
                self._snap.now.timestamp(),
            )
            if power_segments != self.charging_loss_db.get("soc_power_segments", []):
                self.charging_loss_db["soc_power_segments"] = power_segments
                self.mark_dirty("charging_loss")
        if data.get("hours"):
            statistics_segments = merge_statistics_segments(
                self.charging_loss_db.get("soc_power_statistics", []),
                find_statistics_power_segments(data["hours"], battery_size, configured),
                self._snap.now.timestamp(),
            )
            if statistics_segments != self.charging_loss_db.get("soc_power_statistics", []):
                self.charging_loss_db["soc_power_statistics"] = statistics_segments
                self.mark_dirty("charging_loss")
        if data.get("soc_power_statistics_done"):
            self.charging_loss_db["soc_power_statistics_version"] = SOC_POWER_STATISTICS_VERSION
            self.mark_dirty("charging_loss")
        self._rebuild_soc_power_model()
        segments = merge_segments(self.charging_loss_db.get("segments", []), found)
        # every segment counts per month, also those not kept: kWh per % over time (battery capacity)
        months = self.charging_loss_db.setdefault("months", {})
        for segment in found:
            month = datetime.datetime.fromtimestamp(segment["start"], self._snap.tz).strftime("%Y-%m")
            entry = months.setdefault(month, {}).setdefault(segment["group"], {"kwh": 0.0, "soc": 0.0, "starts": []})
            if segment["start"] not in entry["starts"]:
                entry["starts"].append(segment["start"])
                entry["kwh"] = round(entry["kwh"] + segment["kwh"], 3)
                entry["soc"] = round(entry["soc"] + segment["soc_delta"], 1)
                self.mark_dirty("charging_loss")
        for month in sorted(months)[:-CAPACITY_MONTHS]:
            del months[month]
        changed = segments != self.charging_loss_db.get("segments")
        if changed or data.get("backfill"):
            self.charging_loss_db["segments"] = segments
            if data.get("backfill"):
                self.charging_loss_db["backfilled"] = True
            self.mark_dirty("charging_loss")
        _LOGGER.debug("Charging loss: %s new segments, %s kept", len(found), len(segments))
        self.publish_charging_loss_model()
        self.publish_soc_power_model()
        return {name: sum(1 for s in segments if s["group"] == name) for _, _, name in LOSS_GROUPS}

    def charging_loss_reset(self) -> None:
        """button recalculate_charging_loss: forget the segments, the coordinator reads the history again."""
        self.charging_loss_db = {
            "segments": [], "soc_power_segments": [], "soc_power_statistics": [],
            "virtual_soc_power_charges": [], "virtual_soc_power_pending": [], "virtual_charge_end_kw": [],
            "backfilled": False, "segment_version": LOSS_SEGMENT_VERSION,
        }
        self._rebuild_soc_power_model()
        self.mark_dirty("charging_loss")
        self.publish_charging_loss_model()
        self.publish_soc_power_model()

    def publish_soc_power_model(self) -> None:
        self.set_state("soc_charging_power_model", self.soc_power_model["status"])
        self.set_attr("soc_charging_power_model", "bands", self.soc_power_model["bands"])
        self.set_attr("soc_charging_power_model", "minimum_sessions", self.soc_power_model["min_sessions"])
        self.set_attr("soc_charging_power_model", "best_sessions", self.soc_power_model.get("best_sessions", 0))

    def publish_charging_loss_model(self) -> None:
        """The sensor: the loss at the max charging power, kWh from the charger per 1 % (what the
        plan needs, independent of the battery size), the curves and the measurements."""
        if not self.is_ev_configured():
            return
        segments = self.charging_loss_db.get("segments", [])
        fallback_share = self._fallback_loss_share()
        display_segments, rejected_segments = _outlier_segments(segments)
        model = _fit_model(display_segments, fallback_share)
        voltage = float(self.config["charger"]["power_voltage"])
        max_amps = int(self.config["charger"]["charging_max_amp"])
        configured = int(self.config["charger"]["charging_phases"])
        battery_size = float(self.config["ev_car"]["battery_size"])
        measured_groups = {s["group"] for s in display_segments}
        measured_phases = {3 if s["phases"] >= 3 else 1 for s in display_segments}

        def per_percent(share: float) -> float:
            return battery_size / 100 / (1 - share) if share < 1 else 0.0

        curve: dict[str, list] = {}
        # without data the configured loss (one flat line), with one group only where it was measured,
        # with a model for every phase count that has measurements
        phase_counts = sorted({configured}) if model["status"] == "no_data" else sorted(measured_phases)
        for phases in phase_counts:
            points = []
            for amps in range(6, max(max_amps, 6) + 1):
                kw = amps * voltage * phases / 1000
                if model["status"] == "one_group" and _group(kw) not in measured_groups:
                    continue
                fixed = model["p0"] / kw
                loss = fixed + model["c"][phases]
                points.append({
                    "amps": amps, "phases": phases, "kw": round(kw, 3), "loss": round(loss, 4), "fixed": round(fixed, 4),
                    "charger": round(model["c"][phases], 4), "kwh_per_percent": round(per_percent(loss), 4),
                })
            if points:
                curve[str(phases)] = points
        all_points = sorted((p for points in curve.values() for p in points), key=lambda p: p["kw"])
        low, top = (all_points[0], all_points[-1]) if all_points else (None, None)

        # measured: kWh from the charger per 1 % of the battery level
        def measured(group_segments):
            soc = sum(s["soc_delta"] for s in group_segments)
            return round(sum(s["kwh"] for s in group_segments) / soc, 4) if soc else None

        def segment_attributes(s):
            return {
                "time": local(s["start"]), "kw": s["kw"], "loss": s["loss"], "phases": s["phases"], "soc_delta": s["soc_delta"],
                "kwh": s["kwh"], "kwh_per_percent": round(s["kwh"] / s["soc_delta"], 4), "source": s["source"],
            }

        local = lambda ts: datetime.datetime.fromtimestamp(ts, self._snap.tz).isoformat(timespec="minutes")  # noqa: E731
        self.set_state("charging_loss_model", round(top["loss"] * 100, 1) if top else None)
        attrs = {
            "status": model["status"],
            "kwh_per_percent": measured(display_segments),
            "kwh_per_percent_configured": round(per_percent(self._fallback_loss_share()), 4),
            # what the plan uses now: the configured or (use_measured_charging_loss) the measured loss
            "plan_uses_measured": self.switch_state("use_measured_charging_loss", error_state="off") == "on" and model["status"] != "no_data",
            "kwh_per_percent_plan": round(battery_size / 100 * (1 + self.charging_loss_factor()), 4),
            "fixed_kw": round(model["p0"], 3),
            "charger_loss_1_phase": round(model["c"][1], 4) if 1 in measured_phases else None,
            "charger_loss_3_phases": round(model["c"][3], 4) if 3 in measured_phases else None,
            "configured_loss": round(self._fallback_loss_share(), 4),
            "battery_size": battery_size,
            "loss_low": low,
            "loss_high": top,
            "groups": {name: sum(1 for s in display_segments if s["group"] == name) for _, _, name in LOSS_GROUPS},
            "groups_kwh_per_percent": {name: measured([s for s in display_segments if s["group"] == name]) for _, _, name in LOSS_GROUPS},
            "segments": [segment_attributes(s) for s in display_segments],
            "rejected_segments": [segment_attributes(s) for s in rejected_segments],
            "curve": curve,
            # kWh per % per month and group: falling over the years = less battery capacity (or less loss), rising = more loss
            "capacity_months": [
                {"month": month, "group": group, "kwh_per_percent": round(v["kwh"] / v["soc"], 4), "segments": len(v["starts"])}
                for month, groups in sorted(self.charging_loss_db.get("months", {}).items())
                for group, v in groups.items() if v["soc"]
            ],
            "backfilled": bool(self.charging_loss_db.get("backfilled")),
            # how far back each group had to go for its measurements
            "group_oldest": {
                name: local(min(s["start"] for s in group)) if (group := [s for s in display_segments if s["group"] == name]) else None
                for _, _, name in LOSS_GROUPS
            },
        }
        for key, value in attrs.items():
            self.set_attr("charging_loss_model", key, value)

    def measured_charging_loss_factor(self, kw: float | None = None) -> float | None:
        """The measured loss as kWh from the charger / kWh in the car - 1 (None without measurements).

        At kw when the model knows more than one power (one group: the measured loss at any
        power), else at the max charging power, which the planned grid charging uses.
        """
        segments = self.charging_loss_db.get("segments", [])
        model = fit_model(segments, self._fallback_loss_share())
        if model["status"] == "no_data":
            return None
        configured = int(self.config["charger"]["charging_phases"])
        if kw is None or kw <= 0 or model["status"] != "model":
            kw = int(self.config["charger"]["charging_max_amp"]) * float(self.config["charger"]["power_voltage"]) * configured / 1000
        share = loss_share(model, kw, 3 if configured >= 3 and kw > LOSS_THREE_PHASE_MIN_KW else 1)
        # may be a little negative when the battery size is set too high: the plan still fits
        return share / (1 - share) if share < 1 else None

    def charging_loss_backfilled(self) -> bool:
        return bool(self.charging_loss_db.get("backfilled"))


def resample_steps(series: Series, start: float, end: float, step: float = 300.0) -> list[tuple[float, float, float, float]]:
    """(start, mean, min, max) per step from readings that only come on a change (the value holds until the next)."""
    rows = []
    t = start - start % step
    index = 0
    current = None
    while t < end:
        values = []
        while index < len(series) and series[index][0] <= t:
            current = series[index][1]
            index += 1
        if current is not None:
            values.append(current)
        look = index
        while look < len(series) and series[look][0] < t + step:
            values.append(series[look][1])
            look += 1
        if values:
            rows.append((t, sum(values) / len(values), min(values), max(values)))
        t += step
    return rows


def as_series(rows: Any) -> Series:
    """(timestamp, float) pairs from recorder rows, unknown values skipped."""
    result = []
    for ts, value in rows:
        try:
            result.append((float(ts), float(value)))
        except (TypeError, ValueError):
            continue
    return sorted(result)
