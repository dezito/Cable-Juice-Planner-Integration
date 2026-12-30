"""Battery levels, range, distance and charging loss."""
from __future__ import annotations

import datetime
import logging
import math

from ..const import CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS, CHARGER_PLUGGED_UNKNOWN_STATUS, CHARGER_READY_STATUS, ENTITY_UNAVAILABLE_STATES, EV_UNPLUGGED_STATES
from ..utils.helpers import float_or_none, round_up
from . import temperature_efficiency
from .analysis.helpers import ANALYSIS_DRIVES

_LOGGER = logging.getLogger(__name__)

# How long ago the car's battery level sensor may have stopped giving numbers for its last number to still be used
BATTERY_LEVEL_MAX_AGE = datetime.timedelta(hours=6)


class Battery:
    """Battery levels, range, distance and charging loss."""

    def get_min_daily_battery_level(self) -> float:
        return self._number_or_config("min_daily_battery_level", ("ev_car", "min_daily_battery_level"), "daily battery level")

    def get_min_trip_battery_level(self) -> float:
        return self._number_or_config("min_trip_battery_level", ("ev_car", "min_trip_battery_level"), "min trip battery level")

    def get_min_charge_limit_battery_level(self) -> float:
        return self._number_or_config("min_charge_limit_battery_level", ("ev_car", "min_charge_limit_battery_level"), "min charge limit battery level")

    def get_max_recommended_charge_limit_battery_level(self) -> float:
        return self._number_or_config(
            "max_recommended_charge_limit_battery_level", ("ev_car", "max_recommended_charge_limit_battery_level"), "max recommended charge limit battery level"
        )

    def get_very_cheap_grid_charging_max_battery_level(self) -> float:
        return self._number_or_config(
            "very_cheap_grid_charging_max_battery_level", ("ev_car", "very_cheap_grid_charging_max_battery_level"), "very cheap grid charging max battery level"
        )

    def get_ultra_cheap_grid_charging_max_battery_level(self) -> float:
        return self._number_or_config(
            "ultra_cheap_grid_charging_max_battery_level", ("ev_car", "ultra_cheap_grid_charging_max_battery_level"), "ultra cheap grid charging max battery level"
        )

    def get_powerwall_discharge_above_needed(self):
        if not self.is_powerwall_configured():
            return False
        return self.switch_state("powerwall_discharge_above_needed", error_state="off") == "on"

    def get_powerwall_battery_level(self) -> float:
        """The home battery level; 100 % without a home battery or a level sensor (nothing depends on it then).

        When the sensor gives no number (unavailable, unknown, missing, text, "nan", "inf") the last number it gave
        counts, like for the car: a day back when unavailable, unknown or missing, 6 hours back for a broken value.
        Without one, the switch powerwall_discharge_above_needed decides (user decision): on 100 %, off 0 %.
        """
        if not self.is_powerwall_configured():
            return 100.0
        entity_id = self.config["home"]["entity_ids"]["powerwall_battery_level_entity_id"]
        if not entity_id:
            return 100.0
        level = self.measured_powerwall_battery_level()
        if level is not None:
            return level
        fallback = 100.0 if self.get_powerwall_discharge_above_needed() else 0.0
        if not self._job_cache.get("powerwall_battery_level_warned"):  # asked several times per job: warn once
            self._job_cache["powerwall_battery_level_warned"] = True
            _LOGGER.warning("No home battery level from %s, using %.0f%% (powerwall_discharge_above_needed)", entity_id, fallback)
        return fallback

    def measured_powerwall_battery_level(self) -> float | None:
        """The level the home battery's sensor gives (or last gave), None when there is none: never a fallback value."""
        entity_id = self.config["home"]["entity_ids"]["powerwall_battery_level_entity_id"]
        if not entity_id:
            return None
        try:
            level = self.get_state(entity_id, try_history=False, float_type=True, error_state=None)
            if isinstance(level, float) and math.isfinite(level):
                return level
            state = self.get_state(entity_id, try_history=False, error_state=None)
            max_age = datetime.timedelta(days=1) if state is None or state in ENTITY_UNAVAILABLE_STATES else BATTERY_LEVEL_MAX_AGE
            level = self.history.get_last_value(entity_id, float_type=True, error_state=None, max_age=max_age, warn=False)
            if isinstance(level, float) and math.isfinite(level):
                return level
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Can't read the home battery level from %s: %s", entity_id, err)
        return None

    def get_ev_charge_after_powerwall_battery_level(self) -> float:
        if not self.is_powerwall_configured():
            return 100.0
        value = self.number_state("ev_charge_after_powerwall_battery_level")
        if value is None:
            try:
                return float(self.config["solar"]["ev_charge_after_powerwall_battery_level"])
            except Exception:  # noqa: BLE001
                return 100.0
        return float(value)

    def get_completed_battery_level(self) -> float:
        try:
            if not self.is_ev_configured():
                return float(self.number_state("completed_battery_level"))
            return 100.0
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Using default charge completed battery level 100.0: %s", err)
            return 100.0

    def get_estimated_total_range(self) -> float:
        estimated_total_range = 0.0
        try:
            if self.is_ev_configured():
                calc = self.get_forecast_value(self.km_kwh_efficiency_db, self.drive_forecast_type)
                if calc == 0.0:
                    raise ValueError(f"calc is invalid: {calc}")
                estimated_total_range = self.km_kwh_to_km_percentage(calc) * 100.0
            else:
                try:
                    estimated_total_range = float(self.number_state("estimated_total_range"))
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error("estimated_total_range is not set to a total range: %s", err)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Using default estimated total range 0.0: %s", err)
        return estimated_total_range

    def charging_loss_factor(self, kw: float | None = None) -> float:
        """kWh from the charger = kWh in the car * (1 + this).

        The configured charging loss, or with use_measured_charging_loss the measured one
        (engine/loss.py) once there are measurements: at kw when given and the model knows
        more than one power, else at the max charging power. Calculated once per job and kw.
        """
        if self._snap is not None and self.switch_state("use_measured_charging_loss", error_state="off") == "on":
            cache = self._job_cache.setdefault("charging_loss_factor", {})
            key = None if kw is None else round(kw, 2)
            if key not in cache:
                cache[key] = self.measured_charging_loss_factor(kw)
            if cache[key] is not None:
                return cache[key]
        return abs(self.config["charger"]["charging_loss"])

    def kwh_to_percentage(self, kwh, include_charging_loss=False, kw: float | None = None):
        effective_kwh = kwh
        if include_charging_loss:
            effective_kwh = kwh / (1 + self.charging_loss_factor(kw))
        return effective_kwh / self.config["ev_car"]["battery_size"] * 100

    def percentage_to_kwh(self, percentage, include_charging_loss=False, kw: float | None = None):
        kwh = percentage * self.config["ev_car"]["battery_size"] / 100
        if include_charging_loss:
            kwh = kwh * (1 + self.charging_loss_factor(kw))
        return kwh

    def solar_charging_kw(self) -> float:
        """A typical solar charging power: the middle of the 1 phase solar charging range, and with no 1 phase solar charging
        (max 0 A) the car's lowest solar step, where it really charges (not a 1 phase power it never uses)."""
        solar = self.config["solar"]
        if float(solar["charging_single_phase_max_amp"]) <= 0.0:
            return self.solar_min_watt() / 1000
        amps = (float(solar["charging_single_phase_min_amp"]) + float(solar["charging_single_phase_max_amp"])) / 2
        return amps * float(self.config["charger"]["power_voltage"]) / 1000

    def km_kwh_to_km_percentage(self, kwh):
        return self.percentage_to_kwh(kwh, include_charging_loss=False)

    def km_percentage_to_km_kwh(self, percentage):
        return self.kwh_to_percentage(percentage, include_charging_loss=False)

    def distance_per_percentage(self) -> float:
        output = 3.0
        if not self.is_ev_configured():
            try:
                calc = round(self.get_estimated_total_range() / 100, 2)
                if calc <= 0.0:
                    # number.<prefix>_estimated_total_range is 0 until the user enters the car's range
                    raise ValueError(f"estimated_total_range is not set: {calc * 100}")
                output = calc
            except Exception as err:  # noqa: BLE001
                if not self._job_cache.get("distance_per_percentage_warned"):
                    self._job_cache["distance_per_percentage_warned"] = True
                    _LOGGER.warning("Using default value 3.0: %s", err)
        else:
            try:
                if self.km_kwh_efficiency_db == {}:
                    raise ValueError("No data yet")
                calc = self.get_forecast_value(self.km_kwh_efficiency_db, self.drive_forecast_type)
                if calc == 0.0:
                    raise ValueError(f"calc is invalid: {calc}")
                output = self.km_kwh_to_km_percentage(calc)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Using default value 3.0: %s", err)
        return output

    def calc_distance_to_battery_level(self, distance):
        return distance / self.distance_per_percentage()

    def calc_battery_level_to_distance(self, battery_level):
        return battery_level * self.distance_per_percentage()

    # --- the plan's driving at the forecast temperature (engine/temperature_efficiency.py) -------------------------
    # Only the planner reads these (tests/test_temperature_efficiency.py lists the callers): the measurements, the range
    # and the drive efficiency keep the learned km/kWh.

    def temperature_efficiency_enabled(self) -> bool:
        return bool(self.is_ev_configured() and self.switch_state("temperature_efficiency", error_state="off") == "on")

    def _temperature_efficiency_model(self) -> dict:
        """The line, the temperature of each learned drive and the forecast, once per job."""
        cache = self._job_cache
        if "temperature_efficiency_model" not in cache:
            tz = self._snap.tz
            analysis = getattr(self, "analysis_db", None) or {}
            # the newest drives, like the line shown under Analysis (the What-if keeps more)
            points = temperature_efficiency.drive_points((analysis.get("drives") or [])[-ANALYSIS_DRIVES:], self.config["ev_car"]["battery_size"])
            curve, reason = temperature_efficiency.fit_curve(points)
            hourly, daily = temperature_efficiency.forecast_temperatures(self.get_forecast_dict(), tz)
            cache["temperature_efficiency_model"] = {
                "curve": curve,
                "reason": reason,
                "temps": temperature_efficiency.entry_temperatures(self.km_kwh_efficiency_db, points, tz) if curve else [],
                "hourly": hourly,
                "daily": daily,
                "drives": len(points),
            }
        return cache["temperature_efficiency_model"]

    def temperature_km_kwh(self, start, end=None) -> float | None:
        """The km/kWh for driving from start to end at its forecast temperature, never above the learned one; None keeps the
        learned one (switch off, too little data, no forecast). Every drive the plan asked for is kept for the dashboard."""
        if not self.temperature_efficiency_enabled() or not isinstance(start, datetime.datetime):
            return None
        if isinstance(end, datetime.datetime):
            while end <= start:  # a night shift: home the next morning
                end += datetime.timedelta(days=1)
        uses = self._job_cache.setdefault("temperature_km_kwh", {})
        key = (start, end)
        if key not in uses:
            try:
                uses[key] = self._temperature_km_kwh_use(start, end)
            except Exception as err:  # noqa: BLE001
                # never let the adjustment break the plan: the learned km/kWh is the plan without the switch
                if not self._job_cache.get("temperature_km_kwh_warned"):
                    self._job_cache["temperature_km_kwh_warned"] = True
                    _LOGGER.warning("Adjust driving efficiency to temperature failed, using the learned km/kWh: %s", err)
                uses[key] = {"start": start, "end": end, "temp": None, "learned": None, "km_per_kwh": None, "reason": temperature_efficiency.REASON_FAILED}
        return uses[key]["km_per_kwh"]

    def _temperature_km_kwh_use(self, start, end) -> dict:
        model = self._temperature_efficiency_model()
        learned = float(self.get_forecast_value(self.km_kwh_efficiency_db, self.drive_forecast_type) or 0.0)
        use = {"start": start, "end": end, "temp": None, "learned": round(learned, 2) if learned > 0 else None, "km_per_kwh": None, "reason": model["reason"]}
        if learned <= 0:
            use["reason"] = temperature_efficiency.REASON_NO_LEARNED
        elif model["curve"] is not None:
            temp = temperature_efficiency.window_temperature(model["hourly"], model["daily"], start, end)
            moved = temperature_efficiency.moved_entries(self.km_kwh_efficiency_db, model["temps"], model["curve"], temp) if temp is not None else None
            if temp is None:
                use["reason"] = temperature_efficiency.REASON_NO_FORECAST
            elif moved is None:
                use["reason"] = temperature_efficiency.REASON_TOO_FEW_MATCHED
            else:
                adjusted = float(self.get_forecast_value(moved, self.drive_forecast_type) or 0.0)
                adjusted = max(min(adjusted, learned), learned * temperature_efficiency.MIN_FACTOR)
                use.update(temp=round(temp, 1), km_per_kwh=round(adjusted, 2), reason=None)
        return use

    def distance_per_percentage_for(self, start, end=None) -> float:
        """distance_per_percentage for driving from start to end: with Adjust km/kWh to the temperature on, at the forecast
        temperature of the drive and never more than the learned one."""
        base = self.distance_per_percentage()
        km_kwh = self.temperature_km_kwh(start, end)
        if km_kwh is None:
            return base
        return min(base, self.km_kwh_to_km_percentage(km_kwh))

    def calc_distance_to_battery_level_for(self, distance, start, end=None):
        return distance / self.distance_per_percentage_for(start, end)

    def calc_battery_level_to_distance_for(self, battery_level, start, end=None):
        return battery_level * self.distance_per_percentage_for(start, end)

    def publish_temperature_efficiency(self, now) -> None:
        """What the plan used, as the attribute temperature_adjustment of km_per_kwh (the dashboard's Driving and temperature)."""
        if not self.is_ev_configured():
            return
        enabled = self.temperature_efficiency_enabled()
        data = {"enabled": enabled, "reason": None, "drives": None, "per_degree": None, "drives_used": []}
        if enabled:
            try:
                model = self._temperature_efficiency_model()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Adjust driving efficiency to temperature failed, using the learned km/kWh: %s", err)
                model = {"curve": None, "reason": temperature_efficiency.REASON_FAILED, "drives": None}
            curve = model["curve"]
            data.update(reason=model["reason"], drives=model["drives"], per_degree=round(curve["b"], 3) if curve else None)
            uses = sorted(self._job_cache.get("temperature_km_kwh", {}).values(), key=lambda use: use["start"])
            data["drives_used"] = [
                {
                    "start": use["start"].isoformat(),
                    "end": use["end"].isoformat() if isinstance(use["end"], datetime.datetime) else None,
                    "temp": use["temp"],
                    "learned": use["learned"],
                    "km_per_kwh": use["km_per_kwh"],
                    "reason": use["reason"],
                }
                for use in uses
                if (use["end"] if isinstance(use["end"], datetime.datetime) else use["start"]) >= now
            ]
        self.set_attr("km_per_kwh", "temperature_adjustment", data)

    def battery_level(self, real: bool = False, unknown: float | None = 0.0) -> float | None:
        """The car's battery level (the virtual one without a car integration).

        With simulate_battery_level_while_charging the planning and charger control get the
        simulated level; measurements and history (drive efficiency, charging loss, public
        charging, departures, full charge) ask for the car's own level with real=True.
        `unknown` is what comes back when there is no level at all: 0 % for planning (plans more
        charging, never less), None for measurements that must not mistake it for a real 0 %.
        """
        try:
            if not self.is_ev_configured():
                return float(self.number_state("battery_level", error_state=0.0))
            entity_id = self.config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"]
            self.is_entity_available(entity_id)  # warns/notifies when the car integration is offline
            level = self.get_state(entity_id, try_history=False, float_type=True, error_state=None)
            if not isinstance(level, float) or not math.isfinite(level):
                # unavailable, unknown, text, "nan" or "inf": the last number the sensor gave (also one that
                # never changed since), else 0 % (plans more charging, never less). A car that is unavailable
                # or unknown (e.g. asleep) keeps the window of a day; text, "nan" and "inf" are a broken value
                # and only count 6 hours back for planning. Measurements (real=True) always look a day back.
                state = self.get_state(entity_id, try_history=False, error_state=None)
                unavailable = state is None or state in ENTITY_UNAVAILABLE_STATES
                max_age = datetime.timedelta(days=1) if real or unavailable else BATTERY_LEVEL_MAX_AGE
                level = self.history.get_last_value(entity_id, float_type=True, error_state=None, max_age=max_age, warn=False)
                if not isinstance(level, float) or not math.isfinite(level):
                    # asked ~40 times per job: warn once
                    if not self._job_cache.get("battery_level_warned"):
                        self._job_cache["battery_level_warned"] = True
                        _LOGGER.warning("No battery level from %s the last %s, using 0%%", entity_id, max_age)
                    return unknown
        except Exception as err:  # noqa: BLE001
            _LOGGER.error(err)
            return unknown
        return level if real else self.simulated_battery_level(level)

    def simulated_battery_level(self, real_level: float) -> float:
        """real_level plus what the charger's kWh meter counted since the car reported it.

        For car integrations that update the battery level only every 30-60 minutes while
        charging. Every new value from the car (or a new time in its last update sensor)
        moves the anchor (level, meter), so the simulation is corrected and rises from
        there. It stays 1 % under the charging limit, the car's own level confirms the end.
        A level entered on number.<prefix>_battery_level replaces it until the car reports again.
        Kept in memory only: after a restart it starts from the car's level.
        """
        if not self.battery_simulation_enabled or real_level <= 0.0 or self.charger_guest():
            return real_level
        if "simulated_battery_level" not in self._job_cache:
            try:
                level = self._simulate_battery_level(real_level)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Battery level simulation failed, using the car's %s%%: %s", real_level, err)
                self.battery_simulation = {}
                level = real_level
            self._job_cache["simulated_battery_level"] = level
        return self._job_cache["simulated_battery_level"]

    def _simulate_battery_level(self, real_level: float) -> float:
        meter = self.charger_meter_kwh()
        if meter is None:
            sim = self.battery_simulation
            if self._meter_change_failed and sim:
                # not read in this job only (charger_meter.py): the level so far stays, unless the car reported another one
                return sim["level"] if sim["real"] == real_level else real_level
            self.battery_simulation = {}
            return real_level
        update_id = self.config["ev_car"]["entity_ids"]["last_update_entity_id"]
        reported = str(self.get_state(update_id, try_history=False, error_state="")) if self.is_entity_configured(update_id) else ""
        if reported in ENTITY_UNAVAILABLE_STATES:
            reported = ""
        sim = self.battery_simulation
        if not sim or real_level != sim["real"] or (reported and reported != sim["reported"]):
            # the car reported: start again from its level
            # base/meter: where the counting starts, counted: kWh counted before it since the car reported,
            # manual: entered by the user, published: the value last written to the number entity
            self.battery_simulation = {
                "real": real_level, "reported": reported, "meter": meter, "base": real_level, "level": real_level,
                "counted": 0.0, "kwh": 0.0, "seen": self.now(), "manual": False, "published": None,
            }
            return real_level
        entered = float_or_none(self.setting("battery_level"))
        if entered is not None and sim["published"] is not None and abs(entered - sim["published"]) >= 0.05:
            # entered on the number entity (e.g. the car's level is 30 minutes behind at plug-in):
            # rise from there until the car reports again
            entered = min(max(entered, 0.0), 100.0)
            sim.update(base=entered, level=entered, meter=meter, counted=sim["kwh"], manual=True, published=entered)
            return entered
        if meter < sim["meter"] or not self._battery_simulation_connected():
            # meter reset, or the meter counts without this car: keep the level, count from here
            sim["base"], sim["meter"], sim["counted"] = sim["level"], meter, sim["kwh"]
            return sim["level"]
        sim["kwh"] = sim["counted"] + meter - sim["meter"]
        added = self.kwh_to_percentage(meter - sim["meter"], include_charging_loss=True)
        # an entered level may be under the car's (it can be behind), and above the ceiling
        floor = 0.0 if sim["manual"] else real_level
        sim["level"] = round(max(floor, min(sim["base"] + added, max(self._battery_simulation_ceiling(), sim["base"]))), 1)
        return sim["level"]

    def _battery_simulation_connected(self) -> bool:
        """The charger's kWh meter counts for this car: the charger is connected and the car's cable (if known) too."""
        charger_status = self.get_state(self.config["charger"]["entity_ids"]["status_entity_id"], try_history=False, error_state="unavailable")
        if charger_status not in CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS:
            return False
        cable_id = self.config["ev_car"]["entity_ids"]["charge_cable_entity_id"]
        if self.is_entity_configured(cable_id):
            return self.get_state(cable_id, try_history=False, error_state="unknown") not in EV_UNPLUGGED_STATES
        return True

    def _battery_simulation_ceiling(self) -> float:
        """1 % under the car's charging limit (else the one CJP publishes, else 100 %)."""
        limit = None
        limit_id = self.config["ev_car"]["entity_ids"]["charging_limit_entity_id"]
        if self.is_entity_configured(limit_id):
            limit = self.get_state(limit_id, try_history=False, float_type=True, error_state=None)
        if limit is None:
            limit = self.own_state("charging_limit", float_type=True, error_state=None)
        return max(min(float(limit) if limit else 100.0, 100.0) - 1.0, 0.0)

    def publish_simulated_battery_level(self) -> None:
        """number.<prefix>_battery_level with a car integration: the simulated level the plan uses
        (the user can enter one), the car's own in the attributes."""
        if not self.battery_simulation_enabled:
            return
        key = "battery_level"
        real = self.battery_level(real=True)
        level = self.battery_level()
        sim = self.battery_simulation
        if sim:
            sim["published"] = level
        self.set_setting(key, level if real > 0.0 else None)
        self.set_attr(key, "real_battery_level", real if real > 0.0 else None)
        self.set_attr(key, "simulating", level != real)
        self.set_attr(key, "entered", bool(sim.get("manual")))
        self.set_attr(key, "added_percentage", round(level - real, 1))
        self.set_attr(key, "kwh_since_car_update", round(sim["kwh"], 2) if sim else 0.0)
        self.set_attr(key, "car_update_seen", sim["seen"].isoformat() if sim else None)

    def battery_range(self) -> float:
        distance = 0.0
        if not self.is_ev_configured():
            distance = self.distance_per_percentage() * self.battery_level()
        else:
            entity_id = self.config["ev_car"]["entity_ids"]["estimated_battery_range_entity_id"]
            try:
                if not self.is_entity_available(entity_id):
                    return distance
                distance = float(self.get_state(entity_id, float_type=True, error_state=0.0))
            except Exception as err:  # noqa: BLE001
                _LOGGER.error(err)
        return distance

    def range_to_battery_level(self, extraRange=None, batteryBuffer=None, date=None, drive=None, most=100.0):  # noqa: N803 - names from ev.py
        """drive: (start, end) of the planned drive, so the km/kWh at its forecast temperature counts (the planner's trip);
        without it the learned km/kWh. most: None gives the need as it is, also above what the battery holds."""
        min_range_in_battery_level = self.get_min_charge_limit_battery_level()
        extraRange = extraRange if extraRange is not None else self.get_entity_daily_distance(day_text=None, date=date)
        batteryBuffer = batteryBuffer if batteryBuffer is not None else self.get_min_daily_battery_level()
        try:
            if not isinstance(extraRange, (int, float)):
                raise ValueError(f"extraRange should be a number, but got: {extraRange}")
            if drive is not None:
                level = self.calc_distance_to_battery_level_for(extraRange, *drive)
            else:
                level = self.calc_distance_to_battery_level(extraRange)
            min_range_in_battery_level = round_up(level) + batteryBuffer
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error calculating battery level - extraRange: %s, batteryBuffer: %s: %s", extraRange, batteryBuffer, err)
        return min_range_in_battery_level if most is None else min(min_range_in_battery_level, most)

    def kwh_needed_for_charging(self, targetLevel=None, battery=None):  # noqa: N803
        targetLevel = targetLevel if targetLevel is not None else self.get_min_daily_battery_level()
        battery = battery if battery is not None else self.battery_level()
        return max(round(self.percentage_to_kwh(targetLevel - battery, include_charging_loss=True), 2), 0.0)

    def verify_charge_limit(self, limit):
        entity_id = self.config["ev_car"]["entity_ids"]["charging_limit_entity_id"]
        if not self.is_entity_configured(entity_id):
            return limit
        try:
            if self.get_integration(entity_id) in ("kia_uvo", "cupra_we_connect"):
                limit = float(round_up(limit / 10) * 10)
            limit = min(max(limit, self.get_min_charge_limit_battery_level()), 100.0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error verifying charge limit: %s", err)
            limit = self.get_max_recommended_charge_limit_battery_level()
        return limit
