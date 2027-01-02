"""An Energi Data Service sensor whose tariffs are empty (a failed fetch) prices WITHOUT them: the buy price lacks the grid tariff.

The prices here are built the way EDS builds them (energidataservice custom component, sensor.py _calculate): the price with
tariffs is (spot + additional tariffs + the grid tariff of the hour) * (1 + VAT), without them (the tariff data empty) it is
spot * (1 + VAT); the tariffs attribute gives every value times (1 + VAT) rounded to 3 decimals, and an empty attribute is
{"additional_tariffs": {}, "tariffs": {}}. A sensor with the tariffs disabled has no attribute and is priced as before.

The corrected prices (the lost sensor's price plus the kept tariffs of the hour) must equal the prices with tariffs for the same
spot prices: that is what proves the premise, and a price without the grid tariff differs from it by far more than the tolerance.
"""

from __future__ import annotations

import datetime
import json
import logging

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.prices import create_price_provider
from custom_components.cable_juice_planner.prices.chart_rows import price_chart_rows
from custom_components.cable_juice_planner.utils.codec import decode, encode

from .engine_helpers import DAY, OPTIONS, TEXTS, TZ, snapshot

TODAY = datetime.date(2026, 10, 30)
NOW = datetime.datetime.combine(TODAY, datetime.time(16, 40))
TOMORROW = TODAY + datetime.timedelta(days=1)
VAT = 0.25
ADDITIONAL = {"transmissions_nettarif": 0.12, "systemtarif": 0.054, "elafgift": 0.9}  # the EDS "Note" tariffs, before VAT
EVENING = 18
SENSOR_LOG = "custom_components.cable_juice_planner.prices.energidataservice"
# The attribute is rounded to 3 decimals and CJP rounds the sensor price to 2 decimals before adding the kept tariffs,
# so a corrected price may differ from the price with tariffs by one öre. A wrong premise differs by more than 0.5.
TOLERANCE = 0.015


def spot(hour: int) -> float:
    return 0.45 + 0.01 * hour


def grid(hour: int) -> float:
    """The grid tariff of the hour before VAT: higher in the evening (the hours that matter for a plan)."""
    return 0.6 if 17 <= hour <= 20 else 0.2


def price_with_tariffs(day: datetime.date, hour: int) -> float:
    return (spot(hour) + sum(ADDITIONAL.values()) + grid(hour)) * (1 + VAT)


def price_without_tariffs(day: datetime.date, hour: int) -> float:
    return spot(hour) * (1 + VAT)


def row(day: datetime.date, hour: int, price: float, decimals: int = 3) -> dict:
    """A published price as EDS rounds it (3 decimals by default, the integration's default)."""
    return {"hour": datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ).isoformat(), "price": round(price, decimals)}


def rounded(attributes: dict, decimals: int) -> dict:
    """The attributes with every price and tariff rounded to `decimals`, as EDS does when the user sets the decimals."""
    for key in ("raw_today", "raw_tomorrow"):
        for item in attributes.get(key, []):
            item["price"] = round(item["price"], decimals)
    tariffs = attributes.get("tariffs") or {}
    for group in ("additional_tariffs", "tariffs"):
        for name, value in (tariffs.get(group) or {}).items():
            tariffs[group][name] = round(value, decimals)
    return attributes


def eds_attributes(day: datetime.date, tariffs: str) -> dict:
    """The attributes of an EDS sensor for `day` (raw_today, raw_tomorrow) with the tariffs state: "complete", "empty",
    "incomplete" (one hour missing: EDS then has no grid tariff for the date and prices without it), or "absent" (disabled)."""
    tomorrow = day + datetime.timedelta(days=1)
    if tariffs == "complete":
        # EDS prices with the additional and grid tariff of the hour; the attribute holds them with VAT
        rows = lambda d: [row(d, h, price_with_tariffs(d, h)) for h in range(24)]  # noqa: E731
    elif tariffs == "no_grid":
        # EDS has the grid tariffs of the date as {} (not 24 hours): sensor.py adds no tariffs at all, so the price has none in it
        rows = lambda d: [row(d, h, price_without_tariffs(d, h)) for h in range(24)]  # noqa: E731
    elif tariffs == "no_system":
        # EDS has the system tariffs of the date as {} while the grid tariffs are there: the price has the grid tariff of the hour only
        rows = lambda d: [row(d, h, (spot(h) + grid(h)) * (1 + VAT)) for h in range(24)]  # noqa: E731
    else:
        rows = lambda d: [row(d, h, price_without_tariffs(d, h)) for h in range(24)]  # noqa: E731
    attributes = {"raw_today": rows(day), "tomorrow_valid": True, "raw_tomorrow": rows(tomorrow)}
    if tariffs == "complete":
        attributes["tariffs"] = {
            "additional_tariffs": {key: round(value * (1 + VAT), 3) for key, value in ADDITIONAL.items()},
            "tariffs": {str(h): round(grid(h) * (1 + VAT), 3) for h in range(24)},
        }
    elif tariffs == "no_grid":
        attributes["tariffs"] = {
            "additional_tariffs": {key: round(value * (1 + VAT), 3) for key, value in ADDITIONAL.items()},
            "tariffs": {},
        }
    elif tariffs == "no_system":
        attributes["tariffs"] = {
            "additional_tariffs": {},
            "tariffs": {str(h): round(grid(h) * (1 + VAT), 3) for h in range(24)},
        }
    elif tariffs == "empty":
        attributes["tariffs"] = {"additional_tariffs": {}, "tariffs": {}}
    return attributes


def _provider(buy: dict, sell: dict | None = None, kept: dict | None = None, now: datetime.datetime = NOW):
    provider = create_price_provider(const.build_config({
        **const.default_options(),
        "energidataservice_buy_entity_id": "sensor.eds",
        "energidataservice_sell_entity_id": "sensor.eds_sell",
        "sell_fee": 0.03,
    }))
    provider.set_now(now)
    provider.set_snapshot({"attributes": {"sensor.eds": buy, "sensor.eds_sell": buy if sell is None else sell}, "values": {}})
    provider.set_known_tariff_days(kept or {})
    return provider


def _kept_from_complete(day: datetime.date = TODAY) -> dict:
    """The day records the engine keeps (economy_store_sell_tariffs), taken from a provider that reads the complete sensors."""
    provider = _provider(eds_attributes(day, "complete"), now=datetime.datetime.combine(day, datetime.time(16, 40)))
    buy_day = provider.buy_tariff_days()["sensor.eds"]
    sell_day = provider.sell_tariff_days()["sensor.eds_sell"]
    return {"sensor.eds": {buy_day[0]: buy_day[1]}, "sensor.eds_sell": {sell_day[0]: sell_day[1]}}


def _with_tariffs_buy(day: datetime.date = TODAY) -> dict:
    return _provider(eds_attributes(day, "complete"), eds_attributes(day, "complete")).get_buy_real_prices()


def _with_tariffs_sell(day: datetime.date = TODAY) -> dict:
    return _provider(eds_attributes(day, "complete"), eds_attributes(day, "complete")).get_sell_real_prices()


def _assert_close(found: dict, expected: dict) -> None:
    assert set(found) == set(expected)
    for timestamp, price in expected.items():
        assert found[timestamp] == pytest.approx(price, abs=TOLERANCE), timestamp


# --------------------------------------------------------------------------- the premise


def test_the_price_without_tariffs_is_too_low_by_the_whole_tariff_sum() -> None:
    """EDS prices with the tariffs only when its tariff data is there: the same spot price without them is the absent shape."""
    without = _provider(eds_attributes(TODAY, "absent")).get_buy_real_prices()
    with_tariffs = _with_tariffs_buy()
    for hour in range(24):
        moment = datetime.datetime.combine(TODAY, datetime.time(hour))
        assert without[moment] == pytest.approx(price_without_tariffs(TODAY, hour), abs=TOLERANCE)
        assert with_tariffs[moment] - without[moment] == pytest.approx((sum(ADDITIONAL.values()) + grid(hour)) * (1 + VAT), abs=TOLERANCE)
        assert with_tariffs[moment] - without[moment] > 0.5
    # an empty attribute (the fetch failed) gives no price for the hours that need the tariffs: nothing without them
    assert _provider(eds_attributes(TODAY, "empty")).get_buy_real_prices() == {}


# --------------------------------------------------------------------------- lost tariffs, kept day used


def test_lost_buy_prices_are_the_prices_with_tariffs() -> None:
    kept = _kept_from_complete()
    lost = _provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "complete"), kept)
    _assert_close(lost.get_buy_real_prices(), _with_tariffs_buy())


def test_lost_buy_and_sell_are_the_prices_with_tariffs_the_sell_price_subtracts_only_the_kept_selling_costs() -> None:
    kept = _kept_from_complete()
    lost = _provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "empty"), kept)
    _assert_close(lost.get_buy_real_prices(), _with_tariffs_buy())
    _assert_close(lost.get_sell_real_prices(), _with_tariffs_sell())
    sell_details = lost.sell_price_details[datetime.datetime.combine(TODAY, datetime.time(EVENING))]
    assert sell_details["tariff_sum"] == 0.0  # nothing subtracted: the sensor's price has no tariffs in it
    assert sell_details["sell_transmissions_nettarif"] == pytest.approx(ADDITIONAL["transmissions_nettarif"] * (1 + VAT), abs=0.001)


def test_the_corrected_prices_are_marked_and_never_stored_as_published() -> None:
    lost = _provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "empty"), _kept_from_complete())
    buy = lost.get_buy_real_prices()
    assert buy and set(lost.get_price_sources().values()) == {"energidataservice:corrected"}
    assert lost.without_corrected(buy) == {}
    assert lost.without_corrected(lost.get_sell_real_prices(), sell_prices=True) == {}


def test_the_forecast_days_are_corrected_too() -> None:
    later = TODAY + datetime.timedelta(days=2)
    buy = {**eds_attributes(TODAY, "complete"), "forecast": [row(later, h, price_with_tariffs(later, h)) for h in range(24)]}
    lost = {**eds_attributes(TODAY, "empty"), "forecast": [row(later, h, price_without_tariffs(later, h)) for h in range(24)]}
    with_tariffs = _provider(buy).get_buy_forecast_prices(adder=False)
    corrected = _provider(lost, buy, _kept_from_complete()).get_buy_forecast_prices(adder=False)
    _assert_close(corrected, with_tariffs)


@pytest.mark.parametrize(("age", "used"), [(0, True), (31, True), (32, False)], ids=["today", "31_days", "32_days"])
def test_a_kept_day_is_used_up_to_one_calendar_month_old(age: int, used: bool) -> None:
    kept_day = TODAY - datetime.timedelta(days=age)
    kept = {"sensor.eds": {kept_day.isoformat(): _kept_from_complete(kept_day)["sensor.eds"][kept_day.isoformat()]}}
    lost = _provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "complete"), kept)
    if used:
        _assert_close(lost.get_buy_real_prices(), _with_tariffs_buy())
    else:
        assert lost.get_buy_real_prices() == {}  # no price from the sensor: the history fills those hours


def test_without_a_kept_day_the_lost_hours_have_no_price_and_nothing_is_priced_without_tariffs() -> None:
    lost = _provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "empty"), {})
    assert lost.get_buy_real_prices() == {}
    assert lost.get_sell_real_prices() == {}


@pytest.mark.parametrize("state", ["no_grid", "no_system"])
def test_a_partly_lost_attribute_is_corrected_from_the_good_read_and_its_price_is_not_counted_twice(state: str) -> None:
    """The two partial states EDS has: with the good read the lost amount is judged and added once, what the price has is never counted twice."""
    memory: dict = {}
    _read(memory, eds_attributes(TODAY, "complete"))
    lost = _read(memory, eds_attributes(TODAY, state), eds_attributes(TODAY, state))
    _assert_close(lost.get_buy_real_prices(), _with_tariffs_buy())
    _assert_close(lost.get_sell_real_prices(), _with_tariffs_sell())


@pytest.mark.parametrize(("state", "corrected"), [("no_grid", True), ("no_system", False)])
def test_without_a_good_read_the_hourly_tariffs_decide_a_partly_lost_attribute(state: str, corrected: bool) -> None:
    """EDS adds no tariffs while its hourly tariffs are empty, whatever the additional ones show: the kept day gives them. With the
    hourly tariffs there and no good read, nothing tells which tariffs are in the price: the hours have no price."""
    lost = _provider(eds_attributes(TODAY, state), eds_attributes(TODAY, state), _kept_from_complete())
    if corrected:
        _assert_close(lost.get_buy_real_prices(), _with_tariffs_buy())
    else:
        assert lost.get_buy_real_prices() == {}
        assert len(lost.tariff_lost_starts()) == 48


def test_an_absent_attribute_is_priced_as_before_even_with_a_kept_day() -> None:
    """Tariffs disabled: no attribute at all, so nothing is lost and nothing is corrected (the price is the sensor's own)."""
    provider = _provider(eds_attributes(TODAY, "absent"), eds_attributes(TODAY, "absent"), _kept_from_complete())
    buy = provider.get_buy_real_prices()
    assert buy == pytest.approx({moment: round(price_without_tariffs(TODAY, moment.hour), 2) for moment in buy}, abs=TOLERANCE)
    assert set(provider.get_price_sources().values()) == {"energidataservice:real"}
    assert provider.sell_price_details[datetime.datetime.combine(TODAY, datetime.time(EVENING))]["tariff_sum"] == 0.0


def test_tariffs_back_are_the_prices_at_the_next_read() -> None:
    kept = _kept_from_complete()
    provider = _provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "empty"), kept)
    assert provider.get_buy_real_prices()
    provider.set_snapshot({"attributes": {"sensor.eds": eds_attributes(TODAY, "complete"), "sensor.eds_sell": eds_attributes(TODAY, "complete")}, "values": {}})
    provider.update_prices()
    assert set(provider.get_price_sources().values()) == {"energidataservice:real"}
    _assert_close(provider.get_buy_real_prices(), _with_tariffs_buy())


def test_the_loss_is_logged_once_not_at_every_read(caplog) -> None:
    provider = _provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "empty"), _kept_from_complete())
    with caplog.at_level(logging.INFO, logger=SENSOR_LOG):
        for _ in range(3):
            provider.update_prices()
    assert sum("empty or incomplete tariffs" in record.getMessage() for record in caplog.records) == 2  # one for buy, one for sell


# --------------------------------------------------------------------------- the engine: scheduled read, restart, trial


def _engine(buy_tariffs: str, sell_tariffs: str | None = None):
    engine = CJPEngine(const.build_config({**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell"}), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)))
    snap.price_data["attributes"]["sensor.price"] = _engine_attributes(buy_tariffs)
    snap.price_data["attributes"]["sensor.sell"] = _engine_attributes(sell_tariffs or buy_tariffs)
    assert engine.run_job(snap, engine.startup, {}).error is None
    engine.solar_configured = True
    return engine, snap


def _engine_attributes(tariffs: str) -> dict:
    """The attributes of eds_attributes(), for the engine's day (DAY)."""
    return eds_attributes(DAY, tariffs)


def _set_buy_tariffs(snap, tariffs: str) -> None:
    """A new read of the buy sensor. A new dict: the engine's provider still holds the previous read's dict."""
    snap.price_data = {**snap.price_data, "attributes": {**snap.price_data["attributes"], "sensor.price": _engine_attributes(tariffs)}}


def _engine_buy(engine, snap) -> dict:
    result = engine.run_job(snap, engine.price_update)
    assert result.error is None, result.error
    return engine.price_provider.get_buy_real_prices()


def test_the_scheduled_read_prices_a_lost_buy_sensor_with_the_kept_tariffs_and_stores_no_corrected_price() -> None:
    engine, snap = _engine("complete")
    complete = _engine_buy(engine, snap)
    assert engine.run_job(snap, engine.economy_store_prices).error is None  # the hour end keeps today's tariffs
    kept = engine.economy_db["sell_tariff_days"]["sensor.price"][DAY.isoformat()]
    assert kept["tariffs"] is not None

    engine.tariff_memory.clear()  # a restart: no good read, so the kept day is what corrects the lost hours
    _set_buy_tariffs(snap, "empty")  # the fetch failed
    lost = _engine_buy(engine, snap)
    _assert_close(lost, complete)
    assert engine.price_provider.get_buy_price_entity_id() == "sensor.price"
    assert set(engine.price_provider.get_price_sources().values()) >= {"energidataservice:corrected"}
    # the economy keeps only measured prices: the corrected hours of this read are not stored as published
    before = dict(engine.economy_db.get("prices") or {})
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    assert dict(engine.economy_db.get("prices") or {}) == before


def test_after_a_restart_the_kept_tariffs_are_used() -> None:
    engine, snap = _engine("complete")
    complete = _engine_buy(engine, snap)
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    # the database as it is written and read back, then a new engine started the way the integration starts it (startup with the
    # databases): the kept tariffs must be loaded before the first grid price read, or the first read has no price for the lost hours
    databases = {"economy": decode(json.loads(json.dumps(encode(dict(engine.economy_db)))))}
    restarted = CJPEngine(const.build_config({**OPTIONS, "energidataservice_sell_entity_id": "sensor.sell"}), "cjp_test", TEXTS)
    snap2 = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)))
    snap2.price_data = {**snap2.price_data, "attributes": {
        **snap2.price_data["attributes"], "sensor.price": _engine_attributes("empty"), "sensor.sell": _engine_attributes("empty"),
    }}
    assert restarted.run_job(snap2, restarted.startup, databases).error is None
    _assert_close(restarted.price_provider.get_buy_real_prices(), complete)


def test_after_a_restart_without_kept_tariffs_the_lost_hours_have_no_price_from_the_sensor() -> None:
    fresh, snap = _engine("empty")
    assert _engine_buy(fresh, snap) == {}


def _trial(engine, snap) -> str:
    """The coordinator's trial (coordinator/data.py sets price_trial): the engine's provider keeps its stored prices."""
    snap.price_trial = True
    try:
        return engine.run_job(snap, engine.price_trial).value
    finally:
        snap.price_trial = False


def test_the_trial_of_a_lost_read_is_judged_not_refused_and_settles() -> None:
    """The tariffs going missing is judged on the corrected prices (a change to the same prices is no plan), not refused."""
    engine, snap = _engine("complete")
    _engine_buy(engine, snap)
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    _set_buy_tariffs(snap, "empty")
    first = _trial(engine, snap)
    # the good read (the complete one) judges the lost read as a drop: its prices are corrected to the good read's, which are the
    # stored ones, so the trial is "same" and the plan is not changed
    assert first == "same"
    _engine_buy(engine, snap)  # the scheduled read stores them
    assert _trial(engine, snap) == "same"


def test_the_trial_refuses_a_lost_read_without_a_good_read_or_a_kept_day_when_hours_would_be_lost() -> None:
    engine, snap = _engine("complete")
    _engine_buy(engine, snap)  # no economy store: nothing kept
    engine.tariff_memory.clear()  # no good read to judge the lost read with
    _set_buy_tariffs(snap, "empty")
    assert _trial(engine, snap) == "worse"  # the stored hours have no price now


# --------------------------------------------------------------------------- B2: a raw sell sensor and a buy sensor that lost its tariffs


def test_a_raw_sell_sensor_takes_the_selling_costs_of_a_buy_sensor_that_lost_its_tariffs() -> None:
    provider = _provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "absent"), _kept_from_complete())
    sell = provider.get_sell_real_prices()
    assert sell
    # no tariffs in the raw price, so only the selling fee and Energinet's net and system tariff of the kept day come off it
    for hour in range(24):
        moment = datetime.datetime.combine(TODAY, datetime.time(hour))
        assert sell[moment] == pytest.approx(price_without_tariffs(TODAY, hour) - 0.03 - 0.15 - 0.068, abs=TOLERANCE)
    assert set(provider.get_price_sources(sell_prices=True).values()) == {"energidataservice:corrected"}


def test_a_raw_sell_sensor_with_the_buy_tariffs_lost_and_no_kept_day_has_no_sell_price() -> None:
    provider = _provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "absent"), {})
    assert [price for price in provider.get_sell_real_prices().values() if price == price] == []  # NaN is no price


def test_a_buy_sensor_without_the_attribute_leaves_a_raw_sell_sensor_as_before() -> None:
    provider = _provider(eds_attributes(TODAY, "absent"), eds_attributes(TODAY, "absent"), _kept_from_complete())
    sell = provider.get_sell_real_prices()
    assert set(provider.get_price_sources(sell_prices=True).values()) == {"energidataservice:real"}
    assert sell[datetime.datetime.combine(TODAY, datetime.time(EVENING))] == pytest.approx(
        price_without_tariffs(TODAY, EVENING) - 0.03, abs=TOLERANCE)


# --------------------------------------------------------------------------- the kept day: the newest USABLE one


def test_the_newest_usable_kept_day_is_used_when_a_newer_record_is_damaged_or_in_the_future() -> None:
    yesterday, today, tomorrow = (TODAY + datetime.timedelta(days=delta) for delta in (-1, 0, 1))
    kept = {"sensor.eds": {
        yesterday.isoformat(): _kept_from_complete(yesterday)["sensor.eds"][yesterday.isoformat()],
        today.isoformat(): {"tariffs": {"transmissions_nettarif": "damaged"}},
        tomorrow.isoformat(): _kept_from_complete(tomorrow)["sensor.eds"][tomorrow.isoformat()],
    }}
    _assert_close(_provider(eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "complete"), kept).get_buy_real_prices(), _with_tariffs_buy())


# --------------------------------------------------------------------------- the partial states and the log line


@pytest.mark.parametrize("state", ["no_grid", "no_system"])
def test_the_partial_states_are_judged_as_lost(state: str) -> None:
    assert _provider(eds_attributes(TODAY, state)).get_buy_real_prices() == {}  # no kept day: no price without them


def test_a_price_trial_logs_no_tariff_state_line(caplog) -> None:
    engine, snap = _engine("complete")
    _engine_buy(engine, snap)
    assert engine.run_job(snap, engine.economy_store_prices).error is None  # a kept day: the state line is info, not a warning
    _set_buy_tariffs(snap, "empty")
    with caplog.at_level(logging.INFO, logger=SENSOR_LOG):
        assert _trial(engine, snap) == "same"  # the engine's own read logs the one change of state
        _engine_buy(engine, snap)  # the scheduled read has stored the state
        before = len(caplog.records)
        assert _trial(engine, snap) == "same"  # the trial of the same data logs nothing
    assert not [record for record in caplog.records[before:] if "tariffs" in record.getMessage() and record.name == SENSOR_LOG]


# --------------------------------------------------------------------------- B3: corrected hours are not filled from the recorder


def test_a_corrected_hour_is_never_filled_from_the_recorder_without_its_tariffs() -> None:
    engine, snap = _engine("complete")
    _engine_buy(engine, snap)
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    engine.economy_db.get("prices", {}).clear()  # as if the hours had not been stored yet (the plan read them corrected)
    engine.tariff_memory.clear()  # no good read: the kept day corrects the hours
    _set_buy_tariffs(snap, "empty")
    _engine_buy(engine, snap)
    assert engine.run_job(snap, engine.economy_store_prices).error is None
    early = float(engine.run_job(snap, engine._economy_ts, datetime.datetime.combine(DAY, datetime.time(3))).value)
    assert early in engine.economy_db.get("prices_unmeasured", {})
    # the recorder's price of that hour is the sensor's price without tariffs: it must not become the economy's price
    assert engine.run_job(snap, engine.economy_update, {"prices": {early: 0.45 * (1 + VAT)}}).error is None
    assert early not in engine.economy_db.get("prices_history", {})
    assert early not in engine.economy_db.get("prices", {})


# --------------------------------------------------------------------------- the chart: only a forecast is drawn as forecast


@pytest.mark.parametrize(("label", "forecast"), [
    ("energidataservice:real", False), ("energidataservice:forecast", True), ("energidataservice:corrected", False),
    ("database", True), ("offline", True),
])
def test_only_a_forecast_is_drawn_as_forecast(label: str, forecast: bool) -> None:
    start = datetime.datetime.combine(DAY, datetime.time(0))
    prices = {start + datetime.timedelta(hours=hour): 1.0 for hour in range(4)}
    rows = price_chart_rows(prices, {}, {moment: label for moment in prices}, start, 1, 2)
    assert rows and {row["forecast"] for row in rows} == {forecast}


# --------------------------------------------------------------------------- B1: a COMPLETE attribute whose prices lack tariffs (a fetch in progress)


def _in_price(parts: str, hour: int) -> float:
    """The tariffs (before VAT) that a price has: all of them, the fixed (additional) ones only, or none (EDS connector empty)."""
    return {"all": sum(ADDITIONAL.values()) + grid(hour), "fixed": sum(ADDITIONAL.values()), "none": 0.0}[parts]


def read_attributes(day: datetime.date, parts: str, tomorrow: bool = True, extra=lambda date, hour: 0.0) -> dict:
    """A COMPLETE attribute as EDS shows it, whose prices (today and tomorrow) have only `parts` in them; `extra` adds to the spot price."""
    attributes = eds_attributes(day, "complete")
    attributes["tomorrow_valid"] = tomorrow
    for key, date in (("raw_today", day), ("raw_tomorrow", day + datetime.timedelta(days=1))):
        attributes[key] = [row(date, hour, (spot(hour) + extra(date, hour) + _in_price(parts, hour)) * (1 + VAT)) for hour in range(24)]
    return attributes


def _read(memory: dict, buy: dict, sell: dict | None = None, now: datetime.datetime = NOW, kept: dict | None = None, record: bool = True):
    provider = _provider(buy, sell if sell is not None else buy, kept, now=now)
    provider.set_tariff_memory(memory, record=record)
    provider.update_prices()
    return provider


def _assert_buy_is_with_tariffs(provider, days) -> None:
    prices = provider.get_buy_real_prices()
    for day in days:
        for hour in range(24):
            moment = datetime.datetime.combine(day, datetime.time(hour))
            assert prices[moment] == pytest.approx(price_with_tariffs(day, hour), abs=TOLERANCE), moment


def test_a_fetch_in_progress_with_nothing_in_is_priced_from_the_good_read() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"))
    provider = _read(memory, read_attributes(TODAY, "none"), read_attributes(TODAY, "none"))
    _assert_buy_is_with_tariffs(provider, [TODAY, TOMORROW])
    assert set(provider.get_price_sources().values()) == {"energidataservice:real"}  # the good read's own prices are real, not corrected


def test_a_fetch_in_progress_with_only_the_fixed_tariffs_in_is_corrected_by_the_grid_tariff() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"))
    provider = _read(memory, read_attributes(TODAY, "fixed"), read_attributes(TODAY, "fixed"))
    _assert_buy_is_with_tariffs(provider, [TODAY, TOMORROW])


def test_tomorrows_prices_arriving_in_that_state_are_corrected_with_the_good_read_tariffs() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all", tomorrow=False), read_attributes(TODAY, "all", tomorrow=False))
    provider = _read(memory, read_attributes(TODAY, "none"), read_attributes(TODAY, "none"))  # tomorrow is new and lacks them too
    _assert_buy_is_with_tariffs(provider, [TODAY, TOMORROW])


def test_midnight_in_that_state_is_judged_on_the_new_day_and_corrected() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"))
    after_midnight = datetime.datetime.combine(TOMORROW, datetime.time(0, 30))
    provider = _read(memory, read_attributes(TOMORROW, "none"), read_attributes(TOMORROW, "none"), now=after_midnight)
    _assert_buy_is_with_tariffs(provider, [TOMORROW])


def test_an_ordinary_change_of_the_prices_is_accepted_as_it_is() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"))
    provider = _read(memory, read_attributes(TODAY, "all", extra=lambda date, hour: 0.1), read_attributes(TODAY, "all"))
    prices = provider.get_buy_real_prices()
    assert prices[datetime.datetime.combine(TODAY, datetime.time(12))] == pytest.approx(price_with_tariffs(TODAY, 12) + 0.1 * (1 + VAT), abs=TOLERANCE)
    assert set(provider.get_price_sources().values()) == {"energidataservice:real"}


def test_a_correction_of_a_few_spot_prices_is_accepted_as_it_is() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"))
    corrected = lambda date, hour: 0.3 if date == TODAY and hour in (10, 11, 12) else 0.0  # noqa: E731
    provider = _read(memory, read_attributes(TODAY, "all", extra=corrected), read_attributes(TODAY, "all"))
    assert provider.get_buy_real_prices()[datetime.datetime.combine(TODAY, datetime.time(11))] == pytest.approx(
        price_with_tariffs(TODAY, 11) + 0.3 * (1 + VAT), abs=TOLERANCE)
    assert set(provider.get_price_sources().values()) == {"energidataservice:real"}


def test_the_tariffs_back_are_the_prices_at_once() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"))
    _read(memory, read_attributes(TODAY, "none"), read_attributes(TODAY, "none"), now=NOW + datetime.timedelta(hours=1))
    provider = _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"), now=NOW + datetime.timedelta(hours=2))
    _assert_buy_is_with_tariffs(provider, [TODAY, TOMORROW])
    assert set(provider.get_price_sources().values()) == {"energidataservice:real"}
    assert memory["sensor.eds"]["since"] is None


def test_a_dropped_state_lasting_more_than_24_hours_is_accepted_so_it_cannot_lock() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"))
    _read(memory, read_attributes(TODAY, "none"), read_attributes(TODAY, "none"), now=NOW + datetime.timedelta(hours=1))
    late = NOW + datetime.timedelta(hours=26)
    provider = _read(memory, read_attributes(TODAY, "none"), read_attributes(TODAY, "none"), now=late)
    # accepted: the prices are the read's own (without tariffs), and the read is recorded as the good one
    assert provider.get_buy_real_prices()[datetime.datetime.combine(TOMORROW, datetime.time(10))] == pytest.approx(
        price_without_tariffs(TOMORROW, 10), abs=TOLERANCE)
    assert memory["sensor.eds"]["since"] is None


def test_a_price_trial_judges_a_dropped_read_but_records_nothing_and_the_planned_read_then_records_the_drop() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"))
    trial = _read(memory, read_attributes(TODAY, "none"), read_attributes(TODAY, "none"), now=NOW + datetime.timedelta(hours=1), record=False)
    _assert_buy_is_with_tariffs(trial, [TODAY, TOMORROW])
    assert memory["sensor.eds"].get("since") is None
    planned = _read(memory, read_attributes(TODAY, "none"), read_attributes(TODAY, "none"), now=NOW + datetime.timedelta(hours=1))
    _assert_buy_is_with_tariffs(planned, [TODAY, TOMORROW])
    assert memory["sensor.eds"]["since"] == NOW + datetime.timedelta(hours=1)


@pytest.mark.parametrize("parts", ["none", "fixed"])
def test_a_sell_sensor_alone_subtracts_what_its_price_still_has_when_its_tariffs_are_judged_dropped(parts: str) -> None:
    memory: dict = {}
    kept = _kept_from_complete()
    _read(memory, eds_attributes(TODAY, "absent"), read_attributes(TODAY, "all"), kept=kept)
    provider = _read(memory, eds_attributes(TODAY, "absent"), read_attributes(TODAY, parts), kept=kept)
    sell = provider.get_sell_real_prices()
    expected = _with_tariffs_sell()
    for hour in range(24):
        moment = datetime.datetime.combine(TODAY, datetime.time(hour))
        assert sell[moment] == pytest.approx(expected[moment], abs=TOLERANCE), moment
    assert set(provider.get_price_sources(sell_prices=True).values()) == {"energidataservice:corrected"}


def test_a_change_where_only_some_hours_look_like_a_drop_is_an_ordinary_change() -> None:
    memory: dict = {}
    _read(memory, read_attributes(TODAY, "all"), read_attributes(TODAY, "all"))
    # hours 0 to 5 of today lack all their tariffs (as a drop would look), the other hours do not: not every hour fits, so not a drop
    mixed = read_attributes(TODAY, "all")
    mixed["raw_today"] = [
        row(TODAY, hour, price_without_tariffs(TODAY, hour) if hour < 6 else price_with_tariffs(TODAY, hour)) for hour in range(24)
    ]
    provider = _read(memory, mixed, read_attributes(TODAY, "all"))
    prices = provider.get_buy_real_prices()
    assert prices[datetime.datetime.combine(TODAY, datetime.time(3))] == pytest.approx(price_without_tariffs(TODAY, 3), abs=TOLERANCE)
    assert set(provider.get_price_sources().values()) == {"energidataservice:real"}


def test_an_engine_price_trial_of_a_dropped_read_records_no_good_read_and_the_planned_read_does() -> None:
    engine, snap = _engine("complete")  # the startup read is a good read
    assert engine.tariff_memory["sensor.price"]["rows"]
    snap.price_data = {**snap.price_data, "attributes": {**snap.price_data["attributes"], "sensor.price": read_attributes(DAY, "none")}}
    assert _trial(engine, snap) in ("same", "changed")
    assert engine.tariff_memory["sensor.price"].get("since") is None  # the trial judged the drop and recorded nothing
    _engine_buy(engine, snap)  # the planned read records the drop: the good read stays, its start is kept
    assert engine.tariff_memory["sensor.price"]["since"] == snap.now


# --------------------------------------------------------------------------- the good read: published rows, rounding, lost attributes


def _lost_attributes(day: datetime.date, parts: str, tariffs: str) -> dict:
    """Prices with `parts` in them (read_attributes) and the tariffs attribute of the state `tariffs` (eds_attributes)."""
    attributes = read_attributes(day, parts)
    attributes["tariffs"] = eds_attributes(day, tariffs)["tariffs"]
    return attributes


def test_the_good_read_keeps_the_published_rows_and_never_the_forecast() -> None:
    attributes = eds_attributes(TODAY, "complete")
    attributes["forecast"] = [row(TOMORROW, hour, 99.0) for hour in range(24)]
    memory: dict = {}
    _read(memory, attributes)
    kept = next(iter(memory.values()))["rows"]
    assert 99.0 not in kept.values()  # the forecast is never remembered
    assert len(kept) == 48  # today and tomorrow, as published
    attributes["tomorrow_valid"] = False
    memory = {}
    _read(memory, attributes)
    assert all(moment.date() == TODAY for moment in next(iter(memory.values()))["rows"])


def test_two_decimals_are_judged_with_their_rounding_and_corrected() -> None:
    memory: dict = {}
    _read(memory, rounded(eds_attributes(TODAY, "complete"), 2))
    lost = _read(memory, rounded(read_attributes(TODAY, "none"), 2))  # a fetch in progress: the connector is empty
    assert len(lost.get_buy_real_prices()) == 48
    _assert_buy_is_with_tariffs(lost, [TODAY, TOMORROW])


def test_a_fetch_that_runs_and_then_fails_is_corrected_from_the_good_read_both_times() -> None:
    memory: dict = {}
    _read(memory, eds_attributes(TODAY, "complete"))
    _assert_buy_is_with_tariffs(_read(memory, read_attributes(TODAY, "none")), [TODAY, TOMORROW])  # the fetch is running
    failed = read_attributes(TODAY, "none")  # the fetch failed: the next read has no tariffs in the attribute either
    failed["tariffs"] = eds_attributes(TODAY, "empty")["tariffs"]
    _assert_buy_is_with_tariffs(_read(memory, failed), [TODAY, TOMORROW])


def test_additional_tariffs_in_the_price_with_full_hourly_tariffs_in_the_attribute_add_only_the_grid_tariff() -> None:
    memory: dict = {}
    _read(memory, eds_attributes(TODAY, "complete"))
    lost = _read(memory, _lost_attributes(TODAY, "fixed", "complete"))  # the price has the additional tariffs only, the attribute is whole
    _assert_buy_is_with_tariffs(lost, [TODAY, TOMORROW])


TWO_DECIMAL_FIXED = {"transmissions_nettarif": 0.15, "systemtarif": 0.07, "elafgift": 1.13}  # with VAT, rounded to 2 decimals


def _two_decimal_attributes(day: datetime.date, grid_in_price: bool) -> dict:
    """An EDS sensor with 2 decimals: a complete attribute whose hourly grid tariff is 0.17; its prices have that grid tariff in them
    only when grid_in_price (a fetch in progress has the connector empty while the attribute is complete)."""
    def price(date: datetime.date, hour: int) -> float:
        return spot(hour) * (1 + VAT) + sum(TWO_DECIMAL_FIXED.values()) + (0.17 if grid_in_price else 0.0)

    tomorrow = day + datetime.timedelta(days=1)
    return {
        "raw_today": [row(day, hour, price(day, hour), 2) for hour in range(24)],
        "tomorrow_valid": True,
        "raw_tomorrow": [row(tomorrow, hour, price(tomorrow, hour), 2) for hour in range(24)],
        "tariffs": {"additional_tariffs": dict(TWO_DECIMAL_FIXED), "tariffs": {str(hour): 0.17 for hour in range(24)}},
    }


def test_a_grid_only_drop_of_17_ore_with_2_decimals_is_judged_and_corrected() -> None:
    memory: dict = {}
    _read(memory, _two_decimal_attributes(TODAY, True))
    drop = _read(memory, _two_decimal_attributes(TODAY, False))  # the grid tariff is not in the prices, the attribute is complete
    prices = drop.get_buy_real_prices()
    for day in (TODAY, TOMORROW):
        for hour in range(24):
            moment = datetime.datetime.combine(day, datetime.time(hour))
            assert prices[moment] == pytest.approx(spot(hour) * (1 + VAT) + sum(TWO_DECIMAL_FIXED.values()) + 0.17, abs=0.02), moment
    assert not drop.providers[0].corrected_buy_starts  # every hour has the good read's own price: none is a corrected one


def test_the_hours_of_the_good_read_are_not_marked_corrected_when_a_fetch_is_in_progress() -> None:
    memory: dict = {}
    _read(memory, eds_attributes(TODAY, "complete"))
    fetching = _read(memory, read_attributes(TODAY, "none"))
    assert not fetching.providers[0].corrected_buy_starts
    assert len(fetching.get_buy_real_prices()) == 48


@pytest.mark.parametrize("state", ["empty", "no_grid"])
def test_an_outage_over_24_hours_is_corrected_with_the_kept_day(state: str) -> None:
    """A lost read after more than 24 hours is no drop any more: with the hourly tariffs empty the kept day corrects its prices."""
    later = NOW + datetime.timedelta(hours=25)
    day = later.date()
    memory: dict = {}
    _read(memory, eds_attributes(TODAY, "complete"))
    lost = _read(memory, eds_attributes(day, state), eds_attributes(day, state), now=later, kept=_kept_from_complete())
    _assert_buy_is_with_tariffs(lost, [day, day + datetime.timedelta(days=1)])


def test_after_a_restart_an_empty_attribute_is_corrected_with_the_kept_day_without_any_good_read() -> None:
    lost = _read({}, eds_attributes(TODAY, "empty"), eds_attributes(TODAY, "empty"), kept=_kept_from_complete())
    _assert_close(lost.get_buy_real_prices(), _with_tariffs_buy())


def test_a_sell_sensor_with_only_hourly_tariffs_left_and_no_good_read_has_no_sell_price() -> None:
    """Nothing tells which tariffs are in its price during a retry: no sell price, never one that may be too high."""
    lost = _provider(eds_attributes(TODAY, "complete"), eds_attributes(TODAY, "no_system"), _kept_from_complete())
    assert lost.get_sell_real_prices() == {}


@pytest.mark.parametrize("state", ["empty", "no_grid"])
def test_an_outage_over_24_hours_corrects_the_sell_price_with_the_kept_day(state: str) -> None:
    lost = _provider(eds_attributes(TODAY, "complete"), eds_attributes(TODAY, state), _kept_from_complete(TODAY - datetime.timedelta(days=2)))
    _assert_close(lost.get_sell_real_prices(), _with_tariffs_sell())


def test_the_lost_hours_are_known_also_when_the_provider_has_no_price_at_all() -> None:
    """No kept day and no other provider: the offline prices fill the hours, and the economy must know that their tariffs are lost."""
    engine, snap = _engine("empty")
    engine.tariff_memory.clear()
    engine.run_job(snap, engine.update_grid_prices)
    assert engine.grid_price_cache.get("lost_tariffs")
