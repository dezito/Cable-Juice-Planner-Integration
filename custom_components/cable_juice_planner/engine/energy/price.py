"""Energy prices and the price database."""
from __future__ import annotations

import datetime
import logging
import math
from copy import deepcopy

from ...const import price_decimals
from ...utils.helpers import average, in_between, reset_time_to_hour, ultra_cheap_limit
from ...prices.intervals import hourly_price_averages, price_intervals
from ..pricing import buy_refund

_LOGGER = logging.getLogger(__name__)


class EnergyPrice:
    """Energy prices and the price database."""

    def get_current_hour_price(self) -> float | None:
        """The buy price of the current hour, or None when no price is known: never 0, which is a real price (free, or
        negative). A charge in such an hour is kept with its kWh but without a price (kWh_unpriced)."""
        value = self.own_state("kwh_cost_price", float_type=True, error_state=None)
        if value is None:
            _LOGGER.warning("Cant get current hour price, no price is known for it")
            return None
        return value

    def get_powerwall_kwh_price(self, kwh=None) -> float:
        """What a kWh in the home battery cost: grid at the buy price less the refund, solar at what it could have been sold
        for, from the charging of the last 24 hours that makes up kwh (the whole battery without it). An hour with a price
        missing is not part of the average (never as 0). Without a priced charge it is _cheapest_hours_price().
        """
        if not self.is_powerwall_configured():
            return 0.0

        def is_valid(data: dict, keys: list) -> bool:
            return all(key in data and isinstance(data[key], list) and len(data[key]) > 0 for key in keys)

        if kwh is None:
            kwh = self.config["solar"]["powerwall_battery_size"]
        if kwh <= 0.0:
            return self.get_solar_sell_price()

        def get_data_timestamp(data, timestamp):
            for item in data:
                if reset_time_to_hour(item[0]) == timestamp:
                    return item[1]
            return 0.0

        current_hour = reset_time_to_hour(self.now())
        prices = self._known_prices(self.get_grid_prices)
        sell_prices = None  # read when the first hour with sun needs them
        content_kwh = 0.0  # all that was charged, priced or not: how far back the energy in the battery goes
        powerwall_kwh = []
        powerwall_total_cost = []
        kwh_price_list = []
        try:
            for hour in range(1, 24):
                if content_kwh >= kwh:
                    break
                loop_timestamp = current_hour - datetime.timedelta(hours=hour)
                data = self.power_values_db.setdefault(loop_timestamp.hour, {})
                if not is_valid(data, ["power_consumption_without_all_exclusion", "powerwall_charging_consumption", "powerwall_discharging_consumption", "solar_production"]):
                    continue
                charging = get_data_timestamp(data["powerwall_charging_consumption"], loop_timestamp) / 1000.0
                if charging <= 0.0:
                    continue
                content_kwh += round(charging, 3)
                consumption = get_data_timestamp(data["power_consumption_without_all_exclusion"], loop_timestamp) / 1000.0
                solar_production = get_data_timestamp(data["solar_production"], loop_timestamp) / 1000.0
                solar_share = min(max(solar_production - consumption, 0.0), charging) / charging
                grid_share = 1.0 - solar_share

                kwh_price = 0.0
                if grid_share > 1e-9:
                    bought_at = self._buy_price_of_hour(prices, loop_timestamp)
                    if bought_at is None:
                        continue
                    kwh_price += bought_at * grid_share
                if solar_share > 1e-9:
                    if sell_prices is None:
                        sell_prices = self._known_prices(self.get_sell_prices)
                    sell_price = sell_prices.get(loop_timestamp)
                    if sell_price is None:
                        sell_price = self._history_price("history_sell", loop_timestamp)
                        if sell_price is None:
                            continue
                    kwh_price += self.sell_value(sell_price) * solar_share
                kwh_price_list.append(round(kwh_price, 3))
                powerwall_kwh.append(round(charging, 3))
                powerwall_total_cost.append(round(charging * kwh_price, 3))
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error getting powerwall kWh price: %s %s", err, type(err))
            return self.get_solar_sell_price()

        total_kwh = sum(powerwall_kwh)
        total_cost = sum(powerwall_total_cost)
        if powerwall_kwh:
            self.local_energy_prices["powerwall_kwh_price"] = {
                "powerwall_kwh": powerwall_kwh,
                "powerwall_total_cost": powerwall_total_cost,
                "kwh_price_list": kwh_price_list,
                "kr_per_kwh": round(total_cost / total_kwh, 3) if total_kwh > 0.0 else 0.0,
            }
        return total_cost / total_kwh if total_kwh > 0.0 else self._cheapest_hours_price(prices, current_hour)

    def _cheapest_hours_price(self, prices: dict, current_hour: datetime.datetime) -> float:
        """A rough price of the energy in the home battery when no charge of the last 24 hours has one (a new installation):
        the average buy price of the cheapest of those hours, as many as a full charge takes (same as BattMind, which also
        counts its charging loss; CJP has none for the home battery). 0.0 when none of the hours has a price.
        """
        solar = self.config["solar"]
        charge_kw = max(solar["powerwall_charging_power_limit"] / 1000.0, 0.1)
        hours_to_charge = max(1, math.ceil(solar["powerwall_battery_size"] / charge_kw - 1e-9))
        known = [self._buy_price_of_hour(prices, current_hour - datetime.timedelta(hours=hour)) for hour in range(24)]
        cheapest = sorted(price for price in known if price is not None)[:hours_to_charge]
        return average(cheapest) if cheapest else 0.0

    def _known_prices(self, read) -> dict:
        """The price list read() gives, as hourly averages (an hour of 15 minute prices is not its first quarter); empty when
        there is none: the price history still has the hours of the last day."""
        try:
            return hourly_price_averages(read())
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("No price list for the home battery price: %s %s", err, type(err))
            return {}

    def _buy_price_of_hour(self, prices: dict, hour: datetime.datetime) -> float | None:
        """What a kWh bought in this hour of the last day cost: from the price list, else the price history, else None."""
        price = prices.get(hour)
        if price is None:
            price = self._history_price("history", hour)
            if price is None:
                return None
            price += buy_refund(self)  # stored without it, prices has it
        return self.buy_value(price)

    def _history_price(self, history_key: str, hour: datetime.datetime) -> float | None:
        """The newest kept price of this clock hour and weekday (for an hour of the last day: normally its own price),
        None when the history has none."""
        values = self.kwh_avg_prices_db.get(history_key, {}).get(hour.hour, {}).get(hour.weekday())
        return values[0] if values else None

    def current_buy_price(self) -> float:
        """The buy price of now: the provider's (real, else forecast), else the price of the hour from get_grid_prices (the cached
        prices or the price history) when there are no online prices at all, e.g. every price sensor is down or in the wrong unit.
        A missing price would book the charging at 0; the price of the history is an estimate, not marked as one in the charging
        history."""
        try:
            return self.price_provider.get_buy_price()
        except ValueError:
            result = self.price_provider.get_price_at_timestamp(self.get_grid_prices(), self.now())
            if result is None:
                raise
            return result["price"]

    def calc_kwh_price(self, period=60, update_entities=False, solar_period_current_hour=False) -> float | None:
        """What a kWh the car charged in the period cost; None when it can't be calculated (never 0: that reads as free)."""
        ev_total_price_kwh = 0.0
        valuta = self.t("ui.common.valuta")
        valuta_kwh = self.t("ui.common.valuta_kwh")
        try:
            minute = self.now().minute
            minutes = minute if solar_period_current_hour else period
            minutes = 60 if not in_between(minute, 1, 58) else minutes
            now = self.now()
            past = now - datetime.timedelta(minutes=minutes)

            values = self.power_values(from_time_stamp=past, to_time_stamp=now)
            ev_used_consumption = values["ev_used_consumption"]
            _available, watts_from_local_energy, solar_watts_of_local_energy, powerwall_watts_of_local_energy = self.local_energy_available(
                period=minutes, include_local_energy_distribution=True, without_all_exclusion=True
            )
            trigger = self.solar_charging_trigger_on if self.is_solar_configured() else self.max_watt_charging
            min_watt = trigger / 2 if in_between(minute, 1, 58) else 0.0
            if (ev_used_consumption == 0.0 and not in_between(minute, 1, 58)) or ev_used_consumption < min_watt:
                ev_used_consumption = trigger
            else:
                watts_from_local_energy = round(min(watts_from_local_energy, ev_used_consumption), 3)
            ev_grid_watt = round(max(ev_used_consumption - watts_from_local_energy, 0.0), 3)

            refund = self.price_provider.refund
            grid_kwh_price = self.current_buy_price() - refund
            solar_kwh_price = self.get_solar_sell_price(set_entity_attr=update_entities)
            powerwall_kwh_price = self.get_powerwall_kwh_price()

            try:
                ev_grid_share = min(round(ev_grid_watt / ev_used_consumption, 2), 100.0)
                ev_grid_cost = round(ev_grid_share * grid_kwh_price, 5)
            except Exception:  # noqa: BLE001
                ev_grid_share = ev_grid_cost = 0.0
            try:
                ev_solar_share = min(round(solar_watts_of_local_energy / ev_used_consumption, 2), 100.0)
                ev_solar_cost = round(ev_solar_share * solar_kwh_price, 5)
            except Exception:  # noqa: BLE001
                ev_solar_share = ev_solar_cost = 0.0
            try:
                ev_powerwall_share = min(round(powerwall_watts_of_local_energy / ev_used_consumption, 2), 100.0)
                ev_powerwall_cost = round(ev_powerwall_share * powerwall_kwh_price, 5)
            except Exception:  # noqa: BLE001
                ev_powerwall_share = ev_powerwall_cost = 0.0

            ev_total_price_kwh = round(ev_grid_cost + ev_solar_cost + ev_powerwall_cost, 3)

            # with differing prices in the booked window: what the car charged in every price interval at its price
            # (the entity kwh_cost_price, update_entities, shows the price of now)
            booked = None if update_entities else self._booking_by_interval(past, now, powerwall_kwh_price)
            if booked is not None:
                ev_grid_share, ev_solar_share, ev_powerwall_share = (round(booked[key], 2) for key in ("grid", "solar", "powerwall"))
                ev_grid_cost, ev_solar_cost, ev_powerwall_cost = (round(booked[f"{key}_cost"], 5) for key in ("grid", "solar", "powerwall"))
                if booked["grid"] > 0.0:
                    grid_kwh_price = booked["grid_cost"] / booked["grid"]
                if booked["solar"] > 0.0:
                    solar_kwh_price = booked["solar_cost"] / booked["solar"]
                ev_total_price_kwh = round(booked["grid_cost"] + booked["solar_cost"] + booked["powerwall_cost"], 3)

            if update_entities:
                key = "kwh_cost_price"
                _LOGGER.debug("kWh cost price %s", ev_total_price_kwh)
                self.set_state(key, ev_total_price_kwh)
                if not self.is_solar_configured():
                    raw_price = self.current_buy_price()
                    self.set_attr(key, "raw_price", f"{raw_price:.2f} {valuta_kwh}")
                    self.set_attr(key, "refund", f"{refund:.2f} {valuta_kwh}")
                    self.set_attr(key, "price", f"{raw_price - refund:.2f} {valuta_kwh}")
                else:
                    self.set_attr(key, "local_energy_and_grid_ratio", "")
                    self.set_attr(key, "solar_share", f"{ev_solar_share * 100:.0f}%")
                    self.set_attr(key, "solar_cost", f"{ev_solar_cost:.2f} {valuta}")
                    self.set_attr(key, "solar_kwh_price", f"{solar_kwh_price:.2f} {valuta_kwh}")
                    if self.is_powerwall_configured():
                        self.set_attr(key, "powerwall_share", f"{ev_powerwall_share * 100:.0f}%")
                        self.set_attr(key, "powerwall_cost", f"{ev_powerwall_cost:.2f} {valuta}")
                        self.set_attr(key, "powerwall_kwh_price", f"{powerwall_kwh_price:.2f} {valuta_kwh}")
                    self.set_attr(key, "grid_share", f"{ev_grid_share * 100:.0f}%")
                    self.set_attr(key, "grid_cost", f"{ev_grid_cost:.2f} {valuta}")
                    self.set_attr(key, "grid_kwh_price", f"{grid_kwh_price:.2f} {valuta_kwh}")
                    self.set_attr(key, "ev_kwh_price", f"{ev_total_price_kwh:.2f} {valuta_kwh}")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error calculating kWh price: %s %s", err, type(err))
            self.persistent_notification(f"Error calculating kWh price: {err} {type(err)}", title=f"{self.title} error", notification_id=f"{self.name}_calc_kwh_price_error")
            return None
        return ev_total_price_kwh

    def _interval_is_read(self, start: datetime.datetime, end: datetime.datetime) -> bool:
        """Whether the house consumption, the charger and the home battery (the ones configured) have a state with a number
        for the window: a lost one would count as 0 W."""
        home = self.config["home"]["entity_ids"]
        sensors = (home["power_consumption_entity_id"], self.config["charger"]["entity_ids"]["charger_power_entity_id"],
                   home["powerwall_watt_flow_entity_id"])
        return all(self.history.get_values(entity_id, start, end, float_type=True, error_state=None) for entity_id in sensors if entity_id)

    def _booking_by_interval(self, past: datetime.datetime, now: datetime.datetime, powerwall_kwh_price: float) -> dict | None:
        """What a kWh the car charged between past and now cost, from what it charged in every price interval and that
        interval's buy and sell price: {grid, solar, powerwall: share of the car's energy, <same>_cost: cost per kWh of the
        car's energy}.

        An interval the price list lacks (the minute before midnight, as the list starts at today's first price) takes the
        price of its hour from the price history. None when the window is booked as a whole: it has at most one buy and one
        sell price, the readings show no charging, an interval in which the car charged lacks a reading or a price, or the
        calculation fails.
        """
        try:
            return self._interval_totals(past, now, powerwall_kwh_price)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not book by price interval, booking the whole window: %s %s", err, type(err))
            return None

    def _interval_totals(
        self, past: datetime.datetime, now: datetime.datetime, powerwall_kwh_price: float, whole_window: bool = False
    ) -> dict | None:
        """The shares and the cost per kWh (see _booking_by_interval). whole_window: for charging booked after the fact
        (engine/history/unbooked.py): also with one price in the window, ``{"idle": True}`` when the power shows no charging in
        it, and with the first and the last moment of charging (``first``, ``last``) and its energy by the power (``ev_kwh``)."""
        try:
            buy = self.get_grid_prices()
            sell = self.get_sell_prices() if self.is_solar_configured() else {}
        except Exception as err:  # noqa: BLE001 - e.g. solar without sell prices: expected, not a fault of the booking
            _LOGGER.debug("No price lists to book by interval: %s %s", err, type(err))
            return None
        past_naive, now_naive = past.replace(tzinfo=None), now.replace(tzinfo=None)

        def within(prices: dict) -> list:
            return [(max(start, past_naive), min(end, now_naive), price) for start, end, price in price_intervals(prices)
                    if start < now_naive and end > past_naive]

        buy_parts, sell_parts = within(buy), within(sell)
        if not whole_window and len({price for *_, price in buy_parts}) <= 1 and len({price for *_, price in sell_parts}) <= 1:
            return None
        edges = {past_naive, now_naive, *(edge for start, end, _ in (*buy_parts, *sell_parts) for edge in (start, end))}
        if whole_window:
            # a stretch the price list does not cover (before today's first price, a gap) is cut at every hour: each hour is priced
            # by its own price in the price history, never the whole stretch by the first hour's
            hour = reset_time_to_hour(past_naive) + datetime.timedelta(hours=1)
            while hour < now_naive:
                edges.add(hour)
                hour += datetime.timedelta(hours=1)
        cuts = sorted(edges)
        # a charger's standby (its voltage in W, like the idle check of charging_without_rule) is no charging, in a whole window
        minimum = float(self.config["charger"]["power_voltage"]) if whole_window else 0.0

        def price_at_start(parts: list, moment: datetime.datetime):
            return next((price for start, end, price in parts if start <= moment < end), None)

        totals = dict.fromkeys(("ev", "grid", "solar", "powerwall", "grid_cost", "solar_cost", "powerwall_cost"), 0.0)
        first = last = None
        with self.history.states_only():
            for start, following in zip(cuts, cuts[1:]):
                hours = (following - start).total_seconds() / 3600.0
                end = max(following - datetime.timedelta(seconds=1), start)
                if not self._interval_is_read(start, end):
                    return None
                ev = self.power_values(from_time_stamp=start, to_time_stamp=end)["ev_used_consumption"]
                if ev <= minimum:
                    continue
                _available, local, solar, powerwall = self.local_energy_available(
                    timeFrom=(now_naive - start).total_seconds() / 60.0, timeTo=(now_naive - end).total_seconds() / 60.0,
                    include_local_energy_distribution=True, without_all_exclusion=True,
                )
                grid = max(ev - min(local, ev), 0.0)
                hour = reset_time_to_hour(start)
                bought, sold = price_at_start(buy_parts, start), price_at_start(sell_parts, start)
                bought = self._buy_price_of_hour({}, hour) if bought is None else self.buy_value(bought)
                if sold is None:
                    sold = self._history_price("history_sell", hour)
                sold = None if sold is None else self.sell_value(sold)
                if (grid > 0.0 and bought is None) or (solar > 0.0 and sold is None):
                    return None
                totals["ev"] += ev * hours
                first = start if first is None else first
                last = following
                for key, watt, price in (
                    ("grid", grid, 0.0 if bought is None else bought),
                    ("solar", solar, 0.0 if sold is None else sold),
                    ("powerwall", powerwall, powerwall_kwh_price),
                ):
                    totals[key] += watt * hours
                    totals[f"{key}_cost"] += watt * hours * price
        if totals["ev"] <= 0.0:
            return {"idle": True} if whole_window else None
        result = {key: value / totals["ev"] for key, value in totals.items() if key != "ev"}
        if whole_window:
            result.update(first=first, last=last, ev_kwh=totals["ev"] / 1000.0)  # the sum is W x h
        return result

    def load_kwh_prices(self, database) -> None:
        version = 1.0
        force_save = False
        database = deepcopy(database) if isinstance(database, dict) else {}
        if "version" in database:
            version = float(database.pop("version"))
        self.kwh_avg_prices_db = database

        for name in ("history", "history_sell"):
            if name not in self.kwh_avg_prices_db:
                version = 2.0
                db = self.kwh_avg_prices_db.setdefault(name, {})
                for h in range(24):
                    db.setdefault(h, {})
                    for d in range(7):
                        db[h].setdefault(d, [])
                force_save = True
        for name in ("max", "mean", "min"):
            if name not in self.kwh_avg_prices_db:
                self.kwh_avg_prices_db[name] = []
                force_save = True
        for name in ("history", "history_sell"):
            if self._normalize_price_history(name, version):
                force_save = True
        if self._drop_non_finite_prices():
            force_save = True
        if force_save and self.price_provider is not None:
            self.append_kwh_prices()
        self.mark_dirty("kwh_avg_prices")
        self.set_low_forecast_price()

    def _normalize_price_history(self, name: str, version: float) -> bool:
        """Bring kwh_avg_prices_db[name] to the version 2.0 shape {hour: {weekday: [prices]}}.

        Checks the shape instead of trusting the version: version 1.0 had one list per hour,
        and an earlier migration that ran on data already in version 2.0 wrapped every weekday
        once more ({hour: {weekday: {weekday: [prices]}}}). Returns True when something changed.
        """
        history = self.kwh_avg_prices_db.get(name)
        if not isinstance(history, dict):
            history = self.kwh_avg_prices_db[name] = {}
        transformed = repaired = changed = False
        for h in range(24):
            days = history.get(h)
            if isinstance(days, list):
                history[h] = {d: days.copy() for d in range(7)}
                transformed = changed = True
                continue
            if not isinstance(days, dict):
                days = history[h] = {}
                changed = True
            for d in range(7):
                values = days.get(d)
                if isinstance(values, dict):
                    # the copy of this weekday sits under the same weekday
                    while isinstance(values, dict):
                        values = values.get(d)
                    repaired = True
                if not isinstance(values, list):
                    values = []
                if values is not days.get(d):
                    days[d] = values
                    changed = True
        if transformed:
            _LOGGER.info("Transforming price database %s from version %s to 2.0", name, version)
        if repaired:
            _LOGGER.warning("Repaired price database %s: an earlier migration had nested every weekday twice", name)
        return changed

    def _drop_non_finite_prices(self) -> bool:
        """Remove nan/inf (stored before they were dropped on arrival) from the saved price lists."""
        def finite(value) -> bool:
            return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

        changed = False
        lists = [self.kwh_avg_prices_db[name] for name in ("max", "mean", "min")]
        for name in ("history", "history_sell"):
            for days in self.kwh_avg_prices_db[name].values():
                lists.extend(days.values())
        for values in lists:
            kept = [value for value in values if finite(value)]
            if len(kept) != len(values):
                values[:] = kept
                changed = True
        if changed:
            _LOGGER.warning("Removed prices that were not numbers from the price database")
        return changed

    def append_kwh_prices(self) -> None:
        if len(self.kwh_avg_prices_db) == 0:
            self.load_kwh_prices(None)
        last_save = self.kwh_avg_prices_db.get("last_save", None)
        if isinstance(last_save, datetime.datetime) and last_save.date() == self.now().date():
            _LOGGER.info("KWH avg prices already updated today, skipping append")
            return
        try:
            # only the provider's real prices - never a forecast (a market without published prices stores nothing), and
            # the hours filled from the history must not be stored again
            # never the corrected prices (made with kept tariffs): they are not stored as published prices
            grid_prices = self.price_provider.without_corrected(self.price_provider.get_buy_real_prices())
            sell_prices = self.price_provider.without_corrected(self.price_provider.get_sell_real_prices(), sell_prices=True) if self.is_solar_configured() else {}
            today = self.now().date()
            day_of_week = self.now().weekday()
            max_length = self.config["database"]["kwh_avg_prices_db_data_to_save"]
            refund = self.price_provider.refund

            today_grid_prices = {
                timestamp.hour: price
                for timestamp, price in hourly_price_averages(grid_prices).items()
                if timestamp.date() == today
            }
            today_sell_prices = {}
            if self.is_solar_configured():
                today_sell_prices = {
                    timestamp.hour: price
                    for timestamp, price in hourly_price_averages(sell_prices).items()
                    if timestamp.date() == today
                }

            if len(today_grid_prices) < 23:
                _LOGGER.warning("Missing some hours in today's power prices, not saving to database. Added hours: %s", len(today_grid_prices))
                return
            if self.is_solar_configured() and len(today_sell_prices) < 23:
                _LOGGER.warning("Missing some hours in today's sell prices, not saving to database. Added hours: %s", len(today_sell_prices))
                return

            prices = [price - refund for price in today_grid_prices.values()]
            # changed on a copy: a failure halfway must not leave today's prices in max/mean/min,
            # where the next hourly attempt would add them again
            db = deepcopy(self.kwh_avg_prices_db)
            db["max"].insert(0, max(prices))
            db["mean"].insert(0, round(average(prices), 3))
            db["min"].insert(0, min(prices))
            db["max"] = db["max"][:max_length]
            db["mean"] = db["mean"][:max_length]
            db["min"] = db["min"][:max_length]

            added = 0
            for h in range(24):
                if h not in today_grid_prices:
                    continue
                db["history"][h][day_of_week].insert(0, today_grid_prices[h] - refund)
                db["history"][h][day_of_week] = db["history"][h][day_of_week][:max_length]
                if self.is_solar_configured() and h in today_sell_prices:
                    db["history_sell"][h][day_of_week].insert(0, round(today_sell_prices[h], 3))
                    db["history_sell"][h][day_of_week] = db["history_sell"][h][day_of_week][:max_length]
                added += 1
            if added < 23:
                _LOGGER.warning("Missing some hours in today's power prices, not saving to database. Added hours: %s", added)
                return
            db["last_save"] = self.now()
            self.kwh_avg_prices_db = db
            _LOGGER.info("Price history updated with %s hours", added)
            self.mark_dirty("kwh_avg_prices")
            self.set_low_forecast_price()
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Can't append KWH avg prices: %s %s", err, type(err))

    def set_low_forecast_price(self) -> None:
        # the saved low prices are without the refund, like the prices the planner compares with its limits
        price = round(self.get_price_forecast_value(self.kwh_avg_prices_db["min"]), 3)
        decimals = price_decimals(self.config)
        self.set_attr("charge_very_cheap_battery_level", "low_forecast_price", round(price, decimals))
        self.set_attr("charge_ultra_cheap_battery_level", "low_forecast_price", round(ultra_cheap_limit(price), decimals))
