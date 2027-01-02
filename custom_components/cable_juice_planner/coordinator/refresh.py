"""Analysis, learned driving distance and power history refresh, and the readers of hours and units that the charging loss
(refresh_loss.py) and the economy (refresh_economy.py) share."""
from __future__ import annotations

import bisect
import datetime
import logging
import math
from functools import partial
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import callback
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import DistanceConverter

from ..charger_unit import charger_history_mixed
from ..const import ENTITY_UNAVAILABLE_STATES
from ..engine.distance import DISTANCE_WEEKS
from ..engine.loss import as_series
from ..utils.helpers import float_or_none
from ..utils.power import STATISTICS_POWER_UNITS, power_factor_to_w, statistic_power_factor_to_w
from .constants import CONNECTED_STATUS

_LOGGER = logging.getLogger(__name__)


def hourly_stats(rows: list[tuple[float, float | None]], start: float, end: float) -> dict[float, tuple[float, float, float]]:
    """(mean, lowest, highest) per full hour from the recorder states of an entity [(time, value)]: a value holds until the next,
    the mean is time-weighted.

    Only an hour that is covered completely by known, finite values has a row: no hour is made up (the rule BattMind's what-if
    uses for the hours the long-term statistics lack)."""
    events = sorted({ts: value for ts, value in rows}.items())
    times = [ts for ts, _ in events]
    values = [value for _, value in events]
    result: dict[float, tuple[float, float, float]] = {}
    hour = start - start % 3600.0
    while hour + 3600.0 <= end:
        index = bisect.bisect_right(times, hour) - 1
        if index >= 0:
            cursor, total, low, high, valid = hour, 0.0, math.inf, -math.inf, True
            while cursor < hour + 3600.0:
                value = values[index]
                if value is None or not math.isfinite(value):
                    valid = False
                    break
                following = times[index + 1] if index + 1 < len(times) else hour + 3600.0
                segment_end = min(following, hour + 3600.0)
                if segment_end > cursor:
                    total += value * (segment_end - cursor)
                    low, high = min(low, value), max(high, value)
                    cursor = segment_end
                if cursor < hour + 3600.0:
                    index += 1
                    if index >= len(values):
                        valid = False
                        break
            if valid and cursor == hour + 3600.0:
                result[hour] = (total / 3600.0, low, high)
        hour += 3600.0
    return result


def hourly_means(rows: list[tuple[float, float | None]], start: float, end: float) -> dict[float, float]:
    return {hour: row[0] for hour, row in hourly_stats(rows, start, end).items()}


def current_unit(hass, entity_id: str, metadata: dict | None = None) -> tuple[bool, Any]:
    """(known, unit) of an entity: the unit of its state now (no unit attribute on an available state is None, which is W;
    Home Assistant keeps the unit on an unavailable state), or the unit it was recorded in (metadata) when its state has
    none. (False, None) when neither is known: the reader then drops the values."""
    state = hass.states.get(entity_id)
    if state is not None:
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit is not None or state.state not in ENTITY_UNAVAILABLE_STATES:
            return True, unit
    if metadata and entity_id in metadata:
        return True, metadata[entity_id][1].get("unit_of_measurement")
    return False, None


def current_power_factor(hass, entity_id: str, metadata: dict | None = None) -> float | None:
    """The factor that brings the raw states of a power entity to W (its current unit), or None when the unit is not known."""
    known, unit = current_unit(hass, entity_id, metadata)
    return power_factor_to_w(unit) if known else None


def statistic_factor(metadata: dict, entity_id: str) -> float | None:
    """The factor that brings the values of statistics_during_period(..., STATISTICS_POWER_UNITS) of this entity to W.
    None without metadata (its statistics are of unknown unit) or when the unit it was recorded in is not a power."""
    if entity_id not in metadata:
        return None
    return statistic_power_factor_to_w(metadata[entity_id][1].get("unit_of_measurement"))


class CoordinatorRefresh:
    """Reads long-term statistics for the power history, the analysis and the learned driving distance."""

    async def _async_fill_hours(
        self, instance, have: dict[str, set[float]], first: datetime.datetime, end: datetime.datetime, keep_days: int,
        convert: dict[str, Any] | None = None,
    ) -> dict[str, dict[float, tuple[float, float, float]]]:
        """The hours the long-term statistics lack, from the recorder's own states, like BattMind's what-if does.

        have: the hours the statistics hold per entity. Returns {entity: {hour: (mean, lowest, highest)}} of the others. The
        states are read a day at a time, only the days that have a missing hour and only as far back as the recorder keeps raw
        states, and turned into hours outside the event loop (a power sensor has thousands of states a day). convert: a
        function per entity that brings a state to the unit of its statistics. An hour is only filled when its states cover it
        completely: nothing is made up."""
        from homeassistant.components.recorder import history  # noqa: PLC0415

        filled: dict[str, dict[float, tuple[float, float, float]]] = {entity: {} for entity in have}
        raw_from = max(first, end - datetime.timedelta(days=keep_days + 1))
        day = raw_from.replace(hour=0, minute=0, second=0, microsecond=0)
        while day < end:
            begin, stop = max(day, raw_from), min(day + datetime.timedelta(days=1), end)
            begin_ts, stop_ts = begin.timestamp(), stop.timestamp()
            hours = []
            hour = begin_ts + (-begin_ts) % 3600.0  # the first full hour
            while hour + 3600.0 <= stop_ts:
                hours.append(hour)
                hour += 3600.0
            wanted = sorted(entity for entity, present in have.items() if any(h not in present for h in hours))
            if hours and wanted:
                try:
                    raw = await instance.async_add_executor_job(
                        partial(
                            history.get_significant_states, self.hass, begin, stop, wanted, None,
                            include_start_time_state=True, significant_changes_only=False, minimal_response=False, no_attributes=True,
                        )
                    )
                except Exception as err:  # noqa: BLE001
                    # filling is best effort: the hours the statistics hold are never lost because the states could not be read
                    _LOGGER.debug("Economy: could not read the recorder states of %s: %s", wanted, err)
                    day += datetime.timedelta(days=1)
                    continue
                for entity in wanted:
                    rows = []
                    function = (convert or {}).get(entity)
                    for state in raw.get(entity, []):
                        try:
                            value = float_or_none(state.state) if state.state not in ENTITY_UNAVAILABLE_STATES else None
                            rows.append((state.last_updated.timestamp(), function(value) if function and value is not None else value))
                        except AttributeError:
                            continue
                    got = await self.hass.async_add_executor_job(hourly_stats, rows, begin_ts, stop_ts)
                    filled[entity].update({h: v for h, v in got.items() if h not in have[entity]})
            day += datetime.timedelta(days=1)
        return filled

    def _power_to_watt(self, entity_id: str):
        """A function that brings a state of this power entity to W (its unit as it is now), or None when it has no known unit."""
        factor = current_power_factor(self.hass, entity_id)
        if factor is None:
            return None
        return lambda value: value * factor

    async def _async_statistic_factors(self, instance, stats: dict, entity_ids: tuple[str, ...]) -> dict[str, float | None]:
        """The factor to W of the statistics (STATISTICS_POWER_UNITS) of each entity that has rows; the metadata is read only for those."""
        from homeassistant.components.recorder.statistics import get_metadata  # noqa: PLC0415

        with_rows = [entity_id for entity_id in entity_ids if stats.get(entity_id)]
        if not with_rows:
            return {}
        metadata = await instance.async_add_executor_job(partial(get_metadata, self.hass, statistic_ids=set(with_rows)))
        return {entity_id: statistic_factor(metadata, entity_id) for entity_id in with_rows}

    async def _async_power_values_backfill(self) -> None:
        """Every start: the hours missing in the consumption history from the hourly long-term statistics
        (engine/energy/power.py power_values_backfill). Asked for with STATISTICS_POWER_UNITS and converted by the unit they
        were recorded in (statistic_factor); a sensor whose statistics are not of a power gives no values, so its hours are
        not filled. When hours were added, the plan is made again with them. Optional: a failure is logged and never stops
        the start (the triggers are registered after it)."""
        try:
            await self._async_power_values_backfill_read()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Consumption history: not filled from the long-term statistics: %s", err)

    async def _async_power_values_backfill_read(self) -> None:
        home = self.config["home"]
        ids = home["entity_ids"]
        consumption_id = ids["power_consumption_entity_id"]
        if not consumption_id or "recorder" not in self.hass.config.components:
            return
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period  # noqa: PLC0415

        entities = {
            consumption_id, *ids["ignore_consumption_from_entity_ids"], ids["powerwall_watt_flow_entity_id"],
            self.config["charger"]["entity_ids"]["charger_power_entity_id"], self.config["solar"]["entity_ids"]["production_entity_id"],
            *(home.get("added_consumption") or {}),
        } - {"", None}
        days = int(self.config["database"]["power_values_db_data_to_save"])
        end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        try:
            instance = get_instance(self.hass)
            metadata = await instance.async_add_executor_job(partial(get_metadata, self.hass, statistic_ids=entities))
            stats = await instance.async_add_executor_job(
                statistics_during_period, self.hass, end - datetime.timedelta(days=days + 1), end, entities, "hour",
                STATISTICS_POWER_UNITS, {"mean", "min", "max"},
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Consumption history: could not read the long-term statistics: %s", err)
            return

        def start(row) -> float:
            return row["start"].timestamp() if isinstance(row["start"], datetime.datetime) else float(row["start"])

        rows: dict[str, list[tuple[float, float]]] = {}
        for entity_id, entity_rows in stats.items():
            factor = statistic_factor(metadata, entity_id)
            if factor is None:
                continue
            rows[entity_id] = [(start(row), float(row["mean"]) * factor) for row in entity_rows if isinstance(row.get("mean"), (int, float))]
        if not rows.get(consumption_id):
            _LOGGER.info("Consumption history: no long-term statistics of the consumption in a power unit, the history starts from now")
            return
        # the hours the home battery both charged and discharged: its net mean is not the whole of either (min < 0 < max)
        flow_id = ids["powerwall_watt_flow_entity_id"]
        mixed = [
            start(row) for row in stats.get(flow_id, [])
            if isinstance(row.get("min"), (int, float)) and isinstance(row.get("max"), (int, float)) and row["min"] < 0 < row["max"]
        ] if flow_id else []
        result = await self.async_run_job("power_values_backfill", rows, list(self.auto_ignored_entities), mixed)
        if result.value:
            self._background(self.async_run_job("recalculate", include_forecast=True), "recalculate")

    @callback
    def _analysis_daily(self, _now) -> None:
        self._background(self._async_analysis_refresh(), "analysis")

    async def _async_analysis_refresh(self) -> None:
        """Hourly outdoor temperatures for the drives; the first time also the drives of the
        recorder's raw history (unplugging to plugging in, odometer and battery level)."""
        if not self.ev_configured or "recorder" not in self.hass.config.components:
            return
        from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

        instance = get_instance(self.hass)
        temp_id = self.config["forecast"]["entity_ids"]["outdoor_temp_entity_id"]
        ev = self.config["ev_car"]["entity_ids"]
        status_id = self.config["charger"]["entity_ids"]["status_entity_id"]
        end = dt_util.utcnow()
        keep_days = getattr(instance, "keep_days", 10)
        backfill = not self.engine.analysis_backfilled()
        data: dict[str, Any] = {"backfill": backfill}
        try:
            if temp_id:
                stats = await instance.async_add_executor_job(
                    statistics_during_period, self.hass, end - datetime.timedelta(days=keep_days + 5), end, {temp_id}, "hour", None, {"mean"}
                )
                data["temps"] = {
                    (row["start"].timestamp() if isinstance(row["start"], datetime.datetime) else float(row["start"])): row["mean"]
                    for row in stats.get(temp_id, []) if row.get("mean") is not None
                }
            if (backfill and status_id and ev["odometer_entity_id"] and ev["usable_battery_level_entity_id"]
                    and not charger_history_mixed(self.hass, self.entry)):
                ids = [status_id, ev["odometer_entity_id"], ev["usable_battery_level_entity_id"]]
                states = await instance.async_add_executor_job(
                    partial(
                        history.get_significant_states, self.hass, end - datetime.timedelta(days=keep_days), end, ids, None,
                        include_start_time_state=True, significant_changes_only=False, minimal_response=False, no_attributes=True,
                    )
                )
                data["status"] = [
                    (state.last_changed.timestamp(), self.canonical_status(state.state) in CONNECTED_STATUS)
                    for state in states.get(status_id, []) if state.state not in ENTITY_UNAVAILABLE_STATES
                ]
                data["odometer"] = as_series((state.last_changed.timestamp(), state.state) for state in states.get(ev["odometer_entity_id"], []))
                data["soc"] = as_series((state.last_changed.timestamp(), state.state) for state in states.get(ev["usable_battery_level_entity_id"], []))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Analysis: could not load the history: %s", err)
            return
        _LOGGER.debug("Analysis: %s hourly temperatures, %s status changes", len(data.get("temps", {})), len(data.get("status", [])))
        await self.async_run_job("analysis_update", data)

    @callback
    def _distance_daily(self, _now) -> None:
        self._background(self._async_distance_refresh(), "learned_distance")

    async def _async_distance_refresh(self) -> None:
        """The odometer at the end of each day of the last weeks, for the evenings the engine did
        not read it itself (learned driving distance): the daily long-term statistics (the last
        state, the max for a measurement sensor), without statistics the raw history."""
        if not self.ev_configured or "recorder" not in self.hass.config.components:
            return
        odometer_id = self.config["ev_car"]["entity_ids"]["odometer_entity_id"]
        if not odometer_id:
            return
        from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

        instance = get_instance(self.hass)
        today = dt_util.start_of_local_day()
        start = dt_util.start_of_local_day(today.date() - datetime.timedelta(weeks=DISTANCE_WEEKS, days=1))
        # the statistics in the unit the engine reads the odometer in
        state = self.hass.states.get(odometer_id)
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if state else None
        units = {"distance": unit} if unit in DistanceConverter.VALID_UNITS else None
        readings: dict[str, float] = {}
        try:
            stats = await instance.async_add_executor_job(
                statistics_during_period, self.hass, start, today, {odometer_id}, "day", units, {"state", "max"}
            )
            for row in stats.get(odometer_id, []):
                value = float_or_none(row.get("state") if row.get("state") is not None else row.get("max"))
                begin = row.get("start")
                if value is None or begin is None:
                    continue
                begin = begin if isinstance(begin, datetime.datetime) else dt_util.utc_from_timestamp(float(begin))
                readings[dt_util.as_local(begin).date().isoformat()] = value
            if not readings:
                # no long-term statistics (no state_class): the last state of each day in the raw history
                raw_start = max(start, dt_util.utcnow() - datetime.timedelta(days=getattr(instance, "keep_days", 10)))
                raw = await instance.async_add_executor_job(
                    partial(
                        history.get_significant_states, self.hass, raw_start, today, [odometer_id], None,
                        include_start_time_state=True, significant_changes_only=False, minimal_response=False, no_attributes=True,
                    )
                )
                rows = sorted((state.last_changed, state.state) for state in raw.get(odometer_id, []))
                index, last = 0, None
                day = dt_util.as_local(raw_start).date()
                while day < today.date():
                    day_end = dt_util.start_of_local_day(day + datetime.timedelta(days=1))
                    while index < len(rows) and rows[index][0] < day_end:
                        last = rows[index][1]
                        index += 1
                    # unavailable at the end of the day: no reading, like the engine's own
                    if (value := float_or_none(last)) is not None:
                        readings[day.isoformat()] = value
                    day += datetime.timedelta(days=1)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Learned driving distance: could not load the odometer history: %s", err)
            return
        _LOGGER.debug("Learned driving distance: %s days of odometer history", len(readings))
        if readings:
            await self.async_run_job("distance_backfill", readings)
