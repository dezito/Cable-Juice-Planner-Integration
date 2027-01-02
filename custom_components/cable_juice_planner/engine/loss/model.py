"""The loss model fitted over the segments, without the ones that do not fit the others."""
from __future__ import annotations

import statistics

LOSS_OUTLIER_MIN_SEGMENTS = 6
LOSS_OUTLIER_MAX_FRACTION = 0.2
LOSS_OUTLIER_MIN_RESIDUAL = 0.05
LOSS_STATISTICS_WEIGHT = 0.5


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
