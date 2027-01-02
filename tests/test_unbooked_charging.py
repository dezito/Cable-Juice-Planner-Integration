"""Charging that no session booked (engine/history/unbooked.py): the energy the charger's kWh meter shows after the newest entry
of the history is booked as an entry of its own, at the time and the price of the hours it was charged in, never inside the next
session at that session's price."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, TZ, snapshot

METER = "sensor.charger_kwh"
LAST_KEY = datetime.datetime.combine(DAY, datetime.time(2, 0))
LAST_END_METER = 100.0
BURST_START = datetime.datetime.combine(DAY, datetime.time(16, 0))
NOW = datetime.datetime.combine(DAY, datetime.time(16, 20))
# hourly buy prices of the day: cheap at night (what the next session would have been booked at), dear in the afternoon
PRICES = {hour: (1.8 if hour < 6 else 3.9 if hour == 12 else 3.0) for hour in range(24)}


def _at(hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(DAY, datetime.time(hour, minute))


def _entry(**changes) -> dict:
    entry = {
        "ended": "03:59", "emoji": "2️⃣", "percentage": 12.0, "kWh": 8.0, "kWh_from_public": 0.0, "kWh_from_grid": 8.0,
        "kWh_from_local_energy": 0.0, "solar_kwh_of_local_energy": 0.0, "powerwall_kwh_of_local_energy": 0.0, "cost": 14.4,
        "public_cost": 0.0, "unit": 1.8, "start_charger_meter": 92.0, "end_charger_meter": LAST_END_METER, "charging_type": ["planned"],
    }
    entry.update(changes)
    return entry


def _engine(monkeypatch, *, burst: tuple | None = (BURST_START, _at(16, 12)), idle: bool | None = True, refund: float = 0.0,
            unread: bool = False, prices: dict | None = None, entries: dict | None = None, watt: float = 11040.0,
            sun: float | None = None, connection: datetime.datetime | None = None) -> CJPEngine:
    """An engine whose history ends with the 02:00 entry (end meter 100.0). The charger gave `watt` inside `burst` (None: no
    charging at all) and the meter is set by each call. The price lists are hourly, from 00:00 of DAY. sun: W of the charging
    that came from the sun (the sell price is 1.0). connection: when the connection began (the economy's window)."""
    engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund}), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(NOW, **PLUGGED_IN), engine.startup, {}).error is None
    engine.charging_history_db = dict(entries) if entries is not None else {LAST_KEY: _entry()}
    if connection is not None:
        engine.economy_db = {"windows": [{"start": connection.replace(tzinfo=TZ).timestamp(), "end": None}]}

    def power_values(from_time_stamp=None, to_time_stamp=None, period=None) -> dict:
        wattage = 0.0
        if burst is not None:
            overlap = (min(to_time_stamp, burst[1]) - max(from_time_stamp, burst[0])).total_seconds()
            span = (to_time_stamp - from_time_stamp).total_seconds()
            wattage = watt * max(overlap, 0.0) / span if span > 0 else 0.0
        return {"ev_used_consumption": wattage, "solar_production": 0.0}

    price_lists = {_at(hour): price for hour, price in (PRICES if prices is None else prices).items()}
    sun_w = sun or 0.0
    monkeypatch.setattr(engine, "power_values", power_values)
    monkeypatch.setattr(engine, "local_energy_available", lambda *args, **kwargs: (sun_w, sun_w, sun_w, 0.0))
    monkeypatch.setattr(engine, "_interval_is_read", lambda start, end: not unread, raising=False)
    monkeypatch.setattr(engine, "get_grid_prices", lambda update_prices=False: dict(price_lists))
    monkeypatch.setattr(engine, "get_sell_prices", lambda update_prices=False: {_at(hour): 1.0 for hour in range(24)})
    monkeypatch.setattr(engine, "is_solar_configured", lambda: sun is not None)
    monkeypatch.setattr(engine, "_charger_power_idle", lambda: idle)
    return engine


POWER = "sensor.charger_power"


def _rows(*points: tuple[datetime.datetime, float]) -> list[tuple[float, str]]:
    """The readings of the charger's power sensor (watt): a row where the value changes."""
    return sorted((moment.replace(tzinfo=TZ).timestamp(), str(watt)) for moment, watt in points)


def _book(engine: CJPEngine, meter: float, *, now: datetime.datetime = NOW, force: bool = False, at_start: bool = False,
          power_rows: list | None = None, **kwargs):
    snap = snapshot(now, **{**PLUGGED_IN, **kwargs})
    snap.states[METER] = str(meter)
    if power_rows is not None:
        snap.buffers = {POWER: power_rows}
    result = engine.run_job(snap, engine.book_unbooked_charging, force, at_start)
    assert result.error is None, result.error
    return result.value


def _new_entries(engine: CJPEngine) -> list[tuple[datetime.datetime, dict]]:
    return sorted((key, value) for key, value in engine.charging_history_db.items() if key != LAST_KEY)


def test_a_burst_with_no_session_is_booked_at_its_own_time_and_price(monkeypatch) -> None:
    """12 minutes at 11.04 kW from 16:00 (2.2 kWh), booked when the power is idle: at the 16:00 price (3.0), not at the 1.8 of
    the night session that would have taken it into its own meter delta."""
    engine = _engine(monkeypatch)
    assert _book(engine, LAST_END_METER + 2.208) is True
    [(key, entry)] = _new_entries(engine)
    assert key == BURST_START
    assert entry["kWh"] == pytest.approx(2.208) and entry["unit"] == pytest.approx(3.0) and entry["cost"] == pytest.approx(6.624, abs=0.01)
    assert (entry["start_charger_meter"], entry["end_charger_meter"]) == (LAST_END_METER, LAST_END_METER + 2.208)
    assert entry["charging_type"] == ["no_rule"] and entry["booked_late"] is True and "⚠️" in entry["emoji"]
    assert entry["kWh_from_grid"] == pytest.approx(2.208) and entry["kWh_from_local_energy"] == 0.0
    # the entry before it is not touched
    # the older entry is not touched: it has no unpriced marker, and the merge writes the marker only where a part carries it
    assert engine.charging_history_db[LAST_KEY] == _entry()


def test_the_meter_chain_stays_unbroken_so_the_kwh_add_up_to_the_meter(monkeypatch) -> None:
    engine = _engine(monkeypatch)
    _book(engine, LAST_END_METER + 2.208)
    entries = [engine.charging_history_db[key] for key in sorted(engine.charging_history_db)]
    for before, after in zip(entries, entries[1:]):
        assert after["start_charger_meter"] == before["end_charger_meter"]
    assert sum(entry["kWh"] for entry in entries[1:]) == pytest.approx(entries[-1]["end_charger_meter"] - entries[0]["end_charger_meter"])
    # booked once: the meter has not moved, so the next cron adds nothing
    assert _book(engine, LAST_END_METER + 2.208, now=NOW + datetime.timedelta(minutes=5)) is False
    assert len(engine.charging_history_db) == 2


def test_nothing_is_booked_while_the_power_still_shows_charging(monkeypatch) -> None:
    """The meter is behind the power: wait until the power has been idle, or the entry would be short."""
    engine = _engine(monkeypatch, idle=False)
    assert _book(engine, LAST_END_METER + 1.0) is False
    assert not _new_entries(engine)
    assert _book(engine, LAST_END_METER + 2.208, force=True) is True  # at the start of a session and at the unplug


def test_nothing_is_booked_while_a_session_is_open(monkeypatch) -> None:
    engine = _engine(monkeypatch)
    engine.current_charging_session["start"] = _at(16, 15)
    assert _book(engine, LAST_END_METER + 2.208) is False
    assert not _new_entries(engine)


@pytest.mark.parametrize("meter", [LAST_END_METER + 0.1, LAST_END_METER, LAST_END_METER - 5.0], ids=["a rounding", "no change", "meter went back"])
def test_a_meter_that_did_not_rise_or_went_back_books_nothing(monkeypatch, meter: float) -> None:
    engine = _engine(monkeypatch)
    assert _book(engine, meter) is False
    assert not _new_entries(engine)


def test_without_a_meter_or_a_history_nothing_is_booked(monkeypatch) -> None:
    engine = _engine(monkeypatch, entries={})
    assert _book(engine, 150.0) is False
    engine = _engine(monkeypatch)
    snap = snapshot(NOW, **PLUGGED_IN)
    snap.states[METER] = "unavailable"
    assert engine.run_job(snap, engine.book_unbooked_charging, False).value is False
    assert not _new_entries(engine)


def test_the_tail_a_slow_meter_shows_later_costs_what_the_last_entry_cost(monkeypatch) -> None:
    """The power shows nothing after the last entry ended at 03:59, but the meter rose 1.2 kWh: the meter was behind when it
    ended, so the energy was charged in the hour of that entry and costs its price (1.8), not the price of what comes next."""
    engine = _engine(monkeypatch, burst=None)
    assert _book(engine, LAST_END_METER + 1.2, now=_at(4, 10)) is True
    [(key, entry)] = _new_entries(engine)
    assert key == _at(3, 59) and entry["unit"] == pytest.approx(1.8) and entry["cost"] == pytest.approx(2.16)
    assert entry["charging_type"] == ["planned"] and entry["booked_late"] is True


@pytest.mark.parametrize(("meter_rise", "now"), [(1.2, _at(6, 0)), (4.0, _at(4, 10))], ids=["too long after", "too many kWh"])
def test_a_rise_that_is_not_the_tail_and_has_no_charging_in_the_power_is_left_alone(monkeypatch, meter_rise: float, now) -> None:
    """Not booked on a guess: it stays where it was (carried into the next session), and is not looked at again until the meter moves."""
    engine = _engine(monkeypatch, burst=None)
    assert _book(engine, LAST_END_METER + meter_rise, now=now) is False
    assert not _new_entries(engine)
    calls = []
    original = engine._interval_totals
    monkeypatch.setattr(engine, "_interval_totals", lambda *args, **kwargs: calls.append(1) or original(*args, **kwargs))
    assert _book(engine, LAST_END_METER + meter_rise, now=now + datetime.timedelta(minutes=5)) is False
    assert calls == []
    assert _book(engine, LAST_END_METER + meter_rise + 0.5, now=now + datetime.timedelta(minutes=10)) is False
    assert calls == [1]


def test_a_meter_the_power_does_not_explain_is_not_booked(monkeypatch) -> None:
    """15 kWh on the meter where the power shows 2.2 kWh: part of it is not in the window, so nothing is booked on a guess."""
    engine = _engine(monkeypatch)
    assert _book(engine, LAST_END_METER + 15.0) is False
    assert not _new_entries(engine)


def test_when_the_power_cannot_be_read_the_highest_price_of_the_window_is_used(monkeypatch) -> None:
    """Never the price of another hour: the highest buy price of 03:59-16:20 is 3.9 (12:00), less the refund of 0.5."""
    engine = _engine(monkeypatch, unread=True, refund=0.5)
    assert _book(engine, LAST_END_METER + 2.0) is True
    [(key, entry)] = _new_entries(engine)
    assert key == NOW - datetime.timedelta(seconds=1)  # when it was charged is not known and no connection is: when it is booked
    assert entry["unit"] == pytest.approx(3.4) and entry["cost"] == pytest.approx(6.8)
    assert entry["charging_type"] == ["no_rule"]
    # with a connection that began before the last entry ended, it is keyed at the end of the last entry, inside the connection
    engine = _engine(monkeypatch, unread=True, connection=_at(2, 30))
    assert _book(engine, LAST_END_METER + 2.0) is True
    assert _new_entries(engine)[0][0] == _at(3, 59)


def test_with_no_price_at_all_nothing_is_booked(monkeypatch) -> None:
    engine = _engine(monkeypatch, unread=True, prices={})
    monkeypatch.setattr(engine, "_buy_price_of_hour", lambda prices, hour: None)
    assert _book(engine, LAST_END_METER + 2.0) is False
    assert not _new_entries(engine)


def test_without_a_reading_of_the_power_the_meter_is_given_time_to_catch_up(monkeypatch) -> None:
    engine = _engine(monkeypatch, idle=None, burst=None)
    assert _book(engine, LAST_END_METER + 1.2, now=_at(4, 10)) is False  # 11 minutes after the last entry
    assert _book(engine, LAST_END_METER + 1.2, now=_at(4, 20)) is True  # 21 minutes: the tail


def test_what_a_charger_test_charged_is_never_booked_but_what_comes_after_it_is(monkeypatch) -> None:
    """The test charges outside every session and says so in its result: it is not a charge without a rule, also not when the
    hour after it has gone. Charging after it is booked from where the test left the meter."""
    engine = _engine(monkeypatch, burst=(_at(17, 0), _at(17, 12)))
    engine._charger_test_released_at = NOW - datetime.timedelta(minutes=30)
    assert _book(engine, LAST_END_METER + 2.0) is False  # the test's 2.0 kWh
    later = _at(17, 25)  # the test was released 95 minutes ago
    assert _book(engine, LAST_END_METER + 2.0, now=later) is False  # nothing since: still not booked
    assert _book(engine, LAST_END_METER + 2.0 + 2.208, now=later) is True
    [(key, entry)] = _new_entries(engine)
    assert key == _at(17, 0) and entry["kWh"] == pytest.approx(2.208) and entry["start_charger_meter"] == pytest.approx(LAST_END_METER + 2.0)
    assert entry["unit"] == pytest.approx(3.0)


def test_a_hold_that_is_still_on_books_nothing_and_remembers_the_meter(monkeypatch) -> None:
    engine = _engine(monkeypatch)
    monkeypatch.setattr(engine, "charger_hold_active", lambda: True)
    assert _book(engine, LAST_END_METER + 2.208) is False
    assert engine._unbooked_floor[0] == pytest.approx(LAST_END_METER + 2.208)


def test_the_hourly_recalculation_leaves_the_price_of_a_late_booking_alone(monkeypatch) -> None:
    """At minute 59 the recalculation prices the entries of the current hour at the price of the hour, from the meter: for a
    burst booked by its own intervals that would undo it."""
    engine = _engine(monkeypatch)
    _book(engine, LAST_END_METER + 2.208)
    before = dict(engine.charging_history_db[BURST_START])
    late = _at(16, 59)
    snap = snapshot(late, **PLUGGED_IN)
    snap.states[METER] = str(LAST_END_METER + 2.208)
    assert engine.run_job(snap, engine.charging_history_recalc_price).value is False
    assert engine.charging_history_db[BURST_START] == before


def test_a_session_that_starts_takes_over_from_the_booked_entry(monkeypatch) -> None:
    """The burst is booked first, so the planned session that starts at 16:30 counts only its own kWh, from the end meter
    of the burst (not from the night entry's)."""
    engine = _engine(monkeypatch, idle=False)  # still charging in the power: only force books it
    start = _at(16, 30)
    snap = snapshot(start, **PLUGGED_IN)
    snap.states[METER] = str(LAST_END_METER + 2.208)
    data = {"Price": 3.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0}
    result = engine.run_job(snap, engine.charging_history, data, "planned")
    assert result.error is None, result.error
    session = engine.current_charging_session
    assert session["start_charger_meter"] == pytest.approx(LAST_END_METER + 2.208)
    entries = _new_entries(engine)
    key, entry = entries[0]
    assert key == BURST_START and entry["end_charger_meter"] == pytest.approx(LAST_END_METER + 2.208)
    # the booking rebuilt the database: the new session is in the one that is kept, not in the old one
    assert [value["ended"] for _, value in entries] == [entry["ended"], ">"]
    assert entries[1][1]["start_charger_meter"] == pytest.approx(LAST_END_METER + 2.208)


def test_the_cron_and_the_unplug_book_it(monkeypatch) -> None:
    engine = _engine(monkeypatch)
    snap = snapshot(NOW, settings={"typical_daily_distance": 0.0}, **PLUGGED_IN)
    snap.states[METER] = str(LAST_END_METER + 2.208)
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    assert len(_new_entries(engine)) == 1

    engine = _engine(monkeypatch, idle=False)
    snap = snapshot(NOW, status="disconnected")
    snap.states[METER] = str(LAST_END_METER + 2.208)
    assert engine.run_job(snap, engine.charger_status_changed, "disconnected", "awaiting_start").error is None
    assert len(_new_entries(engine)) == 1  # at the unplug whatever the power says


def test_an_entry_that_starts_and_ends_in_a_minute_with_seconds_in_its_key_is_not_booked_after_again(monkeypatch) -> None:
    """A public charge is keyed with seconds and ends in the minute it started: the new entry must come after it, or the next
    cron would find the same kWh above the newest entry again and book them again."""
    key = _at(14, 23).replace(second=45)
    public = _entry(ended="14:23", kWh_from_public=2.0, charging_type="public_charging", cost=40.0, unit=20.0, public_cost=40.0)
    engine = _engine(monkeypatch, entries={key: public}, unread=True)
    assert _book(engine, LAST_END_METER + 2.0, now=_at(16, 30)) is True
    [(new_key, entry)] = [(k, v) for k, v in engine.charging_history_db.items() if k != key]
    assert new_key > key and entry["charging_type"] == ["no_rule"] and entry["start_charger_meter"] == LAST_END_METER
    for minute in (35, 40, 45):
        assert _book(engine, LAST_END_METER + 2.0, now=_at(16, minute)) is False
    assert len(engine.charging_history_db) == 2
    assert sum(value["kWh"] for value in engine.charging_history_db.values()) == pytest.approx(8.0 + 2.0)


@pytest.mark.parametrize("fallback", [False, True], ids=["by the power", "highest price"])
def test_the_entry_is_inside_the_connection_it_belongs_to_for_the_economy(monkeypatch, fallback: bool) -> None:
    """A burst from 15:58 (the plug-in) is in the price interval that starts at 15:00, but the economy counts an entry by its
    time inside the connection: it is keyed in the connection, so the dear price is in the comparison."""
    burst = (_at(15, 58), _at(16, 10))
    connection = _at(15, 58)
    engine = _engine(monkeypatch, burst=burst, connection=connection, unread=fallback)
    assert _book(engine, LAST_END_METER + 2.208) is True
    [(key, entry)] = _new_entries(engine)
    assert key == connection
    window = {"start": connection.replace(tzinfo=TZ).timestamp(), "end": _at(21, 0).replace(tzinfo=TZ).timestamp()}
    result = engine.run_job(snapshot(NOW, **PLUGGED_IN), engine._economy_sessions)
    inside = engine._economy_window_sessions(window, result.value)
    assert [session["kwh"] for session in inside] == [pytest.approx(2.208)]
    assert inside[0]["cost"] == pytest.approx(entry["cost"])


def test_every_hour_of_a_window_over_midnight_is_priced_by_its_own_price(monkeypatch) -> None:
    """The price list starts at 00:00 today. A burst from 23:45 yesterday, booked at 00:10: the hour 23 costs what the price history
    says for 23:00 (5.0), not the price of the hour the window began in (22:00: 1.0)."""
    yesterday = DAY - datetime.timedelta(days=1)
    key = datetime.datetime.combine(yesterday, datetime.time(22, 0))
    entry = _entry(ended="22:59")
    burst = (datetime.datetime.combine(yesterday, datetime.time(23, 45)), datetime.datetime.combine(yesterday, datetime.time(23, 55)))
    engine = _engine(monkeypatch, entries={key: entry}, burst=burst)
    weekday = yesterday.weekday()
    engine.kwh_avg_prices_db = {"history": {22: {weekday: [1.0]}, 23: {weekday: [5.0]}}, "history_sell": {}, "min": [], "mean": [], "max": []}
    assert _book(engine, LAST_END_METER + 1.84, now=datetime.datetime.combine(DAY, datetime.time(0, 10))) is True
    [(new_key, new_entry)] = [(k, v) for k, v in engine.charging_history_db.items() if k != key]
    assert new_entry["unit"] == pytest.approx(5.0) and new_entry["cost"] == pytest.approx(1.84 * 5.0, abs=0.01)


def test_the_highest_price_of_a_window_over_midnight_also_looks_at_the_hours_the_list_does_not_have(monkeypatch) -> None:
    yesterday = DAY - datetime.timedelta(days=1)
    key = datetime.datetime.combine(yesterday, datetime.time(22, 0))
    engine = _engine(monkeypatch, entries={key: _entry(ended="22:59")}, unread=True)
    weekday = yesterday.weekday()
    engine.kwh_avg_prices_db = {"history": {23: {weekday: [6.5]}}, "history_sell": {}, "min": [], "mean": [], "max": []}
    assert _book(engine, LAST_END_METER + 2.0, now=datetime.datetime.combine(DAY, datetime.time(0, 10))) is True
    [(_, entry)] = [(k, v) for k, v in engine.charging_history_db.items() if k != key]
    assert entry["unit"] == pytest.approx(6.5)  # the evening hour of yesterday, higher than anything the list of today holds


def test_the_standby_of_the_charger_is_no_charging(monkeypatch) -> None:
    """150 W is under the 230 W of the idle check: the power shows no charging, so the rise is the tail of the last entry."""
    engine = _engine(monkeypatch, watt=150.0, burst=(_at(4, 0), _at(4, 8)))
    assert _book(engine, LAST_END_METER + 0.5, now=_at(4, 10)) is True
    [(key, entry)] = _new_entries(engine)
    assert key == _at(3, 59) and entry["unit"] == pytest.approx(1.8) and entry["charging_type"] == ["planned"]


def test_charging_that_goes_on_from_the_last_entry_is_what_that_entry_was_not_charging_without_a_rule(monkeypatch) -> None:
    """The planned hour ended at 15:59 but the charger stopped a minute later: the kWh in between are planned charging at the
    price of their intervals, not a row with ⚠️."""
    entries = {_at(15, 0): _entry(ended="15:59", emoji="1️⃣")}
    engine = _engine(monkeypatch, entries=entries, burst=(_at(15, 59), _at(16, 1)))
    rows = _rows((_at(14, 0), 0.0), (_at(15, 59), 11040.0), (_at(16, 1), 0.0))  # what the charger's power sensor said
    assert _book(engine, LAST_END_METER + 0.368, power_rows=rows) is True
    [(key, entry)] = [(k, v) for k, v in engine.charging_history_db.items() if k != _at(15, 0)]
    assert entry["charging_type"] == ["planned"] and "⚠️" not in entry["emoji"] and "1️⃣" in entry["emoji"]
    # 1 minute at 3.0 (the hour 15) and 1 minute at 3.0 (16): the price of the intervals, and the time of its start
    assert entry["unit"] == pytest.approx(3.0) and key == _at(15, 59)


def test_a_burst_later_in_the_same_hour_is_charging_without_a_rule_not_a_continuation(monkeypatch) -> None:
    entries = {_at(15, 0): _entry(ended="15:30", emoji="1️⃣")}
    engine = _engine(monkeypatch, entries=entries, burst=(_at(15, 50), _at(16, 2)))
    rows = _rows((_at(14, 0), 0.0), (_at(15, 50), 11040.0), (_at(16, 2), 0.0))
    assert _book(engine, LAST_END_METER + 2.2, power_rows=rows) is True
    [(key, entry)] = [(k, v) for k, v in engine.charging_history_db.items() if k != _at(15, 0)]
    assert entry["charging_type"] == ["no_rule"] and "⚠️" in entry["emoji"]


def test_the_first_moment_of_charging_is_read_from_the_power_rows(monkeypatch) -> None:
    """The keys of the readings are times (not timestamps): a burst from 15:58:30 is found to within the sampling of the hour."""
    engine = _engine(monkeypatch)
    snap = snapshot(NOW, **PLUGGED_IN)
    snap.buffers = {POWER: _rows((_at(14, 0), 0.0), (_at(15, 58).replace(second=30), 11040.0), (_at(16, 10), 0.0))}
    moment = engine.run_job(snap, engine._first_charging_moment, _at(15, 0), _at(16, 20)).value
    assert _at(15, 58).replace(second=30) <= moment <= _at(15, 59).replace(second=10)
    # a standby (150 W) is no charging, and no rows can not tell
    snap.buffers = {POWER: _rows((_at(14, 0), 0.0), (_at(15, 0), 150.0))}
    assert engine.run_job(snap, engine._first_charging_moment, _at(15, 0), _at(16, 0)).value is None
    snap.buffers = {}
    assert engine.run_job(snap, engine._first_charging_moment, _at(15, 0), _at(16, 0)).value is None


def test_a_session_that_starts_right_after_the_last_entry_takes_the_seconds_between_them_itself(monkeypatch) -> None:
    """The next planned hour: 15:59 -> 16:00, 0.4 kWh in between at 22 kW. Not an entry of its own every hour of a night: it
    stays in the session, as before (a meter that is behind between two planned hours is not corrected)."""
    entries = {_at(15, 0): _entry(ended="15:59")}
    engine = _engine(monkeypatch, entries=entries, burst=(_at(15, 59), _at(16, 1)))
    assert _book(engine, LAST_END_METER + 0.4, now=_at(16, 0), force=True, at_start=True) is False
    assert len(engine.charging_history_db) == 1
    # at the unplug the same seconds are booked: no session follows to take them
    assert _book(engine, LAST_END_METER + 0.4, now=_at(16, 1), force=True) is True


def test_what_a_charger_test_left_is_not_counted_into_the_next_session_either(monkeypatch) -> None:
    engine = _engine(monkeypatch)
    engine._charger_test_released_at = NOW - datetime.timedelta(minutes=30)
    assert _book(engine, LAST_END_METER + 2.0) is False  # the test's 2.0 kWh: the floor
    start = _at(17, 30)
    snap = snapshot(start, **PLUGGED_IN)
    snap.states[METER] = str(LAST_END_METER + 2.0)
    data = {"Price": 3.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0}
    assert engine.run_job(snap, engine.charging_history, data, "planned").error is None
    assert engine.current_charging_session["start_charger_meter"] == pytest.approx(LAST_END_METER + 2.0)
    assert engine._unbooked_floor is None  # used once


def test_the_floor_of_a_test_is_dropped_when_the_meter_goes_back(monkeypatch) -> None:
    engine = _engine(monkeypatch)
    engine._charger_test_released_at = NOW - datetime.timedelta(minutes=30)
    _book(engine, LAST_END_METER + 2.0)
    assert engine._unbooked_floor is not None
    engine._charger_test_released_at = NOW - datetime.timedelta(minutes=300)
    assert _book(engine, LAST_END_METER - 50.0, now=_at(21, 0)) is False  # a meter per session, started again
    assert engine._unbooked_floor is None


def test_the_sun_part_of_a_burst_is_priced_at_the_sell_price_and_counted_as_local_energy(monkeypatch) -> None:
    """Half of 11.04 kW from the sun: half the kWh at the buy price 3.0 and half at the sell price 1.0 -> 2.0, with the kWh from the
    sun in the entry."""
    engine = _engine(monkeypatch, sun=5520.0, burst=(_at(16, 0), _at(16, 20)))  # 20 minutes at 11.04 kW: 3.68 kWh
    assert _book(engine, LAST_END_METER + 3.68) is True
    [(_, entry)] = _new_entries(engine)
    assert entry["unit"] == pytest.approx(2.0, abs=0.01)
    assert entry["kWh_from_local_energy"] == pytest.approx(1.84, abs=0.02) and entry["solar_kwh_of_local_energy"] == pytest.approx(1.84, abs=0.02)
    assert entry["kWh_from_grid"] == pytest.approx(1.84, abs=0.02)


def test_a_negative_price_is_booked_as_it_is(monkeypatch) -> None:
    engine = _engine(monkeypatch, prices={hour: -0.5 for hour in range(24)})
    assert _book(engine, LAST_END_METER + 2.208) is True
    [(_, entry)] = _new_entries(engine)
    assert entry["unit"] == pytest.approx(-0.5) and entry["cost"] < 0


def test_no_tail_after_a_public_charge_or_an_entry_booked_at_zero(monkeypatch) -> None:
    for changes in ({"charging_type": "public_charging", "kWh_from_public": 8.0}, {"unit": 0.0, "cost": 0.0}):
        engine = _engine(monkeypatch, burst=None, entries={LAST_KEY: _entry(**changes)})
        assert _book(engine, LAST_END_METER + 1.2, now=_at(4, 10)) is False
        assert not _new_entries(engine)


def test_the_booked_burst_is_a_session_of_the_connection_for_the_economy(monkeypatch) -> None:
    """The economy counts the entries inside a connection by their time: the burst is at 16:00, inside the connection that began
    at 15:58, with the cost it really had."""
    engine = _engine(monkeypatch)
    _book(engine, LAST_END_METER + 2.208)
    result = engine.run_job(snapshot(NOW, **PLUGGED_IN), engine._economy_sessions)
    assert result.error is None, result.error
    sessions = result.value
    burst = next(session for session in sessions if session["kwh"] == pytest.approx(2.208))
    assert burst["cost"] == pytest.approx(6.624, abs=0.01) and burst["cost_valid"] is True and burst["public"] is False
