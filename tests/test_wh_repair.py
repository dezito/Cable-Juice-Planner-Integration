"""The repair of old charges counted from a kWh meter in Wh: which ones it corrects (engine/history/wh_repair.py), what is corrected with
them, and the repair in Home Assistant with its preview and backup (management/wh_history.py, coordinator/wh_repair.py)."""
from __future__ import annotations

import datetime
import json
import threading
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.history import wh_repair
from custom_components.cable_juice_planner.engine.history.imported import DB_KEY
from custom_components.cable_juice_planner.engine.state import JobResult
from custom_components.cable_juice_planner.management import wh_history
from custom_components.cable_juice_planner.management.backup import BACKUP_DIR, async_import
from custom_components.cable_juice_planner.management.wh_history import WH_HISTORY_ISSUE, wh_history_issue_id
from custom_components.cable_juice_planner.repairs import async_create_fix_flow
from custom_components.cable_juice_planner.utils.codec import decode, encode

from .conftest import CHARGER_KWH, OBJECT_PREFIX, async_unload_and_join
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, snapshot

NOW = datetime.datetime.combine(DAY, datetime.time(16, 20))  # 2026-10-22
HOUR = datetime.timedelta(hours=1)
PUBLIC_EMOJI = const.CHARGING_TYPES["public_charging"]["emoji"]
KWH_KEYS = ("kWh", "kWh_from_grid", "kWh_from_local_energy", "solar_kwh_of_local_energy", "powerwall_kwh_of_local_energy", "cost", "percentage")


def night(day: int, month: int = 10) -> datetime.datetime:
    return datetime.datetime(2026, month, day, 2, 0, 4)


def charge(kwh: float = 8.0, start: float = 100.0, **changes) -> dict:
    """An entry as it is when the meter is read right: 02:00 to 04:00."""
    return {
        "ended": "04:00", "emoji": "2️⃣", "percentage": round(kwh * 1.25, 1), "kWh": kwh, "kWh_from_public": 0.0, "kWh_from_grid": kwh,
        "kWh_from_local_energy": 0.0, "solar_kwh_of_local_energy": 0.0, "powerwall_kwh_of_local_energy": 0.0, "cost": round(kwh * 1.8, 3),
        "public_cost": 0.0, "unit": 1.8, "start_charger_meter": start, "end_charger_meter": start + kwh, "charging_type": ["planned"], **changes,
    }


def in_wh(entry: dict) -> dict:
    """The entry as an earlier version counted it from a meter in Wh."""
    entry = deepcopy(entry)
    for key in (*KWH_KEYS, "start_charger_meter", "end_charger_meter"):
        entry[key] = round(entry[key] * 1000, 3)
    return entry


def right(days: int = 12, first: int = 2, **changes) -> dict:
    """A charge of 8 kWh every second night, the meter going on."""
    return {night(first + 2 * i, 9): charge(start=100.0 + 8.0 * i, **changes) for i in range(days)}


def wrong(entries: dict) -> dict:
    return {key: in_wh(entry) for key, entry in entries.items()}


def _job(engine: CJPEngine, name: str, *args, now: datetime.datetime = NOW):
    """A job with the meter at 400 kWh, in the unit the engine has read it in."""
    snap = snapshot(now, **PLUGGED_IN)
    unit = (engine.charger_meter_unit or {"unit": "Wh"})["unit"]
    snap.states["sensor.charger_kwh"], snap.units["sensor.charger_kwh"] = "400000" if unit == "Wh" else "400", unit
    return engine.run_job(snap, getattr(engine, name), *args)


def _run(engine: CJPEngine, name: str, *args, **kwargs):
    result = _job(engine, name, *args, **kwargs)
    assert result.error is None, result.error
    return result.value


def made(entries: dict, since: datetime.datetime | None = None, options: dict | None = None, unit: str = "Wh") -> CJPEngine:
    """An engine whose meter is in this unit. since: when the count in kWh began (after the newest entry when it is not given)."""
    engine = CJPEngine(const.build_config({**OPTIONS, **(options or {})}), "cjp_test", TEXTS)
    _run(engine, "startup", {})
    engine.charging_history_db = deepcopy(entries)
    began = since or max((engine._entry_end_time(key, entry) for key, entry in entries.items()), default=NOW) + datetime.timedelta(seconds=1)
    factor = 0.001 if unit == "Wh" else 1.0
    engine.charger_meter_unit = {"unit": unit, "factor": factor, "kwh": 400.0}
    engine.charger_meter_source = {**engine.charger_meter_source, "since": began, "baseline": 300.0}
    engine.charger_meter_raw = {"from": None, "until": began} if unit == "Wh" else None
    engine.economy_db["solar_energy_since"] = 0.0  # (the energy of the sun was stored as energy from the first charge)
    return engine


def ts(moment: datetime.datetime) -> float:
    return moment.replace(tzinfo=snapshot(NOW).tz).timestamp()


def without_emoji(entry: dict) -> dict:
    return {key: value for key, value in entry.items() if key != "emoji"}


def measured(engine: CJPEngine, entries: dict) -> None:
    """The hourly averages the economy keeps of the sun, the house (with the car) and the charger (W), for these charges counted right."""
    hours = dict.fromkeys(range(int(ts(min(entries))) // 3600 - 24, int(ts(max(entries))) // 3600 + 48), None)
    hours = {float(hour * 3600): [0.0, 300.0, 0.0] for hour in hours}
    for key, entry in entries.items():
        start, end = (ts(moment.replace(second=0)) for moment in (key, engine._entry_end_time(key, entry)))
        span = [hour for hour in hours if hour < end and hour + 3600 > start]
        for hour in span:
            part = (min(end, hour + 3600) - max(start, hour)) / (end - start)
            sun, _house, car = hours[hour]
            sun += entry["solar_kwh_of_local_energy"] * 3600.0 / (end - start) * 1000.0  # (it shines all of the hour)
            hours[hour] = [sun, 0.0, car + entry["kWh"] * part * 1000.0]
            hours[hour][1] = hours[hour][2]
    engine.economy_db["power_hours"] = hours


def preview(engine: CJPEngine, **kwargs) -> dict:
    return _run(engine, "wh_history_preview", **kwargs)


def repair(engine: CJPEngine, **kwargs) -> dict:
    return _run(engine, "repair_wh_history", preview(engine, **kwargs)["fingerprint"], **kwargs)


def found(engine: CJPEngine, **kwargs) -> tuple[list, dict]:
    """(the charges it would correct, the doubtful ones with their reason)."""
    seen = preview(engine, **kwargs)
    return [item["start"] for item in seen["changes"]], {item["start"]: item["reason"] for item in seen["doubtful"]}


# --- which charges ------------------------------------------------------------------------------------------------------


def test_charges_counted_in_wh_become_what_they_were() -> None:
    entries = right()
    engine = made(wrong(entries))
    seen = preview(engine)
    assert [(item["kwh_before"], item["kwh_after"]) for item in seen["changes"]] == [(8000.0, 8.0)] * 12 and seen["doubtful"] == []
    assert (seen["changes"][0]["cost_before"], seen["changes"][0]["cost_after"]) == (14400.0, 14.4)
    assert engine.charging_history_db == wrong(entries)  # a look changes nothing
    assert repair(engine)["repaired"] == 12
    for key, entry in entries.items():
        assert {name: engine.charging_history_db[key][name] for name in entry if name != "emoji"} == {name: value for name, value in entry.items() if name != "emoji"}


def test_a_second_repair_finds_nothing_and_changes_nothing() -> None:
    engine = made(wrong(right()))
    repair(engine)
    before = (encode(engine.charging_history_db), encode(engine.economy_db))
    assert found(engine) == ([], {}) and _job(engine, "note_wh_history").wh_history == {"count": 0}
    assert repair(engine) == {"repaired": 0}
    assert (encode(engine.charging_history_db), encode(engine.economy_db)) == before


def test_charges_that_are_right_are_never_found() -> None:
    usual = right()
    long = {  # the most that is possible: a big car charged all night at 22 kW, a little charge, and a charge nobody booked for a week
        night(1): charge(150.0, 200.0, ended="09:00"), night(3): charge(0.2, 350.0, ended="02:05"), night(12): charge(180.0, 350.2, ended="02:10"),
    }
    for unit in ("Wh", "kWh"):
        engine = made({**usual, **long}, options={"battery_size": 100.0}, unit=unit)
        assert found(engine) == ([], {}) and _job(engine, "note_wh_history").wh_history == {"count": 0}


def test_the_charges_after_the_update_stay_as_they_are() -> None:
    old, new = wrong(right()), {night(5): charge(9.0, 300.0), night(7): charge(7.0, 309.0)}
    engine = made({**old, **new}, since=max(old) + 3 * HOUR)
    assert found(engine) == (sorted(old), {})
    repair(engine)
    assert all(engine.charging_history_db[key]["kWh"] == entry["kWh"] and engine.charging_history_db[key]["cost"] == entry["cost"] for key, entry in new.items())


def test_a_single_impossible_charge_between_usual_ones_is_a_jump_of_the_meter() -> None:
    """A kWh meter that read 0 for a moment: 5000 kWh in one charge."""
    entries = right()
    key = sorted(entries)[5]
    entries[key] = charge(5000.0, 0.0)
    for unit in ("Wh", "kWh"):
        engine = made(entries, unit=unit)
        assert found(engine) == ([], {}) and repair(engine) == {"repaired": 0} and engine.charging_history_db[key]["kWh"] == 5000.0
        # two more of them, each by itself, are no run either
        for other in (sorted(entries)[1], sorted(entries)[9]):
            engine.charging_history_db[other] = charge(6000.0, 0.0)
        assert found(engine) == ([], {})


def test_it_is_told_apart_from_the_wrong_charges_and_left_alone() -> None:
    old = wrong(right())
    jump = {night(5): charge(9.0, 300.0), night(7): charge(5000.0, 0.0), night(9): charge(9.0, 309.0)}
    engine = made({**old, **jump}, since=max(old) + 3 * HOUR)
    assert found(engine) == (sorted(old), {night(7): "alone"})
    repair(engine)
    assert engine.charging_history_db[night(7)]["kWh"] == 5000.0


def test_a_few_charges_are_enough_when_the_meter_is_known_to_be_in_wh() -> None:
    entries = wrong(right(2))
    assert len(found(made(entries))[0]) == 2
    assert found(made(entries, unit="kWh")) == ([], {})  # the meter counts in kWh now, and two charges prove nothing
    assert len(found(made(wrong(right(3)), unit="kWh"))[0]) == 3


def test_a_single_wh_charge_needs_the_meter_to_go_on_through_it() -> None:
    """Hours the charger only stood by, 30 Wh, are possible as they are (30 kWh in 9 hours)."""
    idle = {"ended": "11:00"}
    entries = {
        night(2, 9): charge(30.0, 100_000.0, **idle), night(4, 9): in_wh(charge(8.0, 100.03)), night(6, 9): charge(30.0, 108_030.0, **idle),
    }
    assert found(made(entries)) == ([night(4, 9)], {})
    entries[night(6, 9)] = charge(30.0, 200.0, **idle)
    assert found(made(entries)) == ([], {})


def test_a_charge_that_is_possible_between_wrong_ones_is_told_and_left_alone() -> None:
    entries = wrong(right())
    key = sorted(entries)[5]
    entries[key] = {**entries[key], "kWh": 60.0, "cost": 108.0, "ended": "11:00"}
    repaired, doubtful = found(made(entries))
    assert key not in repaired and len(repaired) == 11 and doubtful == {key: "possible"}


def test_a_day_with_charging_from_before_and_after_the_update_is_left_alone() -> None:
    old = wrong(right())
    day = max(old) + datetime.timedelta(days=2)
    both = charge(8009.0, 196_000.0, ended="23:00", end_charger_meter=213.0)
    engine = made({**old, day: both}, since=day + 3 * HOUR)
    assert found(engine) == (sorted(old), {day: "mixed"})
    # also when it is not known when the count in kWh began: the meter went back
    engine.charger_meter_source, engine.charger_meter_raw = {**engine.charger_meter_source, "since": None}, None
    engine.charging_history_db[day + datetime.timedelta(days=2)] = charge(8.0, 213.0)
    assert found(engine) == (sorted(old), {day: "mixed"})


def test_a_charge_that_a_thousandth_does_not_fit_either_is_left_alone() -> None:
    entries = wrong(right())
    key = sorted(entries)[5]
    entries[key] = {**entries[key], "kWh": 300_000.0, "cost": 540_000.0}  # 300 kWh in two hours
    repaired, doubtful = found(made(entries))
    assert len(repaired) == 11 and doubtful == {key: "implausible"}


def test_a_charge_that_is_open_or_has_just_ended_waits() -> None:
    entries = {**wrong(right()), DAY_MORNING: {**in_wh(charge()), "ended": "16:00"}, NOW - datetime.timedelta(minutes=10): {**in_wh(charge()), "ended": ">"}}
    repaired, _ = found(made(entries, since=NOW))
    assert len(repaired) == 12 and max(repaired) < DAY_MORNING


DAY_MORNING = datetime.datetime.combine(DAY, datetime.time(14, 0))


def test_nothing_is_judged_while_the_meter_is_not_settled() -> None:
    engine = made(wrong(right()))
    engine.charger_meter_source = {**engine.charger_meter_source, "entity_id": "sensor.another", "registry_id": "x"}
    with patch.object(type(engine), "charger_meter_pending", return_value=True):
        assert preview(engine) is None and _job(engine, "note_wh_history").wh_history is None
        assert _run(engine, "repair_wh_history", "") == {"repaired": 0}


def test_public_charging_and_imported_charges_are_not_touched() -> None:
    public = {
        "ended": "12:00", "emoji": "🔌", "percentage": 40.0, "kWh": 30.0, "kWh_from_public": 30.0, "kWh_from_local_energy": 0.0,
        "solar_kwh_of_local_energy": 0.0, "powerwall_kwh_of_local_energy": 0.0, "cost": 120.0, "public_cost": 120.0, "unit": 4.0,
        "charging_type": "public_charging", "start_charger_meter": 116_000.0, "end_charger_meter": 116_000.0,
    }
    at, odd = night(7, 9) + 9 * HOUR, night(9, 9) + 9 * HOUR
    old = {k: v for k, v in public.items() if k not in ("kWh_from_public", "public_cost")}  # as the first versions wrote it
    engine = made({**wrong(right()), at: public, odd: {**old, "kWh": 9000.0}})
    imported = {datetime.datetime(2026, 8, 1, 20, 0): {"kWh": 9000.0, "end": datetime.datetime(2026, 8, 1, 22, 0), "cost": 9.0, "emoji": "📥", "charging_type": ["imported"], "unit": 1.0}}
    engine.analysis_db[DB_KEY] = deepcopy(imported)
    assert len(found(engine)[0]) == 12 and found(engine)[1] == {}
    repair(engine)
    assert engine.charging_history_db[at]["kWh"] == 30.0 and engine.charging_history_db[odd]["kWh"] == 9000.0 and engine.analysis_db[DB_KEY] == imported


def test_the_public_part_of_a_day_is_kept() -> None:
    entries = right()
    key = sorted(entries)[3]
    home = entries[key]
    day = {
        **in_wh(home), "kWh": 8030.0, "kWh_from_public": 30.0, "cost": 14520.0, "public_cost": 120.0, "percentage": 10040.0, "ended": "20:00",
        "charging_type": ["planned", "public_charging"], "unit": 1.808,
    }
    engine = made({**wrong(entries), key: day})
    repair(engine)
    entry = engine.charging_history_db[key]
    assert (entry["kWh"], entry["kWh_from_public"], entry["kWh_from_grid"], entry["cost"], entry["public_cost"]) == (38.0, 30.0, 8.0, 134.4, 120.0)
    assert entry["unit"] == pytest.approx(134.4 / 38.0, abs=0.001) and entry["percentage"] == pytest.approx(47.5, abs=0.1)


def test_kwh_without_a_price_stay_without_a_price() -> None:
    entries = right()
    key = sorted(entries)[3]
    entries[key].update(cost=0.0, unit=0.0)
    old = wrong(entries)
    old[key]["kWh_unpriced"] = 8000.0
    engine = made(old)
    change = preview(engine)["changes"][3]
    assert change["cost_before"] is None and change["cost_after"] is None  # unknown, not free
    repair(engine)
    assert engine.charging_history_db[key]["kWh_unpriced"] == 8.0 and engine.charging_history_db[key]["cost"] == 0.0


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ((4000.0, 3000.0, 1000.0), (4.0, 3.0, 1.0)),  # booked as a share of the kWh: 1000 times too high too
        ((4.0, 3.0, 1.0), (4.0, 3.0, 1.0)),  # from the power of the sun: right already
        ((8.4, 6.3, 2.1), (8.0, 6.0, 2.0)),  # from the power too, more than the meter shows
        ((20.0, 20.0, 0.0), (0.02, 0.02, 0.0)),  # a small share
        ((8000.0, 8000.0, 0.0), (8.0, 8.0, 0.0)),  # only the sun
    ],
)
def test_the_share_of_the_sun(stored: tuple, expected: tuple) -> None:
    """The entry does not say in which of the two ways it was booked: the hours of the sun and the car do."""
    entries = right()
    key = sorted(entries)[3]
    names = ("kWh_from_local_energy", "solar_kwh_of_local_energy", "powerwall_kwh_of_local_energy")
    entries[key].update(zip(names, expected))
    hours, entries = entries, wrong(entries)
    key = sorted(entries)[3]
    names = ("kWh_from_local_energy", "solar_kwh_of_local_energy", "powerwall_kwh_of_local_energy")
    entries[key].update(zip(names, stored), kWh_from_grid=8000.0 - stored[0])
    engine = made(entries)
    measured(engine, hours)
    repair(engine)
    entry = engine.charging_history_db[key]
    assert tuple(entry[name] for name in names) == expected and entry["kWh_from_grid"] == 8.0 - expected[0]


@pytest.mark.parametrize(
    ("local", "ended", "sun"),
    [
        (4.0, "02:59", None),  # 4 kWh, or a share of 0.004 kWh: both fit, and nothing tells
        (4000.0, "04:00", None),  # of two sessions one can be the other way
        (4.0, "02:59", 2.0),  # the sun gave neither
        (4003.0, "04:00", 7.0),  # both in one entry: 4 kWh as a share and 3 kWh from the power
    ],
)
def test_a_charge_whose_sun_is_not_certain_is_left_alone(local: float, ended: str, sun: float | None) -> None:
    hours = right(ended=ended)
    key = sorted(hours)[3]
    entries = wrong(hours)
    entries[key].update(kWh_from_local_energy=local, solar_kwh_of_local_energy=local, kWh_from_grid=8000.0 - local)
    engine = made(entries)
    if sun is not None:
        hours[key].update(solar_kwh_of_local_energy=sun)
        measured(engine, hours)
    repaired, doubtful = found(engine)
    assert len(repaired) == 11 and doubtful == {key: "local"}
    repair(engine)
    assert without_emoji(engine.charging_history_db[key]) == without_emoji(entries[key])


def test_the_hours_of_the_sun_need_to_be_whole_and_fit_the_charge() -> None:
    hours = right(ended="02:59", kWh_from_local_energy=4.0, solar_kwh_of_local_energy=4.0, kWh_from_grid=4.0)
    entries = wrong(hours)
    for entry in entries.values():
        entry.update(kWh_from_local_energy=4.0, solar_kwh_of_local_energy=4.0)
    engine = made(entries)
    measured(engine, hours)
    keys = sorted(entries)
    for key, values in ((keys[1], None), (keys[2], [4000.0, 8.0, 8.0]), (keys[3], [4000.0, None, 8000.0])):  # (8 W: a sensor in kW)
        hour = ts(key) // 3600 * 3600
        if values is None:
            del engine.economy_db["power_hours"][hour]
        else:
            engine.economy_db["power_hours"][hour] = values
    assert found(engine) == ([key for key in keys if key not in keys[1:4]], dict.fromkeys(keys[1:4], "local"))


def test_a_small_share_of_the_sun_is_not_taken_for_all_of_the_charge() -> None:
    """Booked as a share of the kWh: 20 of "8000 kWh" is 0.02 kWh, also when 20 kWh is less than the charger could give. The sun and
    the home battery never give more than the car used, so 20 can't be what they gave to a charge of 8 kWh."""
    entries = wrong(right(ended="02:59"))
    key = sorted(entries)[3]
    entries[key].update(kWh_from_local_energy=20.0, solar_kwh_of_local_energy=20.0, kWh_from_grid=7980.0)
    engine = made(entries)
    repair(engine)
    entry = engine.charging_history_db[key]
    assert (entry["kWh"], entry["kWh_from_local_energy"], entry["solar_kwh_of_local_energy"], entry["kWh_from_grid"]) == (8.0, 0.02, 0.02, 7.98)


@pytest.mark.parametrize(
    ("ended", "kwh", "stored", "gave", "expected"),
    [
        ("12:20", 3.667, 11.0, 3.667, 3.667),  # only the sun: 11 kW for 20 minutes
        ("12:20", 3.667, 4.0, 1.333, 1.333),  # a part of it: 4 kW
        ("12:20", 3.667, 4.0, 2.5, None),  # the hours do not say the same
        ("12:20", 3.667, 11.0, None, None),  # nothing tells it
        ("14:00", 22.0, 8.0, 8.0, 8.0),  # two whole hours: a kW is a kWh
        ("13:20", 14.667, 8.0, 5.333, None),  # 4 kW in each of two sessions: how long each was is not known any more
        ("13:30", 16.5, 8.0, 6.0, None),  # nor when the hours are close to it
        ("12:20", 3.667, 3000.0, 3.0, None),  # no power of a charger: a share of the kWh
        ("12:20", 3.667, 0.04, None, 0.04),  # so little that it does not matter
    ],
)
@pytest.mark.parametrize("marker", ["later", "none"])
def test_the_sun_of_a_charge_from_before_it_was_stored_as_energy(
        marker: str, ended: str, kwh: float, stored: float, gave: float | None, expected: float | None) -> None:
    """The first versions stored the average power in kW as if it was kWh: a number larger than the charge is not a share of it then."""
    key = datetime.datetime(2026, 9, 9, 12, 0, 4)
    hours = {**right(), key: charge(kwh, 128.0, ended=ended)}
    entries = wrong(hours)
    entries[key].update(kWh_from_local_energy=stored, solar_kwh_of_local_energy=stored)
    engine = made(entries)
    if marker == "later":
        engine.economy_db["solar_energy_since"] = ts(key + HOUR)
    else:
        del engine.economy_db["solar_energy_since"]
    if gave is not None:
        hours[key].update(kWh_from_local_energy=gave, solar_kwh_of_local_energy=gave)
        measured(engine, hours)
    if expected is None:
        assert found(engine)[1] == {key: "local"}
        return
    repair(engine)
    entry = engine.charging_history_db[key]
    assert entry["kWh"] == kwh and entry["kWh_from_local_energy"] == entry["solar_kwh_of_local_energy"] == pytest.approx(expected, abs=0.001)


def test_the_sun_without_its_own_number_is_the_sun() -> None:
    """The PyScript version first kept one number: the power the sun had to spare, also more than the car took."""
    key = datetime.datetime(2026, 9, 9, 12, 0, 4)
    hours = {**right(), key: charge(3.667, 128.0, ended="12:20", kWh_from_local_energy=3.667, solar_kwh_of_local_energy=3.667)}
    entries = wrong(hours)
    entries[key]["kWh_from_local_energy"] = 14.0
    del entries[key]["solar_kwh_of_local_energy"], entries[key]["powerwall_kwh_of_local_energy"]
    engine = made(entries)
    engine.economy_db["solar_energy_since"] = ts(NOW)
    assert found(engine)[1] == {key: "local"}
    measured(engine, hours)
    repair(engine)
    assert engine.charging_history_db[key]["kWh_from_local_energy"] == 3.667


def test_a_charge_of_less_than_a_minute_has_the_power_of_the_sun() -> None:
    """Its length is not known, so its power is still stored as if it lasted an hour (calc_local_energy_kwh)."""
    key = datetime.datetime(2026, 9, 9, 12, 0, 4)
    entries = wrong({**right(), key: charge(0.18, 128.0, ended="12:00")})
    entries[key].update(kWh_from_local_energy=11.0, solar_kwh_of_local_energy=11.0)
    repaired, doubtful = found(made(entries))
    assert len(repaired) == 12 and doubtful == {key: "local"}


def test_a_meter_that_begins_again_three_times_is_no_meter_in_wh() -> None:
    """A meter in kWh that shows 0 for a moment at the start of three charges in a row: each of them has the whole count."""
    entries = right()
    keys = sorted(entries)
    for i, key in enumerate(keys[4:7]):
        entries[key].update(charge(5010.0 + 8.0 * i, 0.0))
    engine = made(entries, unit="kWh")
    assert found(engine) == ([], {}) and repair(engine) == {"repaired": 0}
    # the same in one entry for a day, whose readings do not hold what it charged
    entries = right()
    for i, key in enumerate(keys[4:7]):
        entries[key].update(charge(5010.0, 5010.0 * i), kWh=10_020.0, ended="23:00")
    assert found(made(entries, unit="kWh")) == ([], {})
    # and without the readings nothing tells it
    entries = wrong(right())
    for entry in entries.values():
        del entry["start_charger_meter"], entry["end_charger_meter"]
    assert found(made(entries, unit="kWh")) == ([], {})
    assert len(found(made(entries))[0]) == 12  # (unless it is known)


def test_only_the_charges_the_meter_goes_on_through_are_three_in_a_row() -> None:
    entries = wrong(right())
    keys = sorted(entries)
    for key in keys[:2]:  # two before another meter took over
        entries[key].update(start_charger_meter=entries[key]["start_charger_meter"] + 9e6, end_charger_meter=entries[key]["end_charger_meter"] + 9e6)
    assert found(made(entries, unit="kWh")) == (keys[2:], dict.fromkeys(keys[:2], "alone"))


def test_a_day_that_holds_less_than_the_meter_counted_is_left_alone() -> None:
    """On a shared charger a charge whose reading was missing is booked from the charger's power, in real kWh: 8, and the meter went on with
    8000. Merged with the other charge of the day it is 8008."""
    entries = wrong(right())
    key = sorted(entries)[-1]
    entries[key].update(kWh=8008.0, kWh_from_grid=8008.0, ended="20:00", end_charger_meter=entries[key]["start_charger_meter"] + 16_000.0)
    repaired, doubtful = found(made(entries))
    assert len(repaired) == 11 and doubtful == {key: "gap"}
    entries[key]["end_charger_meter"] -= 7_500.0  # (the seconds between two sessions, which no session booked)
    assert found(made(entries)) == (sorted(entries), {})


def test_a_day_whose_public_charge_is_not_kept_apart_is_left_alone() -> None:
    """The first versions did not write how much of a day was public: its kWh and its price are right, and are in the same sums."""
    entries = wrong(right())
    for i, named in ((3, {"charging_type": ["planned", "public_charging"]}), (6, {"emoji": f"2️⃣ {PUBLIC_EMOJI}"})):
        entry = entries[sorted(entries)[i]]
        entry.update(kWh=8030.0, cost=14520.0, ended="20:00", **named)
        del entry["kWh_from_public"], entry["public_cost"]
    days = sorted(entries)[3::3][:2]
    engine = made(entries)
    repaired, doubtful = found(engine)
    assert len(repaired) == 10 and doubtful == dict.fromkeys(days, "public")
    repair(engine)
    for day in days:  # (the table writes an emoji and a 0 for what is missing)
        assert {name: engine.charging_history_db[day][name] for name in entries[day] if name != "emoji"} == without_emoji(entries[day])


def test_a_jump_before_another_meter_was_chosen_is_not_counted_in_wh() -> None:
    """The history is right, and its meter was in kWh. Then the user chose a meter in Wh, so the count began again."""
    entries = right()
    entries[max(entries)].update(charge(5000.0, 0.0))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    _run(engine, "startup", {})
    engine.charging_history_db = deepcopy(entries)
    engine.charger_meter_unit = {"unit": "Wh", "factor": 0.001, "kwh": 400.0}
    engine.charger_meter_source = {**engine.charger_meter_source, "since": max(entries) + 5 * HOUR, "baseline": 400.0}
    assert found(engine) == ([], {}) and repair(engine) == {"repaired": 0}
    assert engine.charging_history_db[max(entries)]["kWh"] == 5000.0
    # the same with a later update to this version: what was counted in Wh is what came after that other meter
    engine.charger_meter_raw = {"from": max(entries) + 5 * HOUR, "until": max(entries) + 9 * HOUR}
    assert found(engine) == ([], {})
    engine.charger_meter_raw["from"] = None
    assert found(engine) == ([max(entries)], {})


def test_the_update_notes_what_was_counted_in_wh_and_keeps_it() -> None:
    entries = wrong(right(2))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = _job(engine, "startup", {"charging_history": deepcopy(entries)})
    assert result.error is None and result.wh_history["count"] == 2  # two are enough only because it is known
    raw = engine.charger_meter_raw
    assert raw["from"] is None and raw["until"] > max(entries)
    again = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    again.charger_meter_raw_load(json.loads(json.dumps(engine.charger_meter_raw_state())))
    assert again.charger_meter_raw == raw
    for broken in (None, {}, [], {"from": None, "until": "x"}, {"from": "x", "until": raw["until"].isoformat()}):
        again.charger_meter_raw_load(broken)
        assert again.charger_meter_raw is None, broken
    # a kWh meter has no such entries
    plain = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(NOW, **PLUGGED_IN)
    snap.states["sensor.charger_kwh"], snap.units["sensor.charger_kwh"] = "400", "kWh"
    assert plain.run_job(snap, plain.startup, {"charging_history": right(2)}).error is None and plain.charger_meter_raw is None


def test_a_guests_charges_came_from_the_same_meter() -> None:
    entries = right()
    key = sorted(entries)[3]
    entries[key].update(guest=True, percentage=0.0)
    engine = made(wrong(entries))
    repair(engine)
    assert engine.charging_history_db[key]["kWh"] == 8.0 and engine.charging_history_db[key]["guest"] is True and engine.charging_history_db[key]["percentage"] == 0.0


def test_the_meter_the_count_goes_on_from_keeps_its_reading() -> None:
    """Without a known start of the count in kWh the next charge is counted from the newest entry: its readings are not changed."""
    entries = wrong(right())
    engine = made(entries, unit="kWh")
    engine.charger_meter_source = {**engine.charger_meter_source, "since": None, "baseline": None}
    chain = (engine.last_metered_key(), engine.charging_history_db[engine.last_metered_key()]["end_charger_meter"])
    assert repair(engine)["repaired"] == 12
    keys = sorted(engine.charging_history_db)
    assert (engine.last_metered_key(), engine.charging_history_db[keys[-1]]["end_charger_meter"]) == chain
    assert engine.charging_history_db[keys[0]]["end_charger_meter"] == 108.0 and engine.charging_history_db[keys[-1]]["kWh"] == 8.0


# --- what is calculated from them ---------------------------------------------------------------------------------------

PRICES = {hour: 0.5 + (hour % 24) * 0.1 for hour in range(24)}
SOLAR = {"production_entity_id": "sensor.solar"}


def calculated(entries: dict, options: dict | None = None, hours: dict | None = None, **kwargs) -> CJPEngine:
    """An engine that compared the connections, priced the solar energy and counted the deviations from these entries. hours: the same
    charges counted right, for the hours of the sun."""
    engine = made(entries, options=options, **kwargs)
    snap_ts = lambda moment: moment.replace(tzinfo=snapshot(NOW).tz).timestamp()  # noqa: E731
    windows = [{"start": snap_ts(key - 8 * HOUR), "end": snap_ts(key + 5 * HOUR)} for key in sorted(entries) if key.hour == 2]
    first, last = windows[0]["start"] // 3600 * 3600, windows[-1]["end"]
    prices = {first + i * 3600.0: PRICES[i % 24] for i in range(int((last - first) / 3600) + 2)}
    engine.economy_db = {**engine.economy_db, "windows": windows, "deviations": {"since": "2026-08-01T00:00:00", "months": {}}, "solar_ledger": {}}
    if hours is not None:
        measured(engine, hours)
    _run(engine, "economy_update", {"prices": prices, "odometer_months": {"2026-09": 1500.0}})
    for key, entry in entries.items():
        engine.run_job(snapshot(NOW), engine._record_deviation, key, "manual", entry["kWh"], entry["cost"])
        solar = entry["solar_kwh_of_local_energy"]
        engine.economy_db["solar_ledger"][str(int(snap_ts(key)))] = {
            "start": snap_ts(key), "end": snap_ts(key) + 7200.0, "month": "2026-09", "outcome": "counted", "solar_kwh": solar,
            "grid_cost": round(solar * 1.5, 4), "sell_value": round(solar * 0.5, 4), "powerwall_kwh": entry["powerwall_kwh_of_local_energy"],
        }
    _run(engine, "_show_wh_history")
    _run(engine, "_show_wh_history")  # (the days are merged now: the split between day and night counts a merged day at its start)
    return engine


def shown(engine: CJPEngine) -> dict:
    attributes = engine.sensor_attrs
    what_if = deepcopy(attributes["what_if_solar"]["result"])
    what_if.pop("computed_at")
    return {
        "history": attributes["charging_history"]["history"], "economy": {key: attributes["economy"][key] for key in ("months", "total", "subscription_total")},
        "economy_state": engine.sensor_states["economy"], "what_if_solar": what_if, "expenses": {k: v for k, v in engine.battery_level_expenses.items() if isinstance(k, str)},
        "deviations": {k: v for k, v in engine.economy_db["deviations"].items() if k != "in_kwh"}, "windows": engine.economy_db["windows"], "ledger": engine.economy_db["solar_ledger"],
    }


@pytest.mark.parametrize("merged", [False, True])
def test_everything_calculated_from_the_charges_is_as_if_they_had_been_counted_right(merged: bool) -> None:
    """The same charges counted right and counted in Wh: after the repair nothing tells them apart. merged: a second charge every day, so
    the history has one entry for the day, and no longer the charges the connections were compared with."""
    entries = right()
    if merged:
        for i, key in enumerate(sorted(entries)):
            entries[key]["end_charger_meter"] = entries[key]["start_charger_meter"] + 5.0
            entries[key].update(kWh=5.0, kWh_from_grid=5.0, cost=9.0, percentage=6.2)
            entries[key + 12 * HOUR] = charge(3.0, 105.0 + 8.0 * i, ended="15:30")
    for key in sorted(entries)[::6 if merged else 3]:  # (charges at night, which are larger than this)
        entries[key].update(kWh_from_local_energy=4.0, solar_kwh_of_local_energy=3.0, powerwall_kwh_of_local_energy=1.0, kWh_from_grid=entries[key]["kWh"] - 4.0)
    as_it_should_be = shown(calculated(entries, SOLAR, entries))
    engine = calculated(wrong(entries), SOLAR, entries)
    before = shown(engine)
    assert before["economy"]["total"]["kwh"] == 96_000.0 and all(before[name] != as_it_should_be[name] for name in ("history", "economy", "windows", "ledger", "deviations"))
    assert as_it_should_be["economy"]["total"]["windows"] == 12 and as_it_should_be["economy"]["months"][0]["price_per_km"]
    result = repair(engine)
    assert result["left_out_windows"] == 0 and len(engine.charging_history_db) == result["repaired"] == (15 if merged else 12)  # (the newest days are not merged)
    after = shown(engine)
    for name, value in as_it_should_be.items():
        if name == "windows":
            for window, good in zip(after[name], value, strict=True):
                assert window == pytest.approx(good, abs=0.002)
        elif name == "economy":
            for key in ("kwh", "cost", "daily", "lowest", "average", "achieved", "windows", "scored_windows"):
                assert after[name]["total"][key] == pytest.approx(value["total"][key], abs=0.03), key
            for month, good in zip(after[name]["months"], value["months"], strict=True):  # (three decimals of 1000 times as much were kept)
                assert {k: v for k, v in month.items() if isinstance(v, (int, float))} == pytest.approx({k: v for k, v in good.items() if isinstance(v, (int, float))}, abs=0.03)
        elif name == "economy_state":
            assert after[name] == pytest.approx(value, abs=0.03)
        else:
            assert after[name] == value, name


def test_a_connection_whose_prices_are_gone_is_left_out_or_compared_again() -> None:
    engine = calculated(wrong(right()))
    engine.economy_db["prices_history"], engine.economy_db["prices"] = {}, {}
    unmerged = deepcopy(engine)
    assert repair(engine)["left_out_windows"] == 0  # the history still has its charges: compared again when the recorder has the prices
    assert all("achieved" not in window and "lowest" not in window for window in engine.economy_db["windows"])
    for window in unmerged.economy_db["windows"]:
        window["kwh"] += 500.0  # (the history is merged, and is not what it was compared with)
    assert repair(unmerged)["left_out_windows"] == 12
    assert all(window["kwh"] == 0.0 and "lowest" not in window for window in unmerged.economy_db["windows"])
    assert unmerged.sensor_attrs["economy"]["total"]["windows"] == 0


def test_a_month_with_both_is_not_told_by_the_monthly_summary() -> None:
    old = wrong(right())
    engine = calculated({**old, night(28, 9): charge(9.0, 300.0), night(2): charge(9.0, 309.0)}, since=max(old) + 3 * HOUR)
    october = deepcopy(engine.economy_db["deviations"]["months"]["2026-10"])
    repair(engine)
    ledger = engine.economy_db["deviations"]
    assert ledger["months"] == {"2026-10": october} and engine.deviations_of_month("2026-09") is None and engine.deviations_of_month("2026-10") == october


def test_a_small_charge_outside_the_plan_is_corrected_with_the_others() -> None:
    """A forced charge of 50 Wh, "50 kWh", that is a part of a day that is corrected: its own count in the monthly summary goes with it."""
    engine = made(wrong(right()))
    engine.economy_db["deviations"] = {"since": "2026-08-01T00:00:00", "months": {"2026-09": {
        "low_battery": {"kwh": 50.0, "cost": 90.0, "sessions": 1}, "manual": {"kwh": 8000.0, "cost": 14400.0, "sessions": 1, "kwh_unpriced": 30.0},
    }}}
    repair(engine)
    assert engine.deviations_of_month("2026-09") == {
        "low_battery": {"kwh": 0.05, "cost": 0.09, "sessions": 1}, "manual": {"kwh": 8.0, "cost": 14.4, "sessions": 1, "kwh_unpriced": 0.03},
    }


def test_an_economy_that_was_stored_without_its_charges_is_not_corrected_twice() -> None:
    """Home Assistant stopped between the two files: the charges are corrected again, and the economy is right already."""
    engine = calculated(wrong(right()), SOLAR)
    charges = deepcopy(engine.charging_history_db)
    repair(engine)
    economy, after = deepcopy(engine.economy_db), shown(engine)
    engine.charging_history_db = charges
    assert repair(engine)["repaired"] == 12
    assert engine.economy_db["deviations"] == economy["deviations"] and engine.economy_db["windows"] == economy["windows"] and shown(engine) == after


@pytest.mark.parametrize(("ways", "expected"), [((True, True), 0.008), ((False, False), 8.0), ((True, False), None)])
def test_the_economy_has_the_same_sun_as_the_charges(ways: tuple, expected: float | None) -> None:
    """A connection whose charges are merged by now. Its length allows much more energy than the charge's did."""
    entries = right(ended="02:59")
    first, second = sorted(entries)[3:5]
    old = wrong(entries)
    for key, share in zip((first, second), ways):
        kwh = 0.004 if share else 4.0
        entries[key].update(kWh_from_local_energy=kwh, solar_kwh_of_local_energy=kwh, kWh_from_grid=8.0 - kwh)
        old[key].update(kWh_from_local_energy=4.0, solar_kwh_of_local_energy=4.0, kWh_from_grid=7996.0)
    engine = made(old)
    # (the hours of the sun of the one day say nothing about the other)
    measured(engine, entries)
    window = {"start": ts(first) - 3600.0, "end": ts(second) + 7200.0, "kwh": 16_500.0, "achieved": 29_700.0, "average": 29_700.0, "daily": 1.0, "lowest": 1.0, "local_kwh": 8.0}
    engine.economy_db["windows"] = [window]
    engine.economy_db["prices"] = {ts(first) // 3600 * 3600 + i * 3600.0: 1.8 for i in range(-3, 60)}
    repair(engine)
    [window] = engine.economy_db["windows"]
    assert window["kwh"] == 16.5 and window.get("local_kwh") == expected


@pytest.mark.parametrize(("stored", "gave", "expected"), [(11.0, 3.667, 4.0), (4.0, 1.333, None)])
def test_the_economy_does_not_keep_a_power_as_energy(stored: float, gave: float, expected: float | None) -> None:
    """A connection from before the sun was stored as energy, whose charges can't be found one by one any more: only when the sun gave all
    of them is it known how much it gave to the connection (here 4 kWh)."""
    key = datetime.datetime(2026, 9, 9, 12, 0, 4)
    hours = {**right(), key: charge(3.667, 128.0, ended="12:20", kWh_from_local_energy=gave, solar_kwh_of_local_energy=gave)}
    old = wrong(hours)
    old[key].update(kWh_from_local_energy=stored, solar_kwh_of_local_energy=stored)
    engine = made(old)
    engine.economy_db["solar_energy_since"] = ts(NOW)
    measured(engine, hours)
    window = {"start": ts(key) - 3600.0, "end": ts(key) + 7200.0, "kwh": 4_000.0, "achieved": 7_200.0, "average": 7_200.0, "daily": 1.0, "lowest": 1.0, "local_kwh": stored}
    engine.economy_db["windows"] = [window]
    engine.economy_db["prices"] = {ts(key) // 3600 * 3600 + i * 3600.0: 1.8 for i in range(-3, 6)}
    repair(engine)
    [window] = engine.economy_db["windows"]
    assert window["kwh"] == 4.0 and window.get("local_kwh") == expected


def test_the_saved_what_if_results_go() -> None:
    engine = made(wrong(right()))
    kept = {"status": "ok", "comparable": True}
    engine.economy_db.update(what_if=dict(kept), what_if_no_solar=dict(kept), what_if_settings=dict(kept), what_if_attempt={"status": "ok"})
    assert repair(engine)["what_if_dropped"] is True
    assert "what_if" not in engine.economy_db and "what_if_no_solar" not in engine.economy_db and "what_if_attempt" not in engine.economy_db
    assert engine.economy_db["what_if_settings"] == kept  # it does not read the charging history
    assert engine.sensor_attrs["what_if"]["result"] is None


def test_a_repair_that_fails_changes_nothing() -> None:
    engine = calculated(wrong(right()))
    before = (encode(engine.charging_history_db), encode(engine.economy_db), shown(engine))
    with patch.object(type(engine), "_repair_wh_solar_ledger", side_effect=RuntimeError("boom")):
        result = _job(engine, "repair_wh_history", preview(engine)["fingerprint"])
    assert str(result.error) == "boom"
    assert (encode(engine.charging_history_db), encode(engine.economy_db), shown(engine)) == before


def test_only_what_was_shown_is_corrected() -> None:
    engine = made(wrong(right()))
    seen = preview(engine)["fingerprint"]
    del engine.charging_history_db[max(engine.charging_history_db)]
    before = encode(engine.charging_history_db)
    assert _run(engine, "repair_wh_history", seen) == {"repaired": 0} and encode(engine.charging_history_db) == before


def test_the_start_and_the_end_of_an_hour_say_what_is_found() -> None:
    entries = wrong(right())
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    result = _job(engine, "startup", {"charging_history": deepcopy(entries)})
    expected = {"count": 12, "first": min(entries), "last": max(entries)}
    assert result.error is None and result.wh_history == expected  # the first start after the update: the unit was just read
    assert _job(engine, "hour_end", now=NOW.replace(minute=59)).wh_history == expected
    assert JobResult().wh_history is None and _job(engine, "charge_if_needed").wh_history is None


# --- in Home Assistant --------------------------------------------------------------------------------------------------


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Path:
    hass.config.config_dir = str(tmp_path)
    return tmp_path


def _issue(hass: HomeAssistant, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, wh_history_issue_id(entry.entry_id))


async def _old_charges(hass: HomeAssistant, entry) -> dict:
    """The charging history of an instance that counted in Wh, ending two days ago, and stored."""
    coordinator = entry.runtime_data
    today = dt_util.now().replace(tzinfo=None, hour=2, minute=0, second=4, microsecond=0)
    history = {today - datetime.timedelta(days=2 * i + 2): in_wh(charge(start=300.0 - 8.0 * i)) for i in range(6)}
    hass.states.async_set(CHARGER_KWH, "400000", {"unit_of_measurement": "Wh", "device_class": "energy"})
    engine = coordinator.engine
    engine.charging_history_db = deepcopy(history)
    engine.charger_meter_unit = {"unit": "Wh", "factor": 0.001, "kwh": 400.0}
    engine.charger_meter_source = {**engine.charger_meter_source, "since": max(history) + 3 * HOUR, "baseline": 400.0}
    engine.charger_meter_raw = {"from": None, "until": max(history) + 3 * HOUR}
    await coordinator.async_run_job("charging_history_combine_and_set")
    await coordinator.async_run_job("publish_economy")
    await coordinator.async_run_job("note_wh_history")
    engine.mark_dirty("economy")
    await coordinator.async_run_job("save_charging_history")
    return deepcopy(engine.charging_history_db)


async def _open(hass: HomeAssistant, entry):
    issue = _issue(hass, entry)
    flow = await async_create_fix_flow(hass, issue.issue_id, issue.data)
    flow.hass, flow.handler, flow.context, flow.flow_id = hass, DOMAIN, {"issue_id": issue.issue_id}, "test"
    return flow, await flow.async_step_init()


def _backups(config_dir: Path) -> list[Path]:
    folder = config_dir / BACKUP_DIR
    return [path for path in folder.iterdir() if "before_wh_repair" in path.name] if folder.is_dir() else []


async def test_there_is_no_repair_without_wrong_charges(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    await loaded_entry.runtime_data.async_run_job("note_wh_history")
    assert _issue(hass, loaded_entry) is None


async def test_the_repair_shows_the_charges_backs_up_and_corrects_them(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    before = await _old_charges(hass, loaded_entry)
    coordinator = loaded_entry.runtime_data
    issue = _issue(hass, loaded_entry)
    assert issue is not None and issue.is_fixable and issue.severity is ir.IssueSeverity.WARNING and issue.translation_key == WH_HISTORY_ISSUE

    flow, result = await _open(hass, loaded_entry)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "confirm"
    text = result["description_placeholders"]["preview"]
    assert text.count("8000 → **8,0 kWh**") == 6 and "48000" in text and "48,0 kWh" in text and "ui." not in text
    assert coordinator.engine.charging_history_db == before and not _backups(config_dir)  # nothing is done before the Submit

    result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    after = coordinator.engine.charging_history_db
    assert {entry["kWh"] for entry in after.values()} == {8.0} and set(after) == set(before)
    assert decode(hass_storage[f"{DOMAIN}.{loaded_entry.entry_id}.charging_history"]["data"]) == after
    assert "8000" not in hass.states.get(f"sensor.{OBJECT_PREFIX}_charging_history").attributes["history"]
    assert _issue(hass, loaded_entry) is None
    [backup] = _backups(config_dir)
    assert decode(json.loads(backup.read_text(encoding="utf-8"))["databases"]["charging_history"]) == before
    told = hass.data["persistent_notification"][f"{OBJECT_PREFIX}_wh_repair"]["message"]
    assert backup.name in told and "48,0" in told and "ui." not in told

    # the backup undoes it, and then it is offered again
    await async_import(hass, loaded_entry, backup.name, False)
    await hass.async_block_till_done(wait_background_tasks=True)
    restored = loaded_entry.runtime_data
    assert restored is not coordinator and {key: entry["kWh"] for key, entry in restored.engine.charging_history_db.items()} == {key: 8000.0 for key in before}
    assert _issue(hass, loaded_entry) is not None


@pytest.mark.parametrize("failure", ["write", "content", "cost", "economy", "later"])
async def test_without_a_backup_nothing_is_corrected(hass: HomeAssistant, config_dir: Path, loaded_entry, failure: str) -> None:
    before = await _old_charges(hass, loaded_entry)
    flow, _ = await _open(hass, loaded_entry)
    real = wh_history.async_export

    engine = loaded_entry.runtime_data.engine

    async def export(*args, **kwargs):
        if failure == "write":
            raise OSError("No space left on device")
        name = await real(*args, **kwargs)  # written, but not with what the engine has now
        path = config_dir / BACKUP_DIR / name
        if failure == "later":  # something is booked after the backup
            engine.economy_db["windows"].append({"start": 1.0, "end": 2.0})
        elif failure == "economy":
            stored = json.loads(path.read_text(encoding="utf-8"))
            stored["databases"]["economy"].pop("windows")
            path.write_text(json.dumps(stored), encoding="utf-8")
        else:
            change = ("8000.0", "8001.0") if failure == "content" else ("14400.0", "14401.0")
            path.write_text(path.read_text(encoding="utf-8").replace(*change), encoding="utf-8")
        return name

    with patch.object(wh_history, "async_export", export):
        result = await flow.async_step_confirm({})
    if failure == "later":
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "changed"
    else:
        assert result["type"] is FlowResultType.ABORT and result["reason"] == "repair_failed" and result["description_placeholders"]["error"]
    assert loaded_entry.runtime_data.engine.charging_history_db == before and _issue(hass, loaded_entry) is not None


@pytest.mark.parametrize("database", ["economy", "charging_history"])
async def test_charges_that_can_not_be_stored_are_put_back(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, database: str) -> None:
    before = await _old_charges(hass, loaded_entry)
    coordinator = loaded_entry.runtime_data
    table = hass.states.get(f"sensor.{OBJECT_PREFIX}_charging_history").attributes["history"]
    stored = {name: deepcopy(hass_storage[f"{DOMAIN}.{loaded_entry.entry_id}.{name}"]["data"]) for name in ("economy", "charging_history")}
    flow, _ = await _open(hass, loaded_entry)
    real, failed = Store._async_write_data, []

    async def write(self, data) -> None:
        corrected = {entry["kWh"] for entry in coordinator.engine.charging_history_db.values()} == {8.0}
        if self.key.endswith(f".{database}") and corrected and not failed:
            failed.append(True)
            raise WriteError("No space left on device")
        await real(self, data)

    with patch.object(Store, "_async_write_data", write):
        result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.ABORT and failed
    assert coordinator.engine.charging_history_db == before
    assert hass.states.get(f"sensor.{OBJECT_PREFIX}_charging_history").attributes["history"] == table
    assert {name: hass_storage[f"{DOMAIN}.{loaded_entry.entry_id}.{name}"]["data"] for name in stored} == stored
    flow, result = await _open(hass, loaded_entry)  # and it can be done again
    assert (await flow.async_step_confirm({}))["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize("lasting", [False, True])
async def test_an_economy_that_can_not_be_put_back_is_told(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, lasting: bool) -> None:
    """The economy is stored, the charges are not, and then the disk takes nothing for a while, or nothing at all."""
    before = await _old_charges(hass, loaded_entry)
    coordinator = loaded_entry.runtime_data
    name = f"{DOMAIN}.{loaded_entry.entry_id}.economy"
    stored = deepcopy(hass_storage[name]["data"])
    flow, _ = await _open(hass, loaded_entry)
    real, tried = coordinator.storage.async_save_checked, []

    async def save(database: str, encoded: dict, key: str | None = None) -> bool:
        tried.append(database)
        if database == "economy" and (len(tried) == 1 or (len(tried) > 3 and not lasting)):
            return await real(database, encoded, key)
        return False

    with patch.object(coordinator.storage, "async_save_checked", save):
        result = await flow.async_step_confirm({})
    assert tried == ["economy", "charging_history", "economy", "economy"]
    assert result["type"] is FlowResultType.ABORT and coordinator.engine.charging_history_db == before
    [backup] = _backups(config_dir)
    if lasting:
        assert result["reason"] == "half_stored" and backup.name in result["description_placeholders"]["error"]
        assert "economy" in coordinator.engine._unsaved  # tried again after the next calculation
    else:
        assert result["reason"] == "repair_failed" and backup.name not in result["description_placeholders"]["error"]
        assert hass_storage[name]["data"] == stored


async def test_a_job_that_runs_on_past_the_unload_is_saved(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage) -> None:
    """The unload stops the task that waits for the job, not the job in the worker thread: what it books is still saved."""
    before = await _old_charges(hass, loaded_entry)
    coordinator = loaded_entry.runtime_data
    engine, newest = coordinator.engine, max(before)
    running, go_on = threading.Event(), threading.Event()

    def slow(*_args, **_kwargs) -> None:
        running.set()
        go_on.wait(8)
        engine.charging_history_db[newest]["odometer"] = 4321.0
        engine.mark_dirty("charging_history")

    with patch.object(engine, "save_charging_history", slow):
        coordinator._background(coordinator.async_run_job("save_charging_history"), "a slow job")
        assert await hass.async_add_executor_job(running.wait, 5)
        hass.loop.call_later(0.5, go_on.set)
        assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    assert loaded_entry.runtime_data is not coordinator
    assert decode(hass_storage[f"{DOMAIN}.{loaded_entry.entry_id}.charging_history"]["data"])[newest]["odometer"] == 4321.0


def test_what_a_thrown_away_job_changed_is_still_known_after_the_next_one() -> None:
    engine = made(right())
    _run(engine, "mark_dirty", "economy")  # (its result is never taken)
    _run(engine, "mark_dirty", "runtime")
    assert {"economy", "runtime"} <= set(engine.unsaved_databases())


@pytest.mark.parametrize("unsaved", [False, True])
async def test_an_unload_in_the_middle_leaves_the_files_as_they_were(hass: HomeAssistant, config_dir: Path, loaded_entry, hass_storage, unsaved: bool) -> None:
    """The unload did not wait for the job (history_import.py async_close_history): nothing of the repair is stored, and the next start
    offers it again. What could not be saved before the repair is still saved by the unload, without the repair."""
    before = await _old_charges(hass, loaded_entry)
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    real, save = type(engine).repair_wh_history, coordinator.storage.async_save

    def slow(self, *args):
        result = real(self, *args)
        coordinator.history_closed = True  # while it runs
        return result

    async def full(*args) -> None:
        if not coordinator.history_closed:
            raise OSError("the disk is full")
        await save(*args)

    with patch.object(type(engine), "repair_wh_history", slow), patch.object(coordinator.storage, "async_save", full if unsaved else save):
        if unsaved:
            newest = max(before)
            engine.charging_history_db[newest]["odometer"] = before[newest]["odometer"] = 4321.0
            engine.save_again("runtime")  # (another database, which has nothing to do with the repair)
            await coordinator.async_run_job("save_charging_history")
            assert engine.has_unsaved
        flow, _ = await _open(hass, loaded_entry)
        result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "repair_failed"
    assert {entry["kWh"] for entry in engine.charging_history_db.values()} == {8.0}  # (until the unload takes it back)
    written = []

    async def note(name: str, encoded) -> None:
        written.append(name)
        await save(name, encoded)

    with patch.object(coordinator.storage, "async_save", note):
        assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    assert {"charging_history", "economy"} <= set(written) and (not unsaved or "runtime" in written)
    assert engine.wh_repair_open is None and engine.charging_history_db == before
    await hass.async_block_till_done(wait_background_tasks=True)
    assert decode(hass_storage[f"{DOMAIN}.{loaded_entry.entry_id}.charging_history"]["data"]) == before
    again = loaded_entry.runtime_data
    assert again is not coordinator and {entry["kWh"] for entry in again.engine.charging_history_db.values()} == {8000.0}
    assert _issue(hass, loaded_entry) is not None


async def test_charges_that_changed_since_they_were_shown_are_shown_again(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    await _old_charges(hass, loaded_entry)
    engine = loaded_entry.runtime_data.engine
    flow, _ = await _open(hass, loaded_entry)
    del engine.charging_history_db[min(engine.charging_history_db)]
    before = deepcopy(engine.charging_history_db)
    result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "changed" and "40000" in result["description_placeholders"]["preview"]
    assert engine.charging_history_db == before and not _backups(config_dir)
    assert (await flow.async_step_changed({}))["type"] is FlowResultType.CREATE_ENTRY
    assert {entry["kWh"] for entry in engine.charging_history_db.values()} == {8.0}


async def test_a_repair_that_has_nothing_left_to_do_says_so(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    await _old_charges(hass, loaded_entry)
    flow, _ = await _open(hass, loaded_entry)
    second, _ = await _open(hass, loaded_entry)
    assert (await flow.async_step_confirm({}))["type"] is FlowResultType.CREATE_ENTRY
    result = await second.async_step_confirm({})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "nothing_to_repair" and len(_backups(config_dir)) == 1


async def test_a_car_that_is_not_loaded_is_not_repaired(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    await _old_charges(hass, loaded_entry)
    flow, _ = await _open(hass, loaded_entry)
    await async_unload_and_join(hass, loaded_entry)
    result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "repair_failed"


async def test_a_repair_that_is_ignored_stays_ignored(hass: HomeAssistant, config_dir: Path, loaded_entry) -> None:
    await _old_charges(hass, loaded_entry)
    ir.async_ignore_issue(hass, DOMAIN, wh_history_issue_id(loaded_entry.entry_id), True)
    await loaded_entry.runtime_data.async_run_job("note_wh_history")
    assert _issue(hass, loaded_entry).dismissed_version is not None


def test_the_limits_are_wide() -> None:
    """A kWh charge is never near them: twice the battery in a day, and the time at the most any home charger gives."""
    kw = wh_repair.CHARGER_KW * wh_repair.POWER_MARGIN
    limits = wh_repair.Limits(kw, 12.0)  # a small battery: another car may have charged
    assert limits.kwh(2.0) > 2 * 22.0 and limits.kwh(23.0) == 250.0 and limits.kwh(25.0) == 500.0 and wh_repair.Limits(kw, 120.0).kwh(23.0) == 300.0
