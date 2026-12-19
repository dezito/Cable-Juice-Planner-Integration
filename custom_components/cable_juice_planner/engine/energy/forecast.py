"""Weather and solar forecast."""
from __future__ import annotations

import datetime
import logging

from ...const import WEATHER_CONDITION_DICT
from ...prices.intervals import hourly_price_averages
from ...utils.consumption_history import weekday_rows
from ...utils.solcast import SOLCAST_ENDINGS
from ...utils.solar_sources import CONFIRMED_SOLAR_SOURCES, solar_days
from ...utils.helpers import (
    average,
    day_of_week_text,
    days_between,
    get_closest_key,
    in_between,
    reset_datetime,
    reset_time_to_hour,
    to_local_datetime,
)

_LOGGER = logging.getLogger(__name__)


def planner_consumption(rows: list, day: datetime.datetime, forecast_type: str, get_forecast_value) -> float:
    """The house consumption of an hour that the solar surplus takes off: the forecast of the rows of the same weekday once there are
    enough (utils/consumption_history.py), never below 0. A falling trend over few rows (4 of a weekday) can reach below 0: never more
    surplus than the sun gives. The backtest tests compare the replay with this function (tests/test_forecast_backtest.py)."""
    return max(get_forecast_value(weekday_rows(rows, day), forecast_type), 0.0)


def weather_values() -> list:
    output = []
    for condition in WEATHER_CONDITION_DICT.values():
        if condition not in output:
            output.append(condition)
    return output


def forecast_day(value, tz):
    """The day of a daily forecast time as naive local time.

    A time that is midnight in its own offset names a date (2026-10-23T00:00:00+00:00, or the local midnight with
    the local offset): that date is kept, whatever the time zone. Any other time (the local midnight in UTC, 22:00Z
    in summer in Denmark) is converted to Home Assistant's time zone first.
    """
    wall_time = to_local_datetime(value)
    if isinstance(wall_time, datetime.datetime) and wall_time.time() == datetime.time(0):
        return wall_time
    return to_local_datetime(value, tz)


def strip_forecast_suffix(entity_id: str, endings: list):
    parts = entity_id.split("_")
    if parts[-1] in endings:
        return "_".join(parts[:-1])
    if len(parts) >= 2 and parts[-2] == "day" and parts[-1].isdigit():
        return "_".join(parts[:-2])
    return None


class EnergyForecast:
    """Weather and solar forecast."""

    def solar_check(self) -> dict:
        """The attribute solar_check: what the chosen solar forecast delivers (utils/solar_sources.py). It only
        reports facts: no plan depends on it, and anything that goes wrong gives no result."""
        try:
            source = self._snap.solar_source
            tz = self._snap.tz
            now = self.now()
            return {
                "source": source,
                "confirmed": source in CONFIRMED_SOLAR_SOURCES,
                "checked": now.replace(tzinfo=tz).isoformat(timespec="minutes"),
                "days": solar_days(self._snap.solcast, now.date(), tz),
            }
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("The check of the solar forecast failed: %s %s", err, type(err))
            return {}

    def get_forecast_dict(self) -> dict:
        """weather.get_forecasts result (collected by the coordinator for the job)."""
        forecast = self._snap.forecast_dict if self._snap else None
        return forecast if forecast is not None else {"hourly": {}, "daily": {}}

    def _forecast_index(self, forecast_dict: dict) -> tuple[dict, dict]:
        """First forecast per hour (hourly) and per day (daily), like the list scans of get_forecast."""
        cache = self._job_cache.setdefault("forecast_index", {})
        key = id(forecast_dict)
        if key not in cache:
            hourly: dict = {}
            daily: dict = {}
            # the forecast times come with an offset (UTC from Home Assistant): in Home Assistant's time zone
            tz = self._snap.tz if self._snap else None
            for data in forecast_dict.get("hourly") or []:
                if data is None:
                    continue
                try:
                    hourly.setdefault(reset_time_to_hour(to_local_datetime(data["datetime"], tz)), data)
                except Exception:  # noqa: BLE001
                    break
            for data in forecast_dict.get("daily") or []:
                if data is None:
                    continue
                try:
                    daily.setdefault(forecast_day(data["datetime"], tz).replace(hour=0, minute=0, second=0, tzinfo=None), data)
                except Exception:  # noqa: BLE001
                    break
            cache[key] = (hourly, daily, forecast_dict)
        return cache[key][0], cache[key][1]

    def get_forecast(self, forecast_dict=None, date=None):
        if date is None:
            date = self.start_of_day()
        forecast = None
        try:
            hourly, daily = self._forecast_index(forecast_dict)
            if "hourly" in forecast_dict:
                forecast = hourly.get(reset_time_to_hour(date))
            if forecast is None and "daily" in forecast_dict:
                forecast = daily.get(date.replace(hour=0, minute=0, second=0, tzinfo=None))
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Cant get forecast for date %s %s", date, err)
        return forecast

    @staticmethod
    def forecast_score(data) -> float:
        try:
            if "cloud_coverage" not in data or "uv_index" not in data or "temperature" not in data:
                if "condition" in data and "datetime" in data:
                    return WEATHER_CONDITION_DICT[data["condition"]]
                raise KeyError("Missing required keys in data")
            normalized_cloud_coverage = (100 - data["cloud_coverage"]) / 100
            normalized_uv_index = min(data["uv_index"] / 11, 1)
            temperature = data["temperature"]
            normalized_temperature = temperature / 20 if temperature <= 20 else 20 / temperature
            if data["cloud_coverage"] >= 90:
                normalized_cloud_coverage *= 0.2
                normalized_uv_index *= 0.1
                normalized_temperature *= 0.5
            score = (normalized_cloud_coverage * 0.5 + normalized_uv_index * 0.3 + normalized_temperature * 0.2) * 100
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Cant calculate forecast score, using 50.0: %s\n%s", err, data)
            score = 50.0
        return score

    @staticmethod
    def db_cloud_coverage_to_score(database: dict) -> dict:
        return {hour: {100 - cloud_coverage: data for cloud_coverage, data in database[hour].items()} for hour in database}

    @staticmethod
    def transform_database(database: dict, step_size=20) -> dict:
        new_database: dict = {}
        for hour, cloud_data in database.items():
            new_database[hour] = {}
            for cloud_coverage, entries in cloud_data.items():
                score_group = (cloud_coverage // step_size) * step_size
                upper_group = score_group + step_size
                if score_group not in new_database[hour]:
                    new_database[hour][score_group] = []
                if upper_group not in new_database[hour] and upper_group <= 100:
                    new_database[hour][upper_group] = []
                sorted_entries = sorted(entries, key=lambda x: x[1])
                split_index = len(sorted_entries) // 2
                new_database[hour][score_group].extend(sorted_entries[:split_index])
                if upper_group <= 100:
                    new_database[hour][upper_group].extend(sorted_entries[split_index:])
        return new_database

    def get_solar_kwh_forecast(self) -> dict:
        """(kWh available after the house consumption, sell price) per hour from the solar forecast integration.

        The rows are Solcast's detailedHourly of its day sensors, or the hourly rows of Forecast.Solar or Helios Forecast
        in the same shape (utils/solar_forecast.py), which the coordinator puts under the configured sensor: period_start
        in the local time zone and pv_estimate in kW over the hour (the kWh of the hour). An hour without a row has no
        forecast (never 0).
        """
        forecast_entity = self.config["solar"]["entity_ids"]["forecast_entity_id"]
        if not forecast_entity:
            return {}
        forecast: dict = {}
        hour_prices = self.get_sell_prices()
        hour_averages = hourly_price_averages(hour_prices)  # an hour of 15 minute prices is not its first quarter
        solcast = self._snap.solcast if self._snap else {}
        if self.get_integration(forecast_entity) == "solcast_solar":
            base_entity_id = strip_forecast_suffix(forecast_entity, SOLCAST_ENDINGS)
            entity_ids = [f"{base_entity_id}_{ending}" for ending in SOLCAST_ENDINGS]
        else:
            # Forecast.Solar / Helios Forecast: the coordinator gives rows only for these, under the selected sensor
            entity_ids = [forecast_entity]
        for entity_id in entity_ids:
            try:
                for data in solcast.get(entity_id) or {}:
                    date = to_local_datetime(data["period_start"], self._snap.tz if self._snap else None)
                    if date not in hour_prices or date in forecast:  # the repeated hour of the autumn: the first row, like the weather
                        continue
                    watt = round(data["pv_estimate"] * 1000.0, 0)
                    # the house consumption of the hour: the same weekday's rows once there are enough (planner_consumption)
                    consumption = planner_consumption(self.power_values_db[date.hour].get("power_consumption_without_all_exclusion", [0.0]), date, self.consumption_forecast_type, self.get_forecast_value)
                    available_kwh = round(max(watt - consumption, 0.0) / 1000.0, 3)
                    # hour_prices are sell prices already (ev.py calculated the sell price of them a second time)
                    forecast[date] = (available_kwh, self.sell_value(hour_averages.get(date, hour_prices[date])))  # (a row off the hour: its own price)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error in forecast_task for %s: %s %s", entity_id, err, type(err))
        return forecast

    def local_energy_prediction(self, powerwall_charging_timestamps=False):  # noqa: C901
        """kWh solar surplus (and sell price) per day for the next 7 days.

        With powerwall_charging_timestamps=True: the hours where the home battery is
        expected to charge from solar instead.

        An hour with neither weather nor a forecast row (e.g. Forecast.Solar has no row for the sunrise hour, and none
        after its last day) adds nothing: no known sun. Nothing reads the hours by position: the planner reads them by
        time (solar_prediction_timestamps) and a day is the sum of its hours, so a missing hour moves no other hour.
        """
        config = self.config
        stop_prediction_before = 3
        days = 7
        today = self.start_of_day()
        output: dict = {"avg": 0, "today": 0}
        output_sell: dict = {"avg": 0, "today": 0}
        # the hours' sun is this run's from here, also when there is none: the planner takes it off the room for grid power,
        # so an earlier run's must not stay
        solar_prediction_timestamps_dict: dict = {}
        self.local_energy_prediction_db["solar_prediction_timestamps"] = solar_prediction_timestamps_dict

        if not self.is_solar_configured() or not self.inverter_available("Inverter not available)"):
            if powerwall_charging_timestamps:
                return []
            return output, output_sell

        try:
            sun_events = self.get_sun_events()
            sunrise = sun_events["sunrise"].hour
            sunset = sun_events["sunset"].hour
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Cant get sunrise/sunset: %s", err)
            return output, output_sell

        trip_planned = self.is_trip_planned()
        start_trip = self.get_trip_date_time() if self.get_trip_date_time() != reset_datetime() and trip_planned else None
        end_trip = self.get_trip_homecoming_date_time() if self.get_trip_homecoming_date_time() != reset_datetime() and trip_planned else None
        trip_last_charging = None
        if start_trip:
            start_trip = reset_time_to_hour(start_trip)
            end_trip = reset_time_to_hour(end_trip)
            trip_last_charging = start_trip - datetime.timedelta(hours=stop_prediction_before)

        using_grid_price = float(config["solar"]["production_price"]) == -1.0

        powerwall_charging_timestamps_dict: dict = {}

        price_lists: dict = {}  # the hourly averages of the price lists, read once and only when the history lacks an hour

        def listed_price(kind: str, read, date) -> float | None:
            if kind not in price_lists:
                price_lists[kind] = self._known_prices(read)
            return price_lists[kind].get(date)

        def sell_value_without_history(date) -> float:
            """A coming hour the price history has nothing of (a new installation) is never free (user decision): the sell
            price of the hour from the price list, else a fixed price as it is, else what a bought kWh costs then. 0.0 only
            when that is unknown too."""
            price = listed_price("sell", self.get_sell_prices, date)
            if price is not None:
                return self.sell_value(price)
            if not using_grid_price:
                return self.sell_value(0.0)
            price = listed_price("buy", self.get_grid_prices, date)
            return 0.0 if price is None else self.buy_value(price)

        def get_database_kwh(cloudiness, date) -> list:
            """[kWh, sell price, has history]; has history is False when neither the score nor its
            neighbours have measurements (the 0 kWh is then unknown, not a measured 0)."""
            hour = date.hour
            day_of_week = date.weekday()
            try:
                power_list = get_closest_key(cloudiness, self.solar_available_db[hour])
                power_one_down_list = []
                power_one_up_list = []
                if type(power_list) is list:
                    forecast_value = self.get_forecast_value(power_list) if power_list else 0.0
                    if len(power_list) <= 6 or forecast_value <= 1000.0:
                        if cloudiness >= 20:
                            power_one_down_list = get_closest_key(cloudiness - 20, self.solar_available_db[hour])
                        if cloudiness <= 80:
                            power_one_up_list = get_closest_key(cloudiness + 20, self.solar_available_db[hour])
                    power_list = [forecast_value] if power_list else []
                    power_one_down_list = [self.get_forecast_value(power_one_down_list)] if power_one_down_list else []
                    power_one_up_list = [self.get_forecast_value(power_one_up_list)] if power_one_up_list else []
                    avg_power = max(average(power_list + power_list + power_list + power_one_down_list + power_one_up_list), 0.0)
                    history = self.kwh_avg_prices_db["history_sell"][hour][day_of_week]
                    avg_sell_price = self.sell_value(self.get_price_forecast_value(history)) if history else sell_value_without_history(date)
                    return [avg_power / 1000, avg_sell_price, bool(power_list or power_one_down_list or power_one_up_list)]
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Cant get cloudiness: %s, hour: %s, day_of_week: %s. %s", cloudiness, hour, day_of_week, err)
            return [0.0, 0.0, False]

        def process_forecast(loop_datetime, is_away, current_hour_factor, cloudiness, solar_forecast_from_integration,
                             total_db, total_db_sell, total_forecast, total_forecast_sell, total_avg, total_avg_sell, powerwall_kwh_needed):
            loop_kwh = []
            loop_sell = []
            if is_away and not self.is_powerwall_configured():
                return powerwall_kwh_needed
            database_used = False
            if cloudiness is not None:
                power_cost = get_database_kwh(cloudiness, loop_datetime)
                total_db.append(round(power_cost[0], 3))
                total_db_sell.append(round(power_cost[1], 3))
                # no solar history for the hour and weather: the forecast integration alone instead of averaging with an
                # unknown 0
                if power_cost[2] or loop_datetime not in solar_forecast_from_integration:
                    database_used = True
                    power_factor = 0.5 if loop_datetime in solar_forecast_from_integration else 1.0
                    power_factor *= current_hour_factor
                    loop_kwh.append(power_cost[0] * power_factor)
                    loop_sell.append(power_cost[1] * power_factor)
            if loop_datetime in solar_forecast_from_integration:
                power_factor = 1.5 if database_used else 1.0
                power_factor *= current_hour_factor
                loop_kwh.append(solar_forecast_from_integration[loop_datetime][0] * power_factor)
                loop_sell.append(solar_forecast_from_integration[loop_datetime][1] * power_factor)
                total_forecast.append(round(solar_forecast_from_integration[loop_datetime][0], 3))
                total_forecast_sell.append(round(solar_forecast_from_integration[loop_datetime][1], 3))
            if loop_kwh:
                loop_kwh = round(average(loop_kwh), 3)
                loop_sell = round(average(loop_sell), 3)
                if loop_kwh > 0.0:
                    if powerwall_kwh_needed > 0.0:
                        now_hour = self.current_hour()
                        diff = powerwall_kwh_needed - loop_kwh
                        charging_kwh = loop_kwh if diff >= 0.0 else powerwall_kwh_needed
                        powerwall_kwh_needed -= charging_kwh
                        if in_between(loop_datetime, now_hour, now_hour + datetime.timedelta(hours=25)):
                            powerwall_charging_timestamps_dict[loop_datetime] = round(charging_kwh, 3)
                        if diff < 0.0:
                            loop_kwh = loop_kwh - abs(diff)
                    loop_kwh = round(loop_kwh, 3)
                    if powerwall_kwh_needed <= 0.0:
                        # (not the hours the car counts as away: they are not in the day's sun either)
                        if is_away:
                            pass
                        elif loop_datetime not in solar_prediction_timestamps_dict:
                            solar_prediction_timestamps_dict[loop_datetime] = loop_kwh
                        else:
                            solar_prediction_timestamps_dict[loop_datetime] += loop_kwh
                        total_avg.append(loop_kwh)
                        total_avg_sell.append(loop_sell)
            return powerwall_kwh_needed

        def day_prediction_task(day, forecast_dict, solar_forecast_from_integration):
            date = today + datetime.timedelta(days=day)
            output[date] = 0.0
            output_sell[date] = 0.0
            day_name = day_of_week_text(self.time_plus_days(day))
            total_database, total_database_sell, total_forecast, total_forecast_sell, total, total_sell = [], [], [], [], [], []
            total_away_database, total_away_database_sell, total_away_forecast, total_away_forecast_sell, total_away, total_away_sell = [], [], [], [], [], []
            powerwall_kwh_needed = 0.0
            expensive_hours = [hour.hour for hour in self.get_expensive_hours(day=day)]
            current_hour = self.now().hour
            from_hour = sunrise if day > 0 else max(sunrise, current_hour)
            to_hour = sunset
            work_last_charging = None
            end_work = None
            try:
                if self.workplan_charging_enabled() and self.switch_state(f"workday_{day_name}") == "on":
                    departure_time, homecoming_time = self.effective_workday_times(day_name, date.date() if isinstance(date, datetime.datetime) else date)
                    work_last_charging = date.replace(hour=departure_time.hour) - datetime.timedelta(hours=stop_prediction_before)
                    end_work = date.replace(hour=homecoming_time.hour)
                    if day == 0 and in_between(self.now(), work_last_charging, end_work) and self.ready_to_charge():
                        work_last_charging = None
                        end_work = None
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Cant get workday_homecoming_%s datetime, using from sunrise: %s", day_name, err)

            if forecast_dict:
                if from_hour <= to_hour:
                    if self.is_powerwall_configured():
                        powerwall_battery_level = self.get_powerwall_battery_level() if day == 0 else 0.0
                        powerwall_reserved_battery_level = self.get_ev_charge_after_powerwall_battery_level()
                        powerwall_percentage_needed = max(powerwall_reserved_battery_level - powerwall_battery_level, 0.0)
                        powerwall_kwh_needed = powerwall_percentage_needed * config["solar"]["powerwall_battery_size"] / 100
                    home_hours = []
                    for hour in range(from_hour, to_hour + 1):
                        loop_datetime = date.replace(hour=hour)
                        if config["solar"]["enable_selling_during_expensive_hours"] and hour in expensive_hours and using_grid_price:
                            continue
                        forecast = self.get_forecast(forecast_dict, loop_datetime)
                        cloudiness = self.forecast_score(forecast) if forecast is not None else None
                        current_hour_factor = abs((self.now().minute / 60.0) - 1) if day == 0 and hour == current_hour else 1.0
                        is_away = (work_last_charging and in_between(loop_datetime, work_last_charging, end_work)) or (
                            trip_last_charging and in_between(loop_datetime, trip_last_charging, end_trip)
                        ) or self.away_on_remembered_trip(loop_datetime)
                        if is_away:
                            powerwall_kwh_needed = process_forecast(
                                loop_datetime, is_away, current_hour_factor, cloudiness, solar_forecast_from_integration,
                                total_away_database, total_away_database_sell, total_away_forecast, total_away_forecast_sell,
                                total_away, total_away_sell, powerwall_kwh_needed,
                            )
                        else:
                            home_hours.append(hour)
                    for hour in home_hours:
                        loop_datetime = date.replace(hour=hour)
                        forecast = self.get_forecast(forecast_dict, loop_datetime)
                        cloudiness = self.forecast_score(forecast) if forecast is not None else None
                        current_hour_factor = abs((self.now().minute / 60.0) - 1) if day == 0 and hour == current_hour else 1.0
                        powerwall_kwh_needed = process_forecast(
                            loop_datetime, False, current_hour_factor, cloudiness, solar_forecast_from_integration,
                            total_database, total_database_sell, total_forecast, total_forecast_sell,
                            total, total_sell, powerwall_kwh_needed,
                        )
                total = round(sum(total), 3)
                total_sell = round(average(total_sell), 3)
                total_away = round(sum(total_away), 3)
                total_away_sell = round(average(total_away_sell), 3)
                if not powerwall_charging_timestamps:
                    day_db = self.local_energy_prediction_db["solar_prediction"].setdefault(day, {})
                    day_db["home"] = {
                        "total_database": total_database,
                        "total_database_sell": total_database_sell,
                        "total_forecast": total_forecast,
                        "total_forecast_sell": total_forecast_sell,
                        "total": total,
                        "total_sell": total_sell,
                    }
                    day_db["away"] = {
                        "total_database": total_away_database,
                        "total_database_sell": total_away_database_sell,
                        "total_forecast": total_away_forecast,
                        "total_forecast_sell": total_away_forecast_sell,
                        "total": total_away,
                        "total_sell": total_away_sell,
                    }
                if day == 0:
                    output["today"] = total
                    output_sell["today"] = total_sell
            else:
                if day == 0:
                    output["today"] = sum(total)
                    output_sell["today"] = average(total_sell)
                total = None
                total_sell = None
            output[date] = total
            output_sell[date] = total_sell

        forecast_dict = self.get_forecast_dict()
        solar_forecast_from_integration = self._job_cache.get("solar_kwh_forecast")
        if solar_forecast_from_integration is None:
            solar_forecast_from_integration = self._job_cache["solar_kwh_forecast"] = self.get_solar_kwh_forecast()
        for day in range(days + 1):
            # the PyScript version ran the days as tasks; an exception only ended that day
            try:
                day_prediction_task(day, forecast_dict, solar_forecast_from_integration)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error in day_prediction_task for day %s: %s %s", day, err, type(err))

        if powerwall_charging_timestamps:
            if self.get_powerwall_battery_level() < self.get_ev_charge_after_powerwall_battery_level() - 1.0:
                charging_planned_today = any(days_between(timestamp, today) == 0 for timestamp in powerwall_charging_timestamps_dict)
                if not charging_planned_today:
                    powerwall_charging_timestamps_dict[self.current_hour()] = self.percentage_to_kwh(
                        self.get_ev_charge_after_powerwall_battery_level() - self.get_powerwall_battery_level()
                    )
            self.local_energy_prediction_db["powerwall_charging_timestamps"] = powerwall_charging_timestamps_dict
            return powerwall_charging_timestamps_dict.keys()

        avg = [output[key] for key in output if key not in ("avg", "today") and output[key] is not None]
        output["avg"] = average(avg)
        avg_sell = [
            output_sell[key] for key in output_sell
            if key not in ("avg", "today") and output_sell[key] is not None and output[key] != 0.0
        ]
        output_sell["avg"] = average(avg_sell)
        for date in output:
            if output[date] is None:
                output[date] = output["avg"]
        for date in output_sell:
            if output_sell[date] is None:
                output_sell[date] = output_sell["avg"]
        return output, output_sell
