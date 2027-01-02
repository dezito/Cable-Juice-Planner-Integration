"""The hand made Snapshot of the engine tests (test_engine*.py and others) and what they share: the options, the prices, a planning run."""
from __future__ import annotations

import datetime
import json
import zoneinfo
from copy import deepcopy
from pathlib import Path

import pytest
from astral import Observer

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine, Snapshot

TZ = zoneinfo.ZoneInfo("Europe/Copenhagen")
ASTRAL = Observer(57.02, 8.68, 0)
DAY = datetime.date(2026, 10, 22)  # a Thursday
EXPENSIVE_HOURS = set(range(17, 21))

OPTIONS = {
    **const.default_options(),
    "status_entity_id": "sensor.charger_status",
    "charger_power_entity_id": "sensor.charger_power",
    "kwh_meter_entity_id": "sensor.charger_kwh",
    "lifetime_kwh_meter_entity_id": "sensor.charger_lifetime_kwh",
    "usable_battery_level_entity_id": "sensor.ev_battery_level",
    "estimated_battery_range_entity_id": "sensor.ev_range",
    "odometer_entity_id": "sensor.ev_odometer",
    "charge_port_door_entity_id": "binary_sensor.ev_charge_port",
    "charging_limit_entity_id": "number.ev_charge_limit",
    "location_entity_id": "device_tracker.ev",
    "power_consumption_entity_id": "sensor.consumption",
    "energidataservice_buy_entity_id": "sensor.price",
    "power_voltage": 230.0,
    "charging_phases": 3.0,
    "charging_max_amp": 16.0,
    "battery_size": 75.0,
}
MAX_WATT = 230 * 3 * 16


def _texts() -> dict[str, str]:
    path = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner" / "texts" / "da.json"
    texts: dict[str, str] = {}

    def flatten(data: dict, prefix: str = "") -> None:
        for key, value in data.items():
            if isinstance(value, dict):
                flatten(value, f"{prefix}{key}.")
            else:
                texts[f"{prefix}{key}"] = value

    flatten(json.loads(path.read_text(encoding="utf-8")))
    return texts


TEXTS = _texts()


def default_settings() -> dict:
    """The values of the setting entities right after the first setup (car configured, no solar)."""
    settings: dict = {key: info["default"] for key, info in const.SWITCH_SETTINGS.items() if info.get("requires") is None}
    settings.update(
        {key: float(info["default"]) for key, info in const.NUMBER_SETTINGS.items() if info.get("requires") in (None, "ev", "public_charging")}
    )
    settings.update({key: info["default"] for key, info in const.SELECT_SETTINGS.items()})
    settings.update({key: datetime.time.fromisoformat(info["default"]) for key, info in const.TIME_SETTINGS.items()})
    settings.update(dict.fromkeys(const.DATETIME_SETTINGS))
    return settings


def _price_rows(day: datetime.date, base: float) -> list[dict]:
    rows = []
    for hour in range(24):
        price = base + (1.5 if hour in EXPENSIVE_HOURS else 0.6 if 7 <= hour <= 16 else 0.0) + hour / 100
        rows.append({"hour": datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ).isoformat(), "price": round(price, 3)})
    return rows


# The switches whose default was changed to on and that every car has (the others, which need a car, solar or a Powerwall, are only
# in the settings when a test sets them). The helper pins them off under the settings of a test, so a test that does not
# set them still plans as the plan did before they were on by default; a test of one of them sets it, and the tests of
# the defaults ask for features_off=False.
DEFAULT_ON_SWITCHES = ("learn_soc_charge_power", "auto_forecast_type")


def snapshot(
    now: datetime.datetime,
    *,
    level: float = 40,
    status: str = "disconnected",
    port: str = "off",
    power: float = 0,
    settings: dict | None = None,
    site: dict | None = None,
    circuit_linked: bool = False,
    features_off: bool = True,
) -> Snapshot:
    tomorrow = now.date() + datetime.timedelta(days=1)
    price = {
        "raw_today": _price_rows(now.date(), 1.0),
        "raw_tomorrow": _price_rows(tomorrow, 0.8),
        "tomorrow_valid": True,
        "forecast": _price_rows(tomorrow + datetime.timedelta(days=1), 0.9) + _price_rows(tomorrow + datetime.timedelta(days=2), 1.1),
    }
    states = {
        "sensor.charger_status": status,
        "sensor.charger_power": str(power),
        "sensor.charger_kwh": "0",
        "sensor.charger_lifetime_kwh": "1000",
        "sensor.ev_battery_level": str(level),
        "sensor.ev_range": str(level * 4.5),
        "sensor.ev_odometer": "25000",
        "binary_sensor.ev_charge_port": port,
        "number.ev_charge_limit": "80",
        "device_tracker.ev": "home",
        "sensor.consumption": "650",
        "sensor.price": "1.2",
    }
    return Snapshot(
        now=now,
        tz=TZ,
        settings={**default_settings(), **(dict.fromkeys(DEFAULT_ON_SWITCHES, False) if features_off else {}), **(settings or {})},
        states=states,
        attributes={"sensor.price": price},
        units={"sensor.charger_power": "W", "sensor.consumption": "W"},
        price_data={"attributes": {"sensor.price": price}, "values": {}},
        astral=ASTRAL,
        site=site,
        circuit_linked=circuit_linked,  # the real snapshot says True when it cannot tell; a car without a shared circuit is False
    )


def run(hour: int, databases: dict | None = None, **kwargs) -> tuple[CJPEngine, object]:
    """Start an engine and plan once at <hour>:30 on DAY."""
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    started = engine.run_job(snapshot(now, **kwargs), engine.startup, databases or {})
    assert started.error is None, started.error
    result = engine.run_job(snapshot(now, **kwargs), engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def charge_hours(engine: CJPEngine) -> list[datetime.datetime]:
    return sorted(ts for ts in engine.charge_hours if isinstance(ts, datetime.datetime))


PLUGGED_IN = {"status": "awaiting_start", "port": "on"}


def _charger_amps(result) -> list:
    return [result.states[f"charger_phase_{i}_amps"] for i in (1, 2, 3)]


def _circuit_amps(result) -> list:
    return [result.attributes["charger_action"][f"circuit_phase_{i}_amps"] for i in (1, 2, 3)]


def _forecast(result) -> dict[datetime.datetime, float]:
    flow = result.attributes["current_charging_rule"]["battery_forecast"]
    return {datetime.datetime.fromisoformat(p["time"]): p["battery_level"] for p in flow}


def _loss_job(engine: CJPEngine, hour: int, source: str, *args, level: float, kwh: float, status: str = "charging"):
    now = datetime.datetime.combine(DAY, datetime.time(hour, 0))
    snap = snapshot(now, level=level, status=status, port="on", settings={"calculate_charging_loss": True})
    snap.states["sensor.charger_kwh"] = str(kwh)
    result = engine.run_job(snap, engine.calculate_charging_loss, source, *args)
    assert result.error is None, result.error
    return result


def _loss_engine() -> CJPEngine:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(datetime.datetime.combine(DAY, datetime.time(1, 0))), engine.startup, {}).error is None
    return engine


def _distance_engine(daily_km: dict[int, float], weeks: int = 4) -> CJPEngine:
    """An engine with odometer readings: daily_km per weekday (0 = monday) for <weeks> weeks up to DAY."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    odometer = 20000.0
    first = DAY - datetime.timedelta(weeks=weeks)
    for offset in range((DAY - first).days + 1):
        date = first + datetime.timedelta(days=offset)
        odometer += daily_km.get(date.weekday(), 0.0) if offset else 0.0
        engine.daily_odometer[date.isoformat()] = odometer
    return engine


def _price_history() -> dict:
    """Price history where the price tells the weekday: 2.<weekday> in every hour."""
    history = {hour: {dow: [2.0 + dow / 10] * 3 for dow in range(7)} for hour in range(24)}
    return {"history": history, "history_sell": deepcopy(history), "max": [3.0], "mean": [2.0], "min": [1.0], "version": 2.0}


def _short_of_hours_engine(
    departure: datetime.time, missing_hours: tuple[int, ...] = (), databases: dict | None = None, refund: float = 0.0, distance: float = 150.0
) -> CJPEngine:
    """Work plan whose need (150 km by default) cannot be met before departure: the planner then uses every hour until departure.

    Planned at 03:30 on DAY; missing_hours are left out of today's published prices."""
    now = datetime.datetime.combine(DAY, datetime.time(3, 30))
    settings = {
        "workplan_charging": True,
        "workday_thursday": True,
        "workday_departure_thursday": departure,
        "workday_distance_needed_thursday": distance,
    }
    snap = snapshot(now, level=20, settings=settings, **PLUGGED_IN)
    attributes = snap.price_data["attributes"]["sensor.price"]
    attributes["raw_today"] = [row for row in attributes["raw_today"] if int(row["hour"][11:13]) not in missing_hours]
    engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund}), "cjp_test", TEXTS)
    assert engine.run_job(snap, engine.startup, databases or {}).error is None
    assert engine.run_job(snap, engine.charge_if_needed, True).error is None
    return engine


def _work_and_trip_settings(trip_goto: datetime.time, work_km: float) -> dict:
    return {
        "workplan_charging": True,
        "workday_thursday": True,
        "workday_departure_thursday": datetime.time(7),
        "workday_homecoming_thursday": datetime.time(14),
        "workday_distance_needed_thursday": work_km,
        "trip_date_time": datetime.datetime.combine(DAY, trip_goto),
        "trip_homecoming_date_time": datetime.datetime.combine(DAY, datetime.time(23)),
        "trip_charge_procent": 100.0,
        "max_recommended_charge_limit_battery_level": 100.0,
    }


def _clock(hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(DAY, datetime.time(hour, minute))


def _as_utc(moment: datetime.datetime) -> datetime.datetime:
    return moment.replace(tzinfo=TZ).astimezone(datetime.timezone.utc)


# a Saturday: no work day takes hours out of the solar prediction, and a week before the clocks go back (25 October)
SAT = DAY - datetime.timedelta(days=5)
SOLAR_FORECAST_OPTIONS = {**OPTIONS, "production_entity_id": "sensor.solar", "enable_selling_during_expensive_hours": False}


def _sun_kw(day: int, hour: int) -> float:
    """A sunny day: 0 at night, up to 4 kW at noon, a little less every day."""
    return round(max(0.0, 4.0 - abs(hour - 12) * 0.9) * (1 - 0.1 * day), 3) if 9 <= hour <= 16 else 0.0


def _solcast_rows(days: int = 3) -> dict[str, list]:
    """The detailedHourly rows of Solcast's day sensors (period_start: a datetime with the local offset)."""
    rows = {}
    for day, ending in enumerate(("today", "tomorrow", "day_3", "day_4")[:days]):
        date = SAT + datetime.timedelta(days=day)
        rows[f"sensor.solcast_{ending}"] = [
            {
                "period_start": datetime.datetime.combine(date, datetime.time(hour), tzinfo=TZ),
                "pv_estimate": _sun_kw(day, hour),
                "pv_estimate10": round(_sun_kw(day, hour) * 0.7, 3),
            }
            for hour in range(24)
        ]
    return rows


def _solar_engine(forecast_entity: str, platform: str | None, rows: dict[str, list], weather: bool = True, now: datetime.datetime | None = None):
    """A started engine and a snapshot with the given solar forecast rows (snapshot.solcast) and platform."""
    now = now or datetime.datetime.combine(SAT, datetime.time(3, 30))
    engine = CJPEngine(const.build_config({**SOLAR_FORECAST_OPTIONS, "forecast_entity_id": forecast_entity}), "cjp_test", TEXTS)
    snap = snapshot(now)
    snap.states["sensor.solar"] = "0"
    snap.platforms = {forecast_entity: platform}
    daily = [{"datetime": datetime.datetime.combine(SAT + datetime.timedelta(days=day), datetime.time(0)).isoformat(), "condition": "sunny"} for day in range(8)]
    # without weather the coordinator still gives the dict (with no forecasts in it)
    snap.forecast_dict = {"hourly": [], "daily": daily if weather else []}
    snap.solcast = rows
    assert engine.run_job(snap, engine.startup, {}).error is None
    return engine, snap


SOLAR_OPTIONS = {**OPTIONS, "production_entity_id": "sensor.solar", "allow_grid_charging_above_solar_available": -100.0}

ONE_PHASE = [16, 0, 0]
THREE_PHASES = [6, 6, 6]


def _phase_run(monkeypatch: pytest.MonkeyPatch, options: dict | None = None, fields: dict | None = None):
    """A car waiting on solar charging. The returned run(minute, watt, **settings) plans once at 11:00 + minute with that
    solar surplus and gives the amps per phase; the circuit limit must always follow them."""
    options = {**OPTIONS, "production_entity_id": "sensor.solar", "enable_selling_during_expensive_hours": False, **(options or {})}
    engine = CJPEngine(const.build_config(options), "cjp_test", TEXTS)
    surplus = {"watt": 0.0}
    monkeypatch.setattr(engine, "max_local_energy_available_remaining_period", lambda: (surplus["watt"], surplus["watt"]))
    start = datetime.datetime.combine(DAY, datetime.time(11, 0))

    def snap(minute, settings: dict, site: dict | None = None):
        now = minute if isinstance(minute, datetime.datetime) else start + datetime.timedelta(minutes=minute)
        result = snapshot(now, settings={"solar_charging": True, "typical_daily_distance": 0.0, **settings}, site=site, **PLUGGED_IN)
        result.states["sensor.solar"] = "5000"
        for name, value in (fields or {}).items():
            setattr(result, name, value)
        return result

    assert engine.run_job(snap(0, {}), engine.startup, {}).error is None

    def run(minute, watt: float, site: dict | None = None, **settings) -> list[int]:
        surplus["watt"] = watt
        result = engine.run_job(snap(minute, settings, site), engine.charge_if_needed, True)
        assert result.error is None, result.error
        assert engine.charger_mode == "normal"
        amps = [int(a) for a in _charger_amps(result)]
        # not with load balancing: it makes the circuit limit from both the planned and the limited amps
        if sum(amps) > 0 and not settings.get("allow_manual_charging_now") and site is None:
            assert [int(a) for a in _circuit_amps(result)] == amps
        return amps

    return engine, run


ALL_FREE = {"live": [16, 16, 16], "circuit_phases": None}


def _site_snapshot(site: dict, minute: int = 1) -> object:
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(11, minute)), settings={"solar_charging": True}, site=site, **PLUGGED_IN)
    snap.states["sensor.solar"] = "5000"
    return snap


OPEN_CIRCUIT = [16, 16, 16]
UNPLUGGED = {"status": "disconnected", "port": "off"}


def _price_history_net_of(refund: float) -> dict:
    """_price_history() as CJP stores it with a refund: the buy prices less the refund, the sell prices as they are."""
    database = _price_history()
    database["history"] = {
        hour: {dow: [price - refund for price in prices] for dow, prices in days.items()} for hour, days in database["history"].items()
    }
    for name in ("max", "mean", "min"):
        database[name] = [price - refund for price in database[name]]
    return database


def _quarters(rows: list[dict], key: str = "hour") -> list[dict]:
    """Every hourly row as four 15 minute rows with the same price."""
    result = []
    for row in rows:
        start = datetime.datetime.fromisoformat(row[key])
        result.extend({**row, key: (start + datetime.timedelta(minutes=minute)).isoformat()} for minute in (0, 15, 30, 45))
    return result
