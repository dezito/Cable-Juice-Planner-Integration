"""At most X kWh per charge (ev_car.max_kwh_per_charge, 0 = no limit): what the charger delivers from the plug-in to the unplug.

The count and the stop are engine/control/connection_kwh.py. The plan's side is engine/planner/kwh_limit.py: the limit holds while the
plan is made, so every number shown (hours, totals, levels, departures, the forecast, the comparison) is that of the same plan."""
from __future__ import annotations

import datetime
import json
import logging
import math
import random
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.control.connection_kwh import _loaded, counted_look, kwh_per_charge_limit, new_connection
from custom_components.cable_juice_planner.engine.control.readiness import MIN_SHORTFALL_PERCENT, REASON_HOURS, REASON_KWH
from custom_components.cable_juice_planner.engine.history.history import History
from custom_components.cable_juice_planner.engine.planner import kwh_limit
from custom_components.cable_juice_planner.llm_tools import _kwh_per_charge
from custom_components.cable_juice_planner.management.backup import async_restore_databases

from .test_departure_readiness import NOT_READY, Car, _workday
from .test_departure_totals import TRIP, WORK
from .engine_helpers import DAY, MAX_WATT, OPTIONS, PLUGGED_IN, TEXTS, TZ, _charger_amps, _forecast, _phase_run, snapshot

NOW = datetime.datetime.combine(DAY, datetime.time(12, 30))
FIVE_MIN = datetime.timedelta(minutes=5)
METER = "sensor.charger_kwh"
MANUAL = {"allow_manual_charging_now": True}
STOP = [0, 0, 0]
FULL = [16, 16, 16]
RULE_KEY = "ui.charge_if_needed.kwh_limit_reached"
ROOT = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner"


def _rule(limit: str, charged: str) -> str:
    return "⛔" + TEXTS[RULE_KEY].format(limit=limit, charged=charged)


# --- the option ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [0, 0.0, -1, None, "3", True, math.nan, math.inf])
def test_no_limit_unless_a_positive_finite_number_is_set(value) -> None:
    assert kwh_per_charge_limit({"ev_car": {"max_kwh_per_charge": value}}) == 0.0


def test_a_missing_option_is_no_limit_and_a_set_one_is_read() -> None:
    assert kwh_per_charge_limit({"ev_car": {}}) == 0.0
    assert kwh_per_charge_limit({}) == 0.0
    assert kwh_per_charge_limit({"ev_car": {"max_kwh_per_charge": 2.5}}) == 2.5


# --- the count of the readings (pure) -----------------------------------------------------------------------------------

IDLE = "idle"


def _look(
    record: dict, minute: float, reading: float | None, *, max_kw: float = 11.0, power: float | None = None, idle: bool = False, offered: bool = False,
) -> dict:
    return counted_look(record, reading, minute * 60.0, max_kw=max_kw, power_kw=power, idle=idle, offered=offered)


def _counted(*looks: tuple, max_kw: float = 11.0, power: float | None = None) -> float:
    """What looks at one meter count: (minute, reading) while the charger charges, (minute, reading, IDLE) while it does not.
    power: the charger's power sensor, None for a charger without one."""
    record = new_connection(0.0)
    for minute, reading, *idle in looks:
        record = _look(record, minute, reading, max_kw=max_kw, power=0.0 if idle and power is not None else power, idle=bool(idle))
    return round(record["kwh"], 6)


def test_the_first_reading_is_the_start_and_the_rises_are_added() -> None:
    assert _counted((0, 1000.0)) == 0.0
    assert _counted((0, 1000.0), (5, 1000.9), (10, 1001.8), (15, 1001.8)) == pytest.approx(1.8)


def test_a_rise_the_chargers_power_explains_counts_at_once_and_any_other_at_the_next_look() -> None:
    assert _counted((0, 10.0), (5, 10.9), power=11.0) == pytest.approx(0.9)
    assert _counted((0, 10.0), (5, 10.9)) == 0.0
    assert _counted((0, 10.0), (5, 10.9), (5.5, 10.9)) == 0.0, "a look half a minute later is the same look"
    assert _counted((0, 10.0), (5, 10.9), (10, 10.9)) == pytest.approx(0.9)
    # 3.7 kW does not explain 0.9 kWh in five minutes
    assert _counted((0, 10.0), (5, 10.9), power=3.7) == 0.0


@pytest.mark.parametrize("power", [None, 11.0], ids=["no power sensor", "power sensor"])
@pytest.mark.parametrize("glitch", [0.0, 3.0, 9.9])
def test_a_meter_that_drops_and_comes_back_counts_from_the_last_good_reading(glitch: float, power) -> None:
    """10 -> 0 -> 10.1 is 0.1 kWh, however long it was low."""
    assert _counted((0, 10.0), (5, glitch), (10, 10.1), (15, 10.1), power=power) == pytest.approx(0.1)
    assert _counted((0, 10.0), (5, glitch), (10, glitch), (60, 10.1), (65, 10.1), power=power) == pytest.approx(0.1)
    assert _counted((0, 10.0), (5, glitch), (10, 10.0), (15, 10.0), power=power) == 0.0


def test_a_meter_that_is_really_reset_goes_on_from_zero() -> None:
    """Also when it later passes its old reading."""
    assert _counted((0, 10.0), (5, 10.9), (10, 11.8), (12, 11.8), (15, 0.0), (20, 0.9), (25, 1.8), (30, 1.8)) == pytest.approx(3.6)
    rows = [(0, 2.0), (5, 0.0)] + [(10 + 5 * n, 0.9 * (n + 1)) for n in range(5)] + [(35, 4.5)]
    assert _counted(*rows) == pytest.approx(4.5)


def test_a_session_meter_that_charges_already_when_it_is_first_seen_after_its_reset_counts_from_zero() -> None:
    assert _counted((0, 10.0), (5, 0.9), (10, 1.8), (15, 1.8)) == pytest.approx(1.8)
    # a low reading no charger can have given since is not what was charged
    assert _counted((0, 100.0), (5, 40.0), (10, 40.5), (15, 40.5)) == pytest.approx(0.5)


def test_a_meter_that_is_back_without_charging_is_not_a_reset() -> None:
    """0 -> 9.9 in five minutes is more than the charger gives: the meter is back, not reset."""
    assert _counted((0, 10.0), (5, 0.0), (10, 9.95), (15, 10.05), (20, 10.05)) == pytest.approx(0.05, abs=0.01)


# the review's cases: a reading that is wrong must not stop a car that has not charged

LIMIT = 20.0


@pytest.mark.parametrize("power", [None, 11.0], ids=["no power sensor", "power sensor"])
def test_a_first_reading_of_zero_does_not_count_the_meters_whole_reading(power) -> None:
    """0 at the plug-in, then 5000: it is where the count begins. An allowance that grew by the hour reached 20 kWh in 43 minutes."""
    waiting = [(5 * n, 5000.0, IDLE) for n in range(1, 100)]
    assert _counted((0, 0.0, IDLE), *waiting, power=power) == 0.0
    charging = [(5 * n, 5000.0 + max(n - 2, 0) * 0.9) for n in range(1, 13)]
    charged = _counted((0, 0.0), *charging, (65, 5009.0), power=power)
    assert 9.0 - 1.0 <= charged <= 9.0 + 0.001


@pytest.mark.parametrize("power", [None, 11.0], ids=["no power sensor", "power sensor"])
@pytest.mark.parametrize("new", [70.0, 500.0, 60.0 + 12000.0])
def test_a_lasting_jump_is_a_new_level_to_count_from(new: float, power) -> None:
    """A replaced meter behind the same entity."""
    before = [(5 * n, 50.0 + 0.9 * n) for n in range(6)]
    after = [(30 + 5 * n, new + 0.9 * n) for n in range(8)]
    counted = _counted(*before, *after, (70, after[-1][1]), power=power)
    assert 0.9 * 12 - 2.0 <= counted <= 0.9 * 13 + 0.001


@pytest.mark.parametrize("power", [None, 11.0], ids=["no power sensor", "power sensor"])
@pytest.mark.parametrize("spike", [190.0, 25.0, 5000.0])
def test_a_spike_after_hours_without_charging_is_not_counted(spike: float, power) -> None:
    """Plugged in at 17 with 10, nothing until 02, one reading of 200, back to 10: nine hours of waiting give nothing."""
    waiting = [(5 * n, 10.0, IDLE) for n in range(108)]
    assert _counted(*waiting, (540, 10.0 + spike), power=power) == 0.0
    assert _counted(*waiting, (540, 10.0 + spike), (545, 10.0), (550, 10.0), power=power) == 0.0
    # the reading stands over some looks (the charger just started), and what comes after it is counted
    assert _counted(*waiting, (540, 10.0 + spike), (545, 10.0 + spike), (550, 10.9), (555, 11.8), (560, 11.8), power=power) == pytest.approx(1.8)


@pytest.mark.parametrize("power", [None, 11.0], ids=["no power sensor", "power sensor"])
def test_a_spike_that_a_plausible_lower_reading_follows_counts_only_what_follows(power) -> None:
    assert _counted((0, 10.0), (5, 500.0), (10, 10.0), (15, 10.0), power=power) == 0.0
    assert _counted((0, 10.0), (5, 500.0), (10, 10.9), (15, 10.9), power=power) == pytest.approx(0.9)
    assert _counted((0, 10.0), (5, 12.5), (10, 11.8), (15, 11.8), power=power) == pytest.approx(1.8)


def test_a_jump_that_was_taken_as_real_is_taken_back_when_the_meter_goes_back() -> None:
    """2 kWh after ten minutes could be charging, and stands over two looks: counted, until the meter shows its old level again."""
    looks = [(0, 10.0), (10, 12.0), (15, 12.0)]
    assert _counted(*looks) == pytest.approx(2.0)
    assert _counted(*looks, (20, 10.5), (25, 10.9), (30, 10.9)) == pytest.approx(0.9)


@pytest.mark.parametrize("spike", [False, True], ids=["real", "spike"])
def test_a_restart_between_two_looks_neither_counts_a_spike_nor_loses_a_rise(spike: bool) -> None:
    record = _look(_look(new_connection(0.0), 0, 10.0), 5, 200.0 if spike else 10.9)
    record = _loaded(json.loads(json.dumps(record)))
    assert record["pending"] is not None and record["kwh"] == 0.0
    for minute, reading in ((30, 10.9), (35, 10.9)):
        record = _look(record, minute, reading)
    assert record["kwh"] == pytest.approx(0.9)


def test_a_meter_that_was_behind_counts_all_of_it_when_the_time_allows_it() -> None:
    """It stays at 10 for 40 minutes of charging and then shows what was charged: 7.3 kWh."""
    behind = [(5 * n, 10.0) for n in range(8)]
    for power in (None, 11.0):
        assert _counted(*behind, (40, 17.3), (45, 17.3), (105, 17.3), (110, 17.3), power=power) == pytest.approx(7.3)
    # the next report confirms it at once
    assert _counted(*behind, (40, 17.3), (45, 18.2), (50, 18.2)) == pytest.approx(8.2)
    # the same rise five minutes after the reading was right cannot be told from a jump: it does not stop the car, however long it
    # stands
    assert _counted((0, 10.0), (5, 17.3), (30, 17.3), (300, 17.3)) == 0.0


@pytest.mark.parametrize("power", [False, True], ids=["no power sensor", "power sensor"])
@pytest.mark.parametrize("max_kw", [3.7, 11.0, 22.0])
def test_a_meter_that_reports_once_an_hour_is_counted_in_full(max_kw: float, power: bool) -> None:
    rows = [(minute, 10.0 + max_kw * (minute // 60)) for minute in range(0, 181, 5)]
    kwargs = {"max_kw": max_kw, "power": max_kw if power else None}
    assert _counted(*rows, **kwargs) >= max_kw * 2, "at most the last report waits to be confirmed"
    # the charge is over, and the last report stands
    assert _counted(*rows, *[(minute, 10.0 + max_kw * 3, IDLE) for minute in range(185, 260, 5)], **kwargs) == pytest.approx(max_kw * 3)


def test_an_hourly_meters_jump_is_not_counted_before_the_next_report() -> None:
    """After an hour nearly any reading is possible: it has to be confirmed, however many looks see the one report."""
    rows = [(minute, 10.0) for minute in range(0, 60, 5)]
    rows += [(minute, 24.0) for minute in range(60, 120, 5)]  # 11 kW gives at most 11, with the margin 14
    assert _counted(*rows) == 0.0
    assert _counted(*rows, (120, 21.0), (125, 21.0), (180, 32.0), (185, 32.0)) == pytest.approx(11.0)


@pytest.mark.parametrize("real", [7.4, 11.0, 22.0])
def test_a_charger_that_delivers_more_than_it_is_set_to_is_counted(real: float) -> None:
    """Set to 3.7 kW, no power sensor: every reading replaced the last one as an impossible jump, for the whole connection."""
    rows = [(5 * n, 10.0 + real / 12 * n) for n in range(37)]
    counted = _counted(*rows, max_kw=3.7)
    assert real * 3 - real * 0.5 <= counted <= real * 3


def test_a_meter_that_keeps_climbing_is_believed_when_the_charger_says_it_waits() -> None:
    """A status that is stuck, and no power sensor: three hours at 11 kW, seen as idle at every look."""
    rows = [(5 * n, 10.0 + 11.0 / 12 * n, IDLE) for n in range(37)]
    assert 33.0 - 5.5 <= _counted(*rows) <= 33.0
    # it holds while the meter climbs: hours later a jump is no charging again
    assert _counted(*rows, *[(minute, 43.0, IDLE) for minute in range(185, 480, 5)], (480, 60.0, IDLE), (485, 60.0, IDLE), (550, 60.0, IDLE)) <= 33.0


def test_one_jump_and_a_second_one_are_not_a_meter_that_climbs() -> None:
    waiting = [(5 * n, 10.0, IDLE) for n in range(60)]
    assert _counted(*waiting, (300, 200.0, IDLE), (305, 400.0, IDLE), (310, 5000.0, IDLE), (315, 5000.0, IDLE), (320, 9000.0, IDLE), (325, 9000.0, IDLE),
                    (330, 9002.0, IDLE), (335, 9002.0, IDLE), (340, 9002.0, IDLE)) == 0.0


def test_the_clock_that_goes_back_makes_no_jump_possible() -> None:
    record = _look(new_connection(6000.0), 100, 10.0)
    for minute, reading in ((40, 60.0), (45, 60.5), (50, 60.5)):
        record = _look(record, minute, reading)
    assert record["kwh"] == pytest.approx(0.5)


@pytest.mark.parametrize("jumps", [True, False])
def test_a_rise_that_is_not_counted_is_said_in_the_log(caplog, jumps: bool) -> None:
    with caplog.at_level(logging.WARNING):
        _counted((0, 0.0), (5, 5000.0 if jumps else 0.9), (10, 5000.0 if jumps else 0.9))
    assert ("not counted for the kWh per charge limit" in caplog.text) == jumps


# a charger with a true meter behind a faulty sensor, looked at every five minutes and at some events

METER_FAULTS = ("none", "spike", "drop", "zero first", "high first", "reset", "replaced", "unavailable", "restart", "spike and restart")
# what goes wrong around a good meter: the load balancing starts and stops the charge between the looks, the charger is set to 3.7 kW and
# gives more, its status says all the time that it waits, or any of these with a spike
CHARGER_FAULTS = ("balanced", "undersized", "stuck", "balanced spike", "undersized spike", "stuck spike")
FAULTS = METER_FAULTS + CHARGER_FAULTS


def _meter_run(rng: random.Random, fault: str, cadence: int, *, power: bool, session: bool = False) -> tuple[float, float, dict]:
    """One connection of 1-8 hours of charging with a wait before and after it. cadence: minutes between the meter's reports.
    session: a meter that shows the last charge until some minutes into this one.
    -> the most the count led what the charger really delivered (kWh), the most it lagged, what was drawn."""
    kw, step = rng.choice([3.7, 11.0, 22.0]), rng.choice([0.001, 0.1, 1.0])
    kw = max(kw, 11.0) if "undersized" in fault else kw
    actual = kw * rng.uniform(0.4, 1.0)
    charged = False
    start = rng.randrange(0, 200)
    stop = start + rng.randrange(60, 500)
    end = stop + 180
    when, down = rng.randrange(20, end - 20), rng.randrange(5, 120)
    phase = rng.randrange(cadence)
    device = rng.choice([0.0, 3.0, 25.0]) if session else rng.uniform(0, 9000)
    true = lead = lag = 0.0
    shown, record = None, new_connection(0.0)
    for minute in range(end):
        on = start <= minute < stop and (minute % 5 > 0 or "balanced" not in fault)
        charged = charged or on
        if on:
            true += actual / 60
            if not session or minute > start + 3:
                device += actual / 60
        if session and minute == start + 3:
            device = true
        if minute == when and fault == "reset":
            device = 0.0
        if minute == when and fault == "replaced":
            device = rng.choice([device + 4000, device + 60, 40.0])
        if minute % cadence == phase or minute == 0:
            shown = math.floor(device / step + 1e-9) * step
            if "spike" in fault and "restart" not in fault and rng.random() < (0.05 if cadence < 60 else 0.2):
                shown += rng.choice([rng.uniform(1, 12), 190.0, 5000.0])
            if fault == "drop" and rng.random() < 0.05:
                shown *= rng.choice([0.0, rng.random()])
            if minute < 2 and fault in ("zero first", "high first"):
                shown = 0.0 if fault == "zero first" else 9999.0
        if minute == when and fault == "spike and restart":
            shown += 190.0
        readable = not (fault == "unavailable" and when <= minute < when + down)
        if fault == "restart" and when <= minute < when + down:
            continue
        if minute in (when + 1, when + down) and "restart" in fault:
            record = _loaded(json.loads(json.dumps(record)))
        if minute % 5 and rng.random() >= 0.03 and minute not in (when, start, stop):
            continue
        record = _look(
            record, minute, shown if readable else None, max_kw=3.7 if "undersized" in fault else kw,
            power=(actual if on else 0.0) if power else None, idle=not on or "stuck" in fault, offered=charged and "stuck" not in fault,
        )
        charged = on
        lead, lag = max(lead, record["kwh"] - true), max(lag, true - record["kwh"])
    return lead, lag, {"kw": kw, "actual": actual, "step": step}


@pytest.mark.parametrize("cadence", [1, 5, 15, 60])
@pytest.mark.parametrize("fault", FAULTS)
def test_the_count_never_leads_what_the_charger_delivered(fault: str, cadence: int, caplog) -> None:
    """A count that leads stops the car short of the limit by as much. It may lead by the meter's own rounding (whole kWh: up to 1).
    The one fault it cannot tell from charging is a wrong rise of what the charger could have delivered since the meter's last
    report, on a meter that reports seldom: then it leads by no more than that."""
    caplog.set_level(logging.ERROR)
    for number in range(60):
        rng = random.Random(f"{fault} {cadence} {number}")
        power, session = bool(number % 2), number % 3 == 0
        lead, _, info = _meter_run(rng, fault, cadence, power=power, session=session)
        allowed = info["step"] + 0.01
        if fault.endswith("spike") or fault == "replaced" and cadence == 60:
            allowed += 0.5 + info["kw"] * 1.25 * max(cadence, 5) / 60
        assert lead <= allowed, (number, power, session, info)


@pytest.mark.parametrize("power", [True, False], ids=["power sensor", "no power sensor"])
@pytest.mark.parametrize("cadence", [1, 5, 15, 60])
def test_the_count_lags_a_good_meter_by_its_report_and_a_look(cadence: int, power: bool) -> None:
    """How far a charge can go over the limit: in minutes of charging, beside the meter's own rounding. Without a power sensor a
    report waits for the look, or for a meter that reports seldom the report, that confirms it."""
    minutes = cadence + 10 if power else 2 * cadence + 10
    for number in range(60):
        _, lag, info = _meter_run(random.Random(f"none {cadence} {number}"), "none", cadence, power=power)
        assert lag <= info["actual"] * minutes / 60 + info["step"] + 0.01, (number, info, lag)


@pytest.mark.parametrize("fault", ["none", *(name for name in CHARGER_FAULTS if "spike" not in name)])
@pytest.mark.parametrize("cadence", [1, 5, 15, 60])
def test_the_count_follows_a_good_meter_whatever_the_charger_does(fault: str, cadence: int) -> None:
    """It never stays behind for the whole charge: at most some looks, or four to five reports of a meter that reports seldom."""
    for number in range(60):
        _, lag, info = _meter_run(random.Random(f"{fault} {cadence} {number}"), fault, cadence, power=False)
        assert lag <= info["actual"] * (5 * cadence + 30) / 60 + 2.0 + info["step"], (number, info, lag)


# --- the count, through real jobs ---------------------------------------------------------------------------------------

CONFIRM = datetime.timedelta(minutes=2)
CHARGING = {"status": "charging", "power": MAX_WATT}


def _engine(limit: float = 0.0, *, options: dict | None = None, databases: dict | None = None, settings: dict | None = None, now: datetime.datetime = NOW) -> CJPEngine:
    """An engine that has seen the plug-in (the meter shows 10)."""
    engine = CJPEngine(const.build_config({**OPTIONS, "max_kwh_per_charge": limit, **(options or {})}), "cjp_test", TEXTS)
    started = engine.run_job(_snap(now, 10.0, settings=settings), engine.startup, databases or {})
    assert started.error is None, started.error
    _look_at(engine, 10.0, now=now - 2 * FIVE_MIN)
    return engine


def _snap(now: datetime.datetime, meter, *, away: bool = False, guest: bool = False, **kwargs):
    snap = snapshot(now, **{**PLUGGED_IN, **kwargs})
    snap.charger_away, snap.charger_guest = away, guest
    snap.states[METER] = "unavailable" if meter is None else str(meter)
    return snap


def _job(engine: CJPEngine, function, *args, meter=10.0, now: datetime.datetime = NOW, **kwargs):
    result = engine.run_job(_snap(now, meter, **kwargs), function, *args)
    assert result.error is None, result.error
    return result


def _status(engine: CJPEngine, status: str, **kwargs) -> None:
    _job(engine, engine.track_charger_plugged, status, status=status, **kwargs)


def _look_at(engine: CJPEngine, meter, **kwargs) -> None:
    def job() -> None:
        engine.track_charger_plugged("awaiting_start")
        engine.count_connection_kwh()

    _job(engine, job, meter=meter, **kwargs)


def _count(engine: CJPEngine, meter, *, now: datetime.datetime, **kwargs) -> None:
    """The charger charges and its meter shows <meter>, at two looks: the second one confirms the reading."""
    for when in (now - CONFIRM, now):
        _look_at(engine, meter, now=when, **{**CHARGING, **kwargs})


def _charge(engine: CJPEngine, meter, *, now: datetime.datetime = NOW, **kwargs):
    """The plan at <now>, with a look two minutes before it that saw the same reading while the charger charged."""
    if now - CONFIRM > NOW:
        _job(engine, engine.count_connection_kwh, meter=meter, now=now - CONFIRM, **{**kwargs, **CHARGING})
    return _job(engine, engine.charge_if_needed, True, meter=meter, now=now, **kwargs)


def test_the_count_adds_the_meter_rise_since_the_plug_in() -> None:
    engine = _engine(2.0)
    assert engine.kwh_per_charge_counted() == 0.0
    _count(engine, 11.5, now=NOW + FIVE_MIN)
    assert engine.kwh_per_charge_left() == pytest.approx(0.5) and not engine.kwh_per_charge_reached()
    _count(engine, 12.0, now=NOW + 2 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(2.0)
    assert engine.kwh_per_charge_left() == 0.0 and engine.kwh_per_charge_reached()


def test_the_engine_counts_a_glitch_of_the_meter_as_the_difference_from_the_last_good_reading() -> None:
    engine = _engine(10.0)
    _count(engine, 0.0, now=NOW + FIVE_MIN)
    _count(engine, 10.1, now=NOW + 2 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(0.1)


def test_an_unreadable_meter_adds_nothing_and_what_it_counted_meanwhile_is_added_later() -> None:
    engine = _engine(2.0)
    _count(engine, None, now=NOW + FIVE_MIN)
    assert engine.kwh_per_charge_counted() == 0.0 and not engine.kwh_per_charge_reached()
    _count(engine, 11.0, now=NOW + 2 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(1.0)


def test_another_meter_goes_on_from_its_own_first_reading() -> None:
    engine = _engine(20.0)
    _count(engine, 11.0, now=NOW + FIVE_MIN)
    engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"] = "sensor.other_kwh"

    def job(reading: float, now: datetime.datetime) -> None:
        for when in (now - CONFIRM, now):
            snap = _snap(when, 11.0, **CHARGING)
            snap.states["sensor.other_kwh"] = str(reading)
            assert engine.run_job(snap, engine.count_connection_kwh).error is None

    job(12.5, NOW + 2 * FIVE_MIN)  # above the old meter's reading, but not a rise of it
    assert engine.kwh_per_charge_counted() == pytest.approx(1.0)
    job(13.0, NOW + 3 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(1.5)


def test_a_renamed_meter_is_the_same_meter(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _engine(20.0)
    monkeypatch.setattr(engine, "_current_registry_id", lambda: "abc")
    _count(engine, 11.0, now=NOW + FIVE_MIN)
    engine.config["charger"]["entity_ids"]["kwh_meter_entity_id"] = "sensor.renamed_kwh"
    snap = _snap(NOW + 2 * FIVE_MIN, 11.0, **CHARGING)
    snap.states["sensor.renamed_kwh"] = "11.8"
    assert engine.run_job(snap, engine.count_connection_kwh).error is None
    assert engine.kwh_per_charge_counted() == pytest.approx(1.8)


def _unit_count(engine: CJPEngine, reading: float, unit: str | None, now: datetime.datetime) -> None:
    for when in (now - CONFIRM, now):
        snap = _snap(when, reading, **CHARGING)
        if unit is not None:
            snap.units[METER] = unit
        assert engine.run_job(snap, engine.count_connection_kwh).error is None


@pytest.mark.parametrize(("unit", "kwh"), [("Wh", 1000.0), ("kWh", 1.0), ("MWh", 0.001), (None, 1.0), ("", 1.0)])
def test_the_meter_is_read_in_its_own_unit(unit: str | None, kwh: float) -> None:
    """No unit is kWh, as for the other readers of the meter. A Wh meter read as kWh reached the limit after 20 Wh."""
    engine = CJPEngine(const.build_config({**OPTIONS, "max_kwh_per_charge": 20.0}), "cjp_test", TEXTS)
    assert engine.run_job(_snap(NOW, 10.0 * kwh), engine.startup, {}).error is None
    engine.charger_plugged = True
    _unit_count(engine, 10.0 * kwh, unit, NOW)
    _unit_count(engine, 10.9 * kwh, unit, NOW + FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(0.9)


@pytest.mark.parametrize("unit", ["W", "%", "m³", "kvarh"])
def test_a_meter_in_a_unit_that_is_no_energy_counts_nothing_and_stops_nothing(unit: str) -> None:
    engine = CJPEngine(const.build_config({**OPTIONS, "max_kwh_per_charge": 2.0}), "cjp_test", TEXTS)
    assert engine.run_job(_snap(NOW, 10.0), engine.startup, {}).error is None
    engine.charger_plugged = True
    for number in range(8):
        _unit_count(engine, 10.0 + number, unit, NOW + number * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == 0.0 and engine.connection_kwh["meter"] == 10.0, "only the reading of the plug-in"


@pytest.mark.parametrize(("first", "second"), [("kWh", "Wh"), ("Wh", "kWh"), ("MWh", "kWh")])
def test_a_meter_that_changes_its_unit_does_not_jump(first: str, second: str) -> None:
    size = {"Wh": 1000.0, "kWh": 1.0, "MWh": 0.001}
    engine = CJPEngine(const.build_config({**OPTIONS, "max_kwh_per_charge": 20.0}), "cjp_test", TEXTS)
    assert engine.run_job(_snap(NOW, 10.0), engine.startup, {}).error is None
    engine.charger_plugged = True
    _unit_count(engine, 10.0 * size[first], first, NOW)
    _unit_count(engine, 10.9 * size[first], first, NOW + FIVE_MIN)
    _unit_count(engine, 11.8 * size[second], second, NOW + 2 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(1.8)


def test_the_next_plug_in_starts_the_count_again() -> None:
    engine = _engine(2.0)
    _count(engine, 12.0, now=NOW + FIVE_MIN)
    assert engine.kwh_per_charge_reached()
    _status(engine, "disconnected", meter=12.0, now=NOW + 2 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() is None and not engine.kwh_per_charge_reached()
    _status(engine, "awaiting_start", meter=12.0, now=NOW + 3 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == 0.0
    assert engine.kwh_per_charge_left() == 2.0


def test_an_unplug_across_an_unavailable_status_starts_the_count_again() -> None:
    """The history's connection stays open then, so the count cannot follow it."""
    engine = _engine(2.0)
    _count(engine, 12.0, now=NOW + FIVE_MIN)
    _status(engine, "unavailable", meter=12.0, now=NOW + 2 * FIVE_MIN)
    assert engine.kwh_per_charge_reached(), "an unavailable status is not an unplug"
    _status(engine, "disconnected", meter=12.0, now=NOW + 3 * FIVE_MIN)
    _status(engine, "awaiting_start", meter=12.0, now=NOW + 4 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == 0.0


def test_a_guest_is_not_counted_and_does_not_reset_the_count() -> None:
    engine = _engine(10.0)
    _count(engine, 12.0, now=NOW + FIVE_MIN)
    _count(engine, 12.0, now=NOW + 2 * FIVE_MIN, guest=True)
    _count(engine, 18.0, now=NOW + 20 * FIVE_MIN, guest=True)
    assert engine.connection_kwh["kwh"] == pytest.approx(2.0)
    _count(engine, 18.0, now=NOW + 21 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(2.0), "neither the guest's 6 kWh nor a new count"
    _count(engine, 18.5, now=NOW + 22 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(2.5)


def test_the_limit_does_not_stop_a_guest() -> None:
    engine = _engine(1.0)
    _count(engine, 12.0, now=NOW + FIVE_MIN)
    result = _charge(engine, 12.0, now=NOW + 2 * FIVE_MIN, guest=True, settings=MANUAL)
    assert engine.charger_action == "charge" and _charger_amps(result) == FULL


def test_another_car_on_a_shared_charger_is_not_counted() -> None:
    """The car that is not the chosen one sees the charger without a cable (coordinator/data.py), whatever the other car does."""
    engine = _engine(10.0)
    _count(engine, 12.0, now=NOW + FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(2.0)
    for minutes, meter in ((10, 12.0), (30, 15.0), (50, 16.0)):
        _status(engine, "disconnected", meter=meter, now=NOW + datetime.timedelta(minutes=minutes), away=True)
        _job(engine, engine.count_connection_kwh, meter=meter, now=NOW + datetime.timedelta(minutes=minutes), away=True, status="disconnected")
        assert engine.connection_kwh is None and engine.kwh_per_charge_counted() is None
    # chosen again: its count starts from the reading then
    _look_at(engine, 16.0, now=NOW + 11 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == 0.0
    _count(engine, 17.0, now=NOW + 12 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(1.0)


def test_a_job_that_runs_while_the_charger_is_another_cars_counts_nothing() -> None:
    """The first jobs after the change can still know the plug-in: the count waits for the car."""
    engine = _engine(10.0)
    _count(engine, 12.0, now=NOW + FIVE_MIN)
    for minutes, meter in ((30, 15.0), (32, 15.0)):
        _job(engine, engine.count_connection_kwh, meter=meter, now=NOW + datetime.timedelta(minutes=minutes), away=True, **CHARGING)
    assert engine.connection_kwh["kwh"] == pytest.approx(2.0) and engine.connection_kwh["meter"] is None


@pytest.mark.parametrize("case", ["a first reading of 0", "after a guest", "another meter"])
def test_a_car_is_not_stopped_by_a_reading_that_is_wrong_at_first(case: str) -> None:
    """Three hours with a limit of 20 kWh, and nothing charged: an allowance that grew by the hour stopped it after 43 minutes."""
    engine = _engine(20.0, settings=MANUAL)
    if case == "after a guest":
        _look_at(engine, 30.0, now=NOW + FIVE_MIN, guest=True)
    if case == "another meter":
        engine.connection_kwh["entity"] = "sensor.other_kwh"
    first = NOW + 2 * FIVE_MIN
    if case == "a first reading of 0":
        engine.connection_kwh = None
    _look_at(engine, 0.0, now=first)
    for number in range(1, 37):
        result = _job(engine, engine.charge_if_needed, meter=5000.0, now=first + number * FIVE_MIN, settings=MANUAL)
        assert engine.charger_action == "charge" and "⛔" not in result.states["current_charging_rule"], number
    assert engine.kwh_per_charge_counted() == 0.0


def test_a_spike_after_a_night_without_charging_does_not_stop_the_car() -> None:
    engine = _engine(20.0)
    for number in range(1, 100):
        _look_at(engine, 10.0, now=NOW + number * FIVE_MIN)
    for number, meter in ((100, 200.0), (101, 10.0), (102, 10.0)):
        _job(engine, engine.charge_if_needed, meter=meter, now=NOW + number * FIVE_MIN, settings=MANUAL)
        assert engine.charger_action == "charge" and engine.kwh_per_charge_counted() == 0.0


def _site(amps: float) -> dict:
    return {"live": [amps] * 3, "hour_capacity": {}, "urgent_hours": 12.0}


@pytest.mark.parametrize("restart", [False, True], ids=["running", "a restart in every stop"])
def test_what_is_charged_between_two_looks_that_both_see_a_stop_is_counted(restart: bool) -> None:
    """The plan looks, then starts the car; the load balancing stops it before the next plan. Both looks see a charger that
    waits, and 0.73 kWh came between them, again and again."""
    engine = _engine(20.0, settings=MANUAL)
    reached = None
    for number in range(1, 40):
        now, meter = NOW + number * FIVE_MIN, round(10.0 + 0.73 * (number - 1), 2)
        snap = _snap(now, meter, settings=MANUAL, site=_site(16.0))
        assert engine.run_job(snap, engine.charge_if_needed).error is None
        if engine.kwh_per_charge_reached():
            reached = meter - 10.0
            break
        assert engine.charger_action == "charge"
        assert engine.run_job(_snap(now + 2 * CONFIRM, meter + 0.7, settings=MANUAL, site=_site(0.0)), engine.site_limit).error is None
        assert engine.charger_action == "stop", "the load balancing stopped it"
        if restart:
            runtime = json.loads(json.dumps(engine._runtime_state(), default=str))
            engine = CJPEngine(const.build_config({**OPTIONS, "max_kwh_per_charge": 20.0}), "cjp_test", TEXTS)
            snap = _snap(now + 2 * CONFIRM, meter + 0.7, settings=MANUAL)
            assert engine.run_job(snap, engine.startup, {"runtime": runtime}).error is None
    assert reached is not None, f"only {engine.kwh_per_charge_counted()} kWh counted"
    assert 20.0 <= reached <= 21.5


def test_a_charge_that_was_offered_since_the_last_look_is_remembered_over_a_restart() -> None:
    engine = _engine(20.0)
    assert engine.connection_kwh["offered"] is False
    started = _job(engine, engine.start_charging, now=NOW + FIVE_MIN)
    assert engine.connection_kwh["offered"] is True and "runtime" in started.db_saves
    _job(engine, engine.stop_charging, now=NOW + FIVE_MIN)
    engine.connection_kwh_load(json.loads(json.dumps(engine._runtime_state(), default=str))["connection_kwh"])
    for number in (2, 3):
        _look_at(engine, 11.0, now=NOW + number * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(1.0)
    assert engine.connection_kwh["offered"] is False, "and it is over: what comes now is no charging"


def test_a_plan_that_starts_and_is_stopped_in_the_same_job_offered_nothing() -> None:
    """The load balancing without room, all night: the charger never got a start."""
    engine = _engine(20.0, settings=MANUAL)
    for number in range(1, 80):
        assert engine.run_job(_snap(NOW + number * FIVE_MIN, 10.0, settings=MANUAL, site=_site(0.0)), engine.charge_if_needed).error is None
        assert engine.charger_action == "stop"
        assert engine.connection_kwh["offered"] is False or number == 1, "(the plan of the start offered it, without load balancing)"
    for number in (80, 81, 82):
        assert engine.run_job(_snap(NOW + number * FIVE_MIN, 25.0 + number, settings=MANUAL, site=_site(0.0)), engine.charge_if_needed).error is None
    assert engine.kwh_per_charge_counted() <= 2.0


@pytest.mark.parametrize("seen", ["status", "power"])
def test_a_charge_nobody_offered_is_seen_between_two_looks(seen: str) -> None:
    """The charger started by itself and stopped again before the next look."""
    engine = _engine(20.0)
    first = NOW + FIVE_MIN
    if seen == "status":
        _status(engine, "charging", now=first)
    for number in (2, 3):
        snap = _snap(NOW + number * FIVE_MIN, 11.0)
        if seen == "power":
            stamps = [first + datetime.timedelta(minutes=minute) for minute in (-5, 1, 4)]
            snap.buffers = {"sensor.charger_power": [(stamp.replace(tzinfo=TZ).timestamp(), watt) for stamp, watt in zip(stamps, ("0", str(MAX_WATT), "0"))]}
        assert engine.run_job(snap, engine.count_connection_kwh).error is None
    assert engine.kwh_per_charge_counted() == pytest.approx(1.0)


def test_a_full_car_that_is_offered_a_charge_all_night_is_idle() -> None:
    engine = _engine(20.0, settings=MANUAL)
    done = {"status": "completed", "power": 0, "settings": MANUAL}
    for number in range(1, 100):
        _job(engine, engine.count_connection_kwh, meter=10.0, now=NOW + number * FIVE_MIN, **done)
        _job(engine, engine.start_charging, meter=10.0, now=NOW + number * FIVE_MIN, **done)
    for number in (100, 101, 114, 115):
        _job(engine, engine.count_connection_kwh, meter=60.0, now=NOW + number * FIVE_MIN, **done)
    assert engine.kwh_per_charge_counted() == 0.0


def test_the_count_survives_a_restart_and_goes_on() -> None:
    engine = _engine(10.0)
    _count(engine, 12.0, now=NOW + FIVE_MIN)
    runtime = json.loads(json.dumps(engine._runtime_state(), default=str))
    restarted = CJPEngine(const.build_config({**OPTIONS, "max_kwh_per_charge": 10.0}), "cjp_test", TEXTS)
    later = NOW + 3 * FIVE_MIN
    assert restarted.run_job(_snap(later, 12.5, **CHARGING), restarted.startup, {"runtime": runtime}).error is None
    _count(restarted, 12.5, now=later)
    assert restarted.kwh_per_charge_counted() == pytest.approx(2.5), "with what was charged while Home Assistant was down"


@pytest.mark.parametrize("stored", [{"since": "x", "kwh": -4}, {"kwh": math.nan, "at": 0.0}, {"kwh": 1.0, "at": 0.0, "meter": "x"}, {"kwh": 1.0, "seen": 0.0, "pending": 3.0}, {"kwh": 1.0, "seen": 0.0, "pending": {"value": 3.0}}, "x", [], None])
def test_a_malformed_stored_count_is_dropped(stored) -> None:
    engine = _engine(10.0)
    engine.connection_kwh_load(stored)
    assert engine.connection_kwh is None


def test_a_count_an_older_version_stored_goes_on() -> None:
    engine = _engine(10.0)
    old = {"kwh": 3.0, "extra": 1.5, "meter": 13.0, "low": None, "low_at": None, "at": NOW.timestamp(), "entity": METER, "registry_id": None}
    engine.connection_kwh_load(json.loads(json.dumps(old)))
    assert engine.kwh_per_charge_counted() == 3.0, "what was not confirmed is not in it"
    _count(engine, 13.8, now=NOW + FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(3.8)


def test_a_stored_count_without_its_time_goes_on_from_the_next_reading() -> None:
    """When the meter was read is not known, so nearly any rise was possible since then."""
    engine = _engine(10.0)
    engine.connection_kwh_load({"kwh": 3.0, "meter": 13.0, "entity": METER, "registry_id": None})
    _count(engine, 40.0, now=NOW + FIVE_MIN)
    assert engine.kwh_per_charge_counted() == 3.0
    _count(engine, 40.9, now=NOW + 2 * FIVE_MIN)
    assert engine.kwh_per_charge_counted() == pytest.approx(3.9)


def test_a_failing_count_does_not_take_the_plan_down(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _engine(10.0)
    monkeypatch.setattr(engine, "_connection_meter_kwh", lambda entity: 1 / 0)
    _charge(engine, 12.0, settings=MANUAL)
    assert engine.charger_mode == "normal" and engine.charger_action == "charge"


def test_the_repeated_hour_in_autumn_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """02:55 before the clock goes back, 02:10 after it: the kWh of the hour are counted, at the latest at the next plans."""
    night = datetime.datetime(2026, 10, 25, 2, 0)
    engine = _engine(40.0, now=night)
    for minutes, reading in ((5, 10.9), (55, 20.0), (5, 22.0), (55, 31.0), (65, 33.0)):
        _count(engine, reading, now=night + datetime.timedelta(minutes=minutes))
    assert engine.kwh_per_charge_counted() == pytest.approx(23.0)


def test_the_skipped_hour_in_spring_makes_no_jump_possible() -> None:
    """01:55 is followed by 03:00 five minutes later: the hour between them gave nothing."""
    night = datetime.datetime(2026, 3, 29, 1, 50)
    engine = _engine(40.0, now=night)
    _count(engine, 10.9, now=night + FIVE_MIN)
    _count(engine, 21.9, now=datetime.datetime(2026, 3, 29, 3, 2))  # an hour's charging in a few minutes: a jump
    assert engine.kwh_per_charge_counted() == pytest.approx(0.9)
    _count(engine, 22.8, now=datetime.datetime(2026, 3, 29, 3, 7))
    assert engine.kwh_per_charge_counted() == pytest.approx(1.8)


async def test_restoring_a_backup_keeps_the_count_of_the_car_that_is_plugged_in(hass, tmp_path, loaded_entry) -> None:
    """The real export and import: the entry is loaded again with the backup's data, and the count goes on."""
    from .conftest import CHARGER_KWH, CHARGER_STATUS, DOMAIN, EV_PORT, OBJECT_PREFIX

    async def settle() -> None:
        await hass.async_block_till_done(wait_background_tasks=True)

    hass.config.config_dir = str(tmp_path)
    hass.states.async_set(CHARGER_KWH, "10.0", {"unit_of_measurement": "kWh", "device_class": "energy"})
    hass.states.async_set(EV_PORT, "on")
    hass.states.async_set(CHARGER_STATUS, "awaiting_start")
    await settle()
    old = loaded_entry.runtime_data
    assert old.engine.connection_kwh is not None, "the plug-in was seen"

    async def counted(kwh: float) -> None:
        def job() -> None:
            old.engine.connection_kwh = {**old.engine.connection_kwh, "kwh": kwh}
            old.engine.mark_dirty("runtime")

        old.engine.test_job = job
        await old.async_run_job("test_job")
        await settle()

    await counted(30.0)
    response = await hass.services.async_call(DOMAIN, "export_data", {}, blocking=True, return_response=True)
    file = response["files"][OBJECT_PREFIX]
    exported = json.loads((tmp_path / file).read_text(encoding="utf-8"))
    assert exported["databases"]["runtime"]["connection_kwh"]["kwh"] == 30.0, "the backup has the old count"
    await counted(1.0)
    await hass.services.async_call(DOMAIN, "import_data", {"config_entry_id": loaded_entry.entry_id, "file": file}, blocking=True)
    await settle()
    await hass.async_add_executor_job(old._executor.shutdown, True)
    assert loaded_entry.runtime_data is not old
    assert loaded_entry.runtime_data.engine.kwh_per_charge_counted() == pytest.approx(1.0)


async def test_a_backup_does_not_bring_back_an_old_count() -> None:
    saved: dict = {}

    async def load() -> dict:
        return {"runtime": {"connection_kwh": {"kwh": 1.0}, "other": "now"}}

    async def save(name: str, raw) -> None:
        saved[name] = raw

    storage = SimpleNamespace(async_load_raw=load, async_save=save)
    await async_restore_databases(storage, {"databases": {"runtime": {"connection_kwh": {"kwh": 30.0}, "other": "backup"}}})
    assert saved["runtime"] == {"connection_kwh": {"kwh": 1.0}, "other": "backup"}


# --- the stop -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "settings",
    [MANUAL, {"allow_manual_charging_solar": True}, {"charging_method": "always"}, {"forced_charging_daily_battery_level": True}, {}],
    ids=["manual", "manual solar", "always", "low battery", "plan"],
)
def test_the_limit_stops_every_way_of_charging_and_says_why(settings: dict) -> None:
    engine = _engine(2.0, settings=settings)
    result = _charge(engine, 12.0, now=NOW + 3 * FIVE_MIN, level=5, settings=settings)
    assert engine.charger_action == "stop" and _charger_amps(result) == STOP
    assert result.states["current_charging_rule"] == _rule("2", "2.00")
    assert result.attributes["charger_action"]["mode"] == "normal"


def test_the_low_battery_and_always_charge_do_charge_below_the_limit() -> None:
    for settings in (MANUAL, {"charging_method": "always"}, {"forced_charging_daily_battery_level": True}):
        engine = _engine(5.0, settings=settings)
        result = _charge(engine, 11.0, now=NOW + 3 * FIVE_MIN, level=5, settings=settings)
        assert engine.charger_action == "charge", settings
        assert "⛔" not in result.states["current_charging_rule"]


def test_an_unreadable_meter_never_stops_a_charge() -> None:
    engine = _engine(2.0, settings=MANUAL)
    result = _charge(engine, None, settings=MANUAL)
    assert engine.charger_action == "charge" and "⛔" not in result.states["current_charging_rule"]


def test_a_changed_limit_holds_at_once_also_after_it_was_reached() -> None:
    engine = _engine(5.0, settings=MANUAL)
    later = {"now": NOW + 3 * FIVE_MIN, "settings": MANUAL}
    _charge(engine, 12.0, **later)
    assert engine.charger_action == "charge"
    for limit, action in ((1.5, "stop"), (4.0, "charge"), (2.0, "stop"), (0.0, "charge")):
        engine.config["ev_car"]["max_kwh_per_charge"] = limit
        _charge(engine, 12.0, **later)
        assert engine.charger_action == action, limit


def test_a_limit_set_during_a_charge_counts_from_the_plug_in() -> None:
    engine = _engine(0.0, settings=MANUAL)
    _charge(engine, 13.0, now=NOW + 5 * FIVE_MIN, settings=MANUAL)
    assert engine.charger_action == "charge" and engine.kwh_per_charge_left() is None
    engine.config["ev_car"]["max_kwh_per_charge"] = 2.0
    _charge(engine, 13.0, now=NOW + 5 * FIVE_MIN, settings=MANUAL)
    assert engine.charger_action == "stop"


def test_a_reached_limit_is_not_urgent_for_the_grid_connection() -> None:
    engine = _engine(2.0)
    urgent: list[bool] = []
    _job(engine, lambda: urgent.append(engine.site_urgent()), meter=10.0, level=5)
    _count(engine, 12.0, now=NOW + 3 * FIVE_MIN, level=5)
    _job(engine, lambda: urgent.append(engine.site_urgent()), meter=12.0, level=5)
    assert urgent == [True, False]


def test_a_reached_limit_ends_the_measurement_of_the_charging_loss() -> None:
    """The stop would read as a full car, and a wrong loss would be calculated from it."""
    settings = {**MANUAL, "calculate_charging_loss": True}
    engine = _engine(2.0, settings=settings)
    result = _charge(engine, 12.0, now=NOW + 3 * FIVE_MIN, settings=settings)
    assert result.settings["calculate_charging_loss"] is False
    assert engine.charger_action == "stop"
    assert any(TEXTS["ui.calculate_charging_loss.kwh_limit"] in str(notice) for notice in [*result.mobile_notifications, *result.notifications])


def test_the_charger_test_is_counted_but_not_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _engine(2.0)
    monkeypatch.setattr(engine, "charger_hold_active", lambda: True)
    monkeypatch.setattr(engine, "_charger_test_publish", lambda: None)
    for number in (3, 4):
        _job(engine, engine.charge_if_needed, meter=12.5, now=NOW + number * FIVE_MIN, **CHARGING)
    assert engine.kwh_per_charge_counted() == pytest.approx(2.5)
    monkeypatch.undo()
    _charge(engine, 12.5, now=NOW + 5 * FIVE_MIN)
    assert engine.charger_action == "stop"


# --- a failing plan -----------------------------------------------------------------------------------------------------

def _broken(engine: CJPEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args, **kwargs):
        raise RuntimeError("test")

    monkeypatch.setattr(engine, "cheap_grid_charge_hours", fail)


def test_a_failed_plan_stays_stopped_when_the_limit_is_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _engine(2.0)
    _broken(engine, monkeypatch)
    result = _charge(engine, 12.0, now=NOW + 3 * FIVE_MIN)
    assert engine.plan_failed, "the failure is still known"
    assert engine.charger_action == "stop" and _charger_amps(result) == STOP
    assert result.states["current_charging_rule"] == _rule("2", "2.00")
    # the charger automation starts the charger on the mode "error"
    assert result.attributes["charger_action"]["mode"] == "normal"
    # the caller (the AI tools' answer after a changed trip) is still told that no plan was made
    plan_ok: list[bool] = []
    _job(engine, lambda: plan_ok.append(engine.charge_trigger()), meter=12.0, now=NOW + 4 * FIVE_MIN)
    assert plan_ok == [False]


@pytest.mark.parametrize(("limit", "meter"), [(0.0, 50.0), (5.0, 12.0), (2.0, None)], ids=["no limit", "not reached", "not known"])
def test_a_failed_plan_charges_at_full_current_when_the_limit_is_not_reached_or_not_known(monkeypatch: pytest.MonkeyPatch, limit: float, meter) -> None:
    engine = _engine(limit)
    _broken(engine, monkeypatch)
    result = _charge(engine, meter, now=NOW + 30 * FIVE_MIN)
    assert engine.charger_action == "charge" and _charger_amps(result) == FULL
    assert result.attributes["charger_action"]["mode"] == "error"


def test_a_failed_plan_at_the_limit_closes_the_session_and_stops_a_charger_that_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """As a limit that is reached while the plan works does."""
    engine = _engine(2.0, settings=MANUAL)
    _charge(engine, 11.0, now=NOW + FIVE_MIN, settings=MANUAL)
    assert engine.current_charging_session["start"] is not None
    _broken(engine, monkeypatch)
    _charge(engine, 12.0, now=NOW + 3 * FIVE_MIN)
    assert engine.plan_failed and engine.charger_action == "stop"
    assert engine.current_charging_session["start"] is None, "the session is closed at the limit"
    # the charger ignores the stop
    monkeypatch.setattr(History, "get_average_value", lambda *args, **kwargs: float(MAX_WATT))
    requests = engine.charger_stop_request
    for number in range(5, 11):
        result = _charge(engine, 12.0, now=NOW + number * FIVE_MIN, **CHARGING)
        assert engine.plan_failed and engine.charger_action == "stop"
        assert _rule("2", "2.00") in result.states["current_charging_rule"]
    assert engine.charger_stop_request > requests, "the stop is sent again"
    assert engine._charging_no_rule_noted, "and it is told as charging without a rule"


@pytest.mark.parametrize("failing", ["charging_without_rule", "stop_current_charging_session", "_kwh_limit_stop", "set_charger_phase_limits", "_stop_circuit_amps", "kwh_per_charge_rule"])
def test_what_fails_beside_a_failed_plan_at_the_limit_leaves_the_stop(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    engine = _engine(2.0, settings=MANUAL)
    result = _charge(engine, 11.0, now=NOW + FIVE_MIN, settings=MANUAL)
    assert engine.charger_action == "charge" and _charger_amps(result) == FULL
    _broken(engine, monkeypatch)

    def fail(*args, **kwargs):
        raise RuntimeError("also this")

    monkeypatch.setattr(engine, failing, fail)
    result = _charge(engine, 12.0, now=NOW + 3 * FIVE_MIN)
    assert engine.charger_action == "stop" and engine.current_charging_amps == STOP
    assert _charger_amps(result) == STOP and result.states["charger_action"] == "stop"
    if failing != "kwh_per_charge_rule":
        assert result.states["current_charging_rule"] == _rule("2", "2.00")
    assert result.attributes["charger_action"]["mode"] == "normal"
    if failing not in ("stop_current_charging_session", "_kwh_limit_stop", "charging_without_rule", "kwh_per_charge_rule"):
        assert engine.current_charging_session["start"] is None, "the steps after it ran"


def test_the_flags_of_the_solar_rules_are_not_set_when_the_limit_stops_the_charging(monkeypatch: pytest.MonkeyPatch) -> None:
    """They say what the solar rules decided for the current that is sent: none of them decides anything here."""
    engine, run = _phase_run(monkeypatch, {"max_kwh_per_charge": 2.0})
    assert sum(run(0, 4100)) > 0 and engine.solar_phases_decided, "the sun charges below the limit"
    engine.connection_kwh = {**new_connection(0.0), "kwh": 2.0}
    assert run(5, 4100) == STOP
    assert (engine.solar_phases_decided, engine.solar_stop_state_used, engine.curtail_used) == (False, False, False)
    assert engine.last_charging_rule_text == _rule("2", "2.00")
    # and the sun starts it again at the next plug-in
    engine.connection_kwh = new_connection(0.0)
    assert sum(run(30, 4100)) > 0


# --- the plan -----------------------------------------------------------------------------------------------------------

METHODS = list(const.PLANNING_METHODS)
WEEKLY = {"charging_method": "weekly"}
SOLAR = {"production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.solcast_today"}


def _planned(limit: float, *, hour: int = 21, counted: float | None = 0.0, sun: float = 0.0, prepare=None, **kwargs):
    """A plan made at <hour>:30. counted: the kWh since the plug-in, None with nothing plugged in. sun: kWh per hour 9-16."""
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    engine = CJPEngine(const.build_config({**OPTIONS, **(SOLAR if sun else {}), "max_kwh_per_charge": limit}), "cjp_test", TEXTS)
    if sun:
        stamps = [datetime.datetime.combine(DAY + datetime.timedelta(days=day), datetime.time(clock)) for day in range(6) for clock in range(9, 17)]
        engine.get_solar_kwh_forecast = lambda: {stamp: (sun, 0.4) for stamp in stamps if stamp >= now.replace(minute=0)}
        kwargs["settings"] = {"solar_charging": True, **(kwargs.get("settings") or {})}
    state = {} if counted is not None else {"status": "disconnected", "port": "off"}

    def snap():
        result = _snap(now, 10.0, **{**kwargs, **state})
        if sun:
            result.states["sensor.solar"] = "0"
        return result

    started = engine.run_job(snap(), engine.startup, {})
    assert started.error is None, started.error
    if counted:
        engine.connection_kwh = {**new_connection(0.0), "kwh": counted}
        engine.charger_plugged = True
    if prepare:
        prepare(engine)
    result = engine.run_job(snap(), engine.charge_if_needed, True)
    assert result.error is None and engine.charger_mode == "normal", result.error
    return engine, result


def _hours(engine: CJPEngine) -> dict[datetime.datetime, dict]:
    return {key: value for key, value in engine.charge_hours.items() if isinstance(key, datetime.datetime)}


def _kwh(engine: CJPEngine) -> float:
    return sum(value["kWh"] for value in _hours(engine).values())


def _days(engine: CJPEngine) -> list[dict]:
    return [day for key, day in engine.charging_plan.items() if isinstance(key, int)]


def _per_connection(engine: CJPEngine) -> dict[int, float]:
    return engine.kwh_connections.booked(engine.charging_plan, _hours(engine))


@pytest.mark.parametrize("settings", [{}, WORK, {**WORK, **TRIP}], ids=["no work", "work", "work and trip"])
@pytest.mark.parametrize("method", METHODS)
def test_a_limit_no_charge_reaches_changes_no_number_of_the_plan(method: str, settings: dict) -> None:
    settings = {"charging_method": method, **settings}
    free, free_result = _planned(0.0, settings=settings)
    huge, huge_result = _planned(500.0, settings=settings)
    assert free.kwh_connections is None and free.kwh_limit_plan is None
    assert _hours(free) == _hours(huge) and free.charging_plan == huge.charging_plan
    assert free_result.states == huge_result.states
    assert free_result.attributes["overview"]["overview"] == huge_result.attributes["overview"]["overview"]
    assert _forecast(free_result) == _forecast(huge_result)


@pytest.mark.parametrize("limit", [3.0, 12.0])
@pytest.mark.parametrize("settings", [{}, WORK, {**WORK, **TRIP}], ids=["no work", "work", "work and trip"])
@pytest.mark.parametrize("method", METHODS)
def test_every_number_of_a_limited_plan_is_of_the_same_plan(method: str, settings: dict, limit: float) -> None:
    free, _ = _planned(0.0, settings={"charging_method": method, **settings})
    engine, result = _planned(limit, settings={"charging_method": method, **settings})
    assert _kwh(engine) < _kwh(free), "the scenario is limited"
    assert all(kwh <= limit + 0.011 for kwh in _per_connection(engine).values())
    # the plan's totals are those of its hours
    total = engine.charge_hours["total_kwh"]
    assert total == pytest.approx(_kwh(engine), abs=0.05)
    assert engine.charge_hours["total_cost"] == pytest.approx(sum(value["Cost"] for value in _hours(engine).values()), abs=0.05)
    counted = sum(day[key] for day in _days(engine) for key in ("offday_total_kwh", "work_total_kwh", "trip_total_kwh"))
    if method != "fremsynet" and settings:  # (what Smart and the weekly method fill up on a work day belongs to no row)
        assert counted <= total + 0.05
    else:
        assert counted == pytest.approx(total, abs=0.05)
    # the forecast curve rises by what the hours charge
    planned = [entry for entry in result.attributes["current_charging_rule"]["charge_plan"]]
    assert sum(entry["kwh"] for entry in planned) == pytest.approx(_kwh(engine), abs=0.1)
    if "workplan_charging" in settings:
        friday = engine.charging_plan[1]
        assert _forecast(result)[friday["work_goto"]] == pytest.approx(friday["battery_level_before_work_sum"], abs=0.7)


@pytest.mark.parametrize("method", METHODS)
def test_the_comparison_plan_has_the_same_limit(method: str, monkeypatch: pytest.MonkeyPatch) -> None:
    plans = []
    original = CJPEngine.shadow_plan

    def shadow_plan(self, settings):
        plans.append(original(self, settings))
        return plans[-1]

    monkeypatch.setattr(CJPEngine, "shadow_plan", shadow_plan)
    engine, _ = _planned(3.0, settings={"charging_method": method, **WORK})
    assert plans
    for plan in plans:
        kwh = engine.kwh_connections.booked(plan.charging_plan, plan.charge_hours)
        assert kwh and all(value <= 3.011 for value in kwh.values()), kwh


def test_what_is_left_is_planned_in_the_cheapest_of_the_hours() -> None:
    """The free plan's hours before the first departure, the cheapest first."""
    free, _ = _planned(0.0, hour=12, settings={**WEEKLY, **WORK}, level=30)
    engine, _ = _planned(20.0, hour=12, counted=5.0, settings={**WEEKLY, **WORK}, level=30)
    departure = engine.charging_plan[1]["work_goto"]
    first = {hour: value for hour, value in _hours(engine).items() if hour < departure}
    assert sum(value["kWh"] for value in first.values()) == pytest.approx(15.0, abs=0.1), "all of what is left, and no more"
    offered = {hour: value["Price"] for hour, value in _hours(free).items() if hour < departure}
    assert len(offered) > len(first)
    assert max(value["Price"] for value in first.values()) <= min(price for hour, price in offered.items() if hour not in first)


@pytest.mark.parametrize("method", METHODS)
def test_what_is_left_is_not_used_up_in_the_dear_hours_that_are_planned_first(method: str) -> None:
    """A trip to 100 % on Saturday: the part above the max level is planned first, in Saturday morning's 1.64 per kWh. The night
    before Friday costs 0.80 and holds all of what is left."""
    engine, _ = _planned(10.0, hour=12, settings={**TRIP, "typical_daily_distance": 0.0, "charging_method": method}, level=15)
    first = [value for hour, value in _hours(engine).items() if hour < TRIP["trip_date_time"]]
    assert sum(value["kWh"] for value in first) == pytest.approx(10.0, abs=0.05)
    assert {value["Price"] for value in first} == {0.8}


def test_with_nothing_plugged_in_the_plan_has_the_whole_limit() -> None:
    engine, _ = _planned(4.0, counted=None, settings=WEEKLY)
    assert engine.kwh_per_charge_left() is None and engine.kwh_connections.left == 4.0
    kwh = _per_connection(engine)
    assert kwh[0] == pytest.approx(4.0, abs=0.05)
    assert all(value <= 4.011 for value in kwh.values())


def test_the_connections_after_a_departure_have_the_whole_limit_again() -> None:
    engine, _ = _planned(6.0, counted=5.0, settings={**WORK, **WEEKLY}, level=30)
    kwh = _per_connection(engine)
    assert kwh[0] == pytest.approx(1.0, abs=0.05)
    assert max(value for index, value in kwh.items() if index > 0) == pytest.approx(6.0, abs=0.05)


def test_a_reached_limit_plans_nothing_before_the_next_departure() -> None:
    engine, _ = _planned(6.0, counted=7.0, settings={**WORK, **WEEKLY}, level=30)
    assert not [hour for hour in _hours(engine) if hour < engine.charging_plan[1]["work_goto"]]
    assert _kwh(engine) > 0.0


def test_the_sun_counts_in_the_limit_beside_the_planned_grid_charge() -> None:
    settings = {"typical_daily_distance": 60.0}
    free, _ = _planned(0.0, hour=8, sun=2.0, settings=settings)
    engine, _ = _planned(5.0, hour=8, sun=2.0, settings=settings)
    assert sum(sum(day["solar_kwh_prediction"]) for day in _days(free)) > 5.0
    assert any(engine.kwh_connections.sun.values())
    booked = _per_connection(engine)
    for index in range(max([*booked, *engine.kwh_connections.sun]) + 1):
        assert booked.get(index, 0.0) + engine.kwh_connections.sun.get(index, 0.0) <= 5.011


def test_the_sun_of_a_later_connection_is_cut_beside_what_is_booked_there() -> None:
    """The first connection gets less than the trial, so a later one can take over its need: the sun gives way to that."""
    for level in (5, 20, 40):
        for limit in (25.0, 40.0):
            engine, _ = _planned(limit, hour=0, counted=limit * 0.4, sun=2.0, level=level, settings={**WORK, **WEEKLY})
            booked, sun = _per_connection(engine), engine.kwh_connections.sun
            assert all(booked.get(index, 0.0) + kwh <= limit + 0.011 for index, kwh in sun.items()), (level, limit)


def test_the_limit_holds_when_the_plan_without_it_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kwh_limit, "cheapest_share", lambda *args: 1 / 0)
    engine, _ = _planned(3.0, settings={**WORK, **WEEKLY}, level=30)
    assert engine.kwh_connections.share is None
    kwh = _per_connection(engine)
    assert 0.0 < kwh[0] <= 3.011 and all(value <= 3.011 for value in kwh.values())


def test_the_cheapest_share_takes_the_earlier_hour_at_the_same_price() -> None:
    first, second, third = (NOW + datetime.timedelta(hours=index) for index in range(3))
    booked = {third: 2.0, second: 2.0, first: 2.0}
    assert kwh_limit.cheapest_share(booked, {first: 3.0, second: 1.0, third: 1.0}, 3.0) == {second: 2.0, third: 1.0}
    assert kwh_limit.cheapest_share(booked, {}, 0.0) == {}


def _limit_text(result) -> list[str]:
    return [row for row in result.attributes["overview"]["overview"].splitlines() if row.startswith("⛔")]


@pytest.mark.parametrize(("counted", "left"), [(0.0, 6.0), (5.0, 1.0), (7.35, 0.0)], ids=["not used", "used in part", "passed"])
def test_the_overview_tells_what_the_limit_leaves_and_what_the_plan_would_have_charged_more(counted: float, left: float) -> None:
    settings = {**WORK, **WEEKLY}
    free, free_result = _planned(0.0, counted=counted, settings=settings, level=30)
    engine, result = _planned(6.0, counted=counted, settings=settings, level=30)
    departure = free.charging_plan[1]["work_goto"]
    without, planned = (sum(value["kWh"] for hour, value in _hours(plan).items() if hour < departure) for plan in (free, engine))
    assert planned == pytest.approx(left, abs=0.05) and without > 6.0
    cut = round(without - planned, 2)
    assert engine.kwh_limit_plan == {"left": left, "cut": pytest.approx(cut, abs=0.011)}
    text = TEXTS["ui.cheap_grid_charge_hours.kwh_limit"].format(left=f"{left:g}", cut=f"{engine.kwh_limit_plan['cut']:g}")
    assert _limit_text(result) == [f"⛔ {text}"]
    assert _limit_text(free_result) == []


def test_the_overview_says_nothing_of_a_limit_that_cuts_nothing() -> None:
    _, result = _planned(500.0, settings={**WORK, **WEEKLY}, level=30)
    assert _limit_text(result) == []


UNCOUNTED = f"⚠️ {TEXTS['ui.cheap_grid_charge_hours.kwh_limit_uncounted']}"


def _says_uncounted(engine: CJPEngine, meter, **kwargs) -> bool:
    result = _job(engine, engine.charge_if_needed, True, meter=meter, **kwargs)
    assert engine.charger_mode == "normal"
    return UNCOUNTED in result.attributes["overview"]["overview"].splitlines()


def test_the_overview_says_when_the_limit_cannot_be_kept_because_the_meter_cannot_be_read() -> None:
    engine = _engine(5.0)
    assert not _says_uncounted(engine, 10.0, now=NOW)
    assert not _says_uncounted(engine, None, now=NOW + 2 * FIVE_MIN), "a short gap says nothing"
    assert _says_uncounted(engine, None, now=NOW + 7 * FIVE_MIN)
    assert engine.charger_action != "stop" or not engine.kwh_per_charge_reached()
    assert not _says_uncounted(engine, 10.0, now=NOW + 8 * FIVE_MIN), "the meter is back"


def test_the_plan_is_made_again_when_the_meter_can_no_longer_be_read_and_when_it_is_back() -> None:
    engine = _engine(5.0)
    parts = []
    for minutes, meter in ((5, 10.0), (15, None), (40, None), (45, 10.0)):
        _look_at(engine, meter, now=NOW + datetime.timedelta(minutes=minutes))
        _job(engine, lambda: parts.append(engine.get_hash_dict()["KWH_PER_CHARGE"][2]), meter=meter, now=NOW + datetime.timedelta(minutes=minutes))
    assert parts == [False, False, True, False]


def test_the_overview_says_it_for_a_meter_that_never_was_read_and_a_charger_that_never_said_a_status() -> None:
    def started(status: str, meter, **options) -> CJPEngine:
        engine = CJPEngine(const.build_config({**OPTIONS, "max_kwh_per_charge": 5.0, **options}), "cjp_test", TEXTS)
        assert engine.run_job(_snap(NOW, meter, status=status), engine.startup, {}).error is None
        _job(engine, engine.track_charger_plugged, status, status=status, meter=meter)
        return engine

    assert _says_uncounted(started("awaiting_start", None), None)
    engine = started("unavailable", 10.0)
    assert engine.charger_plugged is None, "the scenario: nobody has said that something is plugged in"
    assert _says_uncounted(engine, 10.0, status="unavailable")
    # the car itself says it is not plugged in
    assert not _says_uncounted(started("unavailable", 10.0), 10.0, status="unavailable", port="off")
    assert not _says_uncounted(started("disconnected", None), None, status="disconnected", port="off")


def test_without_a_limit_nothing_is_said_of_an_unreadable_meter() -> None:
    engine = _engine(0.0)
    assert not _says_uncounted(engine, None, now=NOW + 20 * FIVE_MIN)
    assert not engine.kwh_per_charge_uncounted()


def test_a_guest_is_not_under_the_limit_so_nothing_is_said_of_the_meter() -> None:
    engine = _engine(5.0)
    said: list[bool] = []
    _job(engine, lambda: said.append(engine.kwh_per_charge_uncounted()), meter=None, now=NOW + 20 * FIVE_MIN, guest=True)
    _job(engine, lambda: said.append(engine.kwh_per_charge_uncounted()), meter=None, now=NOW + 20 * FIVE_MIN)
    assert said == [False, True]




def test_the_plan_is_made_again_for_what_is_used_of_the_limit() -> None:
    engine = _engine(10.0)
    parts = []
    for minutes, meter in ((2, 10.2), (4, 10.4), (8, 10.8), (20, 12.5), (35, 16.0), (55, 20.0), (58, 20.0)):
        _count(engine, meter, now=NOW + datetime.timedelta(minutes=minutes))
        _job(engine, lambda: parts.append(engine.get_hash_dict()["KWH_PER_CHARGE"]), meter=meter)
    assert parts == [(10.0, left, False) for left in (10, 10, 10, 8, 4, 0, 0)]
    engine.config["ev_car"]["max_kwh_per_charge"] = 0.0
    _job(engine, lambda: parts.append(engine.get_hash_dict()["KWH_PER_CHARGE"]))
    assert parts[-1] is None


# --- the departure's shortage -------------------------------------------------------------------------------------------

EARLY = datetime.datetime.combine(DAY, datetime.time(3, 30))


def _car(limit: float, departure: datetime.time, *, level: float = 20.0, km: float = 150.0, **settings) -> Car:
    car = Car(EARLY, options={"max_kwh_per_charge": limit}, settings={**_workday(departure, km), **settings}, level=level, **PLUGGED_IN)
    car.cron(EARLY)
    return car


def _shortfall(car: Car) -> dict | None:
    return car.engine.charging_plan[0]["departure_shortfall"]


def test_the_notification_tells_the_shortage_the_departure_really_has() -> None:
    """What the departure needs, less the level and the kWh the limit leaves."""
    assert _shortfall(_car(0.0, datetime.time(9))) is None
    car = _car(5.0, datetime.time(9))
    shortfall = _shortfall(car)
    day = car.engine.charging_plan[0]
    need = day["work_battery_level_needed"] + car.engine.get_min_daily_battery_level()
    given = car.engine.kwh_to_percentage(5.0, include_charging_loss=True)
    assert shortfall["reason"] == REASON_KWH
    assert (shortfall["limit_kwh"], shortfall["left_kwh"]) == (5.0, 5.0)
    assert shortfall["missing"] == pytest.approx(need - 20.0 - given, abs=1.0)
    [notice] = car.titled(NOT_READY)
    assert TEXTS["ui.notify_departure.reason_kwh_limit"].format(limit="5", left="5") in notice["message"]
    assert notice["message"].startswith(TEXTS["ui.notify_departure.not_ready"].format(
        departure=TEXTS["ui.notify_departure.today"].format(time="09:00"), missing=round(shortfall["missing"])))
    car.cron(EARLY + FIVE_MIN)
    car.cron(EARLY + 6 * FIVE_MIN)
    assert len(car.titled(NOT_READY)) == 1


def test_a_shortage_that_was_there_already_is_in_the_number() -> None:
    before = _shortfall(_car(0.0, datetime.time(5)))
    after = _shortfall(_car(5.0, datetime.time(5)))
    assert before["reason"] == REASON_HOURS and after["reason"] == REASON_KWH
    assert after["missing"] > before["missing"] + MIN_SHORTFALL_PERCENT


def test_a_limit_that_is_not_what_holds_the_departure_back_is_not_the_reason() -> None:
    assert _shortfall(_car(60.0, datetime.time(5)))["reason"] == REASON_HOURS


def test_nothing_is_told_when_the_departure_is_reached_with_what_the_limit_leaves() -> None:
    """The weekly method wants more than the departure needs: the limit cuts that, not the departure."""
    evening = datetime.datetime.combine(DAY, datetime.time(21, 30))
    for limit, told in ((20.0, 0), (5.0, 1)):
        car = Car(evening, options={"max_kwh_per_charge": limit}, settings={**WORK, "charging_method": "weekly"}, **PLUGGED_IN)
        car.cron(evening)
        assert car.engine.kwh_limit_plan["cut"] > 0.0, "the scenario is cut"
        assert (car.engine.charging_plan[1]["departure_shortfall"] is not None) == bool(told)
        assert len(car.titled(NOT_READY)) == told


def test_always_charge_tells_it_too() -> None:
    always = {"charging_method": "always"}
    assert not _car(0.0, datetime.time(9), **always).titled(NOT_READY)
    assert not _car(60.0, datetime.time(9), **always).titled(NOT_READY)
    car = _car(5.0, datetime.time(9), **always)
    [notice] = car.titled(NOT_READY)
    assert TEXTS["ui.notify_departure.reason_kwh_limit"].format(limit="5", left="5") in notice["message"]
    car.cron(EARLY + FIVE_MIN)
    assert len(car.titled(NOT_READY)) == 1


def test_the_lookup_names_the_limit_and_never_as_a_percent() -> None:
    """The AI tools' answer about a departure."""
    car = _car(5.0, datetime.time(9))
    result = car.run(EARLY + FIVE_MIN, car.engine.charge_if_needed, True)
    departures = result.attributes["current_charging_rule"]["lookup"]["departures"]
    answer = departures[0]
    assert (answer["status"], answer["reason"]) == ("not_expected_ready", "kwh_per_charge_limit")
    assert answer["limit_percent"] is None and answer["over_percent"] is None
    assert (answer["limit_kwh"], answer["left_kwh"]) == (5.0, 5.0)
    assert answer["missing_percent"] == pytest.approx(_shortfall(car)["missing"], abs=0.2)


def _ai_car(engine: CJPEngine) -> SimpleNamespace:
    return SimpleNamespace(engine=engine, charger_guest=lambda: False, charger_away=lambda: False)


def test_the_ai_status_reports_the_limit_only_when_one_is_set() -> None:
    assert _kwh_per_charge(_ai_car(_engine(0.0))) is None
    engine = _engine(4.0)
    _count(engine, 11.0, now=NOW + FIVE_MIN)
    assert _kwh_per_charge(_ai_car(engine)) == {"limit_kwh": 4.0, "counted_kwh": 1.0, "left_kwh": 3.0, "reached": False}
    _count(engine, 14.6, now=NOW + 6 * FIVE_MIN)
    assert _kwh_per_charge(_ai_car(engine)) == {"limit_kwh": 4.0, "counted_kwh": 4.6, "left_kwh": 0.0, "reached": True}


async def test_the_ai_tool_tells_no_count_for_a_guest_or_a_car_that_is_not_on_the_charger(hass, freezer, monkeypatch, tmp_path) -> None:
    """The tool runs outside a job: the count of the car that was chosen last is still there while a guest charges."""
    from .test_car_detection import MOCK_OPTIONS, SELECT, _unload
    from .test_guest_charging import CAR_GUEST, _guest_arrives, _select
    from .test_llm_tools import _call

    hass.config.config_dir = str(tmp_path)
    monkeypatch.setitem(MOCK_OPTIONS, "max_kwh_per_charge", 4.0)
    _, cars = await _guest_arrives(hass, freezer)
    withheld = {"limit_kwh": 4.0, "counted_kwh": None, "left_kwh": None, "reached": None}

    async def answers() -> list[dict]:
        for car in cars:
            car.runtime_data.engine.connection_kwh = {**new_connection(0.0), "kwh": 5.0}
        return [car["kwh_per_charge"] for car in (await _call(hass, "cable_juice_planner_status"))["cars"]]

    assert await answers() == [withheld, withheld], "nobody knows which car it is"
    await _select(hass, CAR_GUEST)
    assert cars[1].runtime_data.charger_guest()
    assert await answers() == [withheld, withheld]
    await _select(hass, next(option for option in hass.states.get(SELECT).attributes["options"] if "two" in option))
    assert not cars[1].runtime_data.charger_guest() and not cars[1].runtime_data.charger_away()
    assert await answers() == [withheld, {"limit_kwh": 4.0, "counted_kwh": 5.0, "left_kwh": 0.0, "reached": True}]
    await _unload(hass, cars)


# --- the setting, the texts and the keys -----------------------------------------------------------------------------

def test_the_setting_is_an_option_of_the_ev_specs_page_with_a_default_of_no_limit() -> None:
    assert "max_kwh_per_charge" in const.FLOW_STEPS["ev_specs"]
    assert const.build_config(OPTIONS)["ev_car"].get("max_kwh_per_charge") == 0.0
    assert const.build_config({**OPTIONS, "max_kwh_per_charge": 3.5})["ev_car"]["max_kwh_per_charge"] == 3.5


def _flat(data: dict, prefix: str = "") -> dict:
    flat = {}
    for key, value in data.items():
        if isinstance(value, dict):
            flat.update(_flat(value, f"{prefix}{key}."))
        else:
            flat[f"{prefix}{key}"] = value
    return flat


LANGUAGES = ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"]


def _placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


KWH_TEXT_PLACEHOLDERS = {
    "ui.charge_if_needed.kwh_limit_reached": {"limit", "charged"},
    "ui.notify_departure.reason_kwh_limit": {"limit", "left"},
    "ui.cheap_grid_charge_hours.kwh_limit": {"left", "cut"},
    "ui.cheap_grid_charge_hours.kwh_limit_uncounted": set(),
    "ui.calculate_charging_loss.kwh_limit": set(),
}


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_new_texts_are_in_every_language_with_their_placeholders(language: str) -> None:
    texts = _flat(json.loads((ROOT / "texts" / f"{language}.json").read_text(encoding="utf-8")))
    for key, placeholders in KWH_TEXT_PLACEHOLDERS.items():
        assert _placeholders(texts[key]) == placeholders, (language, key)
        # these texts can reach the dashboard inserted into Jinja literals: no straight quotes (AGENTS.md)
        assert "'" not in texts[key] and '"' not in texts[key], (language, key)


@pytest.mark.parametrize("path", [("strings.json",)] + [("translations", f"{language}.json") for language in LANGUAGES if language != "en"]
                         + [("translations", "en.json")])
def test_the_setting_has_its_label_and_help_in_strings_and_every_translation(path: tuple) -> None:
    data = json.loads((ROOT.joinpath(*path)).read_text(encoding="utf-8"))
    for step in ("config", "options"):
        block = data[step]["step"]["ev_specs"]
        assert block["data"]["max_kwh_per_charge"]
        assert block["data_description"]["max_kwh_per_charge"]

