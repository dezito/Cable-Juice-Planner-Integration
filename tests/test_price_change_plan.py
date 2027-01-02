"""A change of a price entity's data plans again soon. The snapshot is judged on a provider of its own before anything is stored
(engine price_trial): stored and planned only when a map's hourly prices changed and no future hour was lost. The debounce and the
cap keep it to one plan, an unavailable entity is not read, a failed plan stays owed, unload cancels what is waiting, and the
tariff retries are not used up."""

from __future__ import annotations

import asyncio
import copy
import datetime
import logging
import math
import re
import types
import zoneinfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.cable_juice_planner.const import build_config, default_options
from custom_components.cable_juice_planner.coordinator.constants import PRICE_CHANGE_MIN_INTERVAL_SECONDS as CAP_SECONDS
from custom_components.cable_juice_planner.coordinator import events as coordinator_events
from custom_components.cable_juice_planner.coordinator.coordinator import CJPCoordinator
from custom_components.cable_juice_planner.engine.pricing import price_maps, price_maps_verdict
from custom_components.cable_juice_planner.prices.combined import CombinedPriceProvider
from custom_components.cable_juice_planner.prices import EnergiDataServicePriceProvider, StromligningPriceProvider
from custom_components.cable_juice_planner.prices import intervals
from custom_components.cable_juice_planner.prices.factory import PROVIDER_CLASSES, create_price_provider
from custom_components.cable_juice_planner.prices.intervals import common_interval_minutes, isolated_interval_state

from .conftest import MOCK_OPTIONS, PREFIX, PRICE, async_advance, async_setup, async_unload_and_join, make_entry, price_rows, set_source_states

COPENHAGEN = zoneinfo.ZoneInfo("Europe/Copenhagen")


@pytest.fixture(autouse=True)
def _no_clock_driven_reads(monkeypatch):
    """The hourly and periodic triggers (the scheduled price read at minute 2, the cron every few minutes, the preheat, the hour end)
    run when the test's time crosses them, so a test would depend on the time of day. Those without an hour are left out here;
    a test runs the job it needs itself. The daily triggers (with an hour) stay."""
    from custom_components.cable_juice_planner.coordinator import events as coordinator_events

    real = coordinator_events.async_track_time_change

    def without_hourly_triggers(hass, action, *args, **kwargs):
        if kwargs.get("hour") is None:
            return lambda: None
        return real(hass, action, *args, **kwargs)

    monkeypatch.setattr(coordinator_events, "async_track_time_change", without_hourly_triggers)
UTC = datetime.timezone.utc
SINCE = dt_util.now().replace(minute=0, second=0, microsecond=0)


def _hours(*pairs: tuple[int, float]) -> dict:
    return {SINCE + datetime.timedelta(hours=hour): price for hour, price in pairs}


# --- the verdict of one trial, on maps of hourly prices (engine/pricing.py) ---------------------------------------------------------


def _maps(buy: dict, sell: dict | None = None) -> dict:
    return {"buy_real": buy, "buy_forecast": {}, "sell_real": sell or {}, "sell_forecast": {}}


def test_the_same_prices_are_the_same() -> None:
    assert price_maps_verdict(_maps(_hours((0, 1.0), (1, 2.0))), _maps(_hours((0, 1.0), (1, 2.0))), SINCE) == "same"


def test_changed_prices_for_the_same_hours_are_changed() -> None:
    assert price_maps_verdict(_maps(_hours((0, 1.0), (1, 2.0))), _maps(_hours((0, 1.0), (1, 2.5))), SINCE) == "changed"


def test_hours_added_are_changed() -> None:
    assert price_maps_verdict(_maps(_hours((0, 1.0))), _maps(_hours((0, 1.0), (1, 2.0))), SINCE) == "changed"


def test_a_change_of_a_sell_map_alone_is_changed() -> None:
    before = _maps(_hours((0, 1.0)), _hours((0, 0.5)))
    assert price_maps_verdict(before, _maps(_hours((0, 1.0)), _hours((0, 0.7))), SINCE) == "changed"


def test_an_hour_lost_from_any_map_is_worse_not_changed() -> None:
    before = _maps(_hours((0, 1.0)), _hours((0, 0.5), (1, 0.6)))
    assert price_maps_verdict(before, _maps(_hours((0, 1.0)), _hours((0, 0.5))), SINCE) == "worse"
    forecast = {"buy_real": {}, "buy_forecast": _hours((5, 1.0)), "sell_real": {}, "sell_forecast": {}}
    assert price_maps_verdict(forecast, {"buy_real": {}, "buy_forecast": {}, "sell_real": {}, "sell_forecast": {}}, SINCE) == "worse"


def test_hours_before_the_current_hour_are_not_compared() -> None:
    before = _maps(_hours((-1, 0.5), (0, 1.0)))
    assert price_maps_verdict(before, _maps(_hours((0, 1.0))), SINCE) == "same"  # the hour that has passed: the rollover


def test_a_dst_day_with_25_hours_is_judged_hour_by_hour() -> None:
    """A real Energi Data Service provider on the autumn change (25 hours, the repeated 02:00 hour)."""
    day = datetime.date(2026, 10, 25)
    start = datetime.datetime(2026, 10, 24, 22, tzinfo=UTC)  # local midnight, UTC

    def provider_with(rows: list[dict]) -> dict:
        provider = EnergiDataServicePriceProvider(build_config({**default_options(), "energidataservice_buy_entity_id": "sensor.eds"}))
        provider.shared_data = {"attributes": {"sensor.eds": {"raw_today": rows, "tomorrow_valid": False}}, "values": {}, "version": 1}
        provider.now = datetime.datetime.combine(day, datetime.time(12), tzinfo=COPENHAGEN)
        provider.tz = COPENHAGEN
        provider.update_prices()
        return {"buy_real": dict(provider.buy_real_prices), "buy_forecast": {}, "sell_real": {}, "sell_forecast": {}}

    rows = [{"hour": (start + datetime.timedelta(hours=index)).isoformat(), "price": 1.0 + index / 100} for index in range(25)]
    local_midnight = datetime.datetime.combine(day, datetime.time(0))  # the provider keys its hours by naive local time
    before = provider_with(rows)
    assert len(before["buy_real"]) == 24  # the repeated 02:00 shares one price key (the provider keeps one row)
    assert price_maps_verdict(before, provider_with(rows), local_midnight) == "same"
    changed = [dict(row) for row in rows]
    changed[-1]["price"] = 9.0
    assert price_maps_verdict(before, provider_with(changed), local_midnight) == "changed"
    assert price_maps_verdict(before, provider_with(rows[:-1]), local_midnight) == "worse"


# --- the coordinator with the real provider and engine (coordinator/events.py) -------------------------------------------------


def _attributes(tomorrow_base: float = 0.8, *, tomorrow: bool = True, **extra) -> dict:
    """The attributes set_price_state gives the price entity: a change of tomorrow's base price changes every tomorrow hour."""
    today = dt_util.now().date()
    attributes = {
        "unit_of_measurement": "kr/kWh",
        "raw_today": price_rows(today, 1.0),
        "raw_tomorrow": price_rows(today + datetime.timedelta(days=1), tomorrow_base) if tomorrow else [],
        "tomorrow_valid": tomorrow,
        "forecast": [*price_rows(today + datetime.timedelta(days=2), 0.9), *price_rows(today + datetime.timedelta(days=3), 1.1)],
    }
    attributes.update(extra)
    return attributes


def _publish(hass: HomeAssistant, state: str = "1.2", **kwargs) -> None:
    hass.states.async_set(PRICE, state, _attributes(**kwargs))


async def _end_timer(hass: HomeAssistant, coordinator, timer: str) -> None:
    """The timer of the trigger (ceiling or window) is over: its handler runs now, as if the timer had fired. Used where the
    harness's clock does not move the timers the way the time of the test does."""
    cancel = getattr(coordinator, timer)
    if cancel is None:
        return
    cancel()
    if timer == "_price_ceiling":
        coordinator._price_ceiling_ended(dt_util.utcnow())
    elif timer == "_price_debounce":
        coordinator._price_debounce_ended(dt_util.utcnow())
    else:
        coordinator._price_window_ended(dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)


async def _settle(hass: HomeAssistant, seconds: float = 0) -> None:
    """Run the timers due within <seconds> (the debounce, the cap) and the jobs they start."""
    await async_advance(hass, seconds)
    await hass.async_block_till_done(wait_background_tasks=True)


WATCHED_JOBS = ("price_trial", "charge_trigger")  # the scheduled reads (minute 2, cron, preheat) run on their own timers


def _record_jobs(coordinator, monkeypatch, recorded: list[str]) -> None:
    original = coordinator.async_run_job

    async def recording(job_name, *args, **kwargs):
        if job_name in WATCHED_JOBS:
            recorded.append(job_name)
        return await original(job_name, *args, **kwargs)

    monkeypatch.setattr(coordinator, "async_run_job", recording)



async def test_hours_that_arrive_are_planned_once_with_the_new_prices(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    _publish(hass, tomorrow=False)  # tomorrow's prices are gone: an hour is lost, the trial stores nothing, no plan
    await _settle(hass, 30)
    assert recorded == ["price_trial"]
    recorded.clear()
    coordinator._handle_price_update(None)  # the scheduled read (minute 2) stores what it has: changed, so planned once
    await _settle(hass, 30)
    assert recorded == ["charge_trigger"]
    recorded.clear()
    await _settle(hass, CAP_SECONDS)  # the window of the trial is over
    _publish(hass)  # tomorrow's prices are out: hours added to the stored ones, planned once
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"]
    await async_unload_and_join(hass, loaded_entry)


async def test_a_state_tick_or_an_unrelated_attribute_plans_nothing(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    hass.states.async_set(PRICE, "1.3", dict(hass.states.get(PRICE).attributes))  # the current price ticks over, no row changed
    await _settle(hass, 30)
    assert recorded == []
    hass.states.async_set(PRICE, "1.3", _attributes(note_for_the_user="unrelated"))  # an attribute that is no price
    await _settle(hass, 30)
    assert recorded == ["price_trial"]  # judged: the same prices, nothing stored, no plan
    await async_unload_and_join(hass, loaded_entry)


async def test_a_trial_with_the_same_prices_stores_nothing(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    cache_before = engine.grid_price_cache
    last_update = cache_before.get("last_update")
    _publish(hass, note_for_the_user="unrelated")
    await _settle(hass, 30)
    assert engine.grid_price_cache is cache_before and engine.grid_price_cache.get("last_update") == last_update
    assert coordinator._price_retries == 0
    await async_unload_and_join(hass, loaded_entry)


async def test_a_burst_of_changes_is_read_and_planned_once(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    for base in (0.85, 0.9, 0.95, 1.0):
        _publish(hass, tomorrow_base=base)
        await _settle(hass, 5)  # the burst goes on: the debounce has not run out
    assert recorded == []
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"]
    await async_unload_and_join(hass, loaded_entry)



async def test_a_change_during_the_window_is_read_once_when_the_window_ends(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """One check at a time and at most one read per window: the changes during the window are one check, which reads the last state."""
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)  # the first read and its plan; the window runs for CAP_SECONDS
    assert recorded == ["price_trial", "charge_trigger"] and coordinator._price_window is not None
    recorded.clear()
    _publish(hass, tomorrow_base=1.0)
    await _settle(hass, 30)
    _publish(hass, tomorrow_base=1.1)  # the last change is the one that counts
    await _settle(hass, 30)
    assert recorded == [] and coordinator._price_dirty is True
    await _settle(hass, CAP_SECONDS)  # the window ends: one check reads 1.1 and plans once
    assert recorded == ["price_trial", "charge_trigger"] and coordinator._price_dirty is False
    await async_unload_and_join(hass, loaded_entry)



async def test_a_failed_plan_stays_owed_and_is_planned_when_the_window_ends(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    original = coordinator.async_run_job
    failures = [RuntimeError("planned to fail once")]

    async def failing_once(job_name, *args, **kwargs):
        if job_name == "charge_trigger" and failures:
            recorded.append(job_name)
            failures.pop()
            raise RuntimeError("planned to fail once")
        return await original(job_name, *args, **kwargs)

    monkeypatch.setattr(coordinator, "async_run_job", failing_once)
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"] and coordinator._price_owed is True
    await _settle(hass, CAP_SECONDS)  # the window ends: the owed plan runs
    assert recorded == ["price_trial", "charge_trigger", "charge_trigger"] and coordinator._price_owed is False
    await async_unload_and_join(hass, loaded_entry)


async def test_an_unavailable_price_entity_without_its_rows_is_not_checked_and_with_them_is_judged(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    hass.states.async_set(PRICE, "unavailable", {})  # the attributes are gone: the change is not checked at all
    await _settle(hass, 30)
    assert recorded == [] and coordinator._price_window is None
    hass.states.async_set(PRICE, "unavailable", _attributes(tomorrow_base=0.95))  # rows with no usable state: judged like any change
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"]
    await _settle(hass, CAP_SECONDS)
    _publish(hass)  # back, with other prices than the ones it had
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger", "price_trial", "charge_trigger"]
    await async_unload_and_join(hass, loaded_entry)


async def test_a_change_during_a_running_plan_is_judged_and_planned_after_it(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    async with coordinator._job_lock:  # a plan is running: the trial waits for it (no waiting here: the trial waits for this lock)
        _publish(hass, tomorrow_base=0.9)
        await async_advance(hass, 30)
        assert "charge_trigger" not in recorded
    await hass.async_block_till_done(wait_background_tasks=True)
    assert recorded.count("price_trial") == 1 and recorded.count("charge_trigger") == 1
    await async_unload_and_join(hass, loaded_entry)


async def test_the_tariff_retries_are_not_used_up_by_a_change(hass: HomeAssistant, loaded_entry) -> None:
    coordinator = loaded_entry.runtime_data
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)
    assert coordinator._price_retries == 0
    await async_unload_and_join(hass, loaded_entry)



async def test_unload_cancels_a_waiting_change_and_the_window(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)  # a read: the window runs
    assert coordinator._price_window is not None
    _publish(hass, tomorrow_base=1.0)  # a debounce is waiting
    assert coordinator._price_debounce is not None
    await async_unload_and_join(hass, loaded_entry)
    assert coordinator._price_debounce is None and coordinator._price_window is None and coordinator._price_ceiling is None
    assert coordinator._unsubs == []
    recorded.clear()
    _publish(hass, tomorrow_base=1.2)
    await _settle(hass, CAP_SECONDS + 30)
    assert recorded == []


async def test_two_cars_on_one_price_entity_each_plan_once(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    first = loaded_entry.runtime_data
    second_entry = make_entry("two")
    await async_setup(hass, second_entry)
    second = second_entry.runtime_data
    recorded_first: list[str] = []
    recorded_second: list[str] = []
    _record_jobs(first, monkeypatch, recorded_first)
    _record_jobs(second, monkeypatch, recorded_second)
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)
    assert recorded_first == ["price_trial", "charge_trigger"]
    assert recorded_second == ["price_trial", "charge_trigger"]
    await async_unload_and_join(hass, second_entry)
    await async_unload_and_join(hass, loaded_entry)


async def test_a_scheduled_read_that_comes_after_the_change_covers_it(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """The minute-2 read started after the change has the prices as they are now: the debounced trial is not run again."""
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    _publish(hass, tomorrow_base=0.9)
    coordinator._handle_price_update(None)  # the scheduled read, before the debounce has run out
    await _settle(hass, 30)
    assert "price_trial" not in recorded
    await async_unload_and_join(hass, loaded_entry)


async def test_each_change_restarts_the_debounce(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """The read waits for the last change of a burst: every change cancels the timer of the one before."""
    from custom_components.cable_juice_planner.coordinator import events as coordinator_events

    cancelled: list[int] = []
    real_call_later = coordinator_events.async_call_later

    def counting_call_later(hass_, delay, action):
        cancel = real_call_later(hass_, delay, action)

        def counted() -> None:
            cancelled.append(1)
            cancel()

        return counted

    monkeypatch.setattr(coordinator_events, "async_call_later", counting_call_later)
    for base in (0.85, 0.9, 0.95):
        _publish(hass, tomorrow_base=base)
        await hass.async_block_till_done()
    assert len(cancelled) == 2
    await async_unload_and_join(hass, loaded_entry)


async def test_an_attribute_that_disappears_is_not_checked(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """A tariff or fee that is no longer there makes the prices look better: no read on that change (the scheduled read is unchanged)."""
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    _publish(hass, note_for_the_user="a fee")
    await _settle(hass, 30)
    assert recorded == ["price_trial"]
    await _settle(hass, CAP_SECONDS)  # the window is over
    recorded.clear()
    _publish(hass)  # the fee attribute is gone
    await _settle(hass, CAP_SECONDS + 30)
    assert recorded == [] and coordinator._price_dirty is False
    await async_unload_and_join(hass, loaded_entry)


async def test_a_change_between_the_startup_read_and_the_listener_is_checked(hass: HomeAssistant, monkeypatch) -> None:
    """The prices changed after the startup read and before the listener was registered: the startup check covers it."""
    recorded: list[str] = []
    original_run = CJPCoordinator.async_run_job

    async def recording(self, job_name, *args, **kwargs):
        if job_name in WATCHED_JOBS:
            recorded.append(job_name)
        return await original_run(self, job_name, *args, **kwargs)

    original_register = coordinator_events.CoordinatorEvents._register_triggers

    def register_after_a_change(self) -> None:
        _publish(hass, tomorrow_base=0.9)  # no listener yet: the event is missed
        original_register(self)

    monkeypatch.setattr(CJPCoordinator, "async_run_job", recording)
    monkeypatch.setattr(coordinator_events.CoordinatorEvents, "_register_triggers", register_after_a_change)
    set_source_states(hass)
    entry = make_entry("startup")
    await async_setup(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert recorded.count("price_trial") == 1 and "charge_trigger" in recorded
    await async_unload_and_join(hass, entry)


async def test_a_partial_read_never_overwrites_the_prices_stored_now(hass: HomeAssistant, loaded_entry) -> None:
    """The trial judges against the prices stored now (not the last plan's): a read that loses an hour stores nothing."""
    coordinator = loaded_entry.runtime_data
    provider = coordinator.engine.price_provider
    maps_before = price_maps(provider)
    cache_before = coordinator.engine.grid_price_cache
    _publish(hass, tomorrow=False)
    await _settle(hass, 30)
    assert price_maps(provider) == maps_before
    assert coordinator.engine.grid_price_cache is cache_before
    await async_unload_and_join(hass, loaded_entry)


def _day_provider(rows: list[dict], day: datetime.date) -> dict:
    provider = EnergiDataServicePriceProvider(build_config({**default_options(), "energidataservice_buy_entity_id": "sensor.eds"}))
    provider.shared_data = {"attributes": {"sensor.eds": {"raw_today": rows, "tomorrow_valid": False}}, "values": {}, "version": 1}
    provider.now = datetime.datetime.combine(day, datetime.time(12), tzinfo=COPENHAGEN)
    provider.tz = COPENHAGEN
    provider.update_prices()
    return {"buy_real": dict(provider.buy_real_prices), "buy_forecast": {}, "sell_real": {}, "sell_forecast": {}}


def test_a_spring_day_with_23_hours_is_judged_hour_by_hour() -> None:
    day = datetime.date(2026, 3, 29)
    start = datetime.datetime(2026, 3, 28, 23, tzinfo=UTC)  # local midnight, UTC
    rows = [{"hour": (start + datetime.timedelta(hours=index)).isoformat(), "price": 1.0 + index / 100} for index in range(23)]
    local_midnight = datetime.datetime.combine(day, datetime.time(0))
    before = _day_provider(rows, day)
    assert len(before["buy_real"]) == 23
    assert price_maps_verdict(before, _day_provider(rows, day), local_midnight) == "same"
    changed = [dict(row) for row in rows]
    changed[-1]["price"] = 9.0
    assert price_maps_verdict(before, _day_provider(changed, day), local_midnight) == "changed"
    assert price_maps_verdict(before, _day_provider(rows[:-1], day), local_midnight) == "worse"


def test_quarter_hour_prices_are_judged_per_quarter_hour() -> None:
    """A 15-minute provider (Strømligning): a change of one quarter is a change, a lost quarter is worse."""
    day = datetime.date(2026, 12, 30)  # an ordinary day: 96 quarter hours
    start = datetime.datetime(2026, 12, 29, 23, tzinfo=UTC)  # local midnight, UTC
    rows = [
        {"start": (start + datetime.timedelta(minutes=15 * index)).isoformat(), "price": 1.0 + index / 1000}
        for index in range(96)
    ]

    def provider_with(data: list[dict]) -> dict:
        provider = StromligningPriceProvider(build_config({**default_options(), "stromligning_buy_current_price": "sensor.buy"}))
        provider.shared_data = {"attributes": {"sensor.buy": {"prices": data}}, "values": {}, "version": 1}
        provider.now = datetime.datetime.combine(day, datetime.time(12), tzinfo=COPENHAGEN)
        provider.tz = COPENHAGEN
        provider.update_prices()
        return {"buy_real": dict(provider.buy_real_prices), "buy_forecast": {}, "sell_real": {}, "sell_forecast": {}}

    local_midnight = datetime.datetime.combine(day, datetime.time(0))
    before = provider_with(rows)
    assert len(before["buy_real"]) == 96
    assert price_maps_verdict(before, provider_with(rows), local_midnight) == "same"
    changed = [dict(row) for row in rows]
    changed[-1]["price"] = 9.0
    assert price_maps_verdict(before, provider_with(changed), local_midnight) == "changed"
    assert price_maps_verdict(before, provider_with(rows[:-1]), local_midnight) == "worse"


# --- the trial's provider copies (prices/factory.py) ------------------------------------------------------------------------------

PROVIDER_DAY = datetime.date(2026, 10, 30)
PRICE_PACKAGE_LOGGER_NAME = "custom_components.cable_juice_planner.prices"
PROVIDER_NOW = datetime.datetime.combine(PROVIDER_DAY, datetime.time(10, 30), tzinfo=COPENHAGEN)
PROVIDER_SINCE = datetime.datetime.combine(PROVIDER_DAY, datetime.time(0))  # the provider keys its hours by naive local time
DAY_2 = PROVIDER_DAY + datetime.timedelta(days=1)
DAY_3 = PROVIDER_DAY + datetime.timedelta(days=2)


def _aware(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=COPENHAGEN)


def _iso_utc(moment: datetime.datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _sample_for(name: str) -> tuple[dict, dict]:
    """The options that configure one provider type, and sample attributes of its sensors (as the tests of each provider read them)."""
    hours = [_aware(PROVIDER_DAY, hour) for hour in range(24)]
    tomorrow = [_aware(DAY_2, hour) for hour in range(24)]
    if name == "energidataservice":
        return {"energidataservice_buy_entity_id": "sensor.eds"}, {"sensor.eds": {
            "raw_today": [{"hour": _iso_utc(moment), "price": 1.0 + index / 100} for index, moment in enumerate(hours)], "tomorrow_valid": False}}
    if name == "stromligning":
        return {"stromligning_buy_current_price": "sensor.stromligning"}, {"sensor.stromligning": {
            "prices": [{"start": _iso_utc(moment), "price": 1.0 + index / 100} for index, moment in enumerate(hours)]}}
    if name == "energypriceforecast":
        return {"energypriceforecast_buy_entity_id": "sensor.epf"}, {"sensor.epf": {"raw_today": [
            {"start": _iso_utc(moment), "end": _iso_utc(moment + datetime.timedelta(hours=1)), "value": 1.0 + index / 100}
            for index, moment in enumerate(hours)]}}
    if name == "spotforecast":
        return {"spotforecast_buy_entity_id": "sensor.spotforecast", "spot_vat": 19.0, "spot_surcharge": 0.2}, {"sensor.spotforecast": {"prices": [
            {"time": moment.isoformat(), "price": 1.0 + index / 100, "source": "market"} for index, moment in enumerate(hours)]}}
    if name == "elprognos":
        return {"elprognos_buy_entity_id": "sensor.elprognos", "spot_vat": 19.0, "spot_surcharge": 0.2}, {"sensor.elprognos": {"forecast": [
            {"start": moment.isoformat(), "value": 9.9, "spot": 0.5 + index / 100, "forecast": False} for index, moment in enumerate(hours)]}}
    if name == "wattcast":
        price = {"unit_of_measurement": "ct/kWh", "raw_today": [
            {"start": moment.isoformat(), "end": (moment + datetime.timedelta(hours=1)).isoformat(), "value": 10.0 + index} for index, moment in enumerate(hours)]}
        forecast = {"known_until": _aware(DAY_3, 0).isoformat(), "forecast": [
            {"start": _iso_utc(moment), "p50": 30.0, "p10": 20.0, "p90": 40.0, "k": 1} for moment in tomorrow]}
        return {"wattcast_buy_entity_id": "sensor.wattcast", "wattcast_forecast_entity_id": "sensor.wattcast_forecast", "spot_vat": 19.0, "spot_surcharge": 0.2}, {
            "sensor.wattcast": price, "sensor.wattcast_forecast": forecast}
    if name == "epexspot":
        return {"epexspot_buy_entity_id": "sensor.epex"}, {"sensor.epex": {"unit_of_measurement": "€/kWh", "data": [
            {"start_time": moment.isoformat(), "end_time": (moment + datetime.timedelta(hours=1)).isoformat(),
             "price_per_kwh": 1.0 + index / 100} for index, moment in enumerate(hours)]}}
    if name == "gespot":
        return {"gespot_buy_entity_id": "sensor.gespot"}, {"sensor.gespot": {
            "unit_of_measurement": "EUR/kWh", "data_source": "nordpool", "tomorrow_valid": False,
            "today_interval_prices": [{"time": moment, "value": 1.0 + index / 100, "raw_value": 0.8 + index / 100} for index, moment in enumerate(hours)]}}
    if name == "octopus":
        return {"octopus_buy_entity_id": "event.oct_today"}, {"event.oct_today": {"rates": [
            {"start": moment.astimezone(UTC), "end": (moment + datetime.timedelta(hours=1)).astimezone(UTC), "value_inc_vat": 0.30 + index / 100, "is_capped": False}
            for index, moment in enumerate(hours)]}}
    if name == "nordpool":
        return {"nordpool_buy_entity_id": "sensor.nord"}, {"sensor.nord": {"unit_of_measurement": "DKK/kWh", "raw_today": [
            {"start": moment, "end": moment + datetime.timedelta(hours=1), "value": 1.0 + index / 100} for index, moment in enumerate(hours)]}}
    raise AssertionError(f"no sample for {name}")


def _read(provider, attributes: dict):
    provider.set_now(PROVIDER_NOW, COPENHAGEN)
    provider.set_snapshot({"attributes": attributes, "values": {}, "version": 1})
    provider.update_prices()
    return provider


def _copy_of(options: dict, attributes: dict):
    return _read(create_price_provider(build_config({**default_options(), **options})), attributes)


def test_samples_cover_every_provider_type() -> None:
    assert set(PROVIDER_CLASSES) == {
        "stromligning", "energidataservice", "energypriceforecast", "spotforecast", "elprognos",
        "wattcast", "epexspot", "gespot", "octopus", "nordpool"}


@pytest.mark.parametrize("name", sorted(PROVIDER_CLASSES))
def test_the_trial_copy_of_every_provider_type_is_the_same_and_shares_nothing(name: str) -> None:
    options, attributes = _sample_for(name)
    live = _copy_of(options, attributes)
    live_maps = price_maps(live)
    assert any(live_maps.values()), f"the sample for {name} gives no prices"
    live_shared = copy.deepcopy(live.shared_data)
    warned, cache = set(intervals._WARNED_INTERVALS), list(intervals._INTERVALS_CACHE)
    with isolated_interval_state():
        trial = _copy_of(options, attributes)  # what price_trial does on the copy
    assert trial is not live
    assert price_maps(trial) == live_maps
    assert price_maps_verdict(live_maps, price_maps(trial), PROVIDER_SINCE) == "same"
    assert price_maps(live) == live_maps and live.shared_data == live_shared
    assert intervals._WARNED_INTERVALS == warned and intervals._INTERVALS_CACHE == cache


def test_two_providers_updating_at_different_times_are_judged_as_each_arrives() -> None:
    """The buy sensor of Energi Data Service first, then Strømligning's tomorrow, then the forecast of the first; a repeat is the same,
    and a Strømligning sensor that loses hours is worse (nothing is stored)."""
    options = {"energidataservice_buy_entity_id": "sensor.eds", "stromligning_buy_current_price": "sensor.stromligning"}
    today = [_aware(PROVIDER_DAY, hour) for hour in range(24)]
    tomorrow = [_aware(DAY_2, hour) for hour in range(24)]

    def eds(*, forecast: bool = False) -> dict:
        attrs = {"raw_today": [{"hour": _iso_utc(m), "price": 1.0 + i / 100} for i, m in enumerate(today)], "tomorrow_valid": False}
        if forecast:
            attrs["forecast"] = [{"hour": _iso_utc(_aware(DAY_3, h)), "price": 2.0 + h / 100} for h in range(24)]
        return attrs

    def stromligning(hours: list[datetime.datetime]) -> dict:
        return {"prices": [{"start": _iso_utc(m), "price": 3.0 + i / 100} for i, m in enumerate(hours)]}

    since = PROVIDER_SINCE
    stored = _copy_of(options, {})  # nothing stored yet
    steps = [
        ({"sensor.eds": eds()}, "changed"),  # the buy sensor first
        ({"sensor.eds": eds(), "sensor.stromligning": stromligning(tomorrow)}, "changed"),  # then the other provider, for tomorrow
        ({"sensor.eds": eds(forecast=True), "sensor.stromligning": stromligning(tomorrow)}, "changed"),  # then the forecast
        ({"sensor.eds": eds(forecast=True), "sensor.stromligning": stromligning(tomorrow)}, "same"),  # a repeat
        ({"sensor.eds": eds(forecast=True), "sensor.stromligning": stromligning(tomorrow[:12])}, "worse"),  # hours lost
    ]
    for attributes, expected in steps:
        fresh = _copy_of(options, attributes)
        verdict = price_maps_verdict(price_maps(stored), price_maps(fresh), since)
        assert verdict == expected
        if verdict == "changed":
            stored = fresh  # the real read stores the judged snapshot
    assert price_maps(stored)["buy_forecast"] and len(price_maps(stored)["buy_real"]) == 48


def test_a_trial_does_not_use_up_a_warning_the_real_read_still_gives(monkeypatch, caplog) -> None:
    monkeypatch.setattr(intervals, "_WARNED_INTERVALS", set())
    odd = [datetime.timedelta(minutes=7)]  # a length that does not divide an hour: warned once
    caplog.set_level(logging.WARNING, logger=intervals.__name__)
    with isolated_interval_state():
        common_interval_minutes(odd)  # the trial
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    caplog.clear()
    common_interval_minutes(odd)  # the real read afterwards still gives its warning
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    caplog.clear()
    common_interval_minutes(odd)  # and once only
    assert caplog.records == []


# --- the coordinator with the real engine (coordinator/events.py) --------------------------------------------------------------


async def test_unload_and_reload_during_a_running_trial_leaves_nothing_behind(hass: HomeAssistant, loaded_entry, monkeypatch, caplog) -> None:
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    stored_before = price_maps(engine.price_provider)
    started: list[str] = []
    original = coordinator.async_run_job

    async def stuck_trial(job_name, *args, **kwargs):
        if job_name == "price_trial":
            started.append(job_name)
            await asyncio.Event().wait()  # never finishes: the unload has to cancel it
        return await original(job_name, *args, **kwargs)

    monkeypatch.setattr(coordinator, "async_run_job", stuck_trial)
    _publish(hass, tomorrow_base=0.9)
    await async_advance(hass, 30)  # the debounce ends and the trial starts; it never ends (no wait for background tasks here)
    await hass.async_block_till_done()
    assert started == ["price_trial"] and coordinator._price_busy is True
    caplog.set_level(logging.WARNING)
    await async_unload_and_join(hass, loaded_entry)
    assert coordinator._price_busy is False
    assert coordinator._price_debounce is None and coordinator._price_window is None and coordinator._price_ceiling is None
    assert price_maps(engine.price_provider) == stored_before  # nothing was stored
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    await hass.config_entries.async_setup(loaded_entry.entry_id)  # the reload
    await hass.async_block_till_done(wait_background_tasks=True)
    assert loaded_entry.state is ConfigEntryState.LOADED
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    await async_unload_and_join(hass, loaded_entry)


async def test_partial_data_arriving_before_any_successful_plan_is_never_stored(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)

    def plan_that_fails(*args, **kwargs):
        raise RuntimeError("no plan can succeed")

    monkeypatch.setattr(engine, "charge_trigger", plan_that_fails)
    stored_before = price_maps(engine.price_provider)
    _publish(hass, tomorrow=False)  # partial data first
    await _settle(hass, 30)
    assert recorded == ["price_trial"] and price_maps(engine.price_provider) == stored_before
    recorded.clear()
    await _settle(hass, CAP_SECONDS)  # the window of that check is over
    _publish(hass, tomorrow_base=0.9)  # then the rest: changed, planned, the plan fails and stays owed
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"] and coordinator._price_owed is True
    await async_unload_and_join(hass, loaded_entry)


async def test_a_sensor_rewriting_its_attributes_every_minute_with_the_same_prices_is_checked_not_stored(
    hass: HomeAssistant, loaded_entry, monkeypatch
) -> None:
    """Every rewrite is a change for the trigger, but the prices are the same: at most one trial per window, nothing stored, no plan."""
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    original_trial = coordinator.async_run_job
    in_trial = {"active": False}
    stores: list[int] = []
    original_update = engine.update_grid_prices

    async def marking_trial(job_name, *args, **kwargs):
        if job_name != "price_trial":
            return await original_trial(job_name, *args, **kwargs)
        in_trial["active"] = True
        try:
            return await original_trial(job_name, *args, **kwargs)
        finally:
            in_trial["active"] = False

    def counting_update(*args, **kwargs):
        if in_trial["active"]:
            stores.append(1)
        return original_update(*args, **kwargs)

    monkeypatch.setattr(coordinator, "async_run_job", marking_trial)
    monkeypatch.setattr(engine, "update_grid_prices", counting_update)
    stored_before = price_maps(engine.price_provider)
    for minute in range(5):
        _publish(hass, note_for_the_user=f"minute {minute}")  # the attributes change, the prices do not
        await _settle(hass, 60)
    assert recorded.count("price_trial") == 1  # one check per window of PRICE_CHANGE_MIN_INTERVAL_SECONDS
    assert stores == []  # judged the same: nothing stored
    assert "charge_trigger" not in recorded  # no plan
    assert price_maps(engine.price_provider) == stored_before
    await async_unload_and_join(hass, loaded_entry)


# --- the verdict per side, the tariffs, and a forecast that becomes published (engine/pricing.py) --------------------------------------


def _side(buy_real=None, buy_forecast=None, sell_real=None, sell_forecast=None) -> dict:
    return {"buy_real": buy_real or {}, "buy_forecast": buy_forecast or {}, "sell_real": sell_real or {}, "sell_forecast": sell_forecast or {}}


def test_a_forecast_that_becomes_a_published_price_is_changed_not_worse() -> None:
    before = _side(buy_forecast=_hours((0, 2.0)), sell_forecast=_hours((0, 1.0)))
    after = _side(buy_real=_hours((0, 1.9)), sell_real=_hours((0, 0.9)))
    assert price_maps_verdict(before, after, SINCE) == "changed"


def test_a_real_price_that_goes_to_a_forecast_is_worse_and_a_dead_main_provider_is_worse() -> None:
    before = _side(buy_real=_hours((0, 1.0)))
    assert price_maps_verdict(before, _side(buy_forecast=_hours((0, 1.0))), SINCE) == "worse"
    assert price_maps_verdict(before, _side(), SINCE) == "worse"  # the main provider is dead: its hours are gone
    assert price_maps_verdict(_side(), _side(), SINCE) == "same"  # a dead backup that gave no hour changes nothing


def test_a_sell_hour_lost_is_worse_even_when_buy_is_only_added() -> None:
    before = _side(buy_real=_hours((0, 1.0)), sell_real=_hours((0, 0.5)))
    after = _side(buy_real=_hours((0, 1.0), (1, 1.1)), sell_real={})
    assert price_maps_verdict(before, after, SINCE) == "worse"


def _values_missing(stored: dict, new: dict) -> bool:
    """CombinedPriceProvider.tariff_values_missing of a provider whose stored snapshot is stored (the method reads only shared_data)."""
    return CombinedPriceProvider.tariff_values_missing(types.SimpleNamespace(shared_data=stored), new)


def test_a_tariff_sensor_that_gave_no_number_before_is_no_loss() -> None:
    assert _values_missing({"values": {"sensor.dead": math.nan}}, {"values": {"sensor.dead": math.nan}}) is False
    assert _values_missing({"values": {"sensor.dead": math.nan}}, {"values": {"sensor.dead": 0.1}}) is False
    assert _values_missing({"values": {"sensor.nettariff": 0.05}}, {"values": {"sensor.nettariff": math.nan}}) is True
    assert _values_missing({"values": {"sensor.nettariff": 0.05}}, {"values": {"sensor.nettariff": "unknown"}}) is True


# --- provider copies with forecasts that become published prices, and a dead backup -------------------------------------------------


def _hour_rows(day: datetime.date, price: float, key: str = "hour") -> list[dict]:
    start = datetime.datetime.combine(day, datetime.time(0), tzinfo=COPENHAGEN)
    return [{key: _iso_utc(start + datetime.timedelta(hours=h)), "price": price + h / 100} for h in range(24)]


def test_eds_forecast_for_tomorrow_becomes_published_prices_and_is_changed() -> None:
    options = {"energidataservice_buy_entity_id": "sensor.eds"}
    forecast_only = {"sensor.eds": {"raw_today": _hour_rows(PROVIDER_DAY, 1.0), "tomorrow_valid": False, "forecast": _hour_rows(DAY_2, 2.0)}}
    published = {"sensor.eds": {"raw_today": _hour_rows(PROVIDER_DAY, 1.0), "tomorrow_valid": True, "raw_tomorrow": _hour_rows(DAY_2, 2.5),
                                "forecast": _hour_rows(DAY_2, 2.0)}}
    before, after = price_maps(_copy_of(options, forecast_only)), price_maps(_copy_of(options, published))
    assert len(before["buy_forecast"]) == 24 and all(hour.date() == DAY_2 for hour in before["buy_forecast"])
    assert price_maps_verdict(before, after, PROVIDER_SINCE) == "changed"


def test_stromligning_forecast_for_tomorrow_becomes_published_prices_and_is_changed() -> None:
    options = {"stromligning_buy_current_price": "sensor.buy", "stromligning_buy_tomorrow_available": "binary_sensor.buy_tomorrow"}
    today = [{"start": _iso_utc(_aware(PROVIDER_DAY, h)), "price": 1.0 + h / 100} for h in range(24)]
    tomorrow = [{"start": _iso_utc(_aware(DAY_2, h)), "price": 2.0 + h / 100} for h in range(24)]
    forecast = {"sensor.buy": {"prices": today}, "binary_sensor.buy_tomorrow": {"forecast_data": True, "prices": tomorrow}}
    published = {"sensor.buy": {"prices": today}, "binary_sensor.buy_tomorrow": {"forecast_data": False, "prices": tomorrow}}
    before, after = price_maps(_copy_of(options, forecast)), price_maps(_copy_of(options, published))
    assert before["buy_forecast"] and not any(hour.date() == DAY_2 for hour in before["buy_real"])
    assert price_maps_verdict(before, after, PROVIDER_SINCE) == "changed"


def test_a_separate_forecast_provider_that_becomes_published_is_changed() -> None:
    options = {"energypriceforecast_buy_entity_id": "sensor.epf"}

    def rows(day: datetime.date, price: float) -> list[dict]:
        start = datetime.datetime.combine(day, datetime.time(0), tzinfo=COPENHAGEN)
        return [{"start": _iso_utc(start + datetime.timedelta(hours=h)), "end": _iso_utc(start + datetime.timedelta(hours=h + 1)), "value": price}
                for h in range(24)]

    forecast = {"sensor.epf": {"raw_today": rows(PROVIDER_DAY, 1.0), "raw_forecast": rows(DAY_2, 2.0)}}
    published = {"sensor.epf": {"raw_today": rows(PROVIDER_DAY, 1.0), "raw_tomorrow": rows(DAY_2, 2.5), "raw_forecast": rows(DAY_2, 2.0)}}
    before, after = price_maps(_copy_of(options, forecast)), price_maps(_copy_of(options, published))
    assert before["buy_forecast"]
    assert price_maps_verdict(before, after, PROVIDER_SINCE) == "changed"


def test_a_dead_backup_provider_does_not_block_the_main_one() -> None:
    options = {"energidataservice_buy_entity_id": "sensor.eds", "stromligning_buy_current_price": "sensor.dead"}
    stored = price_maps(_copy_of(options, {"sensor.eds": {"raw_today": _hour_rows(PROVIDER_DAY, 1.0), "tomorrow_valid": False}}))
    later = price_maps(_copy_of(options, {"sensor.eds": {"raw_today": _hour_rows(PROVIDER_DAY, 1.0), "tomorrow_valid": True,
                                                         "raw_tomorrow": _hour_rows(DAY_2, 2.0)}, "sensor.dead": {"state": "unknown"}}))
    assert price_maps_verdict(stored, later, PROVIDER_SINCE) == "changed"


# --- the trigger on the coordinator: restored states, a backup that is dead, a tariff that vanished, the scheduled read ----------------


async def test_a_restored_unavailable_sensor_is_judged_on_its_recovery_not_as_removed_attributes(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """Home Assistant writes "unavailable" with restored: True when an integration unloads and at startup: the attributes are gone,
    which is no change of the prices. The recovery is judged (the old state was unavailable)."""
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    hass.states.async_set(PRICE, "unavailable", {"restored": True, "friendly_name": "Energi Data Service"})
    await _settle(hass, 30)
    assert recorded == []  # the attributes went away with the sensor: not checked
    _publish(hass)  # the integration is back with its prices
    await _settle(hass, 30)
    assert recorded == ["price_trial"]
    await async_unload_and_join(hass, loaded_entry)


async def test_a_dead_backup_provider_does_not_stop_the_plan_for_a_change_of_the_main_one(hass: HomeAssistant, monkeypatch) -> None:
    recorded: list[str] = []
    original_run = CJPCoordinator.async_run_job

    async def recording(self, job_name, *args, **kwargs):
        if job_name in WATCHED_JOBS:
            recorded.append(job_name)
        return await original_run(self, job_name, *args, **kwargs)

    monkeypatch.setattr(CJPCoordinator, "async_run_job", recording)
    set_source_states(hass)
    hass.states.async_set("sensor.dead_backup", "unknown")
    entry = make_entry("backup", {**MOCK_OPTIONS, "stromligning_buy_current_price": "sensor.dead_backup"})
    await async_setup(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    recorded.clear()
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"]
    await async_unload_and_join(hass, entry)


async def test_a_tariff_that_vanishes_during_the_debounce_is_not_stored_and_stays_missing(hass: HomeAssistant, monkeypatch) -> None:
    set_source_states(hass)
    hass.states.async_set("sensor.sell_nettariff", "0.05", {"unit_of_measurement": "kr/kWh"})
    entry = make_entry("tariff", {**MOCK_OPTIONS, "stromligning_sell_nettariff": "sensor.sell_nettariff"})
    await async_setup(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    engine = coordinator.engine
    assert "sensor.sell_nettariff" in engine.price_provider.shared_data["values"]  # the stored read has the tariff
    stored = dict(engine.price_provider.shared_data)
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    monkeypatch.setattr(coordinator, "_read_prices_again_when_a_tariff_is_unknown", lambda: None)  # the cron's retries are scheduled reads
    hass.states.async_set("sensor.sell_nettariff", "unknown", {"unit_of_measurement": "kr/kWh"})  # vanishes during the debounce
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)
    assert recorded == ["price_trial"] and engine.price_provider.shared_data == stored  # judged: missing, nothing stored
    await _settle(hass, CAP_SECONDS)
    _publish(hass, tomorrow_base=1.0)  # the next change, the tariff still missing
    await _settle(hass, 30)
    assert recorded == ["price_trial", "price_trial"] and engine.price_provider.shared_data == stored
    await async_unload_and_join(hass, entry)


def _eds_tariffs(base: float = 0.1) -> dict:
    """The tariffs attribute of an Energi Data Service sensor: the three additional tariffs and one number per hour."""
    return {
        "additional_tariffs": {"transmissions_nettarif": 0.1, "systemtarif": 0.2, "elafgift": 0.3},
        "tariffs": {str(hour): base for hour in range(24)},
    }


def _publish_with_tariffs(hass: HomeAssistant, base: float, tariffs: dict | None) -> None:
    attributes = _attributes(tomorrow_base=base)
    if tariffs is not None:
        attributes["tariffs"] = tariffs  # None: the attribute is gone
    hass.states.async_set(PRICE, "1.2", attributes)


async def test_eds_tariffs_in_their_real_shape_are_checked_through_the_coordinator(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    full = _eds_tariffs()
    _publish_with_tariffs(hass, 0.9, full)
    await _settle(hass, 30)
    assert engine.price_provider.shared_data["attributes"][PRICE]["tariffs"] == full  # stored with the tariffs
    await _settle(hass, CAP_SECONDS + 120)
    cases = {
        "one inner dict emptied": ({**full, "additional_tariffs": {}}, ["price_trial"]),
        "one hour missing": ({**full, "tariffs": {h: v for h, v in full["tariffs"].items() if h != "7"}}, ["price_trial"]),
        # an attribute that disappears is not checked on the event (the state of a sensor coming back looks the same): nothing
        "the attribute gone": (None, []),
    }
    for label, (tariffs, expected) in cases.items():
        recorded.clear()
        _publish_with_tariffs(hass, 1.0, tariffs)  # the prices changed, the tariffs did not come back whole
        await _settle(hass, CAP_SECONDS + 120)
        assert recorded == expected, label  # judged, not planned
        assert engine.price_provider.shared_data["attributes"][PRICE].get("tariffs") == full, label  # nothing stored
        await _settle(hass, CAP_SECONDS + 120)  # the window of the check is over before the next case
    recorded.clear()
    _publish_with_tariffs(hass, 1.5, full)  # the tariffs are whole again: the change is stored and planned
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"]
    await async_unload_and_join(hass, loaded_entry)


async def test_a_tariff_sensor_that_never_gave_a_number_does_not_block_a_change(hass: HomeAssistant, monkeypatch) -> None:
    set_source_states(hass)
    hass.states.async_set("sensor.sell_nettariff", "unknown", {"unit_of_measurement": "kr/kWh"})  # a dead backup tariff
    entry = make_entry("deadtariff", {**MOCK_OPTIONS, "stromligning_sell_nettariff": "sensor.sell_nettariff"})
    await async_setup(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    assert math.isnan(coordinator.engine.price_provider.shared_data["values"]["sensor.sell_nettariff"])
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    monkeypatch.setattr(coordinator, "_read_prices_again_when_a_tariff_is_unknown", lambda: None)
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"]  # the main provider's change is planned
    await async_unload_and_join(hass, entry)


async def test_a_scheduled_read_that_changes_the_prices_plans_once_and_one_that_does_not_plans_nothing(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    _publish(hass, tomorrow_base=0.9)  # changed, and the minute-2 read covers it: its prices are stored, the plan is owed once
    coordinator._handle_price_update(None)
    await _settle(hass, 30)
    assert "price_trial" not in recorded and recorded == ["charge_trigger"]
    recorded.clear()
    coordinator._handle_price_update(None)  # the same prices again: nothing to plan
    await _settle(hass, 30)
    assert recorded == []
    await async_unload_and_join(hass, loaded_entry)


async def test_a_burst_every_10_seconds_for_15_minutes_is_checked_in_every_window(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """The maximum (120 s after the first change) checks the burst; the window of that check ends 300 s later and the next check
    follows at once while the changes go on: a check in every window, none inside one. Each timer is armed by the change that
    starts it; its end (the time it is due) is run when the test's time reaches it."""
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    counts: dict[int, int] = {}
    ceiling_due = window_due = None
    for second in range(10, 901, 10):  # a change every 10 s: the 30 s debounce never ends by itself
        had_ceiling = coordinator._price_ceiling is not None
        _publish(hass, tomorrow_base=0.5 + (second // 10) / 100)  # a new price each time (the rows are rounded to 2 decimals)
        await hass.async_block_till_done(wait_background_tasks=True)
        if not had_ceiling and coordinator._price_ceiling is not None:
            ceiling_due = second + 120  # armed by this change: the most a burst waits
        if ceiling_due is not None and second >= ceiling_due:
            await _end_timer(hass, coordinator, "_price_ceiling")
            ceiling_due = None
        if window_due is None and coordinator._price_window is not None:
            window_due = second + CAP_SECONDS  # armed by the check that just started
        if window_due is not None and second >= window_due:
            await _end_timer(hass, coordinator, "_price_window")
            window_due = second + CAP_SECONDS if coordinator._price_window is not None else None
        if second in (150, 450, 750, 900):
            counts[second] = recorded.count("price_trial")
    # one check at 120 s (the maximum), one at the window's end (420 s), one at 720 s; none inside a window
    assert counts == {150: 1, 450: 2, 750: 3, 900: 3}
    await async_unload_and_join(hass, loaded_entry)


async def test_a_check_that_raises_is_checked_again_when_the_next_window_opens(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    original = coordinator.async_run_job
    failures = [RuntimeError("the check failed once")]

    async def failing_once(job_name, *args, **kwargs):
        if job_name == "price_trial" and failures:
            recorded.append(job_name)
            failures.pop()
            raise RuntimeError("the check failed once")
        return await original(job_name, *args, **kwargs)

    monkeypatch.setattr(coordinator, "async_run_job", failing_once)
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)
    assert recorded == ["price_trial"] and coordinator._price_dirty is True  # the change is not forgotten
    await _settle(hass, CAP_SECONDS + 120)  # the window of the failed check ends: the change is checked, and planned
    assert recorded == ["price_trial", "price_trial", "charge_trigger"]
    await async_unload_and_join(hass, loaded_entry)


async def test_a_main_provider_that_breaks_stores_nothing_and_is_checked_once_per_window(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    stored = dict(engine.price_provider.shared_data)
    for second in range(10, 301, 10):  # the sensor's rows are broken for 5 minutes, a change every 10 s
        attributes = {**_attributes(tomorrow_base=0.5 + (second // 10) / 100), "raw_today": [], "raw_tomorrow": [], "note": second}
        hass.states.async_set(PRICE, "1.2", attributes)
        await hass.async_block_till_done(wait_background_tasks=True)
    await _end_timer(hass, coordinator, "_price_ceiling")  # the maximum: the check of the burst
    assert recorded.count("price_trial") == 1 and "charge_trigger" not in recorded
    assert dict(engine.price_provider.shared_data) == stored  # nothing stored: the hours of the main provider are gone
    for second in range(310, 420, 10):  # more broken changes inside the window: they wait for its end, no check
        hass.states.async_set(PRICE, "1.2", {**_attributes(tomorrow_base=0.5 + (second // 10) / 100), "raw_today": [], "raw_tomorrow": [], "note": second})
        await hass.async_block_till_done(wait_background_tasks=True)
    assert recorded.count("price_trial") == 1
    await _end_timer(hass, coordinator, "_price_debounce")  # the changes are quiet for 30 s now
    assert recorded.count("price_trial") == 1  # the window still runs
    await _end_timer(hass, coordinator, "_price_window")  # the window is over: the changes are checked once
    assert recorded.count("price_trial") == 2 and "charge_trigger" not in recorded
    await _end_timer(hass, coordinator, "_price_window")  # no change since: no check, not an endless loop
    assert recorded.count("price_trial") == 2
    assert dict(engine.price_provider.shared_data) == stored
    await async_unload_and_join(hass, loaded_entry)


async def test_a_plan_that_fails_inside_is_owed_and_planned_again_after_the_window(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """charge_if_needed catches its own errors (the charger goes to max, charger_mode is "error") and does not raise: the job's
    result has no error, and the plan stays owed."""
    coordinator = loaded_entry.runtime_data
    engine = coordinator.engine
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    original = engine.track_charger_plugged
    failures = [RuntimeError("the plan fails inside")]

    def failing_once(*args, **kwargs):
        if failures:
            failures.pop()
            raise RuntimeError("the plan fails inside")
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, "track_charger_plugged", failing_once)  # the first statement of the plan's own try block
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"] and not failures  # the failure happened in the plan
    assert coordinator._price_owed is True
    assert coordinator._price_retry is not None  # the plan is tried again after the retry interval
    await _settle(hass, CAP_SECONDS + 60)
    assert recorded == ["price_trial", "charge_trigger", "charge_trigger"] and coordinator._price_owed is False
    await async_unload_and_join(hass, loaded_entry)


async def test_the_ceiling_is_the_real_timer_of_120_seconds(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """With the debounce at 1000 s only the maximum can check the change: not before its 120 s, and then exactly once."""
    from custom_components.cable_juice_planner.coordinator import events as coordinator_events

    monkeypatch.setattr(coordinator_events, "PRICE_CHANGE_DEBOUNCE_SECONDS", 1000)
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 110)  # _settle fires at now + seconds (not cumulative): 110 s after the change
    assert recorded == []  # the maximum is not due yet
    await _settle(hass, 121)  # 121 s after the change: one check, and the changed prices are planned
    assert recorded == ["price_trial", "charge_trigger"]
    await async_unload_and_join(hass, loaded_entry)


async def test_a_sensor_that_comes_back_from_unavailable_with_fewer_attributes_is_checked(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """Coming back from unavailable, the sensor may show fewer attributes: that is no removed tariff, the change is checked."""
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    hass.states.async_set(PRICE, "unavailable", _attributes(tomorrow_base=0.9, tariff_extra=1.0))
    await hass.async_block_till_done()
    await _settle(hass, 330)  # the change to unavailable is checked on its own first, then the 5 minute window of that check is over
    recorded.clear()
    hass.states.async_set(PRICE, "1.2", _attributes(tomorrow_base=1.0))  # back, without the extra attribute, rows changed
    await _settle(hass, 390)  # the fake clock is already 330 s on (the settle before): this reaches the debounce of this change
    assert recorded[:1] == ["price_trial"]
    await async_unload_and_join(hass, loaded_entry)


async def test_a_trial_is_no_job_of_the_debug_history(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """Judged by job names, not counts: a cron or a scheduled read may run in the same settle."""
    coordinator = loaded_entry.runtime_data

    def names() -> list[str]:
        return [job["job"] for job in coordinator.debug.jobs]

    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    _publish(hass, tomorrow=False)  # tomorrow's hours are gone: a trial that stores nothing (the attributes keep their keys)
    await _settle(hass, 30)
    assert "price_trial" not in names() and recorded == ["price_trial"]
    await _end_timer(hass, coordinator, "_price_window")  # the window of the trial is over (its timer is not the test's clock)
    _publish(hass, tomorrow_base=0.9)  # a plan is a job of the history, as the cron's is
    await _end_timer(hass, coordinator, "_price_debounce")  # the change is quiet for 30 s: checked, and planned
    assert recorded == ["price_trial", "price_trial", "charge_trigger"], recorded
    assert "charge_trigger" in names() and "price_trial" not in names()
    await async_unload_and_join(hass, loaded_entry)


# --- the trial's log filter, on two threads (engine/control/events.py) ---------------------------------------------------------------


def test_the_quiet_of_a_trial_is_on_its_own_thread_and_another_car_still_logs_its_warnings() -> None:
    import threading

    from custom_components.cable_juice_planner.engine.control.events import _quiet_price_logs, _restore_price_logs

    name = f"{PRICE_PACKAGE_LOGGER_NAME}.thread_probe"
    probe = logging.getLogger(name)
    probe.propagate = False
    captured: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(f"{threading.current_thread().name}:{record.getMessage()}")

    handler = _Capture()
    probe.addHandler(handler)
    try:
        trial_started, other_logged = threading.Event(), threading.Event()

        def trial() -> None:
            quiet = _quiet_price_logs()
            try:
                probe.warning("trial warning")  # dropped: the trial's own thread
                trial_started.set()
                other_logged.wait(5)
            finally:
                _restore_price_logs(quiet)

        def other_car() -> None:
            trial_started.wait(5)
            probe.warning("other car warning")  # kept: another thread
            other_logged.set()

        threads = [threading.Thread(target=trial, name="trial"), threading.Thread(target=other_car, name="other")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        assert captured == ["other:other car warning"]
        assert not any(type(f).__name__ == "_NoWarnings" for f in probe.filters)  # the filter is removed afterwards
    finally:
        probe.removeHandler(handler)


# --- the plan of a change and the cron's plan with the same prices (coordinator/events.py, engine) ------------------------------------

_VOLATILE = ("last_updated", "last_changed", "last_reported", "updated", "time", "timestamp", "since", "last_update")


def _cjp_states(hass: HomeAssistant, prefix: str) -> dict:
    """The states of the entry's charger and plan entities, without the moments they were written and with the entry's prefix taken out
    (two entries of the test have two prefixes; their ids and the entity ids in their attributes are compared as the same)."""
    states = {}
    for state in hass.states.async_all():
        if f"cjp_{prefix}" not in state.entity_id or not any(word in state.entity_id for word in ("charg", "plan", "rule")):
            continue  # the charger's action and the plan (the settings are not what a plan changes)
        if state.state in ("unavailable", "unknown"):
            continue
        attributes = {key: value for key, value in state.attributes.items() if not any(word in key for word in _VOLATILE)}
        if state.entity_id.endswith("current_charging_rule"):  # the rule's own calculation (its timings, its forecasts) is not compared
            attributes = {key: attributes[key] for key in ("charge_plan", "decision") if key in attributes}
        text = repr(sorted(attributes.items(), key=lambda item: item[0])).replace(f"cjp_{prefix}", "cjp_X").replace(f"({prefix})", "(X)")
        text = re.sub(r"'(?:time|updated|worker_thread)'(?:: |, )'[^']*'", "", text)  # the moment of the snapshot, the worker
        text = re.sub(r"'(?:calculation_seconds|duration)', [0-9.]+", "", text)  # how long the calculation took
        key = state.entity_id.replace(f"cjp_{prefix}", "cjp_X")
        if state.entity_id.endswith("current_charging_rule"):
            states[key] = (state.state, "", attributes)  # the plan's values are compared by _same_plan_values
        else:
            states[key] = (state.state, text, None)
    return states


def _same_plan_values(left, right) -> bool:
    """Equal, except that the numbers of a plan may differ by a little and its times by a minute: the plan's end and its kWh, battery
    level and cost are worked out from the real clock (the time since the plug-in), so two plans made seconds apart differ by that.
    Everything else (the lists, the keys, the strings such as the action) must be equal."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_plan_values(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same_plan_values(a, b) for a, b in zip(left, right))
    if isinstance(left, str) and isinstance(right, str) and left != right:
        try:
            return abs(datetime.datetime.fromisoformat(left) - datetime.datetime.fromisoformat(right)) <= datetime.timedelta(minutes=1)
        except ValueError:
            return False
    if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool):
        return abs(left - right) <= 0.05
    return left == right


def _same_states(left: dict, right: dict) -> bool:
    return left.keys() == right.keys() and all(
        left[key][0] == right[key][0] and left[key][1] == right[key][1]
        and (left[key][2] is None or _same_plan_values(left[key][2], right[key][2]))
        for key in left
    )


async def test_a_plan_of_a_change_is_the_cron_plan_with_the_same_prices(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """The change is planned by the trigger; then the same prices are planned again by a forced recalculation (enforce_planning,
    which ignores the plan hash that makes cron skip an unchanged plan): the charger's action and the plan are the same."""
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    _publish(hass, tomorrow_base=0.9)
    await _settle(hass, 30)
    assert recorded == ["price_trial", "charge_trigger"]
    triggered = _cjp_states(hass, PREFIX)
    result = await coordinator.async_run_job("charge_trigger", "enforce_planning", include_forecast=True)
    assert result.error is None and result.value is not False
    await hass.async_block_till_done(wait_background_tasks=True)
    by_forced_plan = _cjp_states(hass, PREFIX)
    assert "sensor.cjp_X_charger_action" in by_forced_plan
    assert _same_states(triggered, by_forced_plan)
    await async_unload_and_join(hass, loaded_entry)


async def test_home_assistant_s_own_attributes_are_no_price_data(hass: HomeAssistant, loaded_entry, monkeypatch) -> None:
    """A "restored" attribute that goes away is Home Assistant's own, not a removed tariff: the change is checked."""
    coordinator = loaded_entry.runtime_data
    recorded: list[str] = []
    _record_jobs(coordinator, monkeypatch, recorded)
    hass.states.async_set(PRICE, "1.2", _attributes(tomorrow_base=0.9, restored=True))  # available, with Home Assistant's mark
    await _settle(hass, 30)
    await _settle(hass, CAP_SECONDS)
    recorded.clear()
    hass.states.async_set(PRICE, "1.2", _attributes(tomorrow_base=1.0))  # the mark is gone, the rows changed
    await _settle(hass, 30)
    assert recorded[:1] == ["price_trial"]
    await async_unload_and_join(hass, loaded_entry)
