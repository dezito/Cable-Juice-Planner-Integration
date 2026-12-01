"""Learn a conservative charging-power cap from stable, phase-matched SOC segments."""
from __future__ import annotations

import math
from statistics import median
from typing import Any

SOC_POWER_BAND_SIZE = 10
SOC_POWER_MIN_SESSIONS = 3
SOC_POWER_SESSION_GAP = 30 * 60
SOC_POWER_STABILITY_RANGE = 0.1
SOC_POWER_TAPER_RATIO = 0.9
SOC_POWER_HISTORY_DAYS = 180
SOC_POWER_MAX_SEGMENTS = 2000
# a car without its integration (virtual EV): the level it counts can be far from the car's, so it has its own learner
# (build_virtual_soc_power_model; the numbers are user decisions, chosen from a month of one car's charging)
VIRTUAL_SOC_POWER_MIN_KW = 0.3  # a lower reading is a start, a stop or the trickle at the very end
VIRTUAL_SOC_POWER_MIN_BAND_HOURS = 10 / 60  # a charge counts in a level only with at least this long in it
VIRTUAL_SOC_POWER_MIN_CHARGES = 3  # a level has its own limit after this many charges
VIRTUAL_SOC_POWER_CHARGES = 5  # the lowest of the newest this many: one bad day does not stay for good
VIRTUAL_SOC_POWER_MARGIN = 0.9  # the plan counts on 10 % less power than measured, to be on the safe side
# the car's own top power: what this many of its newest charges at the current asked now have reached. A charge counts
# only when its measurements reach this many points back from full: one that only tops up never shows the top
VIRTUAL_SOC_POWER_TOP_RANK = 3
VIRTUAL_SOC_POWER_TOP_CHARGES = 10
VIRTUAL_SOC_POWER_TOP_SPAN = 20.0
VIRTUAL_SOC_POWER_MAX_SAMPLES = 5000
# dones closer than this are one charge: a car that tops up reports done again. It is also the longest pause the level
# is counted back across (virtual_samples_from_done)
VIRTUAL_SOC_POWER_SESSION_GAP = 12 * 3600
VIRTUAL_SOC_POWER_PENDING_HOURS = 72  # a measurement that waited longer for the charger to be done is dropped
# the meter must have counted at least this share of what the later measurements drew, else it was behind
VIRTUAL_SOC_POWER_METER_SHARE = 0.7
VIRTUAL_SOC_POWER_METER_SLACK_KWH = 0.05
# a done is believed only when the power just before it fits how this car ends a charge (virtual_done_fits)
VIRTUAL_DONE_MIN_KW = 0.05
VIRTUAL_DONE_LOOKBACK_MINUTES = 30  # the car's last drawing is looked for this far back: the charger's done can come late
VIRTUAL_DONE_DRAW_MINUTES = 5  # it must have drawn this long in that time, whatever the planning interval is
# and the charger must have been charging this long since it last started: a done seconds after a start is not the car
# being full, whatever was drawn before a pause or an unplug
VIRTUAL_DONE_MIN_CHARGING_MINUTES = 1
VIRTUAL_DONE_MIN_ENDS = 3
VIRTUAL_DONE_ENDS = 5  # the newest ends kept
VIRTUAL_DONE_RANGE = 2.0


def _stable(segment: dict[str, Any]) -> bool:
    try:
        kw = float(segment["kw"])
        low = float(segment["power_min_w"])
        high = float(segment["power_max_w"])
        return (
            kw > 0
            and low > 0
            and high >= low
            and high - low <= kw * 1000 * SOC_POWER_STABILITY_RANGE
        )
    except (KeyError, TypeError, ValueError):
        return False


def _trusted(segment: dict[str, Any]) -> bool:
    """Raw history with observed phases, or hourly statistics whose phases were unambiguous."""
    source = segment.get("source")
    return (source == "history" and segment.get("phase_observed") is True) or source == "statistics"


def merge_statistics_segments(old: list[dict[str, Any]], new: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """Add hourly-statistics segments (the same hours found again replace each other), bounded like the raw ones."""
    cutoff = now - SOC_POWER_HISTORY_DAYS * 86400
    unique = {
        (segment["start"], segment["end"], segment["phases"]): segment
        for segment in [*old, *new]
        if isinstance(segment, dict) and segment.get("source") == "statistics" and segment.get("start", 0) >= cutoff
    }
    return sorted(unique.values(), key=lambda segment: segment["start"])[-SOC_POWER_MAX_SEGMENTS:]


def merge_power_segments(
    old: list[dict[str, Any]],
    new: list[dict[str, Any]],
    window_start: float,
    now: float,
) -> list[dict[str, Any]]:
    """Replace recent raw-history segments and retain a bounded rolling history."""
    retained = []
    for segment in old:
        if not isinstance(segment, dict) or segment.get("source") != "history" or segment.get("phase_observed") is not True:
            continue
        try:
            if float(segment["end"]) < window_start:
                retained.append(segment)
        except (KeyError, TypeError, ValueError):
            continue
    merged = retained + [
        segment for segment in new
        if segment.get("source") == "history" and segment.get("phase_observed") is True
    ]
    cutoff = now - SOC_POWER_HISTORY_DAYS * 86400
    unique = {
        (segment["start"], segment["end"], segment["phases"]): segment
        for segment in merged
        if segment.get("start", 0) >= cutoff
    }
    return sorted(unique.values(), key=lambda segment: segment["start"])[-SOC_POWER_MAX_SEGMENTS:]


def _sessions(segments: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    sessions: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    last_end = 0.0
    last_soc_end = 0.0
    last_phases = 0
    for segment in sorted(segments, key=lambda item: item["start"]):
        try:
            start = float(segment["start"])
            end = float(segment["end"])
            phases = int(segment["phases"])
            soc_start = float(segment["soc_start"])
            soc_end = float(segment["soc_end"])
        except (KeyError, TypeError, ValueError):
            continue
        if (
            not _stable(segment)
            or not _trusted(segment)
            or phases not in (1, 3)
            or end <= start
            or not 0 <= soc_start < soc_end <= 100
        ):
            continue
        if current and (
            phases != last_phases
            or start > last_end + SOC_POWER_SESSION_GAP
            or soc_start < last_soc_end - 1.0
        ):
            sessions.append(current)
            current = []
        current.append(segment)
        last_end = max(last_end, end)
        last_soc_end = soc_end
        last_phases = phases
    if current:
        sessions.append(current)
    return sessions


def _band_rows(segments: list[dict[str, Any]]) -> dict[tuple[int, int], dict[str, Any]]:
    """The rows per (phases, band) from segments of one source."""
    samples: dict[tuple[int, int], dict[float, float]] = {}
    tapered: dict[tuple[int, int], dict[float, float]] = {}
    seen: dict[tuple[int, int], list[float]] = {}

    for session in _sessions(segments):
        session_id = float(session[0]["start"])
        by_band: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for segment in session:
            midpoint = (float(segment["soc_start"]) + float(segment["soc_end"])) / 2
            band = min(int(midpoint // SOC_POWER_BAND_SIZE) * SOC_POWER_BAND_SIZE, 90)
            key = (int(segment["phases"]), band)
            by_band.setdefault(key, []).append(segment)
            samples.setdefault(key, {})[session_id] = 0.0
            seen.setdefault(key, []).append(float(segment["kw"]))

        for (phases, band), rows in by_band.items():
            candidate_caps = []
            for segment in rows:
                start_soc = float(segment["soc_start"])
                midpoint = (start_soc + float(segment["soc_end"])) / 2
                lower_power = [
                    float(previous["kw"])
                    for previous in session
                    if int(previous["phases"]) == phases
                    and float(previous["end"]) <= float(segment["start"])
                    and float(previous["soc_end"]) <= start_soc + 1.0
                    and (float(previous["soc_start"]) + float(previous["soc_end"])) / 2
                    <= midpoint - SOC_POWER_BAND_SIZE
                ]
                if lower_power and float(segment["kw"]) < max(lower_power) * SOC_POWER_TAPER_RATIO:
                    candidate_caps.append(float(segment["kw"]))
            if candidate_caps:
                tapered.setdefault((phases, band), {})[session_id] = min(candidate_caps)

    rows = {}
    for phases, band in sorted(set(samples) | set(tapered)):
        observations = tapered.get((phases, band), {})
        cap = min(observations.values()) if len(observations) >= SOC_POWER_MIN_SESSIONS else None
        rows[(phases, band)] = {
            "phases": phases,
            "soc_start": band,
            "soc_end": band + SOC_POWER_BAND_SIZE,
            "sessions": len(observations),
            "sample_sessions": len(samples.get((phases, band), {})),
            # what the car typically drew at this level in its stable segments (the median): shown while no limit is learned,
            # so the chart is not empty. Never used by the plan (planning_power_cap reads cap_kw only)
            "observed_kw": round(median(seen[(phases, band)]), 2) if seen.get((phases, band)) else None,
            "cap_kw": round(cap, 2) if cap is not None else None,
        }
    return rows


def build_soc_power_model(segments: list[dict[str, Any]]) -> dict[str, Any]:
    """Learn a band's cap only when it repeatedly tapers within distinct stable sessions.

    A band without a cap from the raw history takes the cap of the hourly statistics (marked
    source "statistics") until the raw history has measured it itself.
    """
    own = _band_rows([segment for segment in segments if segment.get("source") == "history"])
    older = _band_rows([segment for segment in segments if segment.get("source") == "statistics"])
    rows = []
    for key in sorted(set(own) | set(older)):
        row = own.get(key)
        fallback = older.get(key)
        if fallback is not None and (row is None or (row["cap_kw"] is None and fallback["cap_kw"] is not None)):
            row = {**fallback, "source": "statistics"}
        rows.append(row)
    return {
        "status": "ready" if any(row["cap_kw"] is not None for row in rows) else "learning" if rows else "no_data",
        "min_sessions": SOC_POWER_MIN_SESSIONS,
        # the most slower sessions in one level so far (the dashboard's "x / 3"): how close the nearest limit is
        "best_sessions": max((row["sessions"] for row in rows), default=0),
        "bands": rows,
    }


def virtual_usual_ends(ends: list[float]) -> list[float]:
    """The ends that fit how this car ends a charge: one odd one among them says nothing about the car."""
    return [end for end in ends if virtual_done_fits(ends, end)]


def virtual_done_fits(ends: list[float], end_kw: float) -> bool:
    """Whether the power just before the charger reported done is how this car ends a charge (user decision: judged by
    what is learned, as cars differ). ends are the earlier ones. Until there are enough, any real charging counts. Then it
    must be within VIRTUAL_DONE_RANGE times their median: much less or much more is a done that is not the car being full.
    """
    if end_kw < VIRTUAL_DONE_MIN_KW:
        return False
    if len(ends) < VIRTUAL_DONE_MIN_ENDS:
        return True
    usual = median(ends)
    return usual / VIRTUAL_DONE_RANGE <= end_kw <= usual * VIRTUAL_DONE_RANGE


def _virtual_sample(sample: Any) -> dict[str, float] | None:
    """A stored measurement of a virtual EV (one cron interval at full current), None when it is not usable."""
    try:
        values = {key: float(sample[key]) for key in ("time", "hours", "kw", "commanded_kw", "soc", "phases", "charge", "peak")}
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in values.values()):
        return None
    if values["hours"] <= 0 or values["kw"] < VIRTUAL_SOC_POWER_MIN_KW or values["commanded_kw"] <= 0:
        return None
    if not 0 < values["soc"] < 100 or values["phases"] not in (1, 3):
        return None
    return values


def add_virtual_sample(old: list[dict[str, Any]], sample: dict[str, Any], now: float) -> list[dict[str, Any]]:
    """Add a measurement, keeping the same rolling history as for a car with its integration."""
    cutoff = now - SOC_POWER_HISTORY_DAYS * 86400
    kept = [row for row in [*old, sample] if (values := _virtual_sample(row)) is not None and values["time"] >= cutoff]
    return kept[-VIRTUAL_SOC_POWER_MAX_SAMPLES:]


def _pending_sample(sample: Any) -> dict[str, float] | None:
    """A measurement waiting for the charger to be done: it has the meter (kWh) at its end, and no level yet."""
    try:
        values = {key: float(sample[key]) for key in ("time", "hours", "kw", "commanded_kw", "phases", "meter")}
    except (KeyError, TypeError, ValueError):
        return None
    return values if all(math.isfinite(value) for value in values.values()) else None


def add_pending_virtual_sample(old: list[dict[str, Any]], sample: dict[str, Any], now: float) -> list[dict[str, Any]]:
    """Keep a measurement until the charger is done. A meter that went back (a meter per session) can't tell how much
    was charged after the measurements before it, so they are dropped."""
    cutoff = now - VIRTUAL_SOC_POWER_PENDING_HOURS * 3600
    kept = [values for row in old if (values := _pending_sample(row)) is not None and values["time"] >= cutoff]
    if kept and sample["meter"] < kept[-1]["meter"]:
        kept = []
    return [*kept, sample][-VIRTUAL_SOC_POWER_MAX_SAMPLES:]


def virtual_samples_from_done(
    pending: list[dict[str, Any]], end_meter: float, done_level: float, kwh_per_percent: float, now: float,
) -> list[dict[str, Any]]:
    """The waiting measurements with the level the car had, counted back from the charger being done.

    The level the virtual EV counts can be far from the car's, but when the charger is done the car is at done_level.
    Each measurement was therefore done_level less what the meter counted after the middle of its interval. A meter that
    counted clearly less than the later measurements drew was behind: then nothing is learned from this charge. A gap
    longer than VIRTUAL_SOC_POWER_SESSION_GAP before the next measurement or the done may hide an unplug nobody saw (the
    car drove and charged elsewhere), so nothing before it is labelled.

    Each carries its charge (the time of the done) and peak: the highest power of the whole wait, also of what gets no
    level, when it reaches VIRTUAL_SOC_POWER_TOP_SPAN points back, else 0.
    """
    if kwh_per_percent <= 0:
        return []
    cutoff = now - VIRTUAL_SOC_POWER_PENDING_HOURS * 3600
    rows = sorted(
        (values for row in pending if (values := _pending_sample(row)) is not None and values["time"] >= cutoff),
        key=lambda row: row["time"],
    )
    reaches = bool(rows) and (end_meter - rows[0]["meter"]) / kwh_per_percent >= VIRTUAL_SOC_POWER_TOP_SPAN
    peak = max(row["kw"] for row in rows) if reaches else 0.0
    samples = []
    later = 0.0  # what the measurements after this one drew
    following = now  # the start of the next measurement, or the done
    for row in reversed(rows):
        if following - row["time"] > VIRTUAL_SOC_POWER_SESSION_GAP:
            break
        following = row["time"] - row["hours"] * 3600
        counted = end_meter - row["meter"]
        if counted < 0 or counted < later * VIRTUAL_SOC_POWER_METER_SHARE - VIRTUAL_SOC_POWER_METER_SLACK_KWH:
            return []
        energy = row["kw"] * row["hours"]
        later += energy
        level = done_level - (counted + energy / 2) / kwh_per_percent
        if 0 < level < 100:
            sample = {key: row[key] for key in ("time", "hours", "kw", "commanded_kw")}
            samples.append({**sample, "soc": round(level, 1), "phases": int(row["phases"]), "charge": round(now), "peak": peak})
    return samples[::-1]


def _virtual_charges(samples: list[dict[str, float]]) -> list[list[dict[str, float]]]:
    """The measurements of each charge, the oldest first."""
    charges: list[list[dict[str, float]]] = []
    previous = None
    for sample in sorted(samples, key=lambda item: (item["charge"], item["time"])):
        if previous is None or sample["charge"] - previous > VIRTUAL_SOC_POWER_SESSION_GAP:
            charges.append([])
        charges[-1].append(sample)
        previous = sample["charge"]
    return charges


def _car_limited(kw: float, commanded_kw: float, asked_kw: float) -> float:
    """What a measurement says the car takes at most: its power, when it held itself under what CJP asked for, or when
    that was what CJP asks for now (the plan counts on 10 % less than measured also then). Taking all of a lower current
    says nothing: infinite."""
    return kw if kw < commanded_kw * SOC_POWER_TAPER_RATIO or commanded_kw >= asked_kw * 0.95 else math.inf


def _asked_kw(charges: list[list[dict[str, float]]]) -> float:
    """The full power CJP asks for now: that of the newest charge."""
    return max(sample["commanded_kw"] for sample in charges[-1])


def _virtual_top(charges: list[list[dict[str, float]]]) -> float:
    """The car's own top power: reached by VIRTUAL_SOC_POWER_TOP_RANK of the newest charges, infinite when not known.
    Only charges at the current asked now: another current says nothing about this one."""
    asked = _asked_kw(charges)
    tops = []
    for charge in charges:
        peak, commanded = max((sample["peak"], sample["commanded_kw"]) for sample in charge)
        if peak > 0 and abs(commanded - asked) <= asked * 0.05:
            tops.append(_car_limited(peak, commanded, asked))
    tops = sorted(tops[-VIRTUAL_SOC_POWER_TOP_CHARGES:], reverse=True)
    return tops[VIRTUAL_SOC_POWER_TOP_RANK - 1] if len(tops) >= VIRTUAL_SOC_POWER_TOP_RANK else math.inf


def build_virtual_soc_power_model(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """The limits per level of a car without its integration, with the same rows as build_soc_power_model.

    A charge counts in a level where it spent at least VIRTUAL_SOC_POWER_MIN_BAND_HOURS, with its average power there. A
    level learns from VIRTUAL_SOC_POWER_MIN_CHARGES charges: the lowest of the newest VIRTUAL_SOC_POWER_CHARGES. A level
    without its own has the car's own top power (_virtual_top), and a higher level is never faster than a lower one. The
    plan counts on VIRTUAL_SOC_POWER_MARGIN of that. A limit not learned in the level itself is marked "carried".
    "sessions" are the charges that count in a level, "sample_sessions" all that were measured there.
    """
    valid = [values for sample in samples if (values := _virtual_sample(sample)) is not None]
    rows = []
    for phases in sorted({int(sample["phases"]) for sample in valid}):
        charges = _virtual_charges([sample for sample in valid if int(sample["phases"]) == phases])
        measured: dict[int, list[tuple[float, float]]] = {}  # level: (kW, kW the car held itself to), oldest first
        for charge in charges:
            by_band: dict[int, list[dict[str, float]]] = {}
            for sample in charge:
                by_band.setdefault(min(int(sample["soc"] // SOC_POWER_BAND_SIZE) * SOC_POWER_BAND_SIZE, 90), []).append(sample)
            for band, held in by_band.items():
                hours = sum(row["hours"] for row in held)
                if hours < VIRTUAL_SOC_POWER_MIN_BAND_HOURS - 1e-3:
                    continue
                kw = sum(row["kw"] * row["hours"] for row in held) / hours
                commanded = sum(row["commanded_kw"] * row["hours"] for row in held) / hours
                measured.setdefault(band, []).append((kw, _car_limited(kw, commanded, _asked_kw(charges))))
        top = _virtual_top(charges)
        limit = top
        for band in range(0, 100, SOC_POWER_BAND_SIZE):
            found = measured.get(band, [])
            newest = found[-VIRTUAL_SOC_POWER_CHARGES:]
            own = min(held for _, held in newest) if len(newest) >= VIRTUAL_SOC_POWER_MIN_CHARGES else math.inf
            learned_here = own <= limit and own < math.inf
            limit = min(limit, own)
            if not found and limit == math.inf:
                continue
            row = {
                "phases": phases,
                "soc_start": band,
                "soc_end": band + SOC_POWER_BAND_SIZE,
                "sessions": len(newest),
                "sample_sessions": len(found),
                "observed_kw": round(median(kw for kw, _ in newest), 2) if newest else None,
                "cap_kw": round(limit * VIRTUAL_SOC_POWER_MARGIN, 2) if limit < math.inf else None,
            }
            if row["cap_kw"] is not None and not learned_here:
                row["source"] = "carried"
            rows.append(row)
    return {
        "status": "ready" if any(row["cap_kw"] is not None for row in rows) else "learning" if rows else "no_data",
        "min_sessions": VIRTUAL_SOC_POWER_MIN_CHARGES,
        "best_sessions": max((row["sessions"] for row in rows), default=0),
        "bands": rows,
    }


def virtual_slowest_known_kw(model: dict[str, Any], phases: int) -> float | None:
    """The lowest limit of the curve, once the 90-100 % level has charges enough of its own (also when a slower lower
    level carries up to it). None until then: the curve says nothing about how slow the car gets."""
    phases = 3 if phases >= 3 else 1
    for row in model.get("bands", []):
        if row.get("phases") == phases and row.get("soc_start") == 90 and row.get("sessions", 0) >= VIRTUAL_SOC_POWER_MIN_CHARGES:
            return row.get("cap_kw")
    return None


def planning_power_average(model: dict[str, Any], phases: int, soc_start: float, soc_end: float, base_kw: float) -> float:
    """The average power of an interval that at base_kw would go from soc_start to soc_end, for a virtual EV.

    Its limits reach far down (the margin) and its batteries can be small: the lowest limit of every level crossed
    (planning_power_cap) would charge a whole hour at the power of a level the car only reaches at its end. Here each
    level takes the time its own limit needs, and the interval's time is used up level by level.
    """
    low, high = sorted((max(0.0, min(100.0, soc_start)), max(0.0, min(100.0, soc_end))))
    if base_kw <= 0:
        return base_kw
    if high <= low:
        low = min(low, 99.999)
        high = low + 0.001
    phases = 3 if phases >= 3 else 1  # as measured: a 2 phase charger counts as 1
    caps = {
        row["soc_start"]: float(row["cap_kw"])
        for row in model.get("bands", [])
        if row.get("phases") == phases and row.get("cap_kw") is not None and float(row["cap_kw"]) > 0
    }
    # time is counted in the percentage points base_kw would charge in it
    budget = high - low
    used = delivered = 0.0
    position = low
    while position < 100.0:
        band = int(position // SOC_POWER_BAND_SIZE) * SOC_POWER_BAND_SIZE
        kw = min(base_kw, caps.get(band, base_kw))
        end = min(band + SOC_POWER_BAND_SIZE, 100.0)
        cost = (end - position) * base_kw / kw
        if cost >= budget - used:
            delivered += (budget - used) * kw / base_kw
            used = budget
            break
        delivered += end - position
        used += cost
        position = end
    return base_kw * delivered / used if used > 0 else base_kw


def planning_power_cap(model: dict[str, Any], phases: int, soc_start: float, soc_end: float, base_kw: float) -> float:
    """Clamp an interval to the lowest learned cap in every SOC band it crosses."""
    low, high = sorted((max(0.0, min(100.0, soc_start)), max(0.0, min(100.0, soc_end))))
    if high <= low:
        high = min(low + 0.001, 100.0)
    cap = base_kw
    for row in model.get("bands", []):
        if (
            row.get("phases") == phases
            and row.get("cap_kw") is not None
            and low < row["soc_end"]
            and high > row["soc_start"]
        ):
            cap = min(cap, float(row["cap_kw"]))
    return cap
