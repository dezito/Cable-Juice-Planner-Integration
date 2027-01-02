"""What the coordinator's jobs read from the recorder: the charging loss, the economy, the analysis and the driven distance."""
from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from custom_components.cable_juice_planner.prices import create_price_provider

from .conftest import CHARGER_KWH, CHARGER_POWER, EV_LEVEL as EV_LEVEL_ID, CHARGER_STATUS, OBJECT_PREFIX


async def test_charging_loss_reads_the_recorder(hass: HomeAssistant, loaded_entry) -> None:
    """The first time: raw history and statistics, a kW power sensor (its statistics come in W) and a Wh meter converted,
    the sensor published."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .test_charging_loss_model import _session  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    start = dt_util.utcnow().timestamp() - 2 * 86400
    sessions = [_session(start, 11.04, 3, 3), _session(start + 43200, 4.14, 3, 4)]

    def state(entity_id, ts, value):
        moment = dt_util.utc_from_timestamp(ts)
        return State(entity_id, str(value), last_changed=moment, last_updated=moment)

    states = {
        EV_LEVEL_ID: [state(EV_LEVEL_ID, ts, v) for soc, _, _ in sessions for ts, v in soc],
        CHARGER_KWH: [state(CHARGER_KWH, ts, v * 1000) for _, meter, _ in sessions for ts, v in meter],  # in Wh
    }
    # a power sensor recorded in kW: asked for with STATISTICS_POWER_UNITS, Home Assistant gives its statistics in W
    power = {CHARGER_POWER: [{"start": ts, "mean": m, "min": lo, "max": hi} for _, _, rows in sessions for ts, m, lo, hi in rows]}
    metadata = {CHARGER_POWER: (1, {"unit_of_measurement": "kW"}), CHARGER_KWH: (2, {"unit_of_measurement": "Wh"})}
    # the raw meter states are in the unit the meter has now
    meter_now = hass.states.get(CHARGER_KWH)
    hass.states.async_set(CHARGER_KWH, meter_now.state if meter_now else "0", {"unit_of_measurement": "Wh"})

    def statistics(_hass, _start, _end, _ids, period, *_args):
        return power if period == "5minute" else {}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value=states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value=metadata),
    ):
        await coordinator._async_charging_loss_refresh(backfill=True)
        await hass.async_block_till_done()
    sensor = hass.states.get(f"sensor.{OBJECT_PREFIX}_charging_loss_model")
    assert sensor.attributes["status"] == "model"
    assert sensor.attributes["backfilled"] is True
    assert {s["phases"] for s in sensor.attributes["segments"]} == {3}
    assert 0.15 <= sensor.attributes["fixed_kw"] <= 0.25
    assert coordinator.engine.charging_loss_backfilled()



async def test_charging_loss_statistics_only_as_far_back_as_needed(hass: HomeAssistant, loaded_entry) -> None:
    """30 days at a time: it stops when every group is full or the statistics end."""
    from types import SimpleNamespace  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    calls: list[str] = []

    def statistics(_hass, start, _end, _ids, period, *_args):
        if period == "5minute":
            return {}
        calls.append(start.date().isoformat())
        # the statistics of the power sensor began 3 chunks back
        return {CHARGER_POWER: [{"start": start.timestamp(), "mean": 0.0, "min": 0.0, "max": 0.0}]} if len(calls) <= 3 else {}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value={}),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value={CHARGER_POWER: (1, {"unit_of_measurement": "W"})}),
    ):
        await coordinator.async_recalculate_charging_loss()
        await hass.async_block_till_done()
    assert len(calls) == 4  # three chunks with data, the fourth is empty
    assert coordinator.engine.charging_loss_backfilled()
    assert hass.states.get(f"button.{OBJECT_PREFIX}_recalculate_charging_loss") is not None


@pytest.mark.usefixtures("charges_at_max")
async def test_economy_reads_the_recorder(hass: HomeAssistant, loaded_entry) -> None:
    """Hourly prices, the odometer per month and (the first time) the connection windows."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    # a charge now (charges_at_max, plugged in): the month of the charging history is in the economy
    hass.states.async_set(CHARGER_STATUS, "awaiting_start")
    await hass.async_block_till_done(wait_background_tasks=True)
    await coordinator.async_run_job("recalculate", include_forecast=True)
    now = dt_util.utcnow()
    plugged, unplugged = now - datetime.timedelta(hours=30), now - datetime.timedelta(hours=10)
    states = {CHARGER_STATUS: [
        State(CHARGER_STATUS, "disconnected", last_changed=plugged - datetime.timedelta(hours=1)),
        State(CHARGER_STATUS, "awaiting_start", last_changed=plugged),
        State(CHARGER_STATUS, "disconnected", last_changed=unplugged),
    ]}
    hour = now.replace(minute=0, second=0, microsecond=0)

    price_starts: list = []

    def statistics(_hass, start, _end, ids, period, *_args):
        if period == "hour":
            price_starts.append((start, set(ids)))
            return {next(iter(ids)): [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 1.0 + h / 100} for h in range(48)]}
        return {next(iter(ids)): [{"start": hour.replace(day=1).timestamp(), "change": 812.0}]}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value=states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
    ):
        await coordinator._async_economy_refresh()
        await hass.async_block_till_done()
    windows = coordinator.engine.economy_db["windows"]
    assert (windows[0]["start"], windows[0]["end"]) == (plugged.timestamp(), unplugged.timestamp())
    assert coordinator.engine.economy_db["backfilled"]
    # the price statistics are read as far back as the prices are kept, not only as far as the raw history (keep_days 30)
    price_ids = set(coordinator.price_provider.buy_price_entity_ids())
    assert price_ids and any(ids == price_ids and now - start >= datetime.timedelta(days=399) for start, ids in price_starts)
    months = hass.states.get(f"sensor.{OBJECT_PREFIX}_economy").attributes["months"]
    assert months and 812.0 in coordinator.engine.economy_db["odometer_months"].values()


async def test_analysis_reads_the_recorder(hass: HomeAssistant, loaded_entry) -> None:
    """The first time the drives of the raw history, every time the hourly outdoor temperature."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .conftest import EV_ODOMETER  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    coordinator.config["forecast"]["entity_ids"]["outdoor_temp_entity_id"] = "sensor.outdoor"
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    away, home = hour - datetime.timedelta(hours=10), hour - datetime.timedelta(hours=2)

    def state(entity_id, moment, value):
        return State(entity_id, str(value), last_changed=moment, last_updated=moment)

    states = {
        CHARGER_STATUS: [state(CHARGER_STATUS, away - datetime.timedelta(hours=8), "completed"), state(CHARGER_STATUS, away, "disconnected"), state(CHARGER_STATUS, home, "awaiting_start")],
        EV_ODOMETER: [state(EV_ODOMETER, away - datetime.timedelta(hours=9), 20000), state(EV_ODOMETER, home - datetime.timedelta(minutes=5), 20090)],
        EV_LEVEL_ID: [state(EV_LEVEL_ID, away - datetime.timedelta(hours=9), 80), state(EV_LEVEL_ID, home - datetime.timedelta(minutes=5), 62)],
    }

    def statistics(_hass, _start, _end, ids, *_args):
        return {next(iter(ids)): [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": -2.0} for h in range(30)]}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value=states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
    ):
        await coordinator._async_analysis_refresh()
        await hass.async_block_till_done()
    drives = hass.states.get(f"sensor.{OBJECT_PREFIX}_analysis").attributes["drives"]
    assert len(drives) == 1 and drives[0]["km"] == 90.0 and drives[0]["temp"] == -2.0
    assert coordinator.engine.analysis_backfilled()


async def test_learned_distance_reads_the_daily_statistics(hass: HomeAssistant, loaded_entry) -> None:
    """Evenings without an own odometer reading come from the daily long-term statistics, in the odometer's unit."""
    from types import SimpleNamespace  # noqa: PLC0415

    from .conftest import EV_ODOMETER  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    coordinator.engine.daily_odometer = {}
    today = dt_util.start_of_local_day()
    queried = []

    def statistics(_hass, _start, end, ids, period, units, types):
        if EV_ODOMETER not in ids:
            return {}
        queried.append((end, set(ids), period, units, types))
        return {EV_ODOMETER: [
            {"start": dt_util.start_of_local_day(today.date() - datetime.timedelta(days=days)).timestamp(), "state": 20000.0 + (20 - days) * 30}
            for days in range(20, 0, -1)
        ]}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=10)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value={}) as raw,
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
    ):
        await coordinator._async_distance_refresh()
        await hass.async_block_till_done()
    assert queried == [(today, {EV_ODOMETER}, "day", {"distance": "km"}, {"state", "max"})]
    raw.assert_not_called()
    assert len(coordinator.engine.daily_odometer) == 20
    assert coordinator.engine.daily_odometer[(today.date() - datetime.timedelta(days=1)).isoformat()] == 20570.0
    attributes = hass.states.get(f"number.{OBJECT_PREFIX}_typical_daily_distance").attributes
    assert attributes["learned_days"] == 19 and attributes["learned_distance"] == 30


async def test_learned_distance_uses_the_raw_history_without_statistics(hass: HomeAssistant, loaded_entry) -> None:
    """An odometer without state_class has no statistics: the last state of each day in the raw
    history, also on a day without driving; a day ending unavailable gets no reading."""
    from types import SimpleNamespace  # noqa: PLC0415

    from .conftest import EV_ODOMETER  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    coordinator.engine.daily_odometer = {}
    today = dt_util.start_of_local_day().date()

    def at(days: int, hour: int) -> datetime.datetime:
        return dt_util.start_of_local_day(today - datetime.timedelta(days=days)) + datetime.timedelta(hours=hour)

    def state(moment, value):
        return State(EV_ODOMETER, value, last_changed=moment, last_updated=moment)

    states = {EV_ODOMETER: [
        state(dt_util.utcnow() - datetime.timedelta(days=5), "20000"),  # the state at the start
        state(at(3, 10), "20040"),
        state(at(1, 8), "unavailable"),
    ]}
    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=4)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value=states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", return_value={}),
    ):
        await coordinator._async_distance_refresh()
        await hass.async_block_till_done()
    assert coordinator.engine.daily_odometer == {
        (today - datetime.timedelta(days=4)).isoformat(): 20000.0,
        (today - datetime.timedelta(days=3)).isoformat(): 20040.0,
        (today - datetime.timedelta(days=2)).isoformat(): 20040.0,  # parked all day
    }


async def test_economy_uses_the_raw_price_history_without_statistics(hass: HomeAssistant, loaded_entry) -> None:
    """A price sensor without state_class has no statistics: its raw history gives the hourly prices."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .conftest import PRICE  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    raw = {PRICE: [State(PRICE, str(1.0 + h / 10), last_changed=hour - datetime.timedelta(hours=h), last_updated=hour - datetime.timedelta(hours=h)) for h in range(5, 0, -1)]}
    calls = []

    def history_states(_hass, _start, _end, ids, *_args, **_kwargs):
        calls.append(list(ids))
        return raw if PRICE in ids else {}

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    captured = {}
    original = coordinator.async_run_job

    async def run_job(name, *args, **kwargs):
        if name == "economy_update":
            captured.update(args[0])
        return await original(name, *args, **kwargs)

    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", side_effect=history_states),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", return_value={}),
        patch.object(coordinator, "async_run_job", side_effect=run_job),
    ):
        await coordinator._async_economy_refresh()
    assert [PRICE] in calls
    prices = captured["prices"]
    assert prices[(hour - datetime.timedelta(hours=3)).timestamp()] == pytest.approx(1.3)


def test_hourly_means_are_time_weighted_and_only_for_hours_that_are_known_all_the_way() -> None:
    from custom_components.cable_juice_planner.coordinator.refresh import hourly_means  # noqa: PLC0415

    h = 3600.0
    rows = [(0.0, 1.0), (1.5 * h, 3.0), (4.0 * h, None), (5.0 * h, 2.0)]
    result = hourly_means(rows, 0.0, 8.0 * h)
    # hour 0: 1.0; hour 1: half 1.0 and half 3.0; hour 2 and 3: 3.0; hour 4: unknown (no hour is made up); hour 5-7: 2.0
    assert result == {0.0: 1.0, h: 2.0, 2 * h: 3.0, 3 * h: 3.0, 5 * h: 2.0, 6 * h: 2.0, 7 * h: 2.0}
    assert hourly_means([], 0.0, 4 * h) == {} and hourly_means([(2 * h, 5.0)], 0.0, 4 * h) == {2 * h: 5.0, 3 * h: 5.0}  # (nothing before the first state)


async def test_economy_fills_the_hours_the_statistics_lack_from_the_recorder_states_like_battmind(hass: HomeAssistant, loaded_entry) -> None:
    """The statistics hold only the newest days of a price entity (it got a state_class late); the older hours are in the raw history."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .conftest import PRICE  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    rows = [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 2.0} for h in range(48, 0, -1)]  # two days of statistics
    # the states: a price per hour for ten days, 1.0 + day number (so the overlap with the statistics can be told apart)
    raw = {PRICE: [
        State(PRICE, str(1.0 + (h // 24)), last_changed=hour - datetime.timedelta(hours=h), last_updated=hour - datetime.timedelta(hours=h))
        for h in range(240, 0, -1)
    ]}
    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    captured = {}
    original = coordinator.async_run_job

    async def run_job(name, *args, **kwargs):
        if name == "economy_update":
            captured.update(args[0])
        return await original(name, *args, **kwargs)

    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", side_effect=lambda _hass, _s, _e, ids, *_a, **_k: raw if PRICE in ids else {}),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=lambda *args, **kwargs: {PRICE: rows}),
        patch.object(coordinator, "async_run_job", side_effect=run_job),
    ):
        await coordinator._async_economy_refresh()
    prices = captured["prices"]
    assert prices[(hour - datetime.timedelta(hours=10)).timestamp()] == 2.0  # a statistic always wins
    assert prices[(hour - datetime.timedelta(hours=100)).timestamp()] == pytest.approx(1.0 + 100 // 24)  # older: from the states
    assert "price_sources" not in captured and "price_sources" not in coordinator.engine.economy_db


async def test_economy_does_not_read_the_recorder_states_when_the_statistics_cover_the_period(hass: HomeAssistant, loaded_entry) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from .conftest import PRICE  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    from custom_components.cable_juice_planner.engine.economy import economy_keep_days  # noqa: PLC0415

    days = economy_keep_days(coordinator.config)
    rows = [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 1.5} for h in range(days * 24, 0, -1)]
    calls = []
    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", side_effect=lambda _hass, _s, _e, ids, *_a, **_k: calls.append(list(ids)) or {}),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=lambda *args, **kwargs: {PRICE: rows}),
    ):
        await coordinator._async_economy_refresh()
    assert [PRICE] not in calls  # nothing to fill: the (heavy) raw history of a year is not read for nothing


async def test_economy_prefers_stromligning_over_energi_data_service(hass: HomeAssistant, loaded_entry) -> None:
    """With both price providers the economy uses Strømligning per hour and Energi Data Service where it has none."""
    from types import SimpleNamespace  # noqa: PLC0415

    from .conftest import PRICE  # noqa: PLC0415

    coordinator = loaded_entry.runtime_data
    coordinator.config["prices"]["entity_ids"]["stromligning_buy_current_price"] = "sensor.stromligning"
    # a changed configuration reloads the entry, which builds a new price provider
    coordinator.engine.price_provider = create_price_provider(coordinator.config)
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    queried = []

    def statistics(_hass, _start, _end, ids, period, *_args):
        if period != "hour":
            return {}
        queried.append(set(ids))
        return {
            "sensor.stromligning": [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 1.0} for h in range(1, 4)],
            PRICE: [{"start": (hour - datetime.timedelta(hours=h)).timestamp(), "mean": 2.0} for h in range(1, 7)],
        }

    hass.config.components.add("recorder")
    recorder = SimpleNamespace(async_add_executor_job=hass.async_add_executor_job, keep_days=30)
    captured = {}
    original = coordinator.async_run_job

    async def run_job(name, *args, **kwargs):
        if name == "economy_update":
            captured.update(args[0])
        return await original(name, *args, **kwargs)

    with (
        patch("homeassistant.components.recorder.get_instance", return_value=recorder),
        patch("homeassistant.components.recorder.history.get_significant_states", return_value={}),
        patch("homeassistant.components.recorder.statistics.statistics_during_period", side_effect=statistics),
        patch.object(coordinator, "async_run_job", side_effect=run_job),
    ):
        await coordinator._async_economy_refresh()
    assert {"sensor.stromligning", PRICE} in queried
    prices = captured["prices"]
    assert prices[(hour - datetime.timedelta(hours=2)).timestamp()] == 1.0
    assert prices[(hour - datetime.timedelta(hours=5)).timestamp()] == 2.0
