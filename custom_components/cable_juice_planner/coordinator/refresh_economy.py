"""Economy refresh."""
from __future__ import annotations

import datetime
import logging
import math
from functools import partial
from typing import Any

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ..charger_unit import charger_history_mixed
from ..const import ENTITY_UNAVAILABLE_STATES
from ..engine.economy import economy_keep_days
from ..utils.power import STATISTICS_POWER_UNITS
from .constants import CONNECTED_STATUS

_LOGGER = logging.getLogger(__name__)


class CoordinatorRefreshEconomy:
    """Reads the recorder's history and long-term statistics for the economy."""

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
