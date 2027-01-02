"""The charge going on (engine/history/this_charge.py): when a charge starts and ends, that its numbers are those of the charging
history, and what is shown when a price, the meter or the charge itself is not known."""
from __future__ import annotations

import datetime
import json
import re
import textwrap
from pathlib import Path

import pytest

from homeassistant.helpers.template import Template

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.history.this_charge import BREAKS_KEPT, newest_charge, split_at

from .engine_helpers import DAY, OPTIONS, TEXTS, TZ, snapshot

METER = "sensor.charger_kwh"
STATUS = "sensor.charger_status"
DATA = {"Price": 1.5, "Cost": 9.9, "kWh": 11.0, "battery_level": 14.0}  # what the plan booked for the hour: never what was charged
CHARGES = {"status": "charging", "port": "on"}


def _at(hour: int, minute: int = 0, day: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(DAY, datetime.time(hour, minute)) + datetime.timedelta(days=day)


def _ts(moment: datetime.datetime) -> float:
    return moment.replace(tzinfo=TZ).timestamp()


def _entry(ended: str, kwh: float, unit: float, meter: float, **changes) -> dict:
    return {
        "ended": ended, "emoji": "2️⃣", "percentage": round(kwh, 1), "kWh": kwh, "kWh_from_public": 0.0, "kWh_from_grid": kwh, "kWh_from_local_energy": 0.0,
        "solar_kwh_of_local_energy": 0.0, "powerwall_kwh_of_local_energy": 0.0, "cost": round(kwh * unit, 3), "public_cost": 0.0, "unit": unit,
        "start_charger_meter": meter, "end_charger_meter": meter + kwh, "charging_type": ["planned"], **changes,
    }


class House:
    """A car on its charger: the clock, the meter and the charger's status are set by each call."""

    def __init__(self, monkeypatch, entries: dict | None = None, *, sun: float = 0.0, price: float | None = 2.0, databases: dict | None = None, restart: tuple | None = None) -> None:
        self.monkeypatch, self.sun, self.price = monkeypatch, sun, price
        self.engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
        self._patch()
        # (at the start of the day before: nothing of it is in the tested charge)
        self.started = self.engine.run_job(self.snap(*(restart or (_at(0, 1, day=-1), 100.0, "disconnected", "off"))), self.engine.startup, databases or {})
        assert self.started.error is None, self.started.error
        if databases is None:
            self.engine.charging_history_db = dict(entries or {})
            self.engine.charge_breaks = None

    def _patch(self) -> None:
        patch = self.monkeypatch.setattr
        patch(self.engine, "calc_kwh_price", lambda *args, **kwargs: self.price)
        patch(self.engine, "calc_local_energy_kwh", lambda period, kwh, solar_period_current_hour=False: (round(kwh * self.sun, 3), round(kwh * self.sun, 3), 0.0))
        patch(self.engine, "is_solar_configured", lambda: self.sun > 0.0)
        patch(self.engine, "book_unbooked_charging", lambda *args, **kwargs: False)
        patch(self.engine, "_highest_buy_price", lambda start, now: None)

    def snap(self, now, meter, status="charging", port="on", **kwargs):
        snap = snapshot(now, status=status, port=port, **kwargs)
        snap.states[METER] = str(meter)
        snap.units[METER] = "kWh"
        return snap

    def job(self, func, now, meter, *args, status="charging", port="on", change=None, **kwargs):
        states = kwargs.pop("states", {})
        snap = self.snap(now, meter, status, port, **kwargs)
        snap.states.update(states)
        for name, value in (change or {}).items():
            setattr(snap, name, value)
        result = self.engine.run_job(snap, func, *args)
        assert result.error is None, result.error
        return result

    def charge(self, start, end, meter, kwh, kind="planned", **data) -> None:
        """A whole session: started, and ended after kwh."""
        self.job(self.engine.charging_history, start, meter, {**DATA, **data}, kind)
        self.job(self.engine.stop_current_charging_session, end, meter + kwh)

    def look(self, now, meter, **kwargs) -> tuple:
        result = self.job(self.engine.publish_this_charge, now, meter, **kwargs)
        return result.states["this_charge"], result.attributes["this_charge"]

    def unplug(self, now, meter) -> None:
        self.job(self.engine.track_charger_plugged, now, meter, "disconnected", status="disconnected", port="off")

    def plug_in(self, now, meter) -> None:
        self.job(self.engine.track_charger_plugged, now, meter, "awaiting_start", status="awaiting_start")


def test_no_charge_yet_is_unknown(monkeypatch) -> None:
    kwh, attributes = House(monkeypatch).look(_at(12), 100.0, status="awaiting_start")
    assert kwh is None
    assert all(attributes[key] is None for key in ("status", "start", "end", "cost", "price_per_kwh", "kwh_without_price", "battery_added"))


def test_a_charge_going_on_counts_the_meter_and_not_the_plan(monkeypatch) -> None:
    """The open entry of a planned hour holds the kWh that were planned (11.0 and 9.9 kr) until it ends."""
    house = House(monkeypatch, sun=0.25)
    house.plug_in(_at(0, 30), 100.0)
    house.job(house.engine.charging_history, _at(1), 100.0, dict(DATA), "planned")
    assert house.engine.charging_history_db[_at(1)]["kWh"] == 11.0
    kwh, attributes = house.look(_at(1, 30), 104.0)
    assert kwh == 4.0
    assert attributes["status"] == "charging" and attributes["start"] == _at(1).replace(tzinfo=TZ).isoformat() and attributes["end"] is None
    assert (attributes["cost"], attributes["price_per_kwh"], attributes["kwh_without_price"]) == (8.0, 2.0, 0.0)
    assert (attributes["solar_kwh"], attributes["solar_percentage"]) == (1.0, 25.0)
    assert attributes["battery_added"] > 0.0 and attributes["guest"] is False and attributes["incomplete"] is False


def test_the_numbers_are_those_of_the_history_when_the_charge_ends(monkeypatch) -> None:
    """Three entries over midnight with a pause between them, at different prices."""
    house = House(monkeypatch, sun=0.5)
    house.plug_in(_at(21, day=-1), 100.0)
    for start, end, meter, kwh, price in (
        (_at(23, day=-1), _at(23, 59, day=-1), 100.0, 7.3, 1.111), (_at(0), _at(0, 59), 107.3, 10.9, 0.777), (_at(4), _at(4, 41), 118.2, 5.2, 0.333),
    ):
        house.price = price
        house.charge(start, end, meter, kwh)
    before = house.look(_at(4, 50), 123.4, status="completed")
    house.unplug(_at(7), 123.4)
    kwh, attributes = house.look(_at(7, 5), 123.4, status="disconnected", port="off")
    entries = list(house.engine.charging_history_db.values())
    assert len(entries) == 3
    assert before[0] == kwh == pytest.approx(sum(entry["kWh"] for entry in entries)) == 23.4
    assert attributes["cost"] == pytest.approx(sum(entry["cost"] for entry in entries), abs=0.0051)  # shown with two decimals
    assert attributes["price_per_kwh"] == pytest.approx(attributes["cost"] / 23.4, abs=0.001)
    assert attributes["solar_kwh"] == pytest.approx(sum(entry["solar_kwh_of_local_energy"] for entry in entries), abs=0.01)
    assert attributes["battery_added"] == pytest.approx(sum(entry["percentage"] for entry in entries))
    assert attributes["status"] == "finished" and attributes["expected_end"] is None
    assert attributes["start"] == _at(23, day=-1).replace(tzinfo=TZ).isoformat() and attributes["end"] == _at(4, 41).replace(tzinfo=TZ).isoformat()


def test_an_unplug_ends_the_charge_and_the_next_one_starts_from_zero(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(8), 100.0)
    house.charge(_at(9), _at(9, 30), 100.0, 5.0)
    house.unplug(_at(10), 105.0)
    house.plug_in(_at(11), 105.0)
    kwh, attributes = house.look(_at(11, 1), 105.0, status="awaiting_start")
    assert (kwh, attributes["status"]) == (5.0, "finished"), "plugged in, and nothing charged yet: still the last charge"
    house.job(house.engine.charging_history, _at(12), 105.0, dict(DATA), "planned")
    assert house.look(_at(12, 1), 105.1)[0] == 5.0, "0.1 kWh is no charge yet: the history removes it too"
    kwh, attributes = house.look(_at(12, 20), 107.0)
    assert (kwh, attributes["status"]) == (2.0, "charging") and attributes["start"] == _at(12).replace(tzinfo=TZ).isoformat()


def test_a_plug_in_and_out_without_a_charge_keeps_the_last_charge(monkeypatch) -> None:
    house = House(monkeypatch)
    for hour in (6, 9):  # two charges less than CHARGE_GAP_HOURS apart, with an unplug between them
        house.plug_in(_at(hour), 94.0 + hour)
        house.charge(_at(hour, 5), _at(hour, 30), 94.0 + hour, 3.0)
        house.unplug(_at(hour, 40), 97.0 + hour)
    for minute in range(0, 40, 10):
        house.plug_in(_at(12, minute), 106.0)
        house.unplug(_at(12, minute + 5), 106.0)
    kwh, attributes = house.look(_at(13), 106.0, status="disconnected", port="off")
    assert (kwh, attributes["status"]) == (3.0, "finished") and attributes["start"] == _at(9, 5).replace(tzinfo=TZ).isoformat()
    assert len(house.engine.charge_breaks) <= BREAKS_KEPT


@pytest.mark.parametrize(("pause", "expected"), [(11, 8.0), (13, 3.0)], ids=["a pause", "a new charge"])
def test_a_second_charge_with_the_cable_still_in(monkeypatch, pause: int, expected: float) -> None:
    """A pause goes on for less than 12 hours; what is charged after a longer one is a charge of its own."""
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(1), _at(1, 30), 100.0, 5.0)
    again = _at(1, 30) + datetime.timedelta(hours=pause)
    assert house.look(again - datetime.timedelta(minutes=1), 105.0, status="awaiting_start")[1]["status"] == ("waiting" if pause < 12 else "finished")
    house.charge(again, again + datetime.timedelta(minutes=20), 105.0, 3.0)
    assert house.look(again + datetime.timedelta(minutes=21), 108.0, status="awaiting_start")[0] == expected


def test_two_charges_in_one_clock_hour_are_told_apart_by_the_meter(monkeypatch) -> None:
    """The hourly recalculation makes one entry of the hour's sessions, also across an unplug: 5 kWh before it and 2 kWh after."""
    entry = _entry("12:58", 7.0, 2.0, 100.0)
    house = House(monkeypatch, {_at(12): entry})
    house.engine.charge_breaks = [[_ts(_at(12, 20)), 105.0]]
    house.engine.charger_plugged = True
    kwh, attributes = house.look(_at(13), 107.0, status="awaiting_start")
    assert kwh == 2.0 and attributes["cost"] == 4.0 and attributes["start"] == _at(12, 20).replace(tzinfo=TZ).isoformat()


def test_kwh_without_a_price_are_told_and_never_free(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(1), _at(1, 59), 100.0, 4.0)
    house.price = None  # and no price in the history either
    house.charge(_at(2), _at(2, 59), 104.0, 6.0)
    kwh, attributes = house.look(_at(3), 110.0, status="awaiting_start")
    assert (kwh, attributes["cost"], attributes["price_per_kwh"], attributes["kwh_without_price"]) == (10.0, 8.0, 2.0, 6.0)


def test_a_charge_with_no_price_at_all_has_no_cost(monkeypatch) -> None:
    house = House(monkeypatch, price=None)
    house.plug_in(_at(0), 100.0)
    house.job(house.engine.charging_history, _at(1), 100.0, dict(DATA), "planned")
    kwh, attributes = house.look(_at(1, 30), 104.0)
    assert (kwh, attributes["cost"], attributes["price_per_kwh"], attributes["kwh_without_price"]) == (4.0, None, None, 4.0)


def test_power_that_costs_nothing_is_not_unknown(monkeypatch) -> None:
    house = House(monkeypatch, price=0.0)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(1), _at(1, 59), 100.0, 4.0)
    attributes = house.look(_at(2), 104.0, status="awaiting_start")[1]
    assert (attributes["cost"], attributes["price_per_kwh"], attributes["kwh_without_price"]) == (0.0, 0.0, 0.0)


@pytest.mark.parametrize("lost", ["unit", "reset"])
def test_a_meter_that_cannot_be_read_keeps_the_last_numbers(monkeypatch, lost: str) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.job(house.engine.charging_history, _at(1), 100.0, dict(DATA), "planned")
    assert house.look(_at(1, 20), 103.0)[0] == 3.0
    if lost == "unit":
        monkeypatch.setattr(house.engine, "charger_meter_kwh", lambda *args, **kwargs: None)
    kwh, attributes = house.look(_at(1, 25), 0.2)
    assert (kwh, attributes["status"], attributes["incomplete"]) == (3.0, "charging", True)
    # after a restart those numbers are gone, and the charge before this one is not this one
    house.engine._open_part = None
    kwh, attributes = house.look(_at(1, 30), 0.2)
    assert (kwh, attributes["status"], attributes["incomplete"], attributes["cost"]) == (None, "charging", True, None)


def test_a_look_that_fails_to_find_a_price_sends_no_notification(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.job(house.engine.charging_history, _at(1), 100.0, dict(DATA), "planned")

    def _fail(*args, **kwargs):
        raise KeyError("power")

    monkeypatch.setattr(house.engine, "calc_kwh_price", _fail)
    result = house.job(house.engine.publish_this_charge, _at(1, 20), 103.0)
    assert result.states["this_charge"] == 3.0 and result.attributes["this_charge"]["kwh_without_price"] == 3.0
    assert result.notifications == []


def test_a_look_changes_nothing_in_the_history(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(0, 10), _at(0, 59), 100.0, 4.0)
    house.job(house.engine.charging_history, _at(1), 104.0, dict(DATA), "planned")
    before = repr(house.engine.charging_history_db)
    result = house.job(house.engine.publish_this_charge, _at(1, 20), 107.0)
    assert repr(house.engine.charging_history_db) == before
    assert "charging_history" not in result.db_saves


def test_a_restart_in_the_middle_goes_on(monkeypatch) -> None:
    """The unplugs are kept in the runtime state, and the open session in the history."""
    house = House(monkeypatch)
    house.plug_in(_at(8), 90.0)
    house.charge(_at(9), _at(9, 30), 90.0, 10.0)
    house.unplug(_at(9, 40), 100.0)
    house.plug_in(_at(10), 100.0)
    house.job(house.engine.charging_history, _at(11), 100.0, dict(DATA), "planned")
    runtime = json.loads(json.dumps(house.engine._runtime_state(), default=str))
    again = House(monkeypatch, databases={"runtime": runtime, "charging_history": dict(house.engine.charging_history_db)}, restart=(_at(11, 20), 103.0))
    assert again.started.states["this_charge"] == 3.0, "shown right after the start"
    kwh, attributes = again.look(_at(11, 20), 103.0)
    assert (kwh, attributes["status"]) == (3.0, "charging") and attributes["start"] == _at(11).replace(tzinfo=TZ).isoformat()


@pytest.mark.parametrize("stored", [None, "x", [1, 2], [["a", 1]], [[float("nan"), 1.0]], [[True, 1.0]]])
def test_a_malformed_record_of_the_unplugs_is_none(monkeypatch, stored) -> None:
    house = House(monkeypatch)
    house.engine.charge_breaks_load(stored)
    assert house.engine.charge_breaks is None


def test_before_the_first_unplug_seen_the_measured_connections_count(monkeypatch) -> None:
    """Right after the update from a version without the record: two charges of one day are still two."""
    house = House(monkeypatch, {_at(6): _entry("06:59", 5.0, 2.0, 100.0), _at(12): _entry("12:30", 3.0, 2.0, 105.0)})
    house.engine.economy_db["windows"] = [{"start": _ts(_at(5)), "end": _ts(_at(7))}, {"start": _ts(_at(11)), "end": None}]
    assert house.look(_at(13), 108.0, status="awaiting_start")[0] == 3.0


def test_a_guests_charge_and_the_cars_own_are_never_one(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(8), 100.0)
    house.charge(_at(9), _at(9, 30), 100.0, 5.0)
    house.job(house.engine.charging_history, _at(10), 105.0, {**DATA, "guest": True}, "manual", change={"charger_guest": True})
    kwh, attributes = house.look(_at(10, 30), 107.0, change={"charger_guest": True})
    assert (kwh, attributes["guest"], attributes["battery_added"], attributes["status"]) == (2.0, True, None, "charging")


def test_a_car_that_lost_a_shared_charger_shows_its_own_charge_as_finished(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(8), 100.0)
    house.charge(_at(9), _at(9, 30), 100.0, 5.0)
    kwh, attributes = house.look(_at(10), 120.0, change={"charger_away": True})  # the other car charges: the meter and the status are its own
    assert (kwh, attributes["status"]) == (5.0, "finished")
    # back again within the 12 hours: another connection
    house.charge(_at(12), _at(12, 30), 130.0, 2.0)
    assert house.look(_at(12, 31), 132.0, status="awaiting_start")[0] == 2.0


def test_public_charging_is_no_charge_at_home(monkeypatch) -> None:
    house = House(monkeypatch, {
        _at(6): _entry("06:59", 5.0, 2.0, 100.0),
        _at(9): _entry("09:00", 30.0, 4.0, 105.0, kWh_from_public=30.0, charging_type="public_charging"),
    })
    assert house.look(_at(13), 105.0, status="disconnected", port="off")[0] == 5.0


def test_the_night_the_clocks_go_back(monkeypatch) -> None:
    """02:50 to 02:10 (the second one) is 20 minutes, and the 12 hours are real hours."""
    night = datetime.datetime(2026, 10, 25)
    house = House(monkeypatch, {night.replace(hour=2, minute=50): _entry("02:10", 2.0, 2.0, 100.0)})
    house.engine.charger_plugged = True
    kwh, attributes = house.look(night.replace(hour=3, minute=30), 102.0, status="awaiting_start")
    assert (kwh, attributes["status"]) == (2.0, "waiting")
    # 02:50 +02:00 to 13:55 +01:00 is 12 hours and 5 minutes, though the clock says 11
    assert house.look(night.replace(hour=13, minute=55), 102.0, status="awaiting_start")[1]["status"] == "finished"


def _plan(house: House, monkeypatch, hours: dict, departure: datetime.datetime | None = None) -> None:
    engine = house.engine
    engine.charge_hours = {**{hour: {"kWh": kwh, "battery_level": 1.0, "Cost": 1.0, "Price": 1.0} for hour, kwh in hours.items()}, "total_kwh": sum(hours.values())}
    monkeypatch.setattr(engine, "no_charging_modes_active", lambda: False)
    monkeypatch.setattr(engine, "_live_next_departure", lambda: departure)


def test_the_expected_end_is_the_last_planned_hour_of_this_charge(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(1), _at(1, 59), 100.0, 5.0)
    full = house.engine.max_kwh_charging
    _plan(house, monkeypatch, {_at(1): full, _at(4): full, _at(5): full / 2, _at(20): full})
    attributes = house.look(_at(2), 105.0, status="awaiting_start")[1]
    assert attributes["status"] == "waiting"
    assert attributes["expected_end"] == _at(5, 30).replace(tzinfo=TZ).isoformat(), "20:00 comes after a pause that ends the charge"
    _plan(house, monkeypatch, {_at(4): full, _at(8): full}, departure=_at(7))
    assert house.look(_at(2), 105.0, status="awaiting_start")[1]["expected_end"] == _at(5).replace(tzinfo=TZ).isoformat()
    # a failed plan, or charging by hand: the end is not known, never an old plan's
    house.engine.plan_failed = True
    assert house.look(_at(2), 105.0)[1]["expected_end"] is None
    house.engine.plan_failed = False
    assert house.look(_at(2), 105.0, settings={"allow_manual_charging_now": True})[1]["expected_end"] is None


def test_a_done_car_with_nothing_more_planned_is_finished_with_the_cable_in(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(1), _at(1, 59), 100.0, 5.0)
    _plan(house, monkeypatch, {})
    assert house.look(_at(3), 105.0, status="awaiting_start")[1]["status"] == "waiting", "the sun or a new plan can go on with it"
    attributes = house.look(_at(3), 105.0, status="completed")[1]
    assert attributes["status"] == "finished" and attributes["end"] == _at(1, 59).replace(tzinfo=TZ).isoformat()
    _plan(house, monkeypatch, {_at(5): 3.0})  # many chargers say completed after a stop too
    assert house.look(_at(3), 105.0, status="completed")[1]["status"] == "waiting"


def test_it_is_published_by_the_plan_the_hour_end_a_setting_and_the_unplug(monkeypatch) -> None:
    house = House(monkeypatch)
    engine = house.engine
    for func, args in ((engine.charge_trigger, ()), (engine.hour_end, ()), (engine.recalculate, ()), (engine.charger_status_changed, ("disconnected", "awaiting_start"))):
        assert "this_charge" in house.job(func, _at(12, 59), 100.0, *args, status="awaiting_start").states, func.__name__


def test_the_unplug_event_ends_the_charge_at_once(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(8), 100.0)
    house.job(house.engine.charging_history, _at(9), 100.0, dict(DATA), "planned")
    assert house.look(_at(9, 20), 103.0)[1]["status"] == "charging"
    result = house.job(house.engine.charger_status_changed, _at(9, 30), 104.0, "disconnected", "charging", status="disconnected", port="off")
    assert result.states["this_charge"] == 4.0 and result.attributes["this_charge"]["status"] == "finished"


LOCATION = {"device_tracker.ev": "not_home"}


@pytest.mark.parametrize("status", ["Available", "idle"], ids=["OCPP", "go-e"])
@pytest.mark.parametrize("evidence", ["port", "location"])
def test_a_drive_ends_the_charge_on_a_charger_that_never_says_unplugged(monkeypatch, status: str, evidence: str) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(1), _at(1, 30), 100.0, 5.0)
    house.look(_at(1, 31), 105.0, status="suspendedevse")
    out = {"port": "off"} if evidence == "port" else {"port": "unavailable", "states": LOCATION}
    attributes = house.look(_at(7), 105.0, status=status, **out)[1]
    assert attributes["status"] == "finished", "the charger still counts as plugged in"
    assert house.engine.charger_plugged is True
    for minute in range(5, 60, 5):  # noted once, however long the car is out
        house.look(_at(7, minute), 105.0, status=status, **out)
    assert len(house.engine.charge_breaks) == 1
    house.charge(_at(8), _at(8, 30), 105.0, 3.0)
    assert house.look(_at(8, 31), 108.0, status="awaiting_start")[0] == 3.0


def test_the_cars_own_cable_event_is_enough(monkeypatch) -> None:
    """Out and in again between two plans."""
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(1), _at(1, 30), 100.0, 5.0)
    house.look(_at(1, 31), 105.0, status="suspendedevse")
    result = house.job(house.engine.ev_port_changed, _at(2, 1), 105.0, "off", "on", status="Available", port="off")
    assert result.attributes["this_charge"]["status"] == "finished"
    house.charge(_at(2, 3), _at(2, 30), 105.0, 3.0)
    assert house.look(_at(2, 31), 108.0, status="awaiting_start")[0] == 3.0


@pytest.mark.parametrize(("status", "case"), [
    ("Available", {}), ("charging", {"port": "off", "states": LOCATION}), ("suspendedevse", {"port": "off", "states": LOCATION}),
    ("unavailable", {"port": "unavailable", "states": LOCATION}), ("Available", {"states": LOCATION}),
    ("Available", {"port": "unavailable", "states": {"device_tracker.ev": "unavailable"}}),
], ids=["nothing else", "charging", "plugged in", "no status", "the cable is in", "nothing known"])
def test_what_is_not_certain_ends_no_charge(monkeypatch, status: str, case: dict) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(1), _at(1, 30), 100.0, 5.0)
    if case.get("states") is LOCATION and case.get("port") is None:
        case = {**case, "port": "on"}
    house.look(_at(2), 105.0, status=status, **case)
    assert not house.engine.charge_breaks
    house.charge(_at(3), _at(3, 30), 105.0, 3.0)
    assert house.look(_at(3, 31), 108.0, status="awaiting_start")[0] == 8.0


def test_a_cable_sensor_that_never_said_plugged_in_says_no_unplug(monkeypatch) -> None:
    """A car that sleeps can show the unplug of the day before all night."""
    house = House(monkeypatch)
    for minute in (0, 40):
        house.job(house.engine.charging_history, _at(1, minute), 100.0 + minute / 20, dict(DATA), "planned", port="off")
        house.job(house.engine.stop_current_charging_session, _at(1, minute + 15), 102.0 + minute / 20, port="off")
        kwh = house.look(_at(1, minute + 16), 102.0 + minute / 20, status="Available", port="off")[0]
    assert kwh == 4.0 and not house.engine.charge_breaks


def test_a_session_that_goes_on_past_the_unplug_is_split(monkeypatch) -> None:
    """The plan keeps the session open when the charger's status does not tell, and a meter can be read late."""
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.job(house.engine.charging_history, _at(1), 100.0, dict(DATA), "planned")
    house.look(_at(1, 10), 102.0)
    house.look(_at(1, 20), 104.0, status="Available", port="off")
    kwh, attributes = house.look(_at(1, 25), 104.5, status="Available", port="off")
    assert (kwh, attributes["status"], attributes["end"]) == (4.5, "finished", _at(1, 20).replace(tzinfo=TZ).isoformat())
    kwh, attributes = house.look(_at(1, 50), 107.5)
    assert (kwh, attributes["status"]) == (3.0, "charging")


def test_a_guests_charge_is_not_ended_by_where_the_car_is(monkeypatch) -> None:
    house = House(monkeypatch)
    guest = {"change": {"charger_guest": True}, "states": LOCATION, "port": "off"}
    house.look(_at(9), 100.0, status="awaiting_start", change=guest["change"])
    house.job(house.engine.charging_history, _at(10), 100.0, {**DATA, "guest": True}, "manual", **guest)
    house.look(_at(10, 30), 102.0, status="Available", **guest)
    assert not house.engine.charge_breaks


def test_the_cable_is_remembered_over_a_restart(monkeypatch) -> None:
    house = House(monkeypatch)
    house.plug_in(_at(0), 100.0)
    house.charge(_at(1), _at(1, 30), 100.0, 5.0)
    house.look(_at(1, 31), 105.0, status="awaiting_start")
    runtime = json.loads(json.dumps(house.engine._runtime_state(), default=str))
    again = House(monkeypatch, databases={"runtime": runtime, "charging_history": dict(house.engine.charging_history_db)}, restart=(_at(3), 105.0, "Available", "off"))
    assert again.started.attributes["this_charge"]["status"] == "finished" and len(again.engine.charge_breaks) == 1


def test_the_chargers_own_cable_sensor_counts_without_a_status_sensor(monkeypatch) -> None:
    house = House(monkeypatch)
    ids = house.engine.config["charger"]["entity_ids"]
    monkeypatch.setitem(ids, "status_entity_id", "")
    house.engine.charger_plugged = None
    monkeypatch.setitem(ids, "cable_connected_entity_id", "binary_sensor.cable")
    monkeypatch.setitem(house.engine.config["ev_car"]["entity_ids"], "charge_port_door_entity_id", "")
    house.charge(_at(1), _at(1, 30), 100.0, 5.0)
    house.look(_at(1, 31), 105.0, states={"binary_sensor.cable": "on"})
    result = house.job(house.engine.charger_cable_changed, _at(2, 1), 105.0, "off", "on", states={"binary_sensor.cable": "off"})
    assert result.attributes["this_charge"]["status"] == "finished"


def test_the_unplugs_around_the_last_charge_never_fall_out(monkeypatch) -> None:
    """Many plug-ins without a charge: neither the unplug before the last charge nor the one that ended it is dropped."""
    house = House(monkeypatch)
    for hour in (1, 3):
        house.plug_in(_at(hour), 97.0 + hour)
        house.charge(_at(hour, 5), _at(hour, 30), 97.0 + hour, 2.0)
        house.unplug(_at(hour, 40), 99.0 + hour)
    ends = [item[0] for item in house.engine.charge_breaks]
    for number in range(3 * BREAKS_KEPT):
        house.plug_in(_at(4, number), 102.0)
        house.unplug(_at(4, number), 102.0)
    assert len(house.engine.charge_breaks) <= BREAKS_KEPT and set(ends) <= {item[0] for item in house.engine.charge_breaks}
    house.plug_in(_at(5), 102.0)
    kwh, attributes = house.look(_at(5, 1), 102.0, status="awaiting_start")
    assert (kwh, attributes["status"]) == (2.0, "finished"), "not one charge of 4 kWh, and not waiting"


def test_the_expected_end_stays_put_while_the_hour_runs(monkeypatch) -> None:
    """Half the hour's power: 30 minutes from 04:00, also seen at 04:10 and 04:20."""
    house = House(monkeypatch)
    house.plug_in(_at(3), 100.0)
    full = house.engine.max_kwh_charging
    _plan(house, monkeypatch, {_at(4): full / 2})
    house.look(_at(3, 50), 100.0, status="awaiting_start")
    house.job(house.engine.charging_history, _at(4), 100.0, dict(DATA), "planned")
    for minute in (10, 20):
        attributes = house.look(_at(4, minute), 100.0 + full * minute / 60)[1]
        expected = datetime.datetime.fromisoformat(attributes["expected_end"])
        assert abs((expected - _at(4, 30).replace(tzinfo=TZ)).total_seconds()) < 60, expected
    assert house.look(_at(4, 31), 100.0 + full * 31 / 60)[1]["expected_end"] is None, "the planned kWh are in"
    # a plan made at 04:31 books what is needed from then on
    _plan(house, monkeypatch, {_at(4): full / 4})
    attributes = house.look(_at(4, 31), 100.0 + full * 31 / 60)[1]
    assert attributes["expected_end"] == _at(4, 46).replace(tzinfo=TZ).isoformat()


def test_the_sun_beside_the_planned_kwh_is_not_taken_from_them() -> None:
    parts = [{"start": 0.0, "end": 100.0, "kwh": 10.0, "solar": 4.0}, {"start": 100.0, "end": 100.0, "kwh": 1.0, "solar": 0.0}]
    since = CJPEngine._grid_kwh_since
    assert (since(parts, 0.0), since(parts, 50.0), since(parts, 100.0)) == (6.0, 3.0, 0.0)


def test_split_and_newest_are_pure() -> None:
    part = {"start": 0.0, "end": 100.0, "guest": False, "meters": (10.0, 20.0), "kwh": 10.0, "unpriced": 0.0, "cost": 5.0, "solar": 2.0, "powerwall": 0.0, "percentage": 8.0}
    parts = split_at([part], [[50.0, 12.0]])
    assert [item["kwh"] for item in parts] == [2.0, 8.0] and sum(item["cost"] for item in parts) == 5.0
    assert newest_charge(parts, [[50.0, 12.0]]) == [parts[1]]
    assert split_at([part], [[50.0, None]]) == [part], "the meter at the unplug is not known: not guessed"
    assert part["kwh"] == 10.0


@pytest.mark.parametrize("language", ["en", "da", "uk"])
async def test_the_overview_shows_the_charge(hass, monkeypatch, language: str) -> None:
    """The card says which state it is, never a cost of 0 for an unknown price, and nothing before the first charge."""
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    texts = json.loads((Path(const.__file__).parents[1] / "texts" / f"{language}.json").read_text(encoding="utf-8"))["dashboard"]
    dashboard = (Path(const.__file__).parents[1] / "dashboard" / "cable_juice_planner.yaml").read_text(encoding="utf-8")
    content = dashboard[dashboard.index("        {% set id = 'sensor.cjp_this_charge' %}"):]
    content = textwrap.dedent(content[: content.index("      grid_options:")])
    for key in re.findall("@@(.*?)@@", content):
        content = content.replace(f"@@{key}@@", texts[key])
    render = lambda: Template(content, hass).async_render(parse_result=False).strip()  # noqa: E731
    assert render() == ""
    house = House(monkeypatch)
    hass.states.async_set("sensor.cjp_this_charge", "unknown", house.look(_at(0), 100.0, status="awaiting_start")[1])
    assert render() == ""
    house.plug_in(_at(0, 30), 100.0)
    house.job(house.engine.charging_history, _at(1), 100.0, dict(DATA), "planned")
    hass.states.async_set("sensor.cjp_this_charge", *map(_known, house.look(_at(1, 30), 104.0)))
    out = render()
    assert texts["this_charge_charging"] in out and texts["this_charge_no_price"] not in out
    rows = [line for line in out.splitlines() if line.startswith("|")]
    assert rows[:2] == ["| | |", "|:--|--:|"] and rows[2].startswith(f"| {texts['this_charge_charged']} | 4.0 kWh (+")
    assert rows[3].startswith(f"| {texts['this_charge_cost']} | 8.00 ") and rows[4] == f"| {texts['this_charge_started']} | 22/10 01:00 |"
    lines = out.splitlines()
    assert lines[lines.index(rows[0]): lines.index(rows[0]) + len(rows)] == rows, "one table, no blank line in it"
    house.price = None
    hass.states.async_set("sensor.cjp_this_charge", *map(_known, house.look(_at(1, 40), 105.0)))
    out = render()
    assert f"| {texts['this_charge_cost']} | – |" in out and f"| {texts['this_charge_no_price']} | 5.0 kWh |" in out


def _known(value):
    return value if value is not None else "unknown"
