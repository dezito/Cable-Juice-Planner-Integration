"""The charges that are not the plan's usual ones, per month (engine/history/deviations.py), and the line of them in the monthly
summary (engine/control/notices.py): each kind with its icon, the kWh and the cost, only for a month the counting saw whole."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.const import CHARGING_TYPES
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.history.deviations import DEVIATION_KINDS, DEVIATION_MONTHS, deviation_kind

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, snapshot
from .test_notices import NOVEMBER, MONTHLY, Car, _history, _job, _window

METER = "sensor.charger_kwh"
EARLIER = "2026-09-01T00:00:00"  # the counting began before October


def _icon(kind: str) -> str:
    return CHARGING_TYPES[kind]["emoji"]


@pytest.mark.parametrize(
    ("types", "flags", "expected"),
    [
        ("planned", {"first_workday_preparation": True}, None),  # the plan's usual charging
        ("planned", {"trip": True, "solar": True}, "trip"),
        (["planned", "no_rule"], None, "no_rule"),
        ("manual", {"manual": True, "solar": True}, "manual"),
        ("low_battery", {"low_battery": True}, "low_battery"),
        ("planned", {"battery_health": True}, "battery_health"),
        ("charging_loss", {"charging_loss": True}, "charging_loss"),
        ("error", {"error": True}, "error"),
        # one kind for a charge: the one of the lowest priority number (error, no rule, manual, low battery, battery health, trip)
        ("planned", {"trip": True, "no_rule": True}, "no_rule"),
        ("planned", {"trip": True, "low_battery": True}, "low_battery"),
        ("public_charging", None, None),  # public charging is in the month's data already
        (None, None, None),
    ],
)
def test_the_kind_of_a_charge(types, flags, expected) -> None:
    assert deviation_kind(types, flags) == expected


def test_the_kinds_are_told_in_the_order_of_their_priority() -> None:
    assert DEVIATION_KINDS == ("error", "no_rule", "manual", "low_battery", "battery_health", "trip", "charging_loss")


def _engine() -> CJPEngine:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)), **PLUGGED_IN), engine.startup, {}).error is None
    return engine


def _charge(engine: CJPEngine, data: dict, charging_type: str, start: datetime.datetime, meter_before: float, meter_after: float) -> None:
    """One session: started with `data` of type `charging_type` and ended an hour later."""
    snap = snapshot(start, **PLUGGED_IN)
    snap.states[METER] = str(meter_before)
    assert engine.run_job(snap, engine.charging_history, data, charging_type).error is None
    snap = snapshot(start + datetime.timedelta(hours=1), **PLUGGED_IN)
    snap.states[METER] = str(meter_after)
    assert engine.run_job(snap, engine.charging_history, None, "").error is None


def test_the_ledger_starts_with_the_engine_and_a_month_is_only_known_when_the_counting_began_before_it() -> None:
    engine = _engine()
    ledger = engine.economy_db["deviations"]
    assert ledger["months"] == {} and datetime.datetime.fromisoformat(ledger["since"]) == datetime.datetime.combine(DAY, datetime.time(12, 0))
    assert engine.deviations_of_month("2026-10") is None  # begun on the 22nd: October is not known whole
    assert engine.deviations_of_month("2026-11") == {}  # a month after it: whole, and nothing was charged
    assert engine.deviations_of_month("garbage") is None
    # the ledger is kept: a second start does not move its beginning
    engine.start_deviations_ledger()
    assert engine.economy_db["deviations"] is ledger


@pytest.mark.parametrize(
    ("data", "charging_type", "kind"),
    [
        ({"Price": 1.5, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "trip": True}, "planned", "trip"),
        ({"Price": 1.5, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "manual": True}, "manual", "manual"),
        ({"Price": 1.5, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "no_rule": True}, "no_rule", "no_rule"),
        ({"Price": 1.5, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "low_battery": True}, "low_battery", "low_battery"),
        ({"Price": 1.5, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "charging_loss": True}, "charging_loss", "charging_loss"),
    ],
)
def test_a_session_that_ends_is_counted_in_its_month_by_kind(data: dict, charging_type: str, kind: str) -> None:
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    _charge(engine, data, charging_type, datetime.datetime.combine(DAY, datetime.time(13, 0)), 100.0, 105.0)
    found = engine.deviations_of_month("2026-10")
    assert list(found) == [kind]
    assert found[kind]["kwh"] == pytest.approx(5.0) and found[kind]["sessions"] == 1


def test_the_plans_usual_charging_is_not_counted_and_the_sums_add_up_per_kind() -> None:
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    usual = {"Price": 1.5, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "first_workday_preparation": True}
    trip = {**usual, "trip": True}
    _charge(engine, usual, "planned", datetime.datetime.combine(DAY, datetime.time(1, 0)), 100.0, 104.0)
    _charge(engine, trip, "planned", datetime.datetime.combine(DAY, datetime.time(3, 0)), 104.0, 108.0)
    _charge(engine, trip, "planned", datetime.datetime.combine(DAY, datetime.time(5, 0)), 108.0, 110.0)
    found = engine.deviations_of_month("2026-10")
    assert list(found) == ["trip"] and found["trip"]["sessions"] == 2 and found["trip"]["kwh"] == pytest.approx(6.0)
    assert engine.economy_db["deviations"]["months"]["2026-10"]["trip"]["kwh"] == pytest.approx(6.0)


def test_a_session_that_is_opened_again_and_ends_again_is_counted_once() -> None:
    """A restart or a reload in the same hour continues the last session (load.py): it ends again with more kWh. The month
    holds the session once, with the kWh it ended with, not both of its ends."""
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    start = datetime.datetime.combine(DAY, datetime.time(13, 0))
    trip = {"Price": 1.5, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "trip": True}
    _charge(engine, trip, "planned", start, 100.0, 105.0)
    [(key, entry)] = engine.charging_history_db.items()
    assert entry["deviation"]["kind"] == "trip" and engine.deviations_of_month("2026-10")["trip"]["kwh"] == pytest.approx(5.0)
    # what load.py does at the start: the newest entry of the current hour is the current session again
    engine.current_charging_session = entry["charging_session"]
    entry["ended"] = ">"
    snap = snapshot(start + datetime.timedelta(hours=1, minutes=30), **PLUGGED_IN)
    snap.states[METER] = "108.0"
    assert engine.run_job(snap, engine.charging_history, None, "").error is None
    found = engine.deviations_of_month("2026-10")["trip"]
    assert found["kwh"] == pytest.approx(8.0) and found["sessions"] == 1
    assert engine.charging_history_db[key]["deviation"]["kwh"] == pytest.approx(8.0)  # kept by the rebuild of the history


def test_a_session_that_is_counted_again_as_another_kind_moves_between_the_kinds() -> None:
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    key = datetime.datetime.combine(DAY, datetime.time(13, 0))
    entry = {"kWh": 4.0, "cost": 8.0, "charging_session": {"charging_type": "planned", "data": {"trip": True}}}
    engine.record_session_deviation(key, entry)
    entry["charging_session"]["data"] = {"manual": True}
    entry["kWh"], entry["cost"] = 6.0, 9.0
    engine.record_session_deviation(key, entry)
    assert engine.deviations_of_month("2026-10") == {"manual": {"kwh": 6.0, "cost": 9.0, "sessions": 1}}


def test_a_session_too_short_to_keep_is_not_counted() -> None:
    """A session under 0.1 kWh is removed from the history: it is not a charge of the month either."""
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    _charge(engine, {"Price": 1.5, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "manual": True}, "manual",
            datetime.datetime.combine(DAY, datetime.time(13, 0)), 100.0, 100.05)
    assert engine.deviations_of_month("2026-10") == {}


def test_an_entry_booked_after_the_fact_is_counted_by_its_types() -> None:
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    key = datetime.datetime.combine(DAY, datetime.time(16, 0))
    engine.record_entry_deviation(key, {"kWh": 2.2, "cost": 6.6, "charging_type": ["no_rule"]})
    engine.record_entry_deviation(key, {"kWh": 1.0, "cost": 1.8, "charging_type": ["planned"]})  # the tail of a planned entry: usual
    engine.record_entry_deviation(key, {"kWh": 0.5, "cost": 1.0, "charging_type": ["manual"]})  # the tail of a manual charge
    found = engine.deviations_of_month("2026-10")
    assert {kind: slot["kwh"] for kind, slot in found.items()} == {"no_rule": pytest.approx(2.2), "manual": pytest.approx(0.5)}
    # the tail of a trip hour: its type is "planned", the trip is in the flags of the hour of the entry it belongs to
    engine.record_entry_deviation(key, {"kWh": 1.5, "cost": 3.0, "charging_type": ["planned"]}, {"trip": True, "first_workday_preparation": True})
    assert engine.deviations_of_month("2026-10")["trip"]["kwh"] == pytest.approx(1.5)


@pytest.mark.parametrize("entry", [
    {"kWh": 0.0, "cost": 0.0, "charging_type": ["no_rule"]},
    {"kWh": float("nan"), "cost": 1.0, "charging_type": ["no_rule"]},
    {"kWh": "x", "cost": 1.0, "charging_type": ["no_rule"]},
    {"cost": 1.0, "charging_type": ["no_rule"]},
])
def test_a_charge_without_a_number_of_kwh_is_not_counted(entry: dict) -> None:
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    engine.record_entry_deviation(datetime.datetime.combine(DAY, datetime.time(16, 0)), entry)
    assert engine.deviations_of_month("2026-10") == {}


def test_a_cost_that_is_not_known_counts_the_kwh_and_no_cost() -> None:
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    engine.record_entry_deviation(datetime.datetime.combine(DAY, datetime.time(16, 0)), {"kWh": 2.0, "cost": float("nan"), "charging_type": ["no_rule"]})
    assert engine.deviations_of_month("2026-10")["no_rule"] == {"kwh": 2.0, "cost": 0.0, "sessions": 1}


def test_only_the_last_months_are_kept() -> None:
    engine = _engine()
    engine.economy_db["deviations"]["since"] = "2020-01-01T00:00:00"
    for month in range(1, 13):
        for year in (2024, 2025):
            engine.record_entry_deviation(datetime.datetime(year, month, 10, 12), {"kWh": 1.0, "cost": 1.0, "charging_type": ["manual"]})
    months = sorted(engine.economy_db["deviations"]["months"])
    assert len(months) == DEVIATION_MONTHS and months[-1] == "2025-12"


# ---------------------------------------------------------------------- #
# the line in the monthly summary
# ---------------------------------------------------------------------- #

LEDGER = {
    "since": EARLIER,
    "months": {"2026-10": {
        "no_rule": {"kwh": 68.8, "cost": 216.2, "sessions": 34},
        "manual": {"kwh": 12.0, "cost": 28.4, "sessions": 3},
        "trip": {"kwh": 43.0, "cost": 88.0, "sessions": 2},
        "error": {"kwh": 0.2, "cost": 0.5, "sessions": 1},  # under half a kWh: not told
    }},
}


def _monthly_with(car: Car, now: datetime.datetime, ledger: dict | None) -> list[dict]:
    def job() -> None:
        engine = car.engine
        engine.charging_history_db = _history()
        engine.economy_db["windows"] = [
            {**window, "start": engine._economy_ts(window["start"]), "end": engine._economy_ts(window["end"])} for window in [_window(5)]
        ]
        if ledger is not None:
            engine.economy_db["deviations"] = ledger
        engine.publish_economy({})
        engine.notify_monthly_summary()

    return _job(car, now, job)


def test_the_monthly_summary_tells_the_charges_that_were_not_the_usual_ones_with_their_icon() -> None:
    now = datetime.datetime.combine(NOVEMBER, datetime.time(12, 30))
    car = Car(now)
    _monthly_with(car, now, LEDGER)
    [notice] = car.titled(MONTHLY)
    valuta = TEXTS["ui.common.valuta"]
    labels = {kind: TEXTS[f"ui.notify_more.deviation_{kind}"] for kind in DEVIATION_KINDS}
    items = [
        TEXTS["ui.notify_more.monthly_deviation_item"].format(emoji=_icon("no_rule"), label=labels["no_rule"], kwh=69, cost="216", valuta=valuta),
        TEXTS["ui.notify_more.monthly_deviation_item"].format(emoji=_icon("manual"), label=labels["manual"], kwh=12, cost="28", valuta=valuta),
        TEXTS["ui.notify_more.monthly_deviation_item"].format(emoji=_icon("trip"), label=labels["trip"], kwh=43, cost="88", valuta=valuta),
    ]
    lines = notice["message"].split("\n")
    assert len(lines) == 4  # the month, the average price, the charges that were not the usual ones, the saving
    assert lines[2] == TEXTS["ui.notify_more.monthly_deviations"].format(list=", ".join(items))
    assert lines[3] == TEXTS["ui.notify_more.monthly_saving"].format(amount="20.00", valuta=valuta)
    for icon in (_icon("no_rule"), _icon("manual"), _icon("trip")):
        assert icon in lines[2]
    assert _icon("error") not in lines[2]


@pytest.mark.parametrize(
    "ledger",
    [
        None,  # a ledger that was just started (the default of the engine): the month began before it
        {**LEDGER, "since": "2026-10-15T00:00:00"},  # the counting began in the middle of October
        {"since": EARLIER, "months": {}},  # a whole month without such charges
        {"since": "garbage", "months": LEDGER["months"]},
        {"since": EARLIER},
    ],
    ids=["a month the counting did not see whole", "began in the month", "none to tell", "since is no time", "no months"],
)
def test_no_line_for_a_month_that_was_not_counted_whole_or_had_no_such_charges(ledger) -> None:
    now = datetime.datetime.combine(NOVEMBER, datetime.time(12, 30))
    car = Car(now)
    _monthly_with(car, now, ledger)
    [notice] = car.titled(MONTHLY)
    assert len(notice["message"].split("\n")) == 3  # the month, the average price, the saving
    assert TEXTS["ui.notify_more.monthly_deviations"].split("{")[0] not in notice["message"]


def test_half_a_kwh_is_told_as_one_not_as_zero() -> None:
    now = datetime.datetime.combine(NOVEMBER, datetime.time(12, 30))
    car = Car(now)
    _monthly_with(car, now, {"since": EARLIER, "months": {"2026-10": {"manual": {"kwh": 0.5, "cost": 1.0, "sessions": 1}}}})
    [notice] = car.titled(MONTHLY)
    assert " 1 kWh " in notice["message"].split("\n")[2] and " 0 kWh " not in notice["message"]


def test_a_currency_worth_more_than_a_krone_shows_the_cost_with_two_decimals() -> None:
    now = datetime.datetime.combine(NOVEMBER, datetime.time(12, 30))
    car = Car(now)
    car.engine.config["prices"]["price_scale"] = 0.134
    _monthly_with(car, now, {"since": EARLIER, "months": {"2026-10": {"manual": {"kwh": 12.0, "cost": 3.84, "sessions": 1}}}})
    [notice] = car.titled(MONTHLY)
    assert "(3.84 " in notice["message"].split("\n")[2]


@pytest.mark.parametrize("months", [{"2026-10": ["x"]}, {"2026-10": {"manual": "x"}}, {"2026-10": {"manual": {"kwh": "x", "cost": 1.0}}}, {"2026-10": 5}])
def test_a_damaged_ledger_never_stops_the_monthly_summary(months) -> None:
    now = datetime.datetime.combine(NOVEMBER, datetime.time(12, 30))
    car = Car(now)
    _monthly_with(car, now, {"since": EARLIER, "months": months})
    [notice] = car.titled(MONTHLY)
    assert len(notice["message"].split("\n")) == 3  # the summary without the line of deviations


def test_every_language_has_the_texts_with_the_same_placeholders() -> None:
    import json
    from pathlib import Path

    folder = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner" / "texts"
    keys = ["monthly_deviations", "monthly_deviation_item", *(f"deviation_{kind}" for kind in DEVIATION_KINDS)]
    placeholders = {"monthly_deviations": {"list"}, "monthly_deviation_item": {"emoji", "label", "kwh", "cost", "valuta"}}
    import string

    for language in ("da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"):
        notify = json.loads((folder / f"{language}.json").read_text(encoding="utf-8"))["ui"]["notify_more"]
        for key in keys:
            assert isinstance(notify.get(key), str) and notify[key].strip(), (language, key)
            found = {name for _, name, _, _ in string.Formatter().parse(notify[key]) if name}
            assert found == placeholders.get(key, set()), (language, key)


def test_a_manual_charge_without_a_price_keeps_its_kwh_and_no_cost_is_told_as_a_dash() -> None:
    """20 kWh manual with no known price: the kWh count, the cost is not 0 kr. (it is unknown), and the cost is left out of the sum."""
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    engine.record_entry_deviation(datetime.datetime.combine(DAY, datetime.time(16, 0)), {"kWh": 20.0, "cost": 0.0, "kWh_unpriced": 20.0, "charging_type": ["manual"]})
    slot = engine.deviations_of_month("2026-10")["manual"]
    assert slot["kwh"] == pytest.approx(20.0) and slot["cost"] == 0.0 and slot["kwh_unpriced"] == pytest.approx(20.0)


def test_an_entry_without_the_unpriced_key_keeps_the_slot_shape_of_before() -> None:
    engine = _engine()
    engine.economy_db["deviations"]["since"] = EARLIER
    engine.record_entry_deviation(datetime.datetime.combine(DAY, datetime.time(16, 0)), {"kWh": 2.0, "cost": 4.0, "charging_type": ["manual"]})
    assert engine.deviations_of_month("2026-10")["manual"] == {"kwh": 2.0, "cost": 4.0, "sessions": 1}


def test_the_monthly_cost_of_a_deviation_is_a_dash_only_when_none_of_its_kwh_has_a_price() -> None:
    """Full (20 of 20 kWh unpriced): a dash, never 0 kr. Partly (5 of 43): the known cost, as without unpriced kWh."""
    now = datetime.datetime.combine(NOVEMBER, datetime.time(12, 30))
    car = Car(now)
    ledger = {"since": EARLIER, "months": {"2026-10": {
        "manual": {"kwh": 20.0, "cost": 0.0, "sessions": 1, "kwh_unpriced": 20.0},
        "trip": {"kwh": 43.0, "cost": 88.0, "sessions": 2, "kwh_unpriced": 5.0},
        "no_rule": {"kwh": 68.8, "cost": 216.2, "sessions": 34},
    }}}
    _monthly_with(car, now, ledger)
    [notice] = car.titled(MONTHLY)
    valuta = TEXTS["ui.common.valuta"]
    labels = {kind: TEXTS[f"ui.notify_more.deviation_{kind}"] for kind in DEVIATION_KINDS}
    item = TEXTS["ui.notify_more.monthly_deviation_item"]
    assert item.format(emoji=_icon("manual"), label=labels["manual"], kwh=20, cost="–", valuta=valuta) in notice["message"]
    assert item.format(emoji=_icon("trip"), label=labels["trip"], kwh=43, cost="88", valuta=valuta) in notice["message"]
    assert item.format(emoji=_icon("no_rule"), label=labels["no_rule"], kwh=69, cost="216", valuta=valuta) in notice["message"]
    assert item.format(emoji=_icon("manual"), label=labels["manual"], kwh=20, cost="0", valuta=valuta) not in notice["message"]
