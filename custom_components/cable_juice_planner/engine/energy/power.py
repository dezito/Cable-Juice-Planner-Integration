"""Power measurements and the power database."""
from __future__ import annotations

import datetime
import logging
import math
from copy import deepcopy

from ...utils.consumption_history import weekday_rows
from ...utils.helpers import average, get_specific_values, reset_time_to_hour, start_of_day, unique_entity_ids
from ...utils.power import power_to_w
from .meter_check import charger_meter_verdict

_LOGGER = logging.getLogger(__name__)


POWER_VALUE_KEYS = (
    "power_consumption",
    "ignored_consumption",
    "powerwall_charging_consumption",
    "powerwall_discharging_consumption",
    "ev_used_consumption",
    "solar_production",
    "power_consumption_without_ignored",
    "power_consumption_without_ignored_ev",
    "power_consumption_without_all_exclusion",
)


# A left-out consumer (an ignored sensor, the charger of a car behind this one) that has not reported for this long, with a
# value that is not 0, is taken to be stuck (a hung integration is not 'unavailable'): subtracting it for ever would take
# the house consumption down to 0, so it is not subtracted - the higher consumption is the safe side.
STALE_REPORT_SECONDS = 30 * 60

# set (True) in power_values() when a charger's most stood in for a missing reading; never stored
ESTIMATED_KEY = "estimated"


def derive_power_values(home: dict, consumption: float, ignored: float, charging: float, discharging: float, ev: float,
                        solar: float, added: tuple[float, ...] = ()) -> dict:
    """The power values of a window (W) from its averages: what power_values() measures live and power_values_backfill() reads
    from the long-term statistics, so both store the same. added: what is added to the house, in order (this car's charger on
    its own meter, then the chargers of the cars ahead on their own meter)."""
    if not home["power_consumption_entity_id_include_powerwall_discharging"]:
        consumption += discharging
    if home["power_consumption_entity_id_include_powerwall_charging"]:
        consumption -= charging
    for value in added:
        consumption += value
    without_ignored = round(consumption - ignored, 2)
    without_ignored_ev = round(without_ignored - ev, 2)
    return {
        "power_consumption": consumption,
        "ignored_consumption": ignored,
        "powerwall_charging_consumption": charging,
        "powerwall_discharging_consumption": discharging,
        "ev_used_consumption": ev,
        "solar_production": solar,
        "power_consumption_without_ignored": without_ignored,
        "power_consumption_without_ignored_ev": without_ignored_ev,
        # the battery charging is already left out above, so it is not subtracted again
        "power_consumption_without_all_exclusion": max(without_ignored_ev, 0.0),
    }


def _same_clock_hour(row, now: datetime.datetime) -> bool:
    """A stored row measured in the same local date and clock hour as now."""
    if not (isinstance(row, (list, tuple)) and row and isinstance(row[0], datetime.datetime)):
        return False
    return reset_time_to_hour(row[0]) == reset_time_to_hour(now)


class EnergyPower:
    """Power measurements and the power database."""

    def _ends_after_stuck(self, entity_id, from_time_stamp, to_time_stamp) -> bool | None:
        """Does the window end after the entity got stuck? None when it is not stuck (it reported within the limit, or is unknown).

        Stuck = no report for STALE_REPORT_SECONDS, i.e. from last report + that limit. A window that ended before that was
        recorded while it reported and stays as it was; the live window and the hours since are corrected. Some callers give
        the two ends the other way round (timeFrom=0, timeTo=X), so the later one counts; no window at all is the live one.
        """
        age = (getattr(self._snap, "report_ages", None) or {}).get(entity_id)
        if self._snap is None or age is None or age <= STALE_REPORT_SECONDS:
            return None
        if entity_id not in (self.config["home"].get("charger_entity_ids") or []):
            return None  # only a charger is checked: a plug or a template sensor of a steady load may report only when it changes
        ends = [stamp for stamp in (from_time_stamp, to_time_stamp) if stamp is not None]
        stuck_since = self.now() - datetime.timedelta(seconds=age - STALE_REPORT_SECONDS)
        return not ends or max(ends) > stuck_since

    def _current_reading(self, entity_id) -> float | None:
        """What the entity reads now (the number of its state, in its own unit), None when it is not a number."""
        try:
            return float(self._snap.states.get(entity_id))
        except (TypeError, ValueError):
            return None

    def power_from_ignored(self, from_time_stamp, to_time_stamp) -> float:
        total = 0.0
        stale = self.__dict__.setdefault("_stale_consumers", set())  # the ones already warned about, until they report again
        try:
            for entity_id in unique_entity_ids(self.config["home"]["entity_ids"]["ignore_consumption_from_entity_ids"]):
                try:
                    value = float(self.history.get_average_value(entity_id, from_time_stamp, to_time_stamp, convert_to="W", error_state=0.0))
                    after_stuck = self._ends_after_stuck(entity_id, from_time_stamp, to_time_stamp)
                    if after_stuck is None:
                        if self._snap is not None and entity_id in (self._snap.report_ages or {}):
                            stale.discard(entity_id)  # it reports: a new stop is a new episode
                    elif after_stuck and self._current_reading(entity_id):
                        # stuck = it shows a number that is not 0 NOW; one that shows 0 now was only above 0 earlier in the window
                        if entity_id not in stale:
                            stale.add(entity_id)
                            _LOGGER.warning(
                                "%s has not reported for over %s minutes and still reads %s: it is not subtracted from the house consumption until it reports again",
                                entity_id, STALE_REPORT_SECONDS // 60, self._snap.states.get(entity_id),
                            )
                        continue
                    total += value
                except Exception:  # noqa: BLE001
                    pass
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Cant get ignore values from %s to %s: %s", from_time_stamp, to_time_stamp, err)
        return round(total, 2)

    def _reading_now_w(self, entity_id, from_time_stamp, to_time_stamp) -> float | None:
        """What a sensor without rows in the window reads now (W), only for a window that ends now: a state that has not changed
        since before the recorder's buffer (or a sensor the recorder leaves out) is still a number. None when it is no number,
        no power unit, or the window is in the past (the state now says nothing about it)."""
        if self._snap is None:
            return None
        ends = [stamp for stamp in (from_time_stamp, to_time_stamp) if isinstance(stamp, datetime.datetime)]
        try:
            if ends and max(ends) < self.now() - datetime.timedelta(minutes=5):
                return None
        except TypeError:
            return None
        reading = self._current_reading(entity_id)
        if reading is None or not math.isfinite(reading):
            return None
        watt = power_to_w(reading, (self._snap.units or {}).get(entity_id))
        return abs(watt) if watt is not None and math.isfinite(watt) else None

    def _warn_no_reading(self, entity_id, watt) -> None:
        """One warning per sensor while it has no number and its most is counted in the house (until it has one again)."""
        warned = self.__dict__.setdefault("_no_reading_warned", set())
        if entity_id not in warned:
            warned.add(entity_id)
            _LOGGER.warning(
                "%s has no number: the house consumption counts its most (%s W) until it has one again, so less solar is"
                " counted for this car", entity_id, watt,
            )

    def _power_from_added(self, from_time_stamp, to_time_stamp) -> tuple[float, bool]:
        """The chargers on their own meter of the cars ahead (home.added_consumption, set by the coordinator), added to the
        house: with one meter the house sensor would include their charging. Without a number in the window a charger counts
        its most (the safe side: never more solar for this car than with one meter), and the second value says so. A sensor
        that has a number but has not reported for a while counts that number (a charger that is idle and only reports
        changes reads 0 for hours)."""
        total = 0.0
        estimated = False
        warned = self.__dict__.setdefault("_no_reading_warned", set())
        for entity_id, most in (self.config["home"].get("added_consumption") or {}).items():
            try:
                value = self.history.get_average_value(entity_id, from_time_stamp, to_time_stamp, convert_to="W", error_state=None)
                value = abs(float(value)) if value is not None else None
            except Exception:  # noqa: BLE001
                value = None
            if value is None or not math.isfinite(value):
                value = self._reading_now_w(entity_id, from_time_stamp, to_time_stamp)
            if value is None:
                self._warn_no_reading(entity_id, most)
                value = float(most)
                estimated = True
            else:
                warned.discard(entity_id)
            total += value
        return round(total, 2), estimated

    def powerwall_max_charging_power(self, period=60) -> float:
        if not self.is_powerwall_configured():
            return 0.0
        to_time_stamp = self.now()
        from_time_stamp = to_time_stamp - datetime.timedelta(minutes=period)
        max_power = self.config["solar"]["powerwall_charging_power_limit"]
        entity_id = self.config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"]
        try:
            values = self.history.get_values(entity_id, from_time_stamp, to_time_stamp, float_type=True, convert_to="W", error_state=None)
            if values is None or len(values) == 0:
                raise ValueError(f"No powerwall values for {entity_id} found from {from_time_stamp} to {to_time_stamp}")
            if self.config["home"]["invert_powerwall_watt_flow_entity_id"]:
                max_power = abs(max(get_specific_values(values, positive_only=True)))
            else:
                max_power = abs(min(get_specific_values(values, negative_only=True)))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Cant get powerwall values for %s from %s to %s: %s", entity_id, from_time_stamp, to_time_stamp, err)
        return max_power

    def get_powerwall_values(self, from_timestamp, to_timestamp) -> list:
        entity_id = self.config["home"]["entity_ids"]["powerwall_watt_flow_entity_id"]
        return self.history.get_values(entity_id, from_timestamp, to_timestamp, float_type=True, convert_to="W", error_state=[0.0])

    def charge_from_powerwall(self, powerwall_values) -> float:
        try:
            if self.config["home"]["invert_powerwall_watt_flow_entity_id"]:
                return abs(round(average(get_specific_values(powerwall_values, positive_only=True)), 0))
            return abs(round(average(get_specific_values(powerwall_values, negative_only=True)), 0))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Cant get powerwall charging consumption from values: %s", err)
            return 0.0

    def discharge_from_powerwall(self, powerwall_values) -> float:
        try:
            if self.config["home"]["invert_powerwall_watt_flow_entity_id"]:
                return abs(round(average(get_specific_values(powerwall_values, negative_only=True)), 0))
            return abs(round(average(get_specific_values(powerwall_values, positive_only=True)), 0))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Cant get powerwall discharging consumption from values: %s", err)
            return 0.0

    def power_values(self, from_time_stamp=None, to_time_stamp=None, period=None) -> dict:
        """Average power (W) of consumption, battery, EV and solar in a window. Memoised per job."""
        if period is not None:
            to_time_stamp = self.now()
            from_time_stamp = to_time_stamp - datetime.timedelta(minutes=period)
        cache = self._job_cache.setdefault("power_values", {})
        key = (from_time_stamp, to_time_stamp, getattr(self.history, "states_only_active", False))
        if key not in cache:
            cache[key] = self._calculate_power_values(from_time_stamp, to_time_stamp, period)
        return dict(cache[key])

    def _calculate_power_values(self, from_time_stamp, to_time_stamp, period) -> dict:
        home = self.config["home"]
        history = self.history
        result = dict.fromkeys(POWER_VALUE_KEYS, 0.0)
        estimated = False
        try:
            power_consumption = abs(round(float(history.get_average_value(home["entity_ids"]["power_consumption_entity_id"], from_time_stamp, to_time_stamp, convert_to="W", error_state=0.0)), 2))
            ignored_consumption = abs(self.power_from_ignored(from_time_stamp, to_time_stamp))
            powerwall_values = self.get_powerwall_values(from_time_stamp, to_time_stamp)
            powerwall_charging_consumption = self.charge_from_powerwall(powerwall_values)
            powerwall_discharging_consumption = self.discharge_from_powerwall(powerwall_values)
            charger_entity = self.config["charger"]["entity_ids"]["charger_power_entity_id"]
            ev_reading = history.get_average_value(charger_entity, from_time_stamp, to_time_stamp, convert_to="W", error_state=None)
            if ev_reading is None and charger_entity and not home.get("charger_in_house_meter", True):
                ev_reading = self._reading_now_w(charger_entity, from_time_stamp, to_time_stamp)
            ev_used_consumption = abs(round(float(ev_reading), 2)) if ev_reading is not None else 0.0
            solar_production = abs(round(float(history.get_average_value(self.config["solar"]["entity_ids"]["production_entity_id"], from_time_stamp, to_time_stamp, convert_to="W", error_state=0.0)), 2))

            extra = []
            if not home.get("charger_in_house_meter", True):
                # the charger is on its own meter: the house consumption is taken to include it, as with the home battery,
                # so everything below (the house without the EV, the solar left for the EV) reads the same as with one meter.
                # Without a number from a configured charger sensor the house counts the charger's most (the EV stays 0): with
                # one meter a missing charger reading made the house without the EV too high, never too low, and so does this
                if ev_reading is None and charger_entity:
                    extra.append(float(self.max_watt_charging))
                    self._warn_no_reading(charger_entity, self.max_watt_charging)
                    estimated = True
                else:
                    self.__dict__.setdefault("_no_reading_warned", set()).discard(charger_entity)
                    extra.append(ev_used_consumption)
            added, added_estimated = self._power_from_added(from_time_stamp, to_time_stamp)
            extra.append(added)
            estimated = estimated or added_estimated

            result.update(derive_power_values(
                home, power_consumption, ignored_consumption, powerwall_charging_consumption, powerwall_discharging_consumption,
                ev_used_consumption, solar_production, tuple(extra),
            ))
            if estimated:
                # a charger's most stood in for a missing reading: right for the plan now (the safe side), but no measurement
                # of the house, so power_values_to_db does not store it (the consumption forecast would learn it for weeks)
                result[ESTIMATED_KEY] = True
        except Exception as err:  # noqa: BLE001
            message = f"Failed to get power values from {from_time_stamp} to {to_time_stamp} or period {period}: {err} {type(err)}"
            _LOGGER.error(message)
            self.persistent_notification(message, title=f"{self.title} error", notification_id=f"{self.name}_power_values")
        return result

    def load_power_values_db(self, database) -> None:
        database =deepcopy(database) if isinstance(database, dict) else {}
        database.pop("version", None)
        self.power_values_db = database
        for h in range(24):
            if h not in self.power_values_db:
                self.power_values_db[h] = {}
        self.mark_dirty("power_values")

    def power_values_to_db(self, data) -> None:
        # Recorded whenever the house consumption entity works; ev.py also required solar
        # and a Solcast forecast, which left the history empty without solar.
        entity_id = self.config["home"]["entity_ids"]["power_consumption_entity_id"]
        if not data or not self.is_entity_configured(entity_id):
            return
        if data.get(ESTIMATED_KEY):
            _LOGGER.info("The power values of this hour are not stored: a charger without a reading was counted with its most")
            return
        if not self.is_entity_available(entity_id):
            _LOGGER.error("Power consumption not available (%s = %s): power_values_to_db(%s)", entity_id, self.get_state(entity_id), data)
            return
        if len(self.power_values_db) == 0:
            self.load_power_values_db(None)
        now = self.now()
        hour = now.hour
        keep = self.config["database"]["power_values_db_data_to_save"]
        for key, value in data.items():
            # one row per clock hour: the repeated hour of the autumn change runs hour_end twice and the second pass replaces
            # the first (as BattMind does). The replaced row is also left out of the forecast of this hour: it is this hour.
            rows = [row for row in self.power_values_db[hour].get(key, []) if not _same_clock_hour(row, now)]
            if key == "power_consumption_without_all_exclusion":
                # judged with the rows the forecast of this hour reads: the same weekday's once there are enough
                self.analysis_consumption_forecast(weekday_rows(rows, now), value)
            self.power_values_db[hour][key] = [[now, value], *rows][:keep]
        self.mark_dirty("power_values")

    def power_values_backfill(self, statistics: dict, optional_ids: list | tuple = (), mixed_flow_hours: list | tuple = ()) -> int:
        """Fill the hours missing in the consumption history from the hourly means of the long-term statistics.

        statistics: {entity_id: [(hour start epoch, mean W)]}, converted to W by the coordinator by the unit they were recorded
        in. Runs at every start and only adds days an hour of the day doesn't have yet, back to the length of the history, so
        a new installation forecasts (also by weekday) with the house's own consumption at once. An hour is only added when
        every sensor the hour end measures has a mean: the house, the ignored consumers, the battery flow, this car's charger,
        the chargers of the cars ahead on their own meter and the solar production. A charger's most never stands in (an
        estimated hour is never stored). optional_ids: the chargers of other cars that Cable Juice Planner leaves out by
        itself; one without statistics at all is left out, so it does not stop every hour.

        The battery flow is the net mean of the hour. mixed_flow_hours (hour start epochs): the hours the flow both charged
        and discharged (its min below 0, its max above). With a house sensor that includes neither the battery's charging nor
        its discharging, the house needs the whole discharging, which the net mean understates (too little consumption, too
        much solar surplus): such an hour is not filled; with the other settings the net mean gives the same house or, with
        both included, more. An hour where the house without the ignored consumers and the EV comes out below 0 is an
        impossible measurement (a setting that does not fit the sensors) and is not filled either, rather than stored as 0 W
        for weeks. The values are made like power_values() makes them (derive_power_values). Returns the number of hours
        added (and kept within the length of the history)."""
        home = self.config["home"]
        ids = home["entity_ids"]
        consumption_id = ids["power_consumption_entity_id"]
        if not consumption_id or self._snap is None:
            return 0
        flow_id = ids["powerwall_watt_flow_entity_id"] if self.is_powerwall_configured() else ""
        solar_id = self.config["solar"]["entity_ids"]["production_entity_id"]
        charger_id = self.config["charger"]["entity_ids"]["charger_power_entity_id"]

        means: dict[str, dict[datetime.datetime, float]] = {}
        for entity_id, rows in (statistics or {}).items():
            means[entity_id] = {
                datetime.datetime.fromtimestamp(timestamp, self._snap.tz).replace(tzinfo=None): float(mean)
                for timestamp, mean in rows
                if isinstance(mean, (int, float)) and not isinstance(mean, bool) and math.isfinite(mean)
            }
        ignored_ids = [e for e in unique_entity_ids(ids["ignore_consumption_from_entity_ids"]) if e not in optional_ids or means.get(e)]
        added_ids = list(home.get("added_consumption") or {})
        required = [
            consumption_id, *ignored_ids, *added_ids, *([flow_id] if flow_id else []), *([charger_id] if charger_id else []),
            *([solar_id] if solar_id else []),
        ]
        own_meter = not home.get("charger_in_house_meter", True)
        invert = home["invert_powerwall_watt_flow_entity_id"]
        net_understates = not home["power_consumption_entity_id_include_powerwall_discharging"] and not home["power_consumption_entity_id_include_powerwall_charging"]
        mixed = {datetime.datetime.fromtimestamp(timestamp, self._snap.tz).replace(tzinfo=None) for timestamp in mixed_flow_hours} if flow_id and net_understates else set()

        if not self.power_values_db:
            self.load_power_values_db(None)
        keep = int(self.config["database"]["power_values_db_data_to_save"])
        current_hour = reset_time_to_hour(self.now())
        first = start_of_day(self.now()) - datetime.timedelta(days=keep)
        added = 0
        # newest first, so a day older than the `keep` newer ones is never added and cut off again
        for hour_start in sorted(means.get(consumption_id, {}), reverse=True):
            if not first <= hour_start < current_hour or hour_start in mixed or any(hour_start not in means.get(e, {}) for e in required):
                continue
            hour_values = self.power_values_db.setdefault(hour_start.hour, {})
            stamp = hour_start.replace(minute=59)
            known = [
                row[0] for row in hour_values.get("power_consumption_without_all_exclusion") or []
                if isinstance(row, (list, tuple)) and row and isinstance(row[0], datetime.datetime)
            ]
            # a day the hour has already, or one older than the history keeps (it would be cut off again at once)
            if hour_start.date() in {moment.date() for moment in known} or sum(moment > stamp for moment in known) >= keep:
                continue
            flow = means[flow_id][hour_start] if flow_id else 0.0
            # rounded like the live values (charge_from_powerwall / discharge_from_powerwall); invert: + is charging
            charging, discharging = (max(flow, 0.0), max(-flow, 0.0)) if invert else (max(-flow, 0.0), max(flow, 0.0))
            ev = abs(round(means[charger_id][hour_start], 2)) if charger_id else 0.0
            extra = ((ev,) if own_meter else ()) + (round(sum(abs(means[e][hour_start]) for e in added_ids), 2),)
            values = derive_power_values(
                home,
                abs(round(means[consumption_id][hour_start], 2)),
                abs(round(sum(means[e][hour_start] for e in ignored_ids), 2)),
                abs(round(charging, 0)),
                abs(round(discharging, 0)),
                ev,
                abs(round(means[solar_id][hour_start], 2)) if solar_id else 0.0,
                extra,
            )
            if values["power_consumption_without_ignored_ev"] < 0.0:
                continue
            # stored like power_values_to_db() at the hour end: in the hour itself (minute 59), newest first
            for key, value in values.items():
                rows = [*(hour_values.get(key) or []), [stamp, value]]
                rows.sort(key=lambda row: row[0] if isinstance(row, (list, tuple)) and row and isinstance(row[0], datetime.datetime) else datetime.datetime.min, reverse=True)
                hour_values[key] = rows[:keep]
            added += 1
        if added:
            self.mark_dirty("power_values")
            _LOGGER.info("Consumption history: %s hours added from the long-term statistics", added)
        elif missing := [entity_id for entity_id in required if not means.get(entity_id)]:
            _LOGGER.info("Consumption history: not filled, no long-term statistics in a power unit of %s", ", ".join(missing))
        return added

    def note_charger_meter(self) -> None:
        """The verdict whether the house consumption sensor includes the charger (JobResult.charger_meter, the repair
        charger_outside_house_meter of management/health_checks.py). Only in a job, only with a house sensor and a charger power
        sensor, and only while the option says the charger is in the house consumption (otherwise there is nothing to tell)."""
        if self._out is None or not self.config["home"].get("charger_in_house_meter", True):
            return
        if not self.config["home"]["entity_ids"]["power_consumption_entity_id"] or not self.config["charger"]["entity_ids"]["charger_power_entity_id"]:
            return
        try:  # only information: it must never stop the start or the end of the hour (the economy that follows)
            verdict = charger_meter_verdict(self.power_values_db, self.now())
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not judge whether the house consumption includes the charger: %s", err)
            return
        if verdict["verdict"] is False and self.config["home"].get("added_consumption"):
            # the stored house includes the chargers of the cars ahead on their own meter: it may reach the charger without
            # including it, so it is no proof (a True still is: what was added only makes the house higher)
            verdict = {**verdict, "verdict": None}
        self._out.charger_meter = verdict

    def inverter_available(self, error="") -> bool:
        if not self.is_solar_configured():
            return False
        entity_id = self.config["home"]["entity_ids"]["power_consumption_entity_id"]
        if not self.is_entity_configured(entity_id) or self.is_entity_available(entity_id):
            return True
        _LOGGER.error("Inverter not available (%s = %s): %s", entity_id, self.get_state(entity_id), error)
        return False
