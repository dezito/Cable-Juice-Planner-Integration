"""The structured lookup of the car's plan for the AI tools (llm_tools.py): one attribute, `lookup`, of current_charging_rule.

It is made at the end of the planning job, after the plan was built or after the cron confirmed an unchanged plan. It only reads
what the job already has: the plan's days (departure_shortfall, readiness.py), the battery level, the connection, the prices and
their sources as the plan used them. It changes nothing that is published or planned: not the plan, its hash, the notifications
or the other attributes. A failure is logged (the first one as a warning) and the job goes on.

Times of the plan are naive local times (the engine's own). The moments the tools use to judge freshness (plan_built_at,
confirmed_at) are UTC, so a repeated autumn hour cannot make a fresh plan look stale.
"""
from __future__ import annotations

import datetime
import logging
import math
from dataclasses import dataclass
from typing import Any

from homeassistant.util import dt as dt_util

from ...const import (
    CHARGER_CHARGING_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGER_HELD_STATUS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_PLUGGED_UNKNOWN_STATUS,
    CHARGER_READY_STATUS,
    EV_PLUGGED_STATES,
    EV_UNPLUGGED_STATES,
)
from ...prices.currency import buy_price_currency
from ...utils.power import power_to_w
from ..control.readiness import MIN_SHORTFALL_PERCENT, REASON_CHOICE, REASON_KWH, REASON_LIMIT, REASON_QUIET, TRIP, WORK
from .comparison import DATABASE, FORECAST, UNKNOWN, price_source_kind

_LOGGER = logging.getLogger(__name__)

LOOKUP_ATTRIBUTE = "lookup"
FAILED = "calculation_failed"  # the plan job failed: the tools say so, an older lookup is never shown as current
LOOKUP_DEPARTURES = 4  # the next departures listed
LOOKUP_PERIODS = 48  # rows the tools get at most, once equal neighbours are merged ...
LOOKUP_PERIODS_HARD = 96  # ... and never more than this, even to reach the next departure
MAX_HOURS_TO_CHECK = 24 * 10  # the price check for a departure stops here

# the price source of a planned period, as the tools say it
SOURCE_PUBLISHED = "published"  # a price the provider published
SOURCE_FORECAST = "forecast"  # a price forecast of the provider
SOURCE_ESTIMATE = "estimate"  # from the price history: a stand-in, not a published price

# the shortfall of a departure the plan recorded that is not told (readiness.py: the same rules as the notice)
REASON_BEYOND_FULL = "need_above_full_battery"


@dataclass(frozen=True)
class _Prices:
    """The prices the plan used (get_grid_prices, with the source each hour has in the price cache), and their hours."""

    grid: dict
    sources: dict
    hours: frozenset  # the wall-clock hours (naive) that have a price


def publish_lookup(engine: Any, built: bool) -> None:
    """Publish the lookup at the end of the plan job. A failure is logged and never raised into the job; it is published as
    calculation_failed, so the tools never answer with an older lookup as if it were the current one."""
    try:
        if built:
            engine.plan_built_at = _utcnow()
        lookup: dict[str, Any] = _lookup(engine)
        engine.lookup_failure_logged = False
    except Exception:  # noqa: BLE001 - the plan goes on without the lookup
        first = not getattr(engine, "lookup_failure_logged", False)
        engine.lookup_failure_logged = True
        log = _LOGGER.warning if first else _LOGGER.debug
        log("Could not make the plan lookup for the AI tools (the plan itself is not affected)", exc_info=True)
        lookup = {"error": FAILED}
    _publish(engine, lookup)


def publish_lookup_failed(engine: Any) -> None:
    """The plan failed: the lookup of the last plan must not stay published as the current one. Never raises."""
    _publish(engine, {"error": FAILED})


def publish_lookup_unavailable(engine: Any, reason: str) -> None:
    """No plan was made (for example no prices): the tools say why, and do not show an older plan. Never raises."""
    _publish(engine, {"unavailable": reason})


def _publish(engine: Any, lookup: dict[str, Any]) -> None:
    try:
        engine.set_attr("current_charging_rule", LOOKUP_ATTRIBUTE, lookup)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Could not publish the plan lookup", exc_info=True)


def _lookup(engine: Any) -> dict[str, Any]:
    now = engine.now()
    battery = _battery(engine)
    house_unknown = bool(engine._site().get("house_unknown"))
    prices = _prices(engine)
    upcoming = _upcoming(engine, now)
    lookup: dict[str, Any] = {
        "calculated_at": _stamp(getattr(engine, "plan_built_at", None)),
        # the cron confirms the plan on every run (built or unchanged): the age of this is what says whether it is current
        "confirmed_at": _stamp(_utcnow()),
        "stale_after_minutes": 3 * int(engine.config["cron_interval"]),
        "plan_disabled": bool(engine.plan_disabled()),
        "charging_method": engine.charging_method(),
        "guest_on_charger": bool(engine.charger_guest()),
        "currency": _currency(engine),
        "battery": battery,
        # a configured car that is not home: nothing is plugged in for it here (the reason says so; the tools withhold both)
        "connected": None if _car_away(engine) else _connected(engine),
        "connected_reason": REASON_CAR_NOT_HOME if _car_away(engine) else None,
        "charger": {"measured_watts": _measured_watts(engine)},
        "house_unknown": house_unknown,
    }
    lookup["departures"] = _departures(engine, now, upcoming, battery, house_unknown, prices)
    lookup.update(_periods(engine, now, upcoming, prices))
    return lookup


def _utcnow() -> datetime.datetime:
    """The real moment (UTC) the confirmation and the build are stamped with (one place, so a test can freeze it)."""
    return dt_util.utcnow()


def _stamp(value: Any) -> str | None:
    """A time as the tools give it. An aware time (UTC) is given as it is. A naive plan time in the repeated autumn hour is given
    without an offset (the same wall time occurs twice and the stored value does not say which pass it is); it is marked
    repeated_hour where it is used. Other naive plan times are local time."""
    if not isinstance(value, datetime.datetime):
        return None
    if value.tzinfo is not None:
        return value.isoformat()
    if _repeated(value):
        return value.isoformat()
    return value.replace(tzinfo=dt_util.get_default_time_zone()).isoformat()


def _repeated(value: datetime.datetime) -> bool:
    """True for a naive wall time that occurs twice (the hour the clocks go back)."""
    if value.tzinfo is not None:
        return False
    zone = dt_util.get_default_time_zone()
    # a time that does not exist (the spring change) is not repeated: it is refused elsewhere
    if value.replace(tzinfo=zone, fold=0).astimezone(datetime.UTC).astimezone(zone).replace(tzinfo=None) != value:
        return False
    return value.replace(tzinfo=zone, fold=0).utcoffset() != value.replace(tzinfo=zone, fold=1).utcoffset()


def _naive(value: datetime.datetime) -> datetime.datetime:
    """The plan's times are naive local times; an aware one is converted to Home Assistant's zone first."""
    if value.tzinfo is None:
        return value
    return value.astimezone(dt_util.get_default_time_zone()).replace(tzinfo=None)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _rounded(value: Any, digits: int) -> float | None:
    number = _number(value)
    return round(number, digits) if number is not None else None


def _in(state: Any, *groups: Any) -> bool:
    return state is not None and any(state in group for group in groups)


def _currency(engine: Any) -> str | None:
    """The currency the buy price sensor's unit names (prices/currency.py rules); None when the unit names none."""
    if engine.price_provider is None:
        return None
    try:
        return buy_price_currency(engine.price_provider)
    except Exception:  # noqa: BLE001 - the currency is optional
        _LOGGER.debug("No currency for the plan lookup", exc_info=True)
        return None


def _battery(engine: Any) -> dict[str, Any]:
    """The level now (measured, from the car's own sensor, never a predicted one) and the level the plan uses (may be CJP's
    simulated level while the car charges). Unknown stays None: no default level, and a level never entered is unknown too."""
    configured = engine.is_ev_configured()
    measured = None
    if configured:
        entity_id = engine.config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"]
        now_value = engine.get_state(entity_id, try_history=False, float_type=True, error_state=None)
        measured = float(now_value) if isinstance(now_value, float) and math.isfinite(now_value) else None
    plan_level = engine.battery_level(unknown=None)
    result: dict[str, Any] = {"measured_percent": _rounded(measured, 1), "plan_percent": None, "plan_source": None, "reason": None}
    if plan_level is None:
        result["reason"] = "battery_level_unknown"
        return result
    if not configured and (plan_level <= 0.0 or engine._virtual_level_not_entered(plan_level)):
        # a car without its integration: no level was entered, the level is only what was counted since
        result["reason"] = "battery_level_not_entered"
        return result
    result["plan_percent"] = _rounded(plan_level, 1)
    if not configured:
        # typed in by the user, or counted up from the charger's meter since then: the car does not report it
        result["plan_source"] = "entered_or_counted"
    elif measured is None:
        result["plan_source"] = None  # the car's level is not available now: the plan's level cannot be checked against it
        result["reason"] = "car_level_not_available_now"
    elif abs(plan_level - measured) <= 0.05:
        result["plan_source"] = "car"
    else:
        result["plan_source"] = "simulated"  # CJP's estimate while the car charges; it differs from the car's own level
    return result


REASON_CAR_NOT_HOME = "car_not_home"


def _car_away(engine: Any) -> bool:
    """A configured car that is not home (is_ev_home, as the planner's own checks ask): what is plugged in on a charger is then
    not this car's, a visitor's or one at work's. A car without its integration is judged by its charger (engine/control/events.py)."""
    location = (engine.config.get("ev_car") or {}).get("entity_ids", {}).get("location_entity_id")
    # away is only what a location shows: a car without a location entity is not judged away by its charger's silence
    return bool(engine.is_ev_configured() and engine.is_entity_configured(location) and not engine.is_ev_home())


def _connected(engine: Any) -> bool | None:
    """Whether the car is plugged in. A configured car: the cable or the charge port, and the charger's status when it is this
    car's charger (a shared charger that another car is on tells nothing about this car). A car without its integration: the
    charger's status, when the charger is not away and has no guest (as car_seen_home judges it). False only for a known
    unplugged state; else None."""
    if not engine.is_ev_configured():
        snap = engine._snap
        charger_id = engine.config["charger"]["entity_ids"].get("status_entity_id")
        if snap is None or snap.charger_away or snap.charger_guest or not engine.is_entity_configured(charger_id):
            return None
        status = engine.get_state(charger_id, try_history=False, error_state=None)
        if _in(status, CHARGER_READY_STATUS, CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS, CHARGER_PLUGGED_UNKNOWN_STATUS):
            return True
        return False if _in(status, CHARGER_NOT_READY_STATUS) else None
    ids = engine.config["ev_car"]["entity_ids"]
    states = [
        engine.get_state(entity, try_history=False, error_state=None)
        for entity in (ids["charge_cable_entity_id"], ids["charge_port_door_entity_id"])
        if engine.is_entity_configured(entity)
    ]
    charger_id = engine.config["charger"]["entity_ids"].get("status_entity_id")
    snap = engine._snap
    if snap is not None and not snap.charger_away and engine.is_entity_configured(charger_id):
        states.append(engine.get_state(charger_id, try_history=False, error_state=None))
    if any(_in(state, EV_PLUGGED_STATES, CHARGER_READY_STATUS, CHARGER_HELD_STATUS, CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS, CHARGER_PLUGGED_UNKNOWN_STATUS)
           for state in states):
        return True
    if any(_in(state, EV_UNPLUGGED_STATES, CHARGER_NOT_READY_STATUS) for state in states):
        return False
    return None


def _measured_watts(engine: Any) -> float | None:
    """The charger's own power reading from the snapshot (what the charger draws, not what CJP requests). None when this car is
    not on the charger, when the reading is missing, or when it is not in the snapshot."""
    snap = engine._snap
    if snap is None or snap.charger_away or _car_away(engine):
        return None
    entity = engine.config["charger"]["entity_ids"].get("charger_power_entity_id")
    if not entity or entity not in snap.states:
        return None
    value = _number(snap.states[entity])
    if value is None:
        return None
    return _rounded(power_to_w(value, snap.units.get(entity)), 0)


def _upcoming(engine: Any, now: datetime.datetime) -> list[tuple[dict, str, datetime.datetime]]:
    """(plan day, kind, departure as set) of the plan's departures after now, the first first."""
    if engine.plan_disabled():
        return []
    plan = getattr(engine, "charging_plan", None) or {}
    days = [plan[key] for key in sorted(key for key in plan if isinstance(key, int)) if isinstance(plan[key], dict)]
    found = []
    for day in days:
        # by kind, not by time: a work departure and a trip at the same time are two departures (readiness.py counts them so too)
        if day.get("workday") and day.get("work_goto"):
            found.append((day, WORK, day.get("work_departure") or day["work_goto"]))
        if day.get("trip") and day.get("trip_goto"):
            found.append((day, TRIP, day.get("trip_departure") or day["trip_goto"]))
    return sorted((item for item in found if isinstance(item[2], datetime.datetime) and item[2] > now), key=lambda item: item[2])


def _prices(engine: Any) -> _Prices:
    """The prices the plan used: the price cache the plan's own read filled (get_hour_prices), with the source each hour has. The
    read is not repeated here: it writes that cache and could change what the next run sees. Without prices the list is empty:
    every hour is then unpriced, never a favourable default."""
    cache = getattr(engine, "grid_price_cache", None) or {}
    grid = dict(cache.get("prices") or {})
    sources = dict(cache.get("sources") or {})
    hours = frozenset(_naive(stamp).replace(minute=0, second=0, microsecond=0) for stamp in grid if isinstance(stamp, datetime.datetime))
    return _Prices(grid=grid, sources=sources, hours=hours)


def _departures(engine: Any, now: datetime.datetime, upcoming: list, battery: dict[str, Any], house_unknown: bool, prices: _Prices) -> Any:
    if engine.charger_guest():
        # a guest's car is on the charger: the plan is off for this car while it is (charging_method), the reason says that
        return {"available": False, "reason": "guest_car_on_charger"}
    if engine.plan_disabled():
        return {"available": False, "reason": "plan_disabled", "charging_method": engine.charging_method()}
    if not getattr(engine, "charging_plan", None):
        return {"available": False, "reason": "not_calculated_yet"}
    return [
        _departure(engine, now, day, kind, departure, battery, house_unknown, prices)
        for day, kind, departure in upcoming[:LOOKUP_DEPARTURES]
    ]


def _work_day_on_a_trip(day: dict) -> bool | None:
    """The planner's own answer for a work day (future/scheduled.py scheduled_planner: work_on_trip, worked out where the
    shortfall of the day is): True while the car is away on a trip at the work departure, so the plan records no shortfall for
    it. None when the plan has no answer for the day: unknown, never a favourable one."""
    value = day.get("work_on_trip")
    return value if isinstance(value, bool) else None


def _departure(
    engine: Any, now: datetime.datetime, day: dict, kind: str, departure: datetime.datetime, battery: dict[str, Any],
    house_unknown: bool, prices: _Prices,
) -> dict[str, Any]:
    """One departure. The statuses: not_expected_ready (the plan recorded a shortfall for this departure and kind), no_shortfall_found
    (the plan recorded none for it: an estimate, not a guarantee) and unknown (with the reason)."""
    answer: dict[str, Any] = {"departure": _stamp(departure), "kind": kind, "needed_percent": None}
    if _repeated(departure):
        answer["repeated_hour"] = True
    if kind in (WORK, TRIP):
        try:
            answer["needed_percent"] = _rounded(engine._needed_level(day, kind), 1)
        except Exception:  # noqa: BLE001 - the figure is optional
            _LOGGER.debug("No needed level for the departure", exc_info=True)
    if battery["plan_percent"] is None:
        return {**answer, "status": "unknown", "reason": battery["reason"] or "battery_level_unknown"}
    shortfall = day.get("departure_shortfall")
    shortfall = shortfall if isinstance(shortfall, dict) else None
    matches = shortfall is not None and shortfall.get("set_departure") == departure and shortfall.get("kind") == kind
    if matches and shortfall.get("beyond_full"):
        # a need above a full battery is told whatever the house data says (the plan records it on its own)
        return {**answer, "status": "not_expected_ready", "reason": REASON_BEYOND_FULL, "over_percent": _rounded(shortfall.get("over"), 1)}
    if house_unknown:
        return {**answer, "status": "unknown", "reason": "house_unknown"}
    if _hours_without_price(now, departure, prices):
        return {**answer, "status": "unknown", "reason": "prices_missing"}
    if matches:
        if shortfall.get("house_unknown"):
            return {**answer, "status": "unknown", "reason": "house_unknown"}
        missing = _number(shortfall.get("missing"))
        if missing is None:
            return {**answer, "status": "unknown", "reason": "shortfall_not_readable"}
        if missing < MIN_SHORTFALL_PERCENT:
            return {**answer, "status": "no_shortfall_found"}  # rounding or the cold margin: the plan does not tell it
        return _short(answer, shortfall, missing)
    if shortfall is not None and not _under_margin(shortfall):
        # the plan records one shortfall per day: this departure is not the one it is about (an under-margin one is no shortfall)
        return {**answer, "status": "unknown", "reason": "day_has_another_shortfall"}
    if kind == WORK:
        on_trip = _work_day_on_a_trip(day)
        if on_trip is None:
            return {**answer, "status": "unknown", "reason": "work_day_on_a_trip_not_known"}
        if on_trip:
            return {**answer, "status": "unknown", "reason": "work_day_on_a_trip"}
    return {**answer, "status": "no_shortfall_found"}


def _under_margin(shortfall: dict) -> bool:
    """A recorded shortfall below the margin: the plan does not tell it, so it counts for no departure."""
    missing = _number(shortfall.get("missing"))
    return missing is not None and missing < MIN_SHORTFALL_PERCENT and not shortfall.get("beyond_full")


# the hours before the departure that the user keeps free of charging from the grid (hour_rules.py), else there are too few of them
SHORT_REASONS = {REASON_QUIET: "quiet_hours", REASON_CHOICE: "skipped_hours"}


def _short(answer: dict[str, Any], shortfall: dict, missing: float) -> dict[str, Any]:
    """The shortfall the plan recorded for this departure."""
    at_limit = shortfall.get("reason") == REASON_LIMIT
    if shortfall.get("reason") == REASON_KWH:  # a limit in kWh, never told as a percent
        return {
            **answer, "status": "not_expected_ready", "missing_percent": _rounded(missing, 1), "reason": "kwh_per_charge_limit",
            "limit_percent": None, "over_percent": None,
            "limit_kwh": _rounded(shortfall.get("limit_kwh"), 2), "left_kwh": _rounded(shortfall.get("left_kwh"), 2),
        }
    return {
        **answer,
        "status": "not_expected_ready",
        "missing_percent": _rounded(missing, 1),
        "reason": "charge_limit" if at_limit else SHORT_REASONS.get(shortfall.get("reason"), "too_few_hours"),
        "limit_percent": _rounded(shortfall.get("limit"), 0),
        "over_percent": _rounded(shortfall.get("over"), 1) if at_limit else None,
    }


def _hours_without_price(now: datetime.datetime, departure: datetime.datetime, prices: _Prices) -> bool:
    """True when an hour between now and the departure has no price at all (the plan then has no say about it). The hours are
    walked in real time (UTC) and shown as wall-clock hours, so a wall time that does not exist (the spring change) is never
    looked for, and the repeated autumn hour is walked once per pass."""
    zone = dt_util.get_default_time_zone()
    instant = _naive(now).replace(minute=0, second=0, microsecond=0).replace(tzinfo=zone).astimezone(datetime.UTC)
    end = _naive(departure).replace(tzinfo=zone).astimezone(datetime.UTC)
    for _ in range(MAX_HOURS_TO_CHECK):
        if instant >= end:
            return False
        if instant.astimezone(zone).replace(tzinfo=None) not in prices.hours:
            return True
        instant += datetime.timedelta(hours=1)
    return False


def _battery_forecast(engine: Any) -> list[tuple[datetime.datetime, float]]:
    """The expected battery level over the plan (battery_forecast, planner): the only source of an expected level."""
    rows = engine.own_attr("current_charging_rule", "battery_forecast")
    points = []
    for row in rows if isinstance(rows, list) else []:
        try:
            when = _naive(datetime.datetime.fromisoformat(str(row["time"])))
        except (KeyError, TypeError, ValueError):
            continue
        level = _number(row.get("battery_level"))
        if level is not None:
            points.append((when, level))
    return sorted(points, key=lambda point: point[0])


def _expected_at(forecast: list[tuple[datetime.datetime, float]], when: datetime.datetime) -> float | None:
    """The expected level at `when`: the forecast's last point at or before it (None before the first point)."""
    level = None
    for stamp, value in forecast:
        if stamp > when:
            break
        level = value
    return round(level, 1) if level is not None else None


def _periods(engine: Any, now: datetime.datetime, upcoming: list, prices: _Prices) -> dict[str, Any]:
    """The planned periods, in the plan's order. Equal neighbours (same price and source, touching) are merged, so a 15-minute
    plan does not run out of rows; the list reaches the next departure or tomorrow evening when it can (at most 96 rows)."""
    empty: dict[str, Any] = {"periods_total": 0, "periods_truncated": False, "covered_until": None}
    if engine.charger_guest():
        return {"periods": {"available": False, "reason": "guest_car_on_charger"}, **empty}
    if engine.plan_disabled():
        return {"periods": {"available": False, "reason": "plan_disabled", "charging_method": engine.charging_method()}, **empty}
    rows = engine.own_attr("current_charging_rule", "charge_plan")
    if not isinstance(rows, list):
        return {"periods": {"available": False, "reason": "not_calculated_yet"}, **empty}
    merged: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            start = _naive(datetime.datetime.fromisoformat(str(row["time"])))
            end = _naive(datetime.datetime.fromisoformat(str(row["end"])))
        except (KeyError, TypeError, ValueError):
            continue
        if end <= now:
            continue  # a period that has ended is not a plan any more
        # a period that has begun starts now, as the planner's own merged periods do (planner.py merge_charge_intervals:
        # charge_plan_start), not at the slot's hour
        start = max(start, _naive(now))
        kind = price_source_kind(start, prices.grid, prices.sources)
        item = {
            "start": start, "end": end, "kwh": _number(row.get("kwh")) or 0.0,
            # the charge_plan row's battery_level is the percentage points this period ADDS, not the level it reaches
            "battery_added_percent": _number(row.get("battery_level")) or 0.0,
            "price_per_kwh": _rounded(row.get("price"), 3), "cost": _number(row.get("cost")),
            "price_source": _source(kind), "kind": kind,
        }
        last = merged[-1] if merged else None
        if last and last["end"] == start and last["price_per_kwh"] == item["price_per_kwh"] and last["kind"] == kind:
            last["end"] = end
            last["kwh"] += item["kwh"]
            last["battery_added_percent"] += item["battery_added_percent"]
            last["cost"] = None if last["cost"] is None or item["cost"] is None else last["cost"] + item["cost"]
        else:
            merged.append(dict(item))
    forecast = _battery_forecast(engine)
    target = max(upcoming[0][2] if upcoming else now, (now + datetime.timedelta(days=1)).replace(hour=18, minute=0, second=0, microsecond=0))
    chosen: list[dict[str, Any]] = []
    for item in merged:
        if len(chosen) >= LOOKUP_PERIODS_HARD or (len(chosen) >= LOOKUP_PERIODS and item["start"] > target):
            break
        chosen.append(item)
    return {
        "periods": [_period(item, forecast) for item in chosen],
        "periods_total": len(merged),
        "periods_truncated": len(chosen) < len(merged),
        "covered_until": _stamp(chosen[-1]["end"]) if chosen else None,
    }


def _period(item: dict[str, Any], forecast: list[tuple[datetime.datetime, float]]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "start": _stamp(item["start"]),
        "end": _stamp(item["end"]),
        "kwh": _rounded(item["kwh"], 2),
        "battery_added_percent": _rounded(item["battery_added_percent"], 1),
        "expected_battery_percent": _expected_at(forecast, item["end"]),
        "price_per_kwh": item["price_per_kwh"],
        "cost": _rounded(item["cost"], 2),
        "price_source": item["price_source"],
        "estimate": True,  # the energy and the cost of a plan are planned figures
    }
    if _repeated(item["start"]) or _repeated(item["end"]):
        out["repeated_hour"] = True
    return out


def _source(kind: str) -> str | None:
    if kind == FORECAST:
        return SOURCE_FORECAST
    if kind == DATABASE:
        return SOURCE_ESTIMATE
    if kind == UNKNOWN:
        return None
    return SOURCE_PUBLISHED
