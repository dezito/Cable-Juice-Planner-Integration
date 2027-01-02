"""Ready at departure (engine/analysis/departures.py): why something was missing, and the level the car came home with."""
from __future__ import annotations

import datetime
import json

import pytest
import yaml
from jinja2 import Environment

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.analysis import departures as why
from custom_components.cable_juice_planner.management.dashboard_build import template_text
from custom_components.cable_juice_planner.utils.codec import decode, encode

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, TZ, snapshot

KW = 11.04  # 16 A on 3 phases
LEVEL = "sensor.ev_battery_level"
STATUS = "sensor.charger_status"
POWER = "sensor.charger_power"
CHARGING = {"status": "charging", "port": "on"}
WORK = {"typical_daily_distance": 0.0, "workplan_charging": True, "workday_thursday": True, "workday_distance_needed_thursday": 50.0}
ALWAYS = {**WORK, "charging_method": const.CHARGING_METHOD_ALWAYS}


def _at(hour: int, minute: int = 0, day: datetime.date = DAY) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute))


def _ts(moment: datetime.datetime) -> float:
    return moment.replace(tzinfo=TZ).timestamp()


class Car:
    """An engine; look() is one plan (the cron) with the charger as it is then, and the last minutes' power in the history."""

    def __init__(self, now: datetime.datetime, settings: dict = WORK, databases: dict | None = None, options: dict | None = None, **kwargs) -> None:
        self.settings = settings
        self.level_rows: list[tuple[float, str]] = [(_ts(now) - 7 * 86400, str(kwargs.get("level", 40)))]
        self.status_rows: list[tuple[float, str]] = []
        self.engine = CJPEngine(const.build_config({**OPTIONS, **(options or {})}), "cjp_test", TEXTS)
        self.run(now, self.engine.startup, databases or {}, **kwargs)

    def run(self, now: datetime.datetime, func, *args, states: dict | None = None, settings: dict | None = None, guest: bool = False, **kwargs):
        snap = snapshot(now, settings=self.settings if settings is None else settings, **kwargs)
        snap.states.update(states or {})
        snap.charger_guest = guest
        if self.level_rows[-1][1] != snap.states[LEVEL]:
            self.level_rows.append((_ts(now), snap.states[LEVEL]))
        if not self.status_rows or self.status_rows[-1][1] != snap.states[STATUS]:
            self.status_rows.append((_ts(now), snap.states[STATUS]))
        snap.buffers = {
            LEVEL: list(self.level_rows), STATUS: list(self.status_rows),
            POWER: [(_ts(now) - minutes * 60, snap.states[POWER]) for minutes in (30, 20, 10, 5, 1)],
        }
        result = self.engine.run_job(snap, func, *args)
        assert result.error is None, result.error
        assert not self.engine._failed_steps  # noqa: SLF001 - a step that fails is only logged
        return result

    def look(self, now: datetime.datetime, **kwargs):
        return self.run(now, self.engine.charge_trigger, **kwargs)

    def looks(self, start: datetime.datetime, end: datetime.datetime, **kwargs) -> None:
        while start < end:
            self.look(start, **kwargs)
            start += datetime.timedelta(minutes=5)

    def night(self, start: datetime.datetime, end: datetime.datetime, level: float, power: float = 11000, **kwargs) -> float:
        """Looks where the car does what the plan asks for: it charges with power while the charger is asked to, and its level rises."""
        while start < end:
            charging = self.engine.charger_action == "charge"
            self.look(start, level=round(level), **{**(CHARGING if charging else PLUGGED_IN), "power": power if charging else 0, **kwargs})
            if charging:
                level += power / 1000 / 12 / 75 * 100 * 0.9
            start += datetime.timedelta(minutes=5)
        return level

    def stored(self) -> dict:
        """What a restart loads again."""
        databases = {"analysis": self.engine.analysis_db, "economy": self.engine.economy_db, "runtime": self.engine._runtime_state()}  # noqa: SLF001
        return decode(json.loads(json.dumps(encode(databases))))

    def plug_in(self, now: datetime.datetime, **kwargs) -> None:
        kwargs = {**PLUGGED_IN, **kwargs}
        assert self.run(now, self.engine.charger_status_changed, kwargs["status"], "disconnected", **kwargs).value == "wait"
        self.run(now, self.engine.charger_connected, kwargs["status"], **kwargs)

    def unplug(self, now: datetime.datetime, **kwargs) -> None:
        self.run(now, self.engine.charger_status_changed, "disconnected", "charging", **kwargs)

    @property
    def row(self) -> dict:
        return self.engine.analysis_db["departures"][-1]

    @property
    def watch(self) -> dict:
        return self.engine.analysis_db[why.WATCH_KEY]


def test_no_method_has_the_name_of_another_part_of_the_engine() -> None:
    """The engine is made of many classes: a method with a name that is taken would replace the other one, or be replaced."""
    for name in vars(why.AnalysisDepartures):
        if not name.startswith("__"):
            assert [part for part in CJPEngine.__mro__ if name in vars(part)] == [why.AnalysisDepartures], name


# ---------------------------------------------------------------------- #
# the causes, as the night goes
# ---------------------------------------------------------------------- #


def test_a_ready_departure_has_no_reason_although_the_plans_target_was_higher() -> None:
    car = Car(_at(5), level=60)
    car.plug_in(_at(5), level=60)
    car.look(_at(6), level=60, **PLUGGED_IN)
    pending = car.engine.analysis_db["pending_departure"]
    assert (pending["method"], pending["min"], pending["aim"]) == (const.CHARGING_METHOD_FREMSYNET, 30.0, pending["required"])
    pending["target"] = 90.0
    car.look(_at(7), level=60)
    assert car.row["met"] is True and car.row["target_met"] is False
    assert car.row["reason"] is None
    assert why.WATCH_KEY not in car.engine.analysis_db or car.watch["date"] != DAY.isoformat()


def test_plugged_in_too_late() -> None:
    car = Car(_at(5), level=20)
    car.plug_in(_at(6, 30), level=20)
    car.looks(_at(6, 30), _at(7), level=22, power=11000, **CHARGING)
    car.look(_at(7), level=26, power=11000, **CHARGING)
    assert car.row["met"] is False
    assert car.row["reason"] == why.LATE


def test_never_plugged_in_for_the_departure() -> None:
    yesterday = DAY - datetime.timedelta(days=1)
    windows = [{"start": _ts(_at(1, 0, yesterday)), "end": _ts(_at(7, 0, yesterday))}]
    car = Car(_at(5), level=20, databases={"economy": {"windows": windows}})
    car.looks(_at(5), _at(7, 5), level=20)
    assert car.row["reason"] == why.LATE


def test_no_plug_in_ever_seen_is_not_called_too_late() -> None:
    car = Car(_at(5), level=20)
    car.looks(_at(5), _at(7, 5), level=20)
    assert car.row["reason"] == why.UNKNOWN


LONG_DRIVE = {**WORK, "workday_distance_needed_thursday": 150.0}  # 80 % with the 30 % to be left


def test_unplugged_while_the_plan_still_had_charging_left() -> None:
    """A whole night of the plan's own: it charges when it is asked to, and is unplugged with hours of it left."""
    car = Car(_at(1, 30), LONG_DRIVE, level=20)
    car.plug_in(_at(1, 30), level=20)
    level = car.night(_at(1, 30), _at(4, 5), 20)
    assert level > 21 and car.watch["left"] > 10, car.watch  # it has charged, and more is planned
    car.unplug(_at(4, 7), level=round(level))
    car.looks(_at(4, 10), _at(7, 5), level=round(level))
    assert car.row["met"] is False
    assert car.row["reason"] == why.EARLY


def test_a_stop_is_the_reason_also_when_the_car_is_unplugged_early() -> None:
    """The car takes nothing all night, and is unplugged at 05:00: the two hours left would have given it nothing either."""
    car = Car(_at(0), ALWAYS, level=20)
    car.plug_in(_at(0), level=20)
    car.night(_at(0), _at(5), 20, power=0)
    assert car.watch["share"] == 0.0 and car.watch["left"] == 0.0
    car.unplug(_at(5), level=20)
    car.looks(_at(5, 5), _at(7, 5), level=20)
    assert car.row["reason"] == why.STOPPED


def test_a_car_that_charges_again_after_a_stop_is_expected_to_go_on() -> None:
    car = Car(_at(1), ALWAYS, level=20)
    car.plug_in(_at(1), level=20)
    car.night(_at(1), _at(1, 30), 20, power=0)
    assert car.watch["left"] == 0.0
    car.night(_at(1, 30), _at(2), 20)
    assert car.watch["share"] == pytest.approx(1.0, abs=0.01) and car.watch["left"] > 40


def test_the_charging_left_is_what_the_plan_has_before_the_departure() -> None:
    """05:30: half of the hour now at most, the hours to 07:00, and nothing of what is planned after it."""
    car = Car(_at(5, 30), level=20)
    car.engine.charge_hours = {_at(4): {"kWh": 8.0}, _at(5): {"kWh": 9.0}, _at(6): {"kWh": 4.0}, _at(8): {"kWh": 9.0}, "expensive_hours": []}
    left = car.run(_at(5, 30), car.engine._departure_kwh_left, _at(7), 20.0, 60.0, 1.0, level=20).value  # noqa: SLF001
    assert left == pytest.approx(KW / 2 + 4.0)
    half = car.run(_at(5, 30), car.engine._departure_kwh_left, _at(7), 20.0, 60.0, 0.5, level=20).value  # noqa: SLF001
    assert half == pytest.approx(KW / 4 + 4.0)  # the car took half of what it was offered


def test_the_charger_takes_no_power() -> None:
    car = Car(_at(1), ALWAYS, level=20)
    car.plug_in(_at(1), level=20)
    car.looks(_at(1), _at(7, 5), level=20, power=0, **CHARGING)
    assert car.row["method"] == const.CHARGING_METHOD_ALWAYS
    assert car.row["reason"] == why.STOPPED


def test_the_load_balancing_gave_less() -> None:
    site = {"live": [6, 6, 6], "circuit_phases": 3}
    car = Car(_at(1), ALWAYS, level=20, site=site)
    car.plug_in(_at(1), level=20, site=site)
    car.looks(_at(1), _at(7, 5), level=40, power=4140, site=site, **CHARGING)
    assert car.row["reason"] == why.SITE


def test_a_limit_between_two_plans_counts_for_the_minutes_it_lasted() -> None:
    free, full = {"live": [16, 16, 16], "circuit_phases": 3}, {"live": [0, 0, 0], "circuit_phases": 3}
    car = Car(_at(1), ALWAYS, level=20, site=free)
    car.plug_in(_at(1), level=20, site=free)
    car.look(_at(1, 5), level=20, power=11000, site=free, **CHARGING)
    before = car.watch["site"]
    car.run(_at(1, 6), car.engine.site_limit, level=20, power=11000, site=full, **CHARGING)
    car.look(_at(1, 9), level=20, power=11000, site=free, **CHARGING)
    assert car.watch["site"] - before == pytest.approx(KW * 3 / 60, abs=0.01)


def test_a_limited_current_costs_nothing_for_a_car_at_its_limit() -> None:
    """Always charge to 90 %: the car is done at 89 %, and the fuse's limit did not keep it from anything."""
    site = {"live": [6, 6, 6], "circuit_phases": 3}
    lost = {}
    for level in (70, 89):
        car = Car(_at(5), {**ALWAYS, "max_recommended_charge_limit_battery_level": 90.0}, level=level, site=site)
        car.plug_in(_at(5), level=level, site=site)
        car.looks(_at(5), _at(5, 30), level=level, power=4140, site=site, **CHARGING)
        lost[level] = car.watch["site"]
    assert lost[70] > 2 and lost[89] == 0.0


def test_slower_than_what_was_offered() -> None:
    car = Car(_at(1), ALWAYS, level=20)
    car.plug_in(_at(1), level=20)
    car.looks(_at(1), _at(7, 5), level=35, power=2300, **CHARGING)
    assert car.row["reason"] == why.SLOW


def test_a_power_that_cannot_be_read_says_nothing_while_the_charger_charges() -> None:
    car = Car(_at(1), ALWAYS, level=20)
    car.plug_in(_at(1), level=20)
    car.looks(_at(1), _at(7, 5), level=35, states={POWER: "unavailable"}, **CHARGING)
    assert car.row["reason"] == why.UNKNOWN


def test_the_plan_said_that_the_need_is_above_its_limit() -> None:
    settings = {**WORK, "workday_distance_needed_thursday": 250.0, "max_recommended_charge_limit_battery_level": 60.0}
    car = Car(_at(1), settings, level=59)
    car.plug_in(_at(1), level=59)
    car.looks(_at(1), _at(7, 5), level=59, **PLUGGED_IN)
    assert car.row["required"] > 90
    assert car.row["reason"] == why.PLAN


# ---------------------------------------------------------------------- #
# something was not measured: the plan is short of hours because of it, and that is not the plan's own fault
# ---------------------------------------------------------------------- #


def _short_of_hours(car: Car) -> bool:
    shortfall = car.engine.charging_plan[0].get("departure_shortfall") or {}
    return shortfall.get("reason") == "hours" and shortfall["missing"] > 20


def test_home_assistant_was_off_in_the_middle_of_the_night() -> None:
    """Charging was planned while it was off from 23 to 06, and the car did not charge: nobody saw why."""
    evening = DAY - datetime.timedelta(days=1)
    car = Car(_at(21, 30, evening), LONG_DRIVE, level=20)
    car.plug_in(_at(21, 30, evening), level=20)
    level = round(car.night(_at(21, 30, evening), _at(23, 0, evening), 20))
    assert car.watch["gap"] is False and car.watch["plan"] == 0.0
    again = Car(_at(6), LONG_DRIVE, databases=car.stored(), level=level, **PLUGGED_IN)
    again.night(_at(6), _at(7), level)
    assert _short_of_hours(again) and again.watch["gap"] is True
    again.look(_at(7), level=level + 8, **PLUGGED_IN)
    assert again.row["reason"] == why.UNKNOWN


def test_a_power_that_cannot_be_read_does_not_make_it_the_plans_fault() -> None:
    car = Car(_at(0), LONG_DRIVE, level=20)
    car.plug_in(_at(0), level=20)
    car.looks(_at(0), _at(6, 55), level=20, states={POWER: "unavailable"}, **CHARGING)
    assert _short_of_hours(car)
    car.look(_at(7), level=20, states={POWER: "unavailable"}, **CHARGING)
    assert car.row["reason"] == why.UNKNOWN


def test_a_level_that_stands_still_while_the_car_charges_does_not_make_it_the_plans_fault() -> None:
    car = Car(_at(0), LONG_DRIVE, level=20)
    car.plug_in(_at(0), level=20)
    car.looks(_at(0), _at(6, 55), level=20, power=11000, **CHARGING)
    assert _short_of_hours(car) and car.watch["gap"] is True
    car.look(_at(7), level=20, power=11000, **CHARGING)
    assert car.row["reason"] == why.UNKNOWN


def test_what_the_plan_said_before_the_gap_still_counts() -> None:
    car = Car(_at(5), level=60)
    watch = {"gap": False, "stopped": 0.0, "site": 0.0, "slow": 0.0, "plan": 0.0}

    def says(missing: float, **changes) -> float:
        watch.update(changes)
        day = {"departure_shortfall": {"kind": "work", "reason": "hours", "missing": missing, "over": 0}}
        car.run(_at(5), car.engine._departure_plan_shortfall, watch, day, level=60)  # noqa: SLF001
        return watch["plan"]

    assert says(15.0) == 15.0
    assert says(40.0, gap=True) == 15.0  # what came after the gap is not its own
    assert says(5.0) == 5.0  # and never more than it says now
    assert says(40.0, gap=False, stopped=5.0) == 5.0


def test_a_plug_in_home_assistant_did_not_see_is_a_gap() -> None:
    car = Car(_at(3), LONG_DRIVE, level=20)
    car.engine.economy_db["windows"] = [{"start": _ts(_at(0)), "end": None}]
    car.look(_at(3), level=20, **PLUGGED_IN)
    assert car.watch["gap"] is True
    car.look(_at(3, 5), level=90, **PLUGGED_IN)
    assert car.watch["gap"] is False  # ready: what was not seen does not matter


# ---------------------------------------------------------------------- #
# only the analysis may suffer when it fails
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["departure_note_current", "departure_homecoming", "departure_watch", "departure_reason"])
def test_a_failure_here_changes_no_current_and_no_plan(monkeypatch, name: str) -> None:
    def night() -> tuple:
        car = Car(_at(5), LONG_DRIVE, level=40)
        if broken:
            monkeypatch.setattr(car.engine, name, _fails)
        seen = []
        snap = snapshot(_at(5), settings=LONG_DRIVE, level=40, **PLUGGED_IN)
        for now, func, args in (
            (_at(5), car.engine.charger_status_changed, ("awaiting_start", "disconnected")), (_at(5), car.engine.charger_connected, ("awaiting_start",)),
            (_at(5, 5), car.engine.charge_trigger, ()), (_at(7), car.engine.charge_trigger, ()),
        ):
            snap.now = now
            result = car.engine.run_job(snap, func, *args)
            assert result.error is None, result.error
            seen.append(({key: value for key, value in result.states.items() if key.startswith("charger_") or key == "current_charging_rule"}, result.attributes.get("charger_action")))
        assert car.engine.charger_mode == "normal" and car.engine.plan_failed is False
        assert bool(car.engine._failed_steps) is broken  # noqa: SLF001
        return seen, dict(car.engine.charge_hours), car.engine.current_charging_amps, [row["met"] for row in car.engine.analysis_db["departures"]]

    broken = False
    expected = night()
    assert any(states.get("charger_action") == "charge" for states, _ in expected[0])
    broken = True
    assert night() == expected


def _fails(*_args):
    raise RuntimeError("broken")


# ---------------------------------------------------------------------- #
# the order, and what is not known
# ---------------------------------------------------------------------- #


def _judged(car: Car, **changes) -> str | None:
    """A departure at 07:00 that needed 80 % and left with 60 %: 20 % are 15 kWh in the battery."""
    connection = changes.pop("connection", (_at(0), None))
    car.engine.economy_db["windows"] = [] if connection is None else [{"start": _ts(connection[0]), "end": connection[1] and _ts(connection[1])}]
    start = None if connection is None else _ts(connection[0])
    watch = {"date": DAY.isoformat(), "from": start, "seen": _ts(_at(6, 55)), "out": None, "low": 50.0, "level": 60.0, "gap": False,
             "stopped": 0.0, "site": 0.0, "slow": 0.0, "plan": 0.0, "left": 0.0, "share": 1.0, "taken": 0.0}
    entry = {"date": DAY.isoformat(), "departure": _ts(_at(7)), "target": 90.0, "required": 80.0, "min": 30.0, "aim": 80.0, "method": "fremsynet", "level": 60.0, "met": False}
    now, known = changes.pop("now", _at(7)), changes.pop("level_known", True)
    for key, value in changes.items():
        (entry if key == "level" or key not in watch else watch)[key] = value
    car.engine.analysis_db[why.WATCH_KEY] = watch
    return car.run(now, car.engine.departure_reason, entry, known, level=60).value


def test_the_first_of_the_order_is_the_reason() -> None:
    car = Car(_at(5), level=60)
    late = {"connection": (_at(6, 30), _at(6, 50)), "low": 40.0}
    causes = {"left": 40.0, "stopped": 40.0, "site": 40.0, "slow": 40.0, "plan": 20.0}
    assert _judged(car, **late, **causes) == why.LATE
    causes["connection"] = (_at(0), _at(6))
    assert _judged(car, **causes) == why.STOPPED
    for key, expected in (("stopped", why.EARLY), ("left", why.SITE), ("site", why.SLOW), ("slow", why.PLAN), ("plan", why.UNKNOWN)):
        causes[key] = 0.0
        assert _judged(car, **causes) == expected, key


def test_a_cause_that_explains_less_than_half_is_not_the_reason() -> None:
    car = Car(_at(5), level=60)
    assert _judged(car, stopped=5.0, site=5.0, slow=5.0, plan=9.0) == why.UNKNOWN
    assert _judged(car, stopped=12.0) == why.STOPPED


@pytest.mark.parametrize("changes", [
    {"now": _at(9)},  # Home Assistant was off at the departure: the level is not the one it left with
    {"level_known": False},
    {"date": "2026-10-21"},  # both the watch and the row have a date: the watch is another day's
])
def test_what_is_not_measured_is_unknown(changes: dict) -> None:
    car = Car(_at(5), level=60)
    assert _judged(car, stopped=40.0) == why.STOPPED
    assert _judged(car, stopped=40.0, **changes) == why.UNKNOWN


def test_a_night_without_a_watch_is_unknown() -> None:
    car = Car(_at(5), level=60)
    entry = {"date": DAY.isoformat(), "departure": _ts(_at(7)), "required": 80.0, "min": 30.0, "aim": 80.0, "method": "fremsynet", "level": 60.0, "met": False}
    car.engine.analysis_db.pop(why.WATCH_KEY, None)
    assert car.run(_at(7), car.engine.departure_reason, entry, True, level=60).value == why.UNKNOWN


# ---------------------------------------------------------------------- #
# the charging methods
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize(("method", "level", "reason"), [
    ("fremsynet", 84.0, None), ("weekly", 84.0, None), ("off", 84.0, None),
    ("smart", 84.0, "stopped"), ("always", 84.0, "stopped"),
    ("smart", 89.0, None),  # the tolerance of the plan's target
])
def test_what_each_method_is_judged_on(method: str, level: float, reason: str | None) -> None:
    """The requirement is 80 % and met; the max recommended level is 90 %."""
    car = Car(_at(5), level=60)
    required = 80.0
    settings = {**WORK, "charging_method": method, "max_recommended_charge_limit_battery_level": 90.0}
    aim = car.run(_at(5), car.engine.departure_judged_on, {}, required, settings=settings).value["aim"]
    assert aim == {"smart": 90.0, "always": 90.0, "off": None}.get(method, required)
    assert _judged(car, method=method, aim=aim, level=level, met=True, stopped=40.0) == reason


def test_do_not_charge_has_no_charging_reason_when_the_requirement_is_not_met() -> None:
    car = Car(_at(5), level=60)
    assert _judged(car, method="off", aim=None, stopped=40.0) is None


def test_smart_is_judged_on_the_level_a_trip_needs() -> None:
    car = Car(_at(5), level=60)
    settings = {**WORK, "charging_method": "smart", "max_recommended_charge_limit_battery_level": 90.0}
    trip = {"trip": True, "trip_battery_level_needed": 90.0, "trip_battery_level_above_max": 7.0}
    assert car.run(_at(5), car.engine.departure_judged_on, trip, 50.0, settings=settings).value["aim"] == 97.0


def test_a_guest_on_the_charger_does_not_change_the_stored_method() -> None:
    car = Car(_at(5), level=60)
    settings = {**WORK, "charging_method": "smart"}
    assert car.run(_at(5), car.engine.departure_judged_on, {}, 50.0, settings=settings, guest=True).value["method"] == "smart"


# ---------------------------------------------------------------------- #
# older rows and a restart
# ---------------------------------------------------------------------- #


OLD_ROW = {"date": "2026-10-21", "departure": 1792558800.0, "target": 80.0, "required": 55.0, "level": 40.0, "met": False, "target_met": False}


def test_an_older_row_loads_and_is_shown_without_a_reason() -> None:
    database = {"drives": [], "departures": [dict(OLD_ROW)], "planned_days": {}}
    car = Car(_at(12), databases={"analysis": database}, level=40)
    car.plug_in(_at(12, 30), level=30)
    result = car.run(_at(12, 30), car.engine.publish_analysis, level=30)
    assert car.engine.analysis_db["departures"] == [OLD_ROW]
    [row] = result.attributes["analysis"]["departures"]
    assert not {"reason", "home", "home_min"} & set(row)
    assert result.attributes["analysis"]["departures_met"] == 0.0


def test_a_departure_remembered_by_the_older_version_has_no_reason() -> None:
    pending = {"date": DAY.isoformat(), "departure": _ts(_at(7)), "target": 80.0, "required": 55.0}
    car = Car(_at(7, 5), databases={"analysis": {"drives": [], "departures": [], "planned_days": {}, "pending_departure": pending}}, level=40)
    car.look(_at(7, 5), level=40)
    assert car.row["met"] is False and "reason" not in car.row


def test_the_night_survives_a_restart() -> None:
    car = Car(_at(1), ALWAYS, level=20)
    car.plug_in(_at(1), level=20)
    car.looks(_at(1), _at(5), level=20, power=0, **CHARGING)
    stored = car.stored()
    lost = stored["analysis"][why.WATCH_KEY]["stopped"]
    assert lost > 30
    again = Car(_at(5, 5), ALWAYS, databases=stored, level=20, power=0, **CHARGING)
    again.looks(_at(5, 5), _at(6, 50), level=20, power=11000, **CHARGING)
    assert again.watch["stopped"] == lost
    again.looks(_at(6, 50), _at(7, 5), level=50, power=11000, **CHARGING)
    assert again.row["reason"] == why.STOPPED


def test_the_watch_is_saved_as_the_energy_is_lost_and_not_at_every_plan() -> None:
    car = Car(_at(1), ALWAYS, level=20)
    car.plug_in(_at(1), level=20)
    car.looks(_at(1), _at(1, 30), level=20, power=11000, **CHARGING)
    assert "analysis" not in car.look(_at(1, 30), level=20, power=11000, **CHARGING).db_saves
    car.look(_at(1, 35), level=20, power=0, **CHARGING)
    assert "analysis" in car.look(_at(1, 45), level=20, power=0, **CHARGING).db_saves


@pytest.mark.parametrize("broken", [None, "text", [], {"date": 5}, {"date": "2026-10-22"}, {"date": "2026-10-22", "stopped": float("nan")}])
def test_a_broken_watch_is_dropped(broken) -> None:
    assert why.clean_watch(broken) is None


def test_reaching_the_level_forgets_what_went_wrong() -> None:
    car = Car(_at(1), ALWAYS, level=20)
    car.plug_in(_at(1), level=20)
    car.looks(_at(1), _at(2), level=20, power=0, **CHARGING)
    assert car.watch["stopped"] > 0
    car.look(_at(2), level=95, power=0, **PLUGGED_IN)
    assert car.watch["stopped"] == 0.0


# ---------------------------------------------------------------------- #
# the level at homecoming
# ---------------------------------------------------------------------- #


def _left(required: float = 50.0, **changes) -> Car:
    """Left at 07:00 with 70 %: 20 % were to be used."""
    car = Car(_at(7, 30), level=70)
    row = {"date": DAY.isoformat(), "departure": _ts(_at(7)), "target": 80.0, "required": required, "level": 70.0, "met": True, "target_met": False,
           "method": "fremsynet", "min": 30.0, "aim": required, "reason": None, **changes}
    car.engine.analysis_db["departures"] = [row]
    car.engine.economy_db["windows"] = [{"start": _ts(_at(0)), "end": _ts(_at(6, 55))}]
    car.look(_at(7, 30), level=70)
    return car


def test_the_level_at_homecoming_is_saved_with_the_minimum_of_then() -> None:
    car = _left()
    car.look(_at(15, 50), level=48)
    car.plug_in(_at(16), level=47)
    assert (car.row["home"], car.row["home_min"], car.row["reason"]) == (47.0, 30.0, None)
    [row] = car.run(_at(16, 5), car.engine.publish_analysis, level=47).attributes["analysis"]["departures"]
    assert set(row) == {"date", "time", "target", "required", "level", "met", "target_met", "home", "home_min"}


def test_below_the_minimum_at_homecoming_is_used_more_and_no_charging_fault() -> None:
    car = _left()
    car.look(_at(15, 50), level=24)
    car.plug_in(_at(16), level=22)
    assert (car.row["met"], car.row["home"], car.row["reason"]) == (True, 22.0, why.USED)


def test_a_departure_that_was_not_ready_keeps_its_charging_reason() -> None:
    car = _left(required=80.0, met=False, reason=why.STOPPED)
    car.look(_at(15, 50), level=24)
    car.plug_in(_at(16), level=22)
    assert (car.row["home"], car.row["reason"]) == (22.0, why.STOPPED)


def test_smart_keeps_why_it_was_short_of_the_recommended_level() -> None:
    """Left at 84 of 90 % because the charger stopped, with the requirement met: below the minimum at home does not hide it."""
    car = _left(reason=why.STOPPED, method="smart", aim=90.0, level=84.0)
    car.look(_at(15, 50), level=24)
    car.plug_in(_at(16), level=22)
    assert (car.row["met"], car.row["home"], car.row["reason"]) == (True, 22.0, why.STOPPED)


def test_a_trip_before_the_homecoming_is_not_used_more() -> None:
    """Work needs 50 % and work with the trip 90 %: 70 % to 10 % is the planned driving."""
    car = _left(trip=True)
    car.look(_at(15, 50), level=12)
    car.plug_in(_at(16), level=10)
    assert (car.row["home"], car.row["reason"]) == (10.0, None)


@pytest.mark.parametrize(("trip", "reason"), [(_at(13), None), (_at(20), why.USED)])
def test_a_trip_set_after_the_departure_counts_when_it_has_started(trip: datetime.datetime, reason: str | None) -> None:
    car = _left()
    car.settings = {**WORK, "trip_date_time": trip, "trip_homecoming_date_time": trip + datetime.timedelta(hours=2), "trip_range_needed": 100.0}
    car.look(_at(15, 50), level=12)
    car.plug_in(_at(16), level=10)
    assert (car.row["home"], car.row["reason"]) == (10.0, reason)


@pytest.mark.parametrize(("goto", "before"), [(_at(9), True), (_at(18), False)])
def test_the_trip_of_the_day_is_stored_with_the_departure(goto: datetime.datetime, before: bool) -> None:
    car = Car(_at(5), level=60)
    day = {"workday": True, "trip": True, "trip_goto": goto, "work_homecoming": _at(16)}
    assert car.run(_at(5), car.engine.departure_judged_on, day, 50.0).value["trip"] is before
    assert car.run(_at(5), car.engine.departure_judged_on, {**day, "trip": False}, 50.0).value["trip"] is False


def test_a_minimum_raised_during_the_day_is_not_used_more() -> None:
    car = _left()
    car.settings = {**WORK, "min_daily_battery_level": 60.0}
    car.look(_at(15, 50), level=53)
    car.plug_in(_at(16), level=52)
    assert (car.row["home"], car.row["home_min"], car.row["reason"]) == (52.0, 60.0, None)


def test_a_car_that_reports_late_is_read_again_until_it_charges() -> None:
    car = _left()
    car.plug_in(_at(16), level=70)  # still the level from the morning
    assert "home" not in car.row
    car.look(_at(16, 10), level=47, **PLUGGED_IN)
    assert car.row["home"] == 47.0
    car.look(_at(16, 20), level=46, power=11000, **CHARGING)
    car.look(_at(16, 25), level=49, power=11000, **CHARGING)
    assert car.row["home"] == 47.0


@pytest.mark.parametrize("minutes", [60, 55, 30, 10])
def test_a_level_from_the_drive_is_not_the_level_at_home(minutes: int) -> None:
    """45 % on the way, home with 27 %: 45 % would hide that it was below the minimum. The car's next report is the level."""
    car = _left()
    car.look(_at(16) - datetime.timedelta(minutes=minutes), level=45)
    car.plug_in(_at(16), level=45)
    assert "home" not in car.row
    car.look(_at(16, 10), level=27, **PLUGGED_IN)
    assert (car.row["home"], car.row["reason"]) == (27.0, why.USED)


def test_a_car_that_charges_before_it_reports_stays_empty() -> None:
    car = _left()
    car.look(_at(15, 30), level=45)
    car.plug_in(_at(16), level=45)
    car.look(_at(16, 5), level=45, power=11000, **CHARGING)
    car.look(_at(16, 10), level=28, power=11000, **CHARGING)
    car.look(_at(16, 15), level=29, **PLUGGED_IN)  # it has stopped again
    assert "home" not in car.row


def test_a_level_that_comes_long_after_the_plug_in_is_not_the_homecoming() -> None:
    car = _left()
    car.plug_in(_at(16), level=70)
    car.look(_at(16, 40), level=47, **PLUGGED_IN)
    assert "home" not in car.row


@pytest.mark.parametrize(("reported", "known"), [(_at(15, 58), True), (_at(12), False), ("unavailable", False)])
def test_the_cars_own_time_decides_when_there_is_one(reported, known: bool) -> None:
    car = _left()
    car.engine.config["ev_car"]["entity_ids"]["last_update_entity_id"] = "sensor.ev_update"
    states = {"sensor.ev_update": reported if isinstance(reported, str) else reported.replace(tzinfo=TZ).isoformat()}
    car.look(_at(15, 50), level=48, states=states)
    car.plug_in(_at(16), level=47, states=states)
    assert ("home" in car.row) is known


@pytest.mark.parametrize("state", ["unavailable", "unknown", "nan"])
def test_a_level_that_cannot_be_read_stays_empty(state: str) -> None:
    car = _left()
    car.look(_at(15, 50), level=48)
    car.plug_in(_at(16), states={LEVEL: state})
    assert "home" not in car.row


def test_charged_on_the_way_seen_in_the_level_stays_empty() -> None:
    car = _left()
    car.look(_at(10), level=40)
    car.look(_at(12), level=65)
    car.look(_at(15, 50), level=51)
    car.plug_in(_at(16), level=50)
    assert "home" not in car.row


@pytest.mark.parametrize("where", ["open", "finished", "history"])
def test_charged_in_public_stays_empty(where: str) -> None:
    car = _left()
    car.look(_at(15, 50), level=48)
    if where == "history":
        car.engine.charging_history_db[_at(12)] = {"kWh": 10.0, "kWh_from_public": 10.0, "charging_type": "public_charging"}
    else:
        car.engine.public_charging_sessions = [{"start_battery_level": 40.0, **({"end_battery_level": 41.0, "timestamp": _at(12)} if where == "finished" else {})}]
    car.plug_in(_at(16), level=47)
    assert "home" not in car.row


def test_without_the_drive_in_the_history_a_charge_on_the_way_cannot_be_ruled_out() -> None:
    car = _left()
    car.level_rows = [(_ts(_at(14)), "50")]
    car.look(_at(15, 50), level=48)
    car.plug_in(_at(16), level=47)
    assert "home" not in car.row


def test_a_car_that_was_only_moved_has_not_come_home() -> None:
    car = _left()
    car.engine.economy_db["windows"] = [{"start": _ts(_at(0)), "end": _ts(_at(7, 40))}]
    car.look(_at(7, 50), level=69)
    car.plug_in(_at(8), level=69)
    assert "home" not in car.row
    car.unplug(_at(9), level=69)
    car.look(_at(15, 50), level=48)
    car.plug_in(_at(16), level=47)
    assert car.row["home"] == 47.0


def test_only_the_first_homecoming_counts() -> None:
    car = _left()
    car.plug_in(_at(12), level=70)  # no fresh level: it stays empty
    car.unplug(_at(14), level=70)
    car.look(_at(15, 50), level=48)
    car.plug_in(_at(16), level=47)
    assert "home" not in car.row


def test_not_plugged_in_before_the_next_departure_stays_empty() -> None:
    car = _left()
    friday = DAY + datetime.timedelta(days=1)
    car.engine.analysis_db["pending_departure"] = {"date": friday.isoformat(), "departure": _ts(_at(7, 0, friday)), "target": 80.0, "required": 50.0}
    car.run(_at(7, 50, friday), car.engine.publish_analysis, level=40)
    now = _at(8, 0, friday)
    car.run(now, car.engine.charger_status_changed, "awaiting_start", "disconnected", level=38, **PLUGGED_IN)
    car.run(now, car.engine.departure_homecoming, level=38, **PLUGGED_IN)
    assert "home" not in car.row


def test_a_guest_or_a_car_that_is_away_is_not_a_homecoming() -> None:
    for states, guest in (({}, True), ({"device_tracker.ev": "not_home"}, False)):
        car = _left()
        car.look(_at(15, 50), level=48)
        car.plug_in(_at(16), level=47, states=states, guest=guest)
        car.look(_at(16, 5), level=47, states=states, guest=guest, **PLUGGED_IN)
        assert "home" not in car.row


def test_a_homecoming_across_the_change_of_the_clock() -> None:
    """Left on Saturday evening, home on Sunday morning after the clock went back: the minutes are real ones."""
    saturday, sunday = datetime.date(2026, 10, 24), datetime.date(2026, 10, 25)
    car = Car(_at(20, 0, saturday), level=70)
    car.engine.analysis_db["departures"] = [{
        "date": saturday.isoformat(), "departure": _ts(_at(19, 0, saturday)), "target": 80.0, "required": 50.0, "level": 70.0, "met": True,
        "target_met": False, "method": "fremsynet", "min": 30.0, "aim": 50.0, "reason": None,
    }]
    car.engine.economy_db["windows"] = [{"start": _ts(_at(0, 0, saturday)), "end": _ts(_at(19, 0, saturday))}]
    car.look(_at(1, 50, sunday), level=48)
    car.plug_in(_at(3, 5, sunday), level=47)
    assert car.row["home"] == 47.0


# ---------------------------------------------------------------------- #
# the table
# ---------------------------------------------------------------------- #


def _table(rows: list[dict]) -> list[str]:
    views = yaml.safe_load(template_text({}))
    views = views["views"] if isinstance(views, dict) else views
    [content] = [
        card["content"] for view in views for section in view.get("sections") or [] for card in section.get("cards") or []
        if "a.departures_met" in str(card.get("content"))
    ]

    class States:
        class sensor:  # noqa: N801
            class cjp_analysis:  # noqa: N801
                attributes = {"departures": rows, "departures_met": 0.5, "departures_count": 2}

    environment = Environment()
    environment.filters["round"] = lambda value, digits=0: round(value)  # like Home Assistant's round(0)
    lines = environment.from_string(content).render(states=States).splitlines()
    return [line.strip() for line in lines if line.strip().startswith("|")]


def test_the_table_shows_the_reason_and_the_homecoming_and_nothing_for_an_older_row() -> None:
    old = {"date": "2026-10-20", "time": "07:00", "target": 80.0, "required": 55.0, "level": 40.0, "met": False, "target_met": False}
    new = {**old, "date": "2026-10-21", "level": 70.0, "met": True, "reason": "used", "home": 22.0, "home_min": 30.0}
    header, divider, newest, oldest = _table([old, new])
    assert {line.count("|") for line in (header, divider, newest, oldest)} == {7}
    assert newest == "| 21/10 07:00 | 70 % | 80 % | 55 % ✅ | 22 % ❌ | @@departures_reason_used@@ |"
    assert oldest == "| 20/10 07:00 | 40 % | 80 % | 55 % ❌ |  |  |"


def test_every_reason_has_a_text() -> None:
    for reason in (why.LATE, why.EARLY, why.STOPPED, why.SITE, why.SLOW, why.PLAN, why.USED, why.UNKNOWN):
        row = {"date": "2026-10-21", "time": "07:00", "target": 80.0, "required": 55.0, "level": 40.0, "met": False, "reason": reason}
        assert _table([row])[-1].endswith(f"| @@departures_reason_{reason}@@ |")
