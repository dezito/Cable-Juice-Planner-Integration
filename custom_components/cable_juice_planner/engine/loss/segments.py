"""The measured charging loss segments: found in the recorder's raw history or in its hourly statistics."""
from __future__ import annotations

from typing import Any

LOSS_GROUPS = ((0.0, 2.5, "< 2,5 kW"), (2.5, 4.0, "2,5-4 kW"), (4.0, 7.0, "4-7 kW"), (7.0, 100.0, "> 7 kW"))
LOSS_GROUP_SIZE = 10  # newest segments kept per power group
LOSS_MIN_SOC_DELTA = 5.0  # % per segment: the car reports its level with a delay, short segments are noisy
LOSS_MAX_SEGMENT_HOURS = 8.0
LOSS_MIN_POWER = 1000.0  # W: below this it is not charging
LOSS_MAX_LOW_POWER_SAMPLES = 0.1  # isolated recorder outliers are ignored; sustained dips break a segment
LOSS_METER_MAX_GAP = 20 * 60  # s between the meter readings around a change of the battery level
LOSS_POWER_MAX_GAP = 15 * 60  # s without a power value inside a segment
LOSS_STATISTICS_POWER_MIN_SOC_DELTA = 3.0  # % between two hourly means for the charging power by battery level
LOSS_SHARE_LIMITS = (-0.3, 0.6)  # a wrong battery size moves the loss, so the limits are wide
LOSS_THREE_PHASE_MIN_KW = 3.8  # above the most 1 phase can give (16 A * 230 V = 3.7 kW)
LOSS_PHASE_POWER_MARGIN = 1.15  # measured power above commanded phases x current x voltage by more than this: phases not observed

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
