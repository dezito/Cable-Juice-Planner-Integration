"""The consumption forecast replayed on the stored history (utils/forecast_metrics.py), for the dashboard only.

The replay makes the planner's own forecast (engine/energy/forecast.py) for every hour of the day and every day kept: the rows
of the same weekday once there are enough (utils/consumption_history.py), only the W that are floats (utils/formatting.py
get_list_values), get_forecast_value of each type and max(..., 0.0). Nothing here changes the forecast type, the plan or the
economy. A target without a forecast (too few earlier rows, a missing baseline) is skipped, never scored as 0.
"""
from __future__ import annotations

import datetime
import math
from collections.abc import Callable, Mapping
from typing import Any

from ...utils.consumption_history import weekday_rows
from ...utils.forecast_metrics import backtest
from .helpers import FORECAST_TYPES

CONSUMPTION_KEY = "power_consumption_without_all_exclusion"
MEASURES = ("mae", "rmse", "bias", "skill_yesterday", "skill_last_week")
BASELINE_MEASURES = ("mae", "rmse", "bias")
BASELINES = ("yesterday", "last_week")


def planner_rows(rows: Any, moment: datetime.datetime) -> Any:
    """The rows the planner's forecast of moment reads: the weekday's once there are enough (the weekday rule counts an int W too,
    as the planner does), then only the rows whose W is a float (get_list_values drops the others)."""
    return [row for row in weekday_rows(rows, moment) if isinstance(row, list) and len(row) > 1 and isinstance(row[1], float)]


def planner_forecasters(get_forecast_value: Callable[..., float]) -> dict[str, Callable[[list[float]], float]]:
    """Per type the planner's forecast: get_forecast_value of the rows (newest first) and max(..., 0.0), as the planner uses it."""

    def forecaster(kind: str) -> Callable[[list[float]], float]:
        def forecast(values: list[float]) -> float:
            # backtest gives the W oldest first; get_list_values reads item[1] of a [time, W] row, so the time is not used
            rows = [[None, value] for value in reversed(values)]
            return max(get_forecast_value(rows, kind), 0.0)

        return forecast

    return {kind: forecaster(kind) for kind in FORECAST_TYPES}


def replay(power_values_db: Mapping[int, Any], get_forecast_value: Callable[..., float]) -> dict:
    """The backtest of the consumption history of every hour (power_values_db: hour -> key -> [[time, W], ...])."""
    rows_by_hour = {}
    for hour in range(24):
        hour_values = power_values_db.get(hour)
        rows = hour_values.get(CONSUMPTION_KEY) if isinstance(hour_values, dict) else None
        # no filter here: an int W is scored as a measured hour, and planner_rows keeps it out of the history it reads
        rows_by_hour[hour] = rows if isinstance(rows, list) else []
    return backtest(rows_by_hour, planner_forecasters(get_forecast_value), planner_rows)


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _numbers(entry: Any, keys: tuple[str, ...]) -> dict | None:
    """The keys of entry as numbers (a missing key is None); None when entry is no dict or a value is no finite number."""
    if not isinstance(entry, dict):
        return None
    result = {}
    for key in keys:
        value = entry.get(key)
        if value is None:
            result[key] = None
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return None
        else:
            result[key] = float(value)
    return result


def clean_consumption_backtest(stored: Any) -> dict | None:
    """The stored backtest ({"date", "n", "days", "min_history", "kinds", "baselines"}) or None. Anything wrong (a bool, NaN,
    inf, a wrong type, a missing kind) drops the whole result: it is replayed again on the next day."""
    if not isinstance(stored, dict):
        return None
    try:
        date = datetime.date.fromisoformat(stored.get("date")).isoformat()
    except (TypeError, ValueError):
        return None
    counts = {key: _count(stored.get(key)) for key in ("n", "days", "min_history")}
    kinds_in, baselines_in = stored.get("kinds"), stored.get("baselines")
    if None in counts.values() or not isinstance(kinds_in, dict) or not isinstance(baselines_in, dict):
        return None
    kinds = {}
    for kind in FORECAST_TYPES:
        entry = _numbers(kinds_in.get(kind), MEASURES)
        if entry is None:
            return None
        kinds[kind] = entry
    baselines = {}
    for name in BASELINES:
        entry = _numbers(baselines_in.get(name), BASELINE_MEASURES)
        if entry is None:
            return None
        baselines[name] = entry
    return {"date": date, **counts, "kinds": kinds, "baselines": baselines}
