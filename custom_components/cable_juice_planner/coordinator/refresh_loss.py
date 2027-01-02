"""Charging loss refresh."""
from __future__ import annotations

import datetime
import logging
from functools import partial
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ..charger_unit import charger_history_mixed
from ..engine.loss import LOSS_GROUP_SIZE, as_series, resample_steps
from ..engine.soc_power import SOC_POWER_HISTORY_DAYS
from ..utils.energy import energy_factor_to_kwh, statistic_energy_factor_to_kwh
from ..utils.power import STATISTICS_POWER_UNITS
from .constants import CHARGING_LOSS_STATISTICS_CHUNK_DAYS, CHARGING_LOSS_STATISTICS_DAYS
from .refresh import current_power_factor, current_unit, statistic_factor

_LOGGER = logging.getLogger(__name__)


class CoordinatorRefreshLoss:
    """Reads the recorder's history and long-term statistics for the charging loss."""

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

    async def async_recalculate_charging_loss(self) -> None:
        """button recalculate_charging_loss: forget the measurements and read the whole history again."""
        await self.async_run_job("charging_loss_reset")
        await self._async_charging_loss_refresh(backfill=True)
