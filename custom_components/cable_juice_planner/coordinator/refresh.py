"""Charging loss, economy, analysis and learned driving distance refresh."""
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
from ..engine.economy import economy_keep_days
from ..engine.loss import LOSS_GROUP_SIZE, as_series, resample_steps
from ..engine.soc_power import SOC_POWER_HISTORY_DAYS
from ..utils.energy import energy_factor_to_kwh, statistic_energy_factor_to_kwh
from ..utils.helpers import float_or_none
from ..utils.power import STATISTICS_POWER_UNITS, power_factor_to_w, statistic_power_factor_to_w
from .constants import CHARGING_LOSS_STATISTICS_CHUNK_DAYS, CHARGING_LOSS_STATISTICS_DAYS, CONNECTED_STATUS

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
    """Reads long-term statistics for the charging loss, economy, analysis and learned driving distance."""

    @callback
    def _charging_loss_hourly(self, _now) -> None:
        self._background(self._async_charging_loss_refresh(), "charging_loss_history")

    async def _async_charging_loss_refresh(self, backfill: bool = False) -> None:
        """Find charging loss segments in the recorder: the last day every hour, at the first start
        the whole raw history and, before it, the hourly long-term statistics."""
        if not self.ev_configured or "recorder" not in self.hass.config.components:
            return
        if charger_history_mixed(self.hass, self.entry):
            return  # the recorder does not say which car the charger's kWh went to: nothing is learned from it
        async with self._charging_loss_lock:
            await self._async_charging_loss_read(backfill)

    async def _async_charging_loss_read(self, backfill: bool) -> None:
        from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period  # noqa: PLC0415

        instance = get_instance(self.hass)
        charger = self.config["charger"]["entity_ids"]
        soc_id = self.config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"]
        meter_id = charger["kwh_meter_entity_id"]
        power_id = charger["charger_power_entity_id"]
        if not (soc_id and meter_id and power_id):
            return
        phase_ids = [f"sensor.{self.object_prefix}_charger_phase_{i}_amps" for i in (1, 2, 3)]
        end = dt_util.utcnow()
        raw_start = end - datetime.timedelta(days=getattr(instance, "keep_days", 10) if backfill else 1.1)
        ids = [soc_id, meter_id, *phase_ids]

        def meter_history() -> list[tuple[float, Any, Any]]:
            """(time, state, unit) of the meter: with the attributes, as the sensor can have changed its unit since."""
            rows = history.get_significant_states(
                self.hass, raw_start, end, [meter_id], None,
                include_start_time_state=True, significant_changes_only=False, minimal_response=False, no_attributes=False,
            )
            return [(state.last_changed.timestamp(), state.state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)) for state in rows.get(meter_id, [])]

        def raw_history(entity_ids):
            return instance.async_add_executor_job(
                partial(
                    history.get_significant_states, self.hass, raw_start, end, entity_ids, None,
                    include_start_time_state=True, significant_changes_only=False, minimal_response=False, no_attributes=True,
                )
            )

        try:
            metadata = await instance.async_add_executor_job(partial(get_metadata, self.hass, statistic_ids={*ids, power_id}))
            states = await raw_history([soc_id, *phase_ids])
            meter_states = await instance.async_add_executor_job(meter_history)
            power_stats = await instance.async_add_executor_job(
                statistics_during_period, self.hass, raw_start, end, {power_id}, "5minute", STATISTICS_POWER_UNITS, {"mean", "min", "max"}
            )
            # the statistics come in W (a power sensor) or kWh (a sensor in an h unit), by the unit they were recorded in
            power_stat_factor = statistic_factor(metadata, power_id)
            if power_stat_factor is None or not power_stats.get(power_id):
                # no usable statistics for the power sensor (no state_class, or a unit that is not a power): its raw readings, which can be many
                states.update(await raw_history([power_id]))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Charging loss: could not load the history: %s", err)
            return

        # the raw states of the power are in the unit the sensor has now, those of the meter in the unit each was recorded with (none:
        # the one of now); the meter's statistics come in kWh whatever its unit (STATISTICS_POWER_UNITS)
        power_raw_factor = current_power_factor(self.hass, power_id, metadata)
        meter_known, meter_unit = current_unit(self.hass, meter_id, metadata)
        meter_rows = sorted(
            (ts, value * factor)
            for ts, state, unit in meter_states
            if (factor := energy_factor_to_kwh(unit or (meter_unit if meter_known else None))) is not None
            for _, value in as_series([(ts, state)])
        )
        # 1 for every energy unit: Home Assistant has converted them, they are not converted again
        meter_stat_factor = statistic_energy_factor_to_kwh(metadata[meter_id][1].get("unit_of_measurement")) if meter_id in metadata else 1.0

        def series(entity_id, factor=1.0):
            if factor is None:
                return []  # a unit that is not a power: no value, never a guess
            rows = [(state.last_changed.timestamp(), state.state) for state in states.get(entity_id, [])]
            return [(ts, value * factor) for ts, value in as_series(rows)]

        def stat_ts(row):
            start = row.get("start")
            return start.timestamp() if isinstance(start, datetime.datetime) else float(start)

        power_rows = []
        if power_stat_factor is not None:
            power_rows = [
                (stat_ts(row), row["mean"] * power_stat_factor, row["min"] * power_stat_factor, row["max"] * power_stat_factor)
                for row in power_stats.get(power_id, []) if None not in (row.get("mean"), row.get("min"), row.get("max"))
            ]
        if not power_rows:
            # no statistics for the power sensor: the raw readings in 5 minute steps
            power_rows = resample_steps(series(power_id, power_raw_factor), raw_start.timestamp(), end.timestamp())
        data: dict[str, Any] = {
            "soc": series(soc_id),
            "meter": meter_rows,
            "power": power_rows,
            "phases": [series(entity_id) for entity_id in phase_ids],
        }

        _LOGGER.debug("Charging loss: history %s battery level, %s meter, %s power rows", len(data["soc"]), len(data["meter"]), len(data["power"]))
        groups = (await self.async_run_job("charging_loss_update", {**data, "backfill": False})).value or {}
        if not backfill:
            return

        # older charging from the hourly statistics, 30 days at a time, only as far back as a
        # group still misses measurements (a full group keeps its newest anyway) and as the charging
        # power by battery level keeps its statistics
        chunk_end = raw_start
        statistics_ok = True
        for _ in range(CHARGING_LOSS_STATISTICS_DAYS // CHARGING_LOSS_STATISTICS_CHUNK_DAYS):
            soc_power_done = (end - chunk_end).days >= SOC_POWER_HISTORY_DAYS
            if groups and all(count >= LOSS_GROUP_SIZE for count in groups.values()) and soc_power_done:
                break
            if power_stat_factor is None:
                # no statistics for the power sensor (nothing older is read, as before the statistics began), or statistics in a
                # unit that is not a power: nothing older is read either. The backfill still counts as done, as without
                # statistics: retrying it would read the whole raw history again at every start
                break
            chunk_start = chunk_end - datetime.timedelta(days=CHARGING_LOSS_STATISTICS_CHUNK_DAYS)
            try:
                hourly = await instance.async_add_executor_job(
                    statistics_during_period, self.hass, chunk_start, chunk_end, {soc_id, meter_id, power_id}, "hour", STATISTICS_POWER_UNITS, {"mean", "min", "max", "change"}
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Charging loss: could not load the statistics: %s", err)
                statistics_ok = False
                break
            if not hourly.get(power_id):
                break  # before the statistics of the power sensor began
            hours: dict[float, dict] = {}
            for row in hourly.get(power_id, []):
                if row.get("mean") is not None:
                    hours.setdefault(stat_ts(row), {})
                    hours[stat_ts(row)].update(power_mean=row["mean"] * power_stat_factor, power_min=(row.get("min") or 0.0) * power_stat_factor, power_max=(row.get("max") or 0.0) * power_stat_factor)
            for row in hourly.get(meter_id, []):
                if meter_stat_factor is not None and row.get("change") is not None and stat_ts(row) in hours:
                    hours[stat_ts(row)]["kwh"] = row["change"] * meter_stat_factor
            for row in hourly.get(soc_id, []):
                if row.get("mean") is not None and stat_ts(row) in hours:
                    hours[stat_ts(row)]["soc"] = row["mean"]
            _LOGGER.debug("Charging loss: statistics %s - %s, %s hours", chunk_start.date(), chunk_end.date(), len(hours))
            groups = (await self.async_run_job("charging_loss_update", {"hours": [{"start": ts, **values} for ts, values in hours.items()]})).value or groups
            chunk_end = chunk_start
        await self.async_run_job("charging_loss_update", {"backfill": True, "soc_power_statistics_done": statistics_ok})
        _LOGGER.info("Charging loss: history read back to %s, measurements per group %s", chunk_end.date(), groups)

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
    def _economy_daily(self, _now) -> None:
        self._background(self._async_economy_refresh(), "economy")

    async def _async_economy_refresh(self) -> None:
        """Hourly prices and the odometer per month from the long-term statistics; the first
        time also the connection windows of the last days from the charger's status."""
        if "recorder" not in self.hass.config.components:
            return
        from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

        instance = get_instance(self.hass)
        # the buy price history of every price provider, combined by the provider (priority per hour)
        provider = self.price_provider
        price_ids = provider.buy_price_entity_ids() if provider else []
        odometer_id = self.config["ev_car"]["entity_ids"]["odometer_entity_id"] if self.ev_configured else ""
        status_id = self.config["charger"]["entity_ids"]["status_entity_id"]
        end = dt_util.utcnow()
        keep_days = getattr(instance, "keep_days", 10)
        backfill = not self.engine.economy_db.get("backfilled")
        data: dict[str, Any] = {}

        def stat_ts(row):
            start = row.get("start")
            return start.timestamp() if isinstance(start, datetime.datetime) else float(start)

        try:
            if price_ids:
                # like BattMind's what-if: the long-term statistics first (not purged with the raw history: as far back as the
                # economy keeps prices), and every hour they lack from the recorder's own states as far as it keeps them
                first = end - datetime.timedelta(days=economy_keep_days(self.config))
                stats = await instance.async_add_executor_job(
                    statistics_during_period, self.hass, first, end, set(price_ids), "hour", None, {"mean", "state"}
                )
                recorded = {}
                for price_id in price_ids:
                    hourly = {}
                    for row in stats.get(price_id, []):
                        value = row.get("mean") if row.get("mean") is not None else row.get("state")
                        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                            hourly[stat_ts(row)] = float(value)
                    recorded[price_id] = hourly
                filled = await self._async_fill_hours(instance, {pid: set(h) for pid, h in recorded.items()}, first, end, keep_days)
                for price_id, hourly in recorded.items():
                    for hour, row in filled[price_id].items():
                        hourly.setdefault(hour, row[0])  # a statistic always wins
                # a sensor that gives the price per MWh (Energy Price Forecast): the history is per kWh like the live prices
                for price_id, divisor in provider.price_unit_divisors(self.hass.states.get).items():
                    if price_id in recorded:
                        # (no divisor: the sensor is not in Home Assistant, its unit is unknown and its history is left out)
                        recorded[price_id] = {} if divisor is None else {hour: value / divisor for hour, value in recorded[price_id].items()}
                data["prices"] = provider.combine_history(recorded)
            await self._async_economy_solar_statistics(instance, provider, data, end, stat_ts, keep_days)
            await self._async_economy_ev_statistics(instance, data, end, stat_ts, keep_days)
            if odometer_id:
                months = await instance.async_add_executor_job(
                    statistics_during_period, self.hass, end - datetime.timedelta(days=economy_keep_days(self.config)), end, {odometer_id}, "month", None, {"change"}
                )
                data["odometer_months"] = {
                    dt_util.as_local(dt_util.utc_from_timestamp(stat_ts(row))).strftime("%Y-%m"): row["change"]
                    for row in months.get(odometer_id, []) if row.get("change") is not None
                }
            # (a shared charger's history is not this car's connections)
            if backfill and status_id and not charger_history_mixed(self.hass, self.entry):
                states = await instance.async_add_executor_job(
                    partial(
                        history.get_significant_states, self.hass, end - datetime.timedelta(days=keep_days), end, [status_id], None,
                        include_start_time_state=True, significant_changes_only=False, minimal_response=False, no_attributes=True,
                    )
                )
                windows, start = [], None
                for state in states.get(status_id, []):
                    connected = self.canonical_status(state.state) in CONNECTED_STATUS
                    if connected and start is None:
                        start = state.last_changed.timestamp()
                    elif not connected and start is not None and state.state not in ENTITY_UNAVAILABLE_STATES:
                        windows.append((start, state.last_changed.timestamp()))
                        start = None
                data["windows"] = windows
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Economy: could not load the statistics: %s", err)
            return
        _LOGGER.debug("Economy: %s hourly prices, %s odometer months, %s windows", len(data.get("prices", {})), len(data.get("odometer_months", {})), len(data.get("windows", [])))
        await self.async_run_job("economy_update", data)
        if backfill:
            await self.async_run_job("economy_mark_backfilled")

    async def _async_economy_solar_statistics(
        self, instance, provider, data: dict[str, Any], end: datetime.datetime, stat_ts, keep_days: int = 10
    ) -> None:
        """The What-if solar comparison: the hourly sell price and the hourly solar production, house consumption and
        charger power (W) from the long-term statistics, so it does not have to wait for CJP's own records.
        Missing entities or statistics just leave the keys out (a failure here must never stop the rest of the update)."""
        from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

        start = end - datetime.timedelta(days=economy_keep_days(self.config))
        try:
            sell_ids = provider.sell_price_entity_ids() if provider else []
            if sell_ids:
                stats = await instance.async_add_executor_job(
                    statistics_during_period, self.hass, start, end, set(sell_ids), "hour", None, {"mean"}
                )
                filled = await self._async_fill_hours(
                    instance, {sell_id: {stat_ts(row) for row in stats.get(sell_id, []) if row.get("mean") is not None} for sell_id in sell_ids},
                    start, end, keep_days,
                )
                divisors = provider.price_unit_divisors(self.hass.states.get)
                for sell_id in sell_ids:
                    hourly = {stat_ts(row): row["mean"] for row in stats.get(sell_id, []) if row.get("mean") is not None}
                    hourly.update({hour: row[0] for hour, row in filled[sell_id].items() if hour not in hourly})
                    if sell_id in divisors:  # a price per MWh (Energy Price Forecast) as a price per kWh; an unknown unit: no history
                        hourly = {} if divisors[sell_id] is None else {hour: value / divisors[sell_id] for hour, value in hourly.items()}
                    if hourly:
                        data["sell_history"] = hourly  # the first provider that has a history
                        data["sell_history_entity_id"] = sell_id  # converted by the provider of this entity
                        break
            solar_id = self.config["solar"]["entity_ids"].get("production_entity_id") if self.engine.is_solar_configured() else ""
            house_id = self.config["home"]["entity_ids"].get("power_consumption_entity_id")
            ev_id = self.config["charger"]["entity_ids"].get("charger_power_entity_id")
            if solar_id and house_id and ev_id:
                stats = await instance.async_add_executor_job(
                    statistics_during_period, self.hass, start, end, {solar_id, house_id, ev_id}, "hour", STATISTICS_POWER_UNITS, {"mean"}
                )
                # W, or kWh for a sensor in an h unit: an entity whose statistics have no known power unit is left out (not guessed)
                factors = await self._async_statistic_factors(instance, stats, (solar_id, house_id, ev_id))
                hours: dict[float, dict[str, float]] = {}
                for key, entity_id in (("solar", solar_id), ("house", house_id), ("ev", ev_id)):
                    if factors.get(entity_id) is None:
                        continue
                    for row in stats.get(entity_id, []):
                        if row.get("mean") is not None:
                            hours.setdefault(stat_ts(row), {})[key] = abs(float(row["mean"]) * factors[entity_id])
                converters = {entity_id: self._power_to_watt(entity_id) for entity_id in (solar_id, house_id, ev_id)}
                filled = await self._async_fill_hours(
                    instance, {
                        entity_id: {ts for ts, row in hours.items() if key in row}
                        for key, entity_id in (("solar", solar_id), ("house", house_id), ("ev", ev_id)) if converters[entity_id]
                    }, start, end, keep_days, convert={e: f for e, f in converters.items() if f},
                )
                for key, entity_id in (("solar", solar_id), ("house", house_id), ("ev", ev_id)):
                    for hour, row in filled.get(entity_id, {}).items():
                        hours.setdefault(hour, {}).setdefault(key, abs(row[0]))
                if hours:
                    data["power_hours"] = hours
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Economy: could not load the solar statistics: %s", err)

    async def _async_economy_ev_statistics(
        self, instance, data: dict[str, Any], end: datetime.datetime, stat_ts, keep_days: int = 10
    ) -> None:
        """The What-if older connections: the hourly battery level (mean, lowest, highest) and the charger power (W) from
        the long-term statistics, as far back as the economy keeps its prices. Without the entities, or without statistics
        for them, "ev_hours" is empty (nothing is estimated); when the statistics cannot be read the key is left out
        and what was stored stays."""
        from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

        soc_id = self.config["ev_car"]["entity_ids"].get("usable_battery_level_entity_id") if self.ev_configured else ""
        power_id = self.config["charger"]["entity_ids"].get("charger_power_entity_id")
        if not soc_id or not power_id:
            data["ev_hours"] = {}
            return
        if charger_history_mixed(self.hass, self.entry):
            return  # the charger's power is not all this car's: what was stored stays
        try:
            stats = await instance.async_add_executor_job(
                statistics_during_period, self.hass, end - datetime.timedelta(days=economy_keep_days(self.config)), end, {soc_id, power_id},
                "hour", STATISTICS_POWER_UNITS, {"mean", "min", "max"},
            )
            hours: dict[float, list[float | None]] = {}
            for row in stats.get(soc_id, []):
                if None not in (row.get("mean"), row.get("min"), row.get("max")):
                    hours[stat_ts(row)] = [row["mean"], row["min"], row["max"], None]
            # the charger power in W (kWh for a sensor in an h unit, read as kW); no known power unit: no statistics (the raw states may fill in)
            power_factor = (await self._async_statistic_factors(instance, stats, (power_id,))).get(power_id)
            power: dict[float, float] = {} if power_factor is None else {
                stat_ts(row): abs(float(row["mean"]) * power_factor) for row in stats.get(power_id, []) if row.get("mean") is not None
            }
            # the hours the statistics lack (an entity without a state_class has none): from the recorder states, like BattMind
            to_watt = self._power_to_watt(power_id)
            first = end - datetime.timedelta(days=economy_keep_days(self.config))
            filled = await self._async_fill_hours(
                instance, {soc_id: set(hours), **({power_id: set(power)} if to_watt else {})}, first, end, keep_days,
                convert={power_id: to_watt} if to_watt else None,
            )
            for ts, (mean, low, high) in filled[soc_id].items():
                hours.setdefault(ts, [mean, low, high, None])
            for ts, row in filled.get(power_id, {}).items():
                power.setdefault(ts, abs(row[0]))
            for ts, watt in power.items():
                if ts in hours:
                    hours[ts][3] = watt
            data["ev_hours"] = hours
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Economy: could not load the battery level statistics: %s", err)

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

    async def async_recalculate_charging_loss(self) -> None:
        """button recalculate_charging_loss: forget the measurements and read the whole history again."""
        await self.async_run_job("charging_loss_reset")
        await self._async_charging_loss_refresh(backfill=True)
