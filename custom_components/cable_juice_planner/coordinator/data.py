"""The snapshot of Home Assistant data, buffers and statistics."""
from __future__ import annotations

import asyncio
import bisect
import datetime
import logging
import time
from functools import partial
from typing import Any

import astral
from homeassistant.core import Event, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, HISTORY_BUFFER_HOURS, HISTORY_SHORT_BUFFER_HOURS, ISSUE_SITE_SHARE_UNKNOWN
from ..engine import Snapshot
from ..engine.energy.forecast import SOLCAST_ENDINGS, strip_forecast_suffix
from ..engine.history.history import merge_rows
from ..utils.battmind import battmind_export_limited
from ..utils.solar_forecast import KEY_SEMANTICS, async_solar_forecast_rows
from .constants import FORECAST_TIMEOUT, STATISTICS_REFRESH_SECONDS

_LOGGER = logging.getLogger(__name__)


class CoordinatorData:
    """Collects the snapshot for the worker and keeps the history buffers."""

    def _weather_wanted(self) -> bool:
        """The weather forecast also without solar (preheating, Adjust driving efficiency to temperature), but only with a
        weather entity set: without one the service is never called (and its missing service never logged)."""
        weather_ids = self.config["forecast"]["entity_ids"]
        return bool(self.solar_configured or weather_ids.get("hourly_service_entity_id") or weather_ids.get("daily_service_entity_id"))

    async def _async_snapshot(
        self, include_prices: bool = False, include_forecast: bool = False, weather: dict | None = None, solar_rows: dict | None = None,
        price_trial: bool = False,
        compare_prices: bool = False,
    ) -> Snapshot:
        """weather, solar_rows: the forecasts already fetched for this job (async_run_job), else they are fetched here."""
        await self._async_refresh_statistics()
        now = self._local_now()
        states: dict[str, str] = {}
        attributes: dict[str, dict] = {}
        units: dict[str, str | None] = {}
        report_ages: dict[str, float] = {}
        utc_now = dt_util.utcnow()
        for entity_id in self.snapshot_entities:
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            states[entity_id] = self._canonical_state(entity_id, state.state)
            attributes[entity_id] = dict(state.attributes)
            units[entity_id] = state.attributes.get("unit_of_measurement")
            if (reported := getattr(state, "last_reported", None)) is not None:
                report_ages[entity_id] = max((utc_now - reported).total_seconds(), 0.0)
        for entity_id in self.price_entities:
            if (state := self.hass.states.get(entity_id)) is not None:
                states[entity_id] = state.state
        # a shared charger that another car (or none known) is on: this car sees nothing plugged in
        away = self.charger_away()
        if away:
            charger = self.config["charger"]["entity_ids"]
            for field, unplugged in (("status_entity_id", "disconnected"), ("cable_connected_entity_id", "off")):
                if charger.get(field):
                    states[charger[field]] = unplugged
        self._prune_buffers()
        # like sun.get_astral_observer (HA 2026.10+), built here so older HA versions work too
        observer = astral.Observer(self.hass.config.latitude, self.hass.config.longitude, self.hass.config.elevation)
        snapshot = Snapshot(
            now=now,
            tz=dt_util.get_default_time_zone(),
            settings=dict(self.settings),
            states=states,
            attributes=attributes,
            platforms=dict(self._platforms),
            units=units,
            report_ages=report_ages,
            buffers={entity_id: list(rows) for entity_id, rows in self._buffers.items()},
            statistics={entity_id: list(rows) for entity_id, rows in self._statistics.items()},
            astral=observer,
            site=self._site_snapshot(now),
            circuit_linked=self._circuit_linked(),
            car_limit_steps=getattr(self, "car_limit_steps", None),
            charger_amps_steps=getattr(self, "charger_amps_steps", None),
            export_limited=battmind_export_limited(self.hass),
            charger_meter_registry_id=self._charger_meter_registry_id(),
            charger_away=away,
            charger_guest=self.charger_guest(),
        )
        # every job that asks for prices reads them (the start, minute 2 of every hour, the few extra reads while a tariff is
        # unknown and the price trial after a change of a price sensor, coordinator/events.py): a limit on the time since the
        # last read would make the extra reads do nothing
        if include_prices:
            snapshot.price_data = self._price_snapshot()
            snapshot.price_trial = price_trial
            snapshot.compare_prices = compare_prices
        if include_forecast and self._weather_wanted():
            snapshot.forecast_dict = weather if weather is not None else await self._async_weather_forecasts()
        if include_forecast and self.solar_configured:
            # the hourly solar forecast rows: Solcast's own detailedHourly, else the energy platform of Forecast.Solar
            # or Helios Forecast (utils/solar_forecast.py), normalised to the same rows
            solcast = self._solcast_snapshot()
            snapshot.solcast = solcast or (solar_rows if solar_rows is not None else await self._async_energy_forecast_snapshot())
            # where the rows were read from: Solcast is told by the platform cached at the start, which the registry may not repeat
            snapshot.solar_source = "solcast_solar" if solcast else self._solar_source()
        return snapshot

    _site_snapshot_last: dict | None = None  # the last one that could be made
    _site_snapshot_failures: int | None = None  # in a row; None: none made yet (a repair from before a reload may still be there)

    def _site_snapshot(self, now: datetime.datetime) -> dict | None:
        """This car's share of the load balancing, None without one. When it cannot be made the jobs still run (the plan, and the
        limit of an overload), with a share that is not known: no current for the car until it is (engine/site.py site_clamp)."""
        if self.site is None or self.entry.entry_id not in self.site.members:
            self._site_share_known()
            return None
        try:
            self._site_snapshot_last = self.site.snapshot_for(self, now)
        except Exception as err:  # noqa: BLE001 - whatever it is, the car must not stay at its old current
            self._site_snapshot_failures = (self._site_snapshot_failures or 0) + 1
            if self._site_snapshot_failures == 1:
                _LOGGER.exception("%s: this car's share of the load balancing cannot be told. It gets no current until it can (not logged again until then)", self.object_prefix)
            else:
                # it lasts: the charging rule can only say that the car waits for current, so a repair says why
                ir.async_create_issue(
                    self.hass, DOMAIN, f"{self.entry.entry_id}_{ISSUE_SITE_SHARE_UNKNOWN}", is_fixable=False, severity=ir.IssueSeverity.ERROR,
                    translation_key=ISSUE_SITE_SHARE_UNKNOWN,
                    translation_placeholders={"prefix": self.prefix, "error": f"{type(err).__name__}: {err}"[:200].replace("`", "'")},
                )
            return {**(self._site_snapshot_last or {}), "live": None, "house_unknown": True}
        self._site_share_known()
        return self._site_snapshot_last

    def _site_share_known(self) -> None:
        if self._site_snapshot_failures != 0:
            ir.async_delete_issue(self.hass, DOMAIN, f"{self.entry.entry_id}_{ISSUE_SITE_SHARE_UNKNOWN}")
        self._site_snapshot_failures = 0

    def _charger_meter_registry_id(self) -> str | None:
        """The entity registry id of the configured charger kWh meter (read here, on the event loop): None when it is not known."""
        entity_id = self.config["charger"]["entity_ids"].get("kwh_meter_entity_id")
        entry = er.async_get(self.hass).async_get(entity_id) if entity_id else None
        return entry.id if entry is not None else None

    def _circuit_linked(self) -> bool:
        """Whether the car's charger is on a circuit of the site options (other chargers may share it, also one without a car
        here). Read from the site entry's options, not from the loaded site: a site that is off, reloading or not loaded yet must
        not hide it. True when it cannot be told: the option close_circuit_on_stop then never closes the circuit."""
        from ..const import CIRCUIT_ENTITY_KEYS, CONF_CIRCUITS, CONF_SITE, DOMAIN  # noqa: PLC0415
        from ..site import charger_devices, circuit_of  # noqa: PLC0415

        try:
            site_entry = next((entry for entry in self.hass.config_entries.async_entries(DOMAIN) if entry.data.get(CONF_SITE)), None)
            circuits = site_entry.options.get(CONF_CIRCUITS) if site_entry is not None else None
            if not circuits:
                return False
            entity_ids = self.config["charger"]["entity_ids"]
            own = charger_devices(self.hass, [entity_ids.get(key) or "" for key in CIRCUIT_ENTITY_KEYS])
            if not own:
                return True  # no charger entity with a device to look for in the circuits: it cannot be told
            return bool(circuit_of(circuits, own))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not tell whether the charger is on a circuit of the site", exc_info=True)
            return True

    def _price_snapshot(self) -> dict:
        provider = self.price_provider
        return provider.snapshot(self.hass.states.get) if provider else {"attributes": {}, "values": {}}

    def _solar_source(self) -> str | None:
        """The integration of the configured solar forecast sensor (entity registry), "" when it is not known, None without a sensor."""
        forecast_entity = self.config["solar"]["entity_ids"]["forecast_entity_id"]
        if not forecast_entity:
            return None
        registered = er.async_get(self.hass).async_get(forecast_entity)
        return registered.platform if registered else ""

    def _solcast_snapshot(self) -> dict[str, list]:
        forecast_entity = self.config["solar"]["entity_ids"]["forecast_entity_id"]
        if not forecast_entity or self._platforms.get(forecast_entity) != "solcast_solar":
            return {}
        base = strip_forecast_suffix(forecast_entity, SOLCAST_ENDINGS)
        result = {}
        for ending in SOLCAST_ENDINGS:
            if (state := self.hass.states.get(f"{base}_{ending}")) is not None:
                result[state.entity_id] = list(state.attributes.get("detailedHourly") or [])
        return result

    async def _async_energy_forecast_snapshot(self) -> dict[str, list]:
        """The rows of a Forecast.Solar or Helios Forecast sensor, under the configured sensor (the debug export and its
        replay keep them there). No rows (the forecast is unavailable, see utils/solar_forecast.py) is the same as no
        forecast: the weather forecast and the stored solar history are used. A changed reason is logged once, not at
        every plan.

        The integration is the sensor's platform in the entity registry (what utils/solar_forecast.py reads), not
        self._platforms, which takes the domain of the device's first identifier."""
        forecast_entity = self.config["solar"]["entity_ids"]["forecast_entity_id"]
        registered = er.async_get(self.hass).async_get(forecast_entity) if forecast_entity else None
        platform = registered.platform if registered else None
        if platform not in KEY_SEMANTICS:
            return {}
        rows, problem = await async_solar_forecast_rows(self.hass, forecast_entity, dt_util.get_default_time_zone())
        if problem != self._solar_forecast_problem:
            if problem:
                _LOGGER.warning("No solar forecast from %s (%s): the weather forecast and the stored solar history are used instead", platform, problem)
            elif self._solar_forecast_problem:
                _LOGGER.info("The solar forecast from %s is available again", platform)
            self._solar_forecast_problem = problem
        return {forecast_entity: rows} if rows else {}

    async def _async_weather_forecasts(self) -> dict:
        result: dict[str, Any] = {"hourly": {}, "daily": {}}
        if not self.hass.services.has_service("weather", "get_forecasts"):
            _LOGGER.error("Forecast service not available: weather.get_forecasts")
            return result
        for forecast_type, key in (("hourly", "hourly_service_entity_id"), ("daily", "daily_service_entity_id")):
            entity_id = self.config["forecast"]["entity_ids"].get(key)
            if not entity_id:
                continue
            try:
                async with asyncio.timeout(FORECAST_TIMEOUT):
                    response = await self.hass.services.async_call(
                        "weather", "get_forecasts", {"entity_id": entity_id, "type": forecast_type}, blocking=True, return_response=True
                    )
                if entity_id not in (response or {}):
                    raise HomeAssistantError(f"{entity_id} not in return dict")
                result[forecast_type] = list(response[entity_id].get("forecast", []))
            except (HomeAssistantError, TimeoutError) as err:
                _LOGGER.error("Cant get %s forecast dict: %s", forecast_type, err)
        return result

    async def _async_setup_buffers(self) -> None:
        entities = self.buffered_entities
        if not entities:
            return
        for entity_id in entities:
            self._buffers[entity_id] = []

        @callback
        def _state_listener(event: Event) -> None:
            new_state = event.data.get("new_state")
            if new_state is None:
                return
            rows = self._buffers.setdefault(event.data["entity_id"], [])
            row = (new_state.last_updated.timestamp(), self._canonical_state(event.data["entity_id"], new_state.state))
            if rows and row[0] <= rows[-1][0]:
                if row[0] == rows[-1][0]:
                    rows[-1] = row
                return
            rows.append(row)

        self._unsubs.append(async_track_state_change_event(self.hass, entities, _state_listener))

        if "recorder" not in self.hass.config.components:
            _LOGGER.warning("Recorder is not loaded, Cable Juice Planner starts without history")
            return

        from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415

        end = dt_util.utcnow()
        groups: dict[float, list[str]] = {}
        for entity_id in entities:
            groups.setdefault(self._retention[entity_id], []).append(entity_id)
        for hours, group in groups.items():
            try:
                states = await get_instance(self.hass).async_add_executor_job(
                    partial(
                        history.get_significant_states,
                        self.hass,
                        end - datetime.timedelta(hours=hours),
                        end,
                        group,
                        None,
                        include_start_time_state=True,
                        significant_changes_only=False,
                        minimal_response=False,
                        no_attributes=True,
                    )
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Could not load history: %s", err)
                continue
            for entity_id in group:
                loaded = []
                for state in states.get(entity_id, []):
                    try:
                        loaded.append((state.last_updated.timestamp(), self._canonical_state(entity_id, state.state)))
                    except AttributeError:
                        continue
                self._buffers[entity_id] = merge_rows(loaded, self._buffers.get(entity_id, []))
        await self._async_refresh_statistics(force=True)

    async def _async_odometer_history(self, charging_history) -> dict | None:
        """Odometer around history entries without one (load_charging_history added them)."""
        odometer = self.config["ev_car"]["entity_ids"]["odometer_entity_id"]
        if not odometer or not isinstance(charging_history, dict) or "recorder" not in self.hass.config.components:
            return None
        from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415

        instance = get_instance(self.hass)
        oldest = self._local_now() - datetime.timedelta(days=getattr(instance, "keep_days", 10))
        keys = [key for key, value in charging_history.items() if isinstance(key, datetime.datetime) and isinstance(value, dict) and "odometer" not in value and key >= oldest]
        result: dict = {}
        tz = dt_util.get_default_time_zone()
        for key in keys[:200]:
            start = key.replace(tzinfo=tz)
            try:
                states = await instance.async_add_executor_job(
                    partial(
                        history.get_significant_states, self.hass, start, start + datetime.timedelta(minutes=1), [odometer], None,
                        include_start_time_state=True, significant_changes_only=False, minimal_response=False, no_attributes=True,
                    )
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Could not load odometer history for %s: %s", key, err)
                continue
            rows = []
            for state in states.get(odometer, []):
                ts = state.last_updated.timestamp()
                rows.append((max(ts, start.timestamp()), state.state))
            if rows:
                result[key] = rows
        return result

    async def _async_refresh_statistics(self, force: bool = False) -> None:
        hour = dt_util.now().replace(minute=0, second=0, microsecond=0)
        if not force and time.monotonic() - self._statistics_refreshed < STATISTICS_REFRESH_SECONDS and hour == self._statistics_hour:
            return
        if "recorder" not in self.hass.config.components or not self.power_entities:
            return
        self._statistics_refreshed = time.monotonic()
        self._statistics_hour = hour

        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

        end = dt_util.utcnow()
        hours = HISTORY_BUFFER_HOURS if force or not self._statistics else 4
        start = (end - datetime.timedelta(hours=hours)).replace(minute=0, second=0, microsecond=0)
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, set(self.power_entities), "hour", None, {"mean"}
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not load statistics: %s", err)
            return
        for entity_id in self.power_entities:
            rows = []
            for row in stats.get(entity_id, []):
                start_value = row.get("start")
                if isinstance(start_value, datetime.datetime):
                    start_value = start_value.timestamp()
                if start_value is None:
                    continue
                rows.append((float(start_value), row.get("mean")))
            self._statistics[entity_id] = merge_rows(self._statistics.get(entity_id, []), rows)

    def _prune_buffers(self) -> None:
        now = time.time()
        for entity_id, rows in self._buffers.items():
            cutoff = now - self._retention.get(entity_id, HISTORY_SHORT_BUFFER_HOURS) * 3600
            index = bisect.bisect_left(rows, (cutoff,))
            if index > 1:
                del rows[: index - 1]
        cutoff = now - HISTORY_BUFFER_HOURS * 3600 - 3600
        for rows in self._statistics.values():
            del rows[: bisect.bisect_left(rows, (cutoff,))]
