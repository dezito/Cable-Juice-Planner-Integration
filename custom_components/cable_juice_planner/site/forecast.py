"""The house forecast: the hour of day mean of the last week, without the cars."""
from __future__ import annotations

import datetime
import logging
import math
from functools import partial

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ..utils.helpers import float_or_none
from ..utils.power import apparent_va_factor, statistic_power_factor_to_w
from .common import FORECAST_DAYS, OVERDRAW_SHARE, _energy_unit, _unreadable_phase_unit

_LOGGER = logging.getLogger(__name__)

# the house forecast asks the statistics in these. Not energy (unlike STATISTICS_POWER_UNITS): load balancing reads no energy
# unit as a power, and a phase sensor in an energy unit or a reactive power is no measurement (ISSUE_PHASE_UNITS, the
# reactive units are skipped by their recorded unit, so they need no entry). An apparent power (mVA,
# VA, kVA) comes in VA
FORECAST_UNITS = {"power": "W", "electric_current": "A", "apparent_power": "VA"}


class SiteForecast:
    """Reads the phase sensors' hourly statistics, and has the main fuse judged on them."""

    # ------------------------------------------------------------------ #
    # House forecast (hour of day mean of the last week, without the cars)
    # ------------------------------------------------------------------ #

    @callback
    def _refresh_forecast(self, _now) -> None:
        self.entry.async_create_background_task(self.hass, self._async_refresh_forecast(), name="cjp_site_forecast")

    async def _async_refresh_forecast(self) -> None:
        if "recorder" not in self.hass.config.components or not self.has_phase_sensors:
            return
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period  # noqa: PLC0415

        end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        start = end - datetime.timedelta(days=FORECAST_DAYS)
        # the members as they are now: a car that leaves during the statistics query must not stop the forecast. One car per
        # charger: a shared charger's power is taken off the phases once
        members = {coordinator.entry.entry_id: coordinator for coordinator in self._counted_members()}
        chargers = {e: c.config["charger"]["entity_ids"]["charger_power_entity_id"] for e, c in members.items()}
        ids = {*self.phase_entities, *(c for c in chargers.values() if c)}
        try:
            # fixed units: without them HA converts to the state's unit now, which may not be the recorded one (kW read as W
            # would make the forecast, the fallback for a meter that measures nothing, 1000 times too low)
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, ids, "hour", FORECAST_UNITS, {"mean"}
            )
            metadata = await get_instance(self.hass).async_add_executor_job(partial(get_metadata, self.hass, statistic_ids=ids))
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Site: could not load statistics: %s", err)
            return
        voltage = float(self.config.get("voltage") or 230.0)
        units = {statistic_id: meta.get("unit_of_measurement") for statistic_id, (_, meta) in metadata.items()}

        def series(entity_id, to_amps):
            result = {}
            for row in stats.get(entity_id, []):
                ts = row.get("start")
                ts = ts.timestamp() if isinstance(ts, datetime.datetime) else ts
                if ts is not None and row.get("mean") is not None:
                    result[ts] = to_amps(float(row["mean"]))
            return result

        def statistic_unit(entity_id):
            # the unit the statistics were recorded in (a power statistic comes in W, a current in A, see FORECAST_UNITS). The
            # state is only the fallback: right after a restart it may not be there yet
            unit = units.get(entity_id)
            if not unit:
                state = self.hass.states.get(entity_id)
                unit = state.attributes.get("unit_of_measurement") if state else None
            return unit

        phases = []
        for entity_id in self.phase_entities:
            unit = statistic_unit(entity_id)
            if not unit and stats.get(entity_id):
                # W read as A would leave no current for the cars: keep the previous forecast
                _LOGGER.debug("Site: unit of %s unknown, house forecast not updated", entity_id)
                return
            if _unreadable_phase_unit(unit):
                # an energy is no current, a reactive power only part of it (the repair ISSUE_PHASE_UNITS): keep the
                # previous forecast. The statistics keep the unit they were recorded in until the recorder's own repair is
                # fixed, also when the sensor now reports a current, so this is logged where the user sees it (once per
                # sensor, the forecast runs hourly)
                if entity_id in self._forecast_energy_warned:
                    _LOGGER.debug("Site: %s is in the unit %s, house forecast not updated", entity_id, unit)
                    return
                self._forecast_energy_warned.add(entity_id)
                _LOGGER.warning(
                    "Site: the statistics of %s are in the unit %s (an energy or a reactive power, not a current), the house "
                    "forecast is not updated. If the sensor now reports a current or a power, fix the recorder's repair for "
                    "its statistics",
                    entity_id,
                    unit,
                )
                return
            # a power statistic comes in W and an apparent power one in VA (FORECAST_UNITS): on the phase's voltage. A
            # current (A, mA) and any other unit are amps as before (the fuse)
            watt = statistic_power_factor_to_w(unit) if unit else None
            if watt is None and apparent_va_factor(unit) is not None:
                watt = 1.0  # already VA
            factor = watt / voltage if watt is not None else 1.0
            phases.append(series(entity_id, lambda v, f=factor: abs(v) * f))
        cars = []
        # a power sensor that a car outside the meter uses shows that car's draw in its statistics too, which the phases never
        # held: it is taken off the phases for no car on it (like _house(); the forecast stays higher, never lower)
        outside_sensors = {chargers[e] for e, c in members.items() if not self._in_meter(c) and chargers[e]}
        for entry_id, entity_id in chargers.items():
            coordinator = members[entry_id]
            unit = statistic_unit(entity_id) if entity_id else None
            # a charger's power in W; no unit, an energy unit (a meter picked as the power sensor?) or another unit is no
            # reading: nothing is subtracted, so the house forecast keeps the car's draw (conservative). Never more than the
            # charger can draw per phase, like _car_draw
            watt = statistic_power_factor_to_w(unit) if unit and not _energy_unit(unit) else None
            car_voltage = float(coordinator.config["charger"]["power_voltage"]) or 230.0
            car_phases = int(coordinator.config["charger"]["charging_phases"])
            max_amp = float_or_none(coordinator.config["charger"].get("charging_max_amp"))
            limit = max_amp * (1 + OVERDRAW_SHARE) if max_amp else math.inf
            draw = series(
                entity_id, lambda v, w=watt, cv=car_voltage, cp=car_phases, lim=limit: min(abs(v) * w / cv / cp, lim)
            ) if watt is not None else {}
            inside = self._in_meter(coordinator)
            # (the history of a shared charger with unlike cars: which phases it drew on is not known, nothing is taken off)
            subtract = inside and entity_id not in outside_sensors and not self._mixed_phases(coordinator)
            cars.append((self._order(coordinator)[:car_phases], draw, inside, subtract))
        # the repair for a main fuse the house and the cars exceed: judged on the phases before the cars are taken off (the fuse
        # carries both). A car outside the phase meter is not in them, so its draw is added (it uses the same fuse).
        # An outside car whose statistics don't cover every hour (no or a wrong unit, missing hours) can't be added right: that
        # would count it as 0 A and could remove the repair on unclear data, so nothing is judged (the repair stays as it is).
        # Information only: an error is logged and never holds the forecast up
        try:
            fuse_phases = [dict(phase) for phase in phases]
            judgeable = True
            for grid_phases, draw, inside, _subtract in cars:
                if not inside:
                    for grid_phase in grid_phases:
                        if any(ts not in draw for ts in fuse_phases[grid_phase]):
                            judgeable = False
                        for ts in fuse_phases[grid_phase]:
                            fuse_phases[grid_phase][ts] += draw.get(ts, 0.0)
            if judgeable:
                self._check_fuse(fuse_phases)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Site: the main fuse check failed")
        sums: dict[int, list[float]] = {}
        counts: dict[int, int] = {}
        for ts in set(phases[0]) & set(phases[1]) & set(phases[2]):
            values = [phases[i][ts] for i in range(3)]
            for grid_phases, draw, _inside, subtract in cars:
                if not subtract:
                    continue  # the phase sensors never measured it (or its sensor also shows an outside car): nothing to take off
                for grid_phase in grid_phases:
                    values[grid_phase] -= draw.get(ts, 0.0)
            hour = dt_util.as_local(datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)).hour
            sums[hour] = [a + max(b, 0.0) for a, b in zip(sums.get(hour, [0.0, 0.0, 0.0]), values)]
            counts[hour] = counts.get(hour, 0) + 1
        self.house_forecast = {hour: [round(v / counts[hour], 2) for v in values] for hour, values in sums.items()}
        _LOGGER.debug("Site: house forecast per hour of day %s", self.house_forecast)
