"""The booking of the EV's charging: with differing prices in the booked window, what the car charged in every price interval
costs the price of that interval (calc_kwh_price), never the price of the moment of booking for all of it."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .engine_helpers import DAY, OPTIONS, TEXTS, snapshot

HOUR = datetime.datetime.combine(DAY, datetime.time(12))
NOW = HOUR.replace(minute=59)
BUY = {0: 1.0, 15: 4.0, 30: 2.0, 45: 3.0}
SELL = {0: 0.5, 15: 3.5, 30: 1.5, 45: 2.5}


def _quarters(prices: dict[int, float]) -> dict:
    return {HOUR + datetime.timedelta(minutes=minute): price for minute, price in prices.items()}


def _booked(monkeypatch, ev: dict[int, float], *, solar: dict[int, float] | None = None, buy: dict | None = None, refund: float = 0.0,
            unread: tuple[int, ...] = (), history: dict | None = None, job: str = "calc_kwh_price", args: tuple = (60,)):
    """calc_kwh_price at 12:59 with the car drawing ev[first minute of a quarter] W in that quarter, of which solar[...] W
    came from the sun. unread: quarters without readings."""
    engine = CJPEngine(const.build_config({**OPTIONS, "refund": refund}), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(NOW), engine.startup, {}).error is None
    solar = solar or {}

    def quarter(start: datetime.datetime, end: datetime.datetime) -> int | None:
        """The quarter a window lies in (-1: the minute before 12:00, without charging); None for the whole booked window."""
        if end - start > datetime.timedelta(minutes=15):
            return None
        return start.minute // 15 * 15 if start >= HOUR else -1

    def power_values(from_time_stamp=None, to_time_stamp=None, period=None) -> dict:
        found = quarter(from_time_stamp, to_time_stamp)
        watt = sum(ev.values()) / 4 if found is None else ev.get(found, 0.0)
        return {"ev_used_consumption": watt, "solar_production": 0.0}

    def local_energy_available(period=None, timeFrom=0, timeTo=None, include_local_energy_distribution=False, **_kwargs):  # noqa: N803
        found = None if timeTo is None else quarter(NOW - datetime.timedelta(minutes=timeFrom), NOW - datetime.timedelta(minutes=timeTo))
        sun = sum(solar.values()) / 4 if found is None else solar.get(found, 0.0)
        return (sun, sun, sun, 0.0) if include_local_energy_distribution else sun

    monkeypatch.setattr(engine, "power_values", power_values)
    monkeypatch.setattr(engine, "local_energy_available", local_energy_available)
    monkeypatch.setattr(engine, "_interval_is_read", lambda start, end: quarter(start, end) not in unread, raising=False)
    monkeypatch.setattr(engine, "get_grid_prices", lambda update_prices=False: _quarters(buy or BUY))
    monkeypatch.setattr(engine, "get_sell_prices", lambda update_prices=False: _quarters(SELL))
    monkeypatch.setattr(engine, "current_buy_price", lambda: (buy or BUY)[45])
    monkeypatch.setattr(engine, "get_solar_sell_price", lambda **_kwargs: SELL[45])
    monkeypatch.setattr(engine, "is_solar_configured", lambda: bool(solar))
    if history is not None:
        engine.kwh_avg_prices_db = history
    result = engine.run_job(snapshot(NOW), getattr(engine, job), *args)
    assert result.error is None, result.error
    return result.value


def test_a_charge_in_one_interval_is_booked_at_its_price_not_at_the_price_of_the_booking(monkeypatch) -> None:
    """Charged from 12:15 at 4.0, booked at 12:59 when the price is 3.0."""
    assert _booked(monkeypatch, {15: 4000.0}) == pytest.approx(4.0, abs=0.001)


def test_charging_over_two_intervals_adds_up_what_each_cost_less_the_refund(monkeypatch) -> None:
    """3 parts at 1.0 and 1 part at 4.0, less the refund of 0.5: 0.75 x 0.5 + 0.25 x 3.5 = 1.25."""
    assert _booked(monkeypatch, {0: 3000.0, 15: 1000.0}, refund=0.5) == pytest.approx(1.25, abs=0.001)


def test_the_sun_part_of_an_interval_costs_what_that_interval_would_have_sold_it_for(monkeypatch) -> None:
    """Half the 12:15 charge from the sun: half at 4.0 bought, half at 3.5 not sold."""
    assert _booked(monkeypatch, {15: 4000.0}, solar={15: 2000.0}) == pytest.approx(3.75, abs=0.001)


def test_a_minute_before_the_price_list_is_priced_from_the_price_history_not_the_whole_window_at_now(monkeypatch) -> None:
    """Like at midnight: the list starts at the hour, the minute before it has a price only in the history (stored without the
    refund of 0.5, here 6.0 less it). 4000 W in that minute and in the quarter at 4.0: (6.0 x 1 + 3.5 x 15) / 16 = 3.656."""
    before = HOUR - datetime.timedelta(minutes=1)
    history = {"history": {before.hour: {before.weekday(): [6.0]}}, "history_sell": {}, "min": [], "mean": [], "max": []}
    price = _booked(monkeypatch, {-1: 4000.0, 15: 4000.0}, refund=0.5, history=history)
    assert price == pytest.approx((6.0 * 1 + 3.5 * 15) / 16, abs=0.01)


def test_the_price_entity_stays_the_price_of_now(monkeypatch) -> None:
    """update_entities: sensor kwh_cost_price shows what a kWh costs now, not the average of the last hour."""
    assert _booked(monkeypatch, {15: 4000.0}, args=(60, True)) == pytest.approx(3.0, abs=0.001)


def test_the_kwh_from_the_sun_follow_the_intervals_like_the_price(monkeypatch) -> None:
    """4 kWh: charged from the grid at 12:15 (4000 W), the sun only comes at 12:45 while nothing charges: 0 kWh of sun."""
    local, solar, powerwall = _booked(monkeypatch, {15: 4000.0}, solar={45: 4000.0}, job="calc_local_energy_kwh", args=(60, 4.0))
    assert (local, solar, powerwall) == (pytest.approx(0.0), pytest.approx(0.0), pytest.approx(0.0))


def test_the_raw_readings_alone_are_used_for_a_part_of_an_hour() -> None:
    """The hourly statistics (2000 W) must not pull a quarter (4000 W) towards the mean of the whole hour."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(NOW), engine.startup, {}).error is None
    from custom_components.cable_juice_planner.engine.history.history import History

    tz = snapshot(NOW).tz
    rows = [((HOUR - datetime.timedelta(hours=1)).replace(tzinfo=tz).timestamp(), "4000")]
    history = History({"sensor.charger_power": rows}, {"sensor.charger_power": [(HOUR.replace(tzinfo=tz).timestamp(), 2000.0)]},
                      {"sensor.charger_power": "W"}, tz, NOW)
    end = HOUR + datetime.timedelta(minutes=15)
    assert history.get_average_value("sensor.charger_power", HOUR, end, convert_to="W") < 3500
    with history.states_only():
        assert history.get_average_value("sensor.charger_power", HOUR, end, convert_to="W") == pytest.approx(4000.0)
    assert not history.states_only_active


def test_one_price_in_the_window_is_booked_as_before(monkeypatch) -> None:
    hourly = {minute: 2.0 for minute in (0, 15, 30, 45)}
    assert _booked(monkeypatch, {15: 4000.0}, buy=hourly) == pytest.approx(2.0, abs=0.001)


@pytest.mark.parametrize("case", ["no price where the car charged", "no readings of an interval"])
def test_an_interval_that_can_not_be_priced_books_the_window_as_a_whole(monkeypatch, case: str) -> None:
    """Never at 0 and never at another interval's price alone: the window is booked like before, at the price of now."""
    if case == "no price where the car charged":
        # (a price runs to the next one, as the planner reads it: here the first half hour has none before it, also none in
        # the price history)
        empty = {"history": {}, "history_sell": {}, "min": [], "mean": [], "max": []}
        price = _booked(monkeypatch, {15: 4000.0}, buy={30: 2.0, 45: 3.0}, history=empty)
    else:
        price = _booked(monkeypatch, {15: 4000.0}, unread=(15,))
    assert price == pytest.approx(3.0, abs=0.001)
