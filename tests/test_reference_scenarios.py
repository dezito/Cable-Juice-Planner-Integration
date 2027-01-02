"""Reference scenarios: the charge plan of a few realistic days, locked to the result it gives today.

These tests do not say the plan is right. They make every change of the plan visible: a change to the planner that moves a
charge or its kWh fails here, and the new values are taken over on purpose, with the reason in the change. Only structured
results are locked (the charger action, the charge periods with their kWh and price, the charging limit), never texts, so a
translation never breaks them. Every scenario is one planner run from the engine job, as the worker runs it.
"""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine, Snapshot

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, snapshot

# 15 minute prices that differ inside the hour; the average of every hour is the hourly price of the other scenarios
QUARTER_SHAPE = {0: 0.15, 15: -0.05, 30: -0.15, 45: 0.05}


def _quarters(snap: Snapshot) -> Snapshot:
    """Every hourly price row as four 15 minute rows moved by QUARTER_SHAPE."""
    attributes = snap.price_data["attributes"]["sensor.price"]
    for key, rows in list(attributes.items()):
        if isinstance(rows, list) and rows and "hour" in rows[0]:
            attributes[key] = [
                {
                    **row,
                    "hour": (datetime.datetime.fromisoformat(row["hour"]) + datetime.timedelta(minutes=15 * quarter)).isoformat(),
                    "price": round(row["price"] + QUARTER_SHAPE[15 * quarter], 3),
                }
                for row in rows
                for quarter in range(4)
            ]
    return snap


def _run(hour: int, *, quarters: bool = False, **kwargs):
    now = datetime.datetime.combine(DAY, datetime.time(hour, 30))

    def snap() -> Snapshot:
        result = snapshot(now, features_off=False, **kwargs)
        return _quarters(result) if quarters else result

    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    started = engine.run_job(snap(), engine.startup, {})
    assert started.error is None, started.error
    result = engine.run_job(snap(), engine.charge_if_needed, True)
    assert result.error is None, result.error
    return engine, result


def _summary(engine: CJPEngine, result) -> dict:
    charges = {timestamp: session for timestamp, session in engine.charge_hours.items() if isinstance(timestamp, datetime.datetime)}
    return {
        "action": engine.charger_action,
        "limit": result.states.get("charging_limit"),
        "charge": {
            f"{timestamp:%d %H:%M}": (round(float(charges[timestamp].get("kWh", 0.0)), 2), charges[timestamp].get("Price"))
            for timestamp in sorted(charges)
        },
    }


SCENARIOS = {
    # the default method (the price forecasts over the coming days), hourly prices, plugged in at night
    "fremsynet_hourly": lambda: _run(3, **PLUGGED_IN),
    # the same with 15 minute prices that differ inside the hour, plugged in in the evening
    "fremsynet_quarters": lambda: _run(20, quarters=True, **PLUGGED_IN),
    # optimal weekly charging
    "weekly_hourly": lambda: _run(3, settings={"charging_method": "weekly"}, **PLUGGED_IN),
    # Smart: to the max recommended level in the cheapest periods before the next departure, on 15 minute prices
    "smart_quarters": lambda: _run(20, quarters=True, settings={"charging_method": "smart"}, **PLUGGED_IN),
    # a nearly empty car at noon with the daily minimum level forced
    "low_level_forced": lambda: _run(
        12, level=10, settings={"charging_method": "weekly", "forced_charging_daily_battery_level": True}, **PLUGGED_IN,
    ),
}

# Locked with the default-on switches that every car has in their default state (snapshot(features_off=False)): learn_soc_charge_power
# and auto_forecast_type. Only learn_soc_charge_power moves a scenario (fremsynet_quarters): the charge power by battery level moves
# kWh between two charge quarters (25 01:30 2.49 -> 2.76, 25 04:30 2.36 -> 2.09), the total is the same. solar_charging,
# learn_driving_distance and temperature_efficiency need solar or a car and are not in the settings of these scenarios (the engine reads
# a missing switch as off), so their default is not covered by any scenario.
# Today's driving on a day off is still to come in full until 06:00 (day_drive_left): at 03:30 (fremsynet_hourly) the default method
# charges 1.9 kWh more in the first night than when it was taken off from midnight. In the afternoon and evening (20:30) nothing differs.
EXPECTED: dict[str, dict] = {
    "fremsynet_hourly": {
        "action": "stop", "limit": None,
        "charge": {"23 00:00": (11.04, 0.8), "23 01:00": (11.04, 0.81), "23 02:00": (11.04, 0.82), "23 03:00": (11.04, 0.83),
                   "23 04:00": (8.34, 0.84), "24 00:00": (11.04, 0.97), "24 01:00": (2.09, 0.98), "25 00:00": (11.04, 1.2),
                   "25 01:00": (2.08, 1.21)},
    },
    # the cheap quarters of every hour (:15, :30) are chosen
    "fremsynet_quarters": {
        "action": "stop", "limit": None,
        "charge": {"23 00:15": (2.76, 0.75), "23 00:30": (2.76, 0.65), "23 00:45": (2.65, 0.85), "23 01:15": (2.76, 0.76),
                   "23 01:30": (2.76, 0.66), "23 02:15": (2.76, 0.77), "23 02:30": (2.76, 0.67), "23 03:15": (2.76, 0.78),
                   "23 03:30": (2.76, 0.68), "23 04:15": (2.76, 0.79), "23 04:30": (2.76, 0.69), "23 05:15": (2.76, 0.8),
                   "23 05:30": (2.76, 0.7), "23 06:15": (2.76, 0.81), "23 06:30": (2.76, 0.71), "24 00:30": (2.76, 0.82),
                   "24 01:30": (2.76, 0.83), "24 02:30": (2.76, 0.84), "24 03:30": (2.76, 0.85), "24 04:30": (2.08, 0.86),
                   "25 00:30": (2.76, 1.05), "25 01:30": (2.76, 1.06), "25 02:30": (2.76, 1.07), "25 03:30": (2.76, 1.08),
                   "25 04:30": (2.09, 1.09)},
    },
    "weekly_hourly": {
        "action": "stop", "limit": None,
        "charge": {"23 00:00": (11.04, 0.8), "23 01:00": (7.34, 0.81), "23 02:00": (11.04, 0.82), "23 03:00": (11.04, 0.83),
                   "23 04:00": (11.04, 0.84), "23 05:00": (1.0, 0.85), "24 00:00": (11.04, 0.97), "24 01:00": (2.09, 0.98),
                   "25 00:00": (11.04, 1.2), "25 01:00": (2.09, 1.21)},
    },
    "smart_quarters": {
        "action": "stop", "limit": None,
        "charge": {"23 00:15": (2.76, 0.75), "23 00:30": (2.76, 0.65), "23 00:45": (2.76, 0.85), "23 01:15": (2.76, 0.76),
                   "23 01:30": (2.76, 0.66), "23 01:45": (2.76, 0.86), "23 02:15": (2.76, 0.77), "23 02:30": (2.76, 0.67),
                   "23 02:45": (2.76, 0.87), "23 03:15": (2.76, 0.78), "23 03:30": (2.76, 0.68), "23 03:45": (2.76, 0.88),
                   "23 04:15": (2.76, 0.79), "23 04:30": (2.76, 0.69), "23 04:45": (2.65, 0.89), "23 21:30": (2.09, 0.86),
                   "24 00:30": (2.76, 0.82), "24 01:30": (2.76, 0.83), "24 02:30": (2.76, 0.84), "24 03:30": (2.76, 0.85),
                   "24 21:30": (2.76, 1.03), "24 22:30": (2.76, 1.04), "24 23:30": (2.76, 1.05), "25 00:30": (2.76, 1.05),
                   "25 01:30": (2.08, 1.06), "25 21:15": (2.76, 1.36), "25 21:30": (2.76, 1.26), "25 22:15": (2.09, 1.37),
                   "25 22:30": (2.76, 1.27), "25 23:30": (2.76, 1.28)},
    },
    "low_level_forced": {
        "action": "charge", "limit": 90.0,
        "charge": {"22 21:00": (11.04, 1.21), "22 22:00": (6.8, 1.22), "23 00:00": (11.04, 0.8), "23 01:00": (11.04, 0.81),
                   "23 02:00": (2.08, 0.82), "23 03:00": (11.04, 0.83), "23 04:00": (11.04, 0.84), "23 05:00": (11.04, 0.85),
                   "23 06:00": (1.01, 0.86), "24 00:00": (11.04, 0.97), "24 01:00": (2.08, 0.98), "25 00:00": (11.04, 1.2),
                   "25 01:00": (2.09, 1.21)},
    },
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_reference_scenario_is_locked(name: str) -> None:
    """The scenario gives exactly the locked result. A change here is a change of the plan: take the new value over only
    with the reason for the change (the message holds the new summary)."""
    engine, result = SCENARIOS[name]()
    summary = _summary(engine, result)
    assert summary == EXPECTED.get(name), f"{name!r}: {summary!r},"
