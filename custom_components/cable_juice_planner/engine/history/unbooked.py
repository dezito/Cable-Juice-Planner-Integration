"""Charging that no session booked: the energy the charger's kWh meter shows after the newest history entry.

A session starts from the end meter of the previous entry, so energy charged between two sessions (a car or charger that
starts by itself at the plug-in and is stopped within minutes, or the last kWh the meter shows after a session has ended)
was booked inside the next session, at the price of that session: often a cheap night. It is booked here instead, as its
own entry, at the time and the price of the hours it was charged in.

- The charger's power over the window tells when it charged (``_interval_totals(..., whole_window=True)``, every hour of the
  window priced by its own price), so the price is the price of every price interval it charged in, with the solar and home
  battery share, like any other booking. Charging that goes on from the end of the last entry (the stop came seconds later)
  keeps the type of that entry; charging that starts later is charging without a rule.
- No power in the window: the meter was behind when the last entry ended, so the energy is the tail of that entry and costs
  what that entry cost per kWh (never more than ``UNBOOKED_TAIL_MAX_KWH``, only just after it ended, never after a public
  charge or an entry booked at 0).
- The power can't tell (no readings, no price of an interval): never the price of another hour. The highest buy price of
  the window is used (decided with the user), or nothing is booked when there is no price at all.
- Energy the power does not explain and a meter that went back are left as they were: carried into the next session. What
  a charger test charged is left out for good: it is no entry (the test says so in its result), so it is missing from the
  history, as it always was.
- After a change of the charger's kWh meter setting (another entity, ``charger_meter.py``) the energy counts from the new
  meter's reading at the change, in either direction; nothing of the old meter is subtracted, and the entry is keyed no earlier
  than the change.

The entry is keyed after the newest entry and inside the connection it belongs to (the economy counts the entries of a
connection by their time), and marked ``booked_late`` so the hourly recalculation (recalculate.py) leaves its price alone.
Old history and the comparisons already made are not changed.
"""
from __future__ import annotations

import datetime
import logging
import math

from ...const import price_decimals
from ...prices.intervals import price_intervals
from ...utils.formatting import emoji_parse, emoji_sorting, emoji_update_local_energy
from ...utils.helpers import reset_time_to_hour

_LOGGER = logging.getLogger(__name__)

# kWh under this stay where they are (the meter's rounding, the removal limit of an unfinished entry is 0.1)
UNBOOKED_MIN_KWH = 0.2
# the longest stretch looked at: the charger's power is kept for HISTORY_BUFFER_HOURS, and every price interval costs a read
UNBOOKED_MAX_HOURS = 24
# without a reading of the charger's power the meter is given this long to catch up with the last entry
UNBOOKED_UNREAD_MINUTES = 15
# the tail of an entry (the meter was behind when it ended): at most this much, and only this soon after it ended
UNBOOKED_TAIL_MAX_KWH = 3.0
UNBOOKED_TAIL_MAX_MINUTES = 60
# charging that starts within this long of the end of the last entry goes on from it (the stop reached the charger late)
UNBOOKED_CONTINUES_MINUTES = 2
# the meter may show this much more than the power says it charged: a factor and a margin in kWh (the rest is not explained)
UNBOOKED_PLAUSIBLE_FACTOR = 1.5
UNBOOKED_PLAUSIBLE_MARGIN = 2.0
# a charger test, and this long after it, charges outside every session: left out
UNBOOKED_AFTER_TEST_MINUTES = 60


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class HistoryUnbooked:
    """Books the charging that is in no entry of the history."""

    _unbooked_judged: tuple | None = None  # (newest entry, meter) that was looked at and could not be explained
    _unbooked_floor: tuple | None = None  # (meter, time) a charger test left: what is below it is never booked

    def book_unbooked_charging(self, force: bool = False, at_session_start: bool = False) -> bool:
        """Book what the meter shows after the newest entry as an entry of its own. Not while a session is open. Normally only
        when the charger's power has been idle for a while (the meter has caught up); force: at the start of a session and at
        the unplug, whatever the power says. at_session_start: a session that starts within UNBOOKED_CONTINUES_MINUTES of the end
        of the last entry (the next planned hour) takes the seconds in between itself, as before. True when an entry was
        added. Never raises."""
        try:
            if self.charger_elsewhere():
                return False  # a shared charger: what the meter counts now is another car's
            if self._meter_change_failed:
                return False  # the comparison failed in this job (charger_meter.py): the next job tries it again
            self.sync_charger_meter_source()
            return self._book_unbooked_charging(force, at_session_start)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not book the charging that no session booked: %s %s", err, type(err))
            return False

    def unbooked_session_start_meter(self, chain_meter: float, meter_now: float) -> float:
        """The meter a session that starts now counts from: the end meter of the newest entry, but not below what a charger test
        left (the test's energy is not booked into the next session either). The floor is used once, and only while it is
        newer than the newest entry and the meter has not gone back."""
        floor, self._unbooked_floor = self._unbooked_floor, None
        last_key = self.last_metered_key()
        if floor is not None and chain_meter < floor[0] <= meter_now and (last_key is None or last_key < floor[1]):
            return floor[0]
        return chain_meter

    def _book_unbooked_charging(self, force: bool, at_session_start: bool = False) -> bool:  # noqa: C901
        db = self.charging_history_db
        if not db or self.current_charging_session.get("start") is not None:
            return False
        meter = self._charger_meter()
        now = self.now()
        released = self._minutes_since(self._charger_test_released_at)
        if self.charger_hold_active() or (released is not None and round(released) < UNBOOKED_AFTER_TEST_MINUTES):
            if meter is not None:
                self._unbooked_floor = (meter, now)  # what the test charged is never booked, also after the hour
            return False
        keys = [key for key in db if isinstance(key, datetime.datetime) and isinstance(db[key], dict)]
        if not keys or meter is None:
            return False
        last_key = self.last_metered_key()  # (a public charge without the home meter's values does not break the count)
        last = db[last_key]
        end_meter = self.charger_meter_chain(last_key, last)  # the old meter's entries count from the new meter's reading
        if last.get("ended") == ">" or not _finite(end_meter):
            return False
        last_end = self._entry_end_time(last_key, last)
        from_meter, from_time = float(end_meter), last_end
        floor = self._unbooked_floor
        if floor is not None and (meter < floor[0] or last_key >= floor[1]):
            floor = self._unbooked_floor = None  # the meter went back, or an entry came after the test: nothing to keep out any more
        if floor is not None and floor[0] > from_meter:
            from_meter, from_time = floor[0], max(last_end, floor[1])
        since = self.charger_meter_since()
        if since is not None and last_end < since:
            from_time = max(from_time, since)  # counted from the new meter: the time before the change is not its charging
        minutes_after_last = self._minutes_since(last_end)
        if at_session_start and minutes_after_last is not None and minutes_after_last <= UNBOOKED_CONTINUES_MINUTES:
            return False  # the next planned hour: the seconds between two sessions are the session's own, as before
        kwh = round(meter - from_meter, 3)
        if kwh < UNBOOKED_MIN_KWH:
            self._unbooked_judged = None
            return False
        if self._unbooked_judged == (last_key, round(meter, 2)):
            return False
        if not force and not self._unbooked_settled(now, last_end):
            return False
        start = max(from_time, now - datetime.timedelta(hours=UNBOOKED_MAX_HOURS))
        if start >= now:
            return False

        totals = self._interval_totals(start, now, self.get_powerwall_kwh_price(), whole_window=True)
        solar_kwh = powerwall_kwh = 0.0
        charging_type: list = ["no_rule"]
        emoji = emoji_parse({"no_rule": True})
        flags = None  # the flags of the hour of the entry it belongs to (a trip hour, a battery health hour ...), for the monthly summary
        last_data = (last.get("charging_session") or {}).get("data") if isinstance(last.get("charging_session"), dict) else None
        public = "public_charging" in str(last.get("charging_type") or "") or bool(last.get("kWh_from_public"))
        if totals is None:
            # the power or a price could not be read: never the price of another hour, the highest of the window
            price = self._highest_buy_price(start, now)
            if price is None:
                return self._unbooked_unexplained(last_key, meter, "no price for the window")
            # when it was charged is not known: in the connection it is in (from its start), else when it is booked
            connection_now = self._connection_start(now)
            candidate, ended = (max(start, connection_now) if connection_now is not None else now), now
            how = "at the highest price of the window"
        elif totals.get("idle"):
            # the power shows nothing in the window: the meter was behind when the last entry ended
            unit = last.get("unit")
            minutes = self._minutes_since(last_end)
            if (
                public or kwh > UNBOOKED_TAIL_MAX_KWH or minutes is None or minutes > UNBOOKED_TAIL_MAX_MINUTES
                or not _finite(unit) or unit == 0 or start != last_end
            ):
                return self._unbooked_unexplained(last_key, meter, "no charging in the window and not the tail of the last entry")
            price = float(unit)
            candidate = ended = last_end
            # the same shares of the sun and the home battery as the entry it belongs to
            if _finite(last.get("kWh")) and last["kWh"] > 0.0:
                solar_kwh = kwh * float(last.get("solar_kwh_of_local_energy") or 0.0) / last["kWh"]
                powerwall_kwh = kwh * float(last.get("powerwall_kwh_of_local_energy") or 0.0) / last["kWh"]
            charging_type = self._types_of(last)
            emoji = last.get("emoji") or emoji
            flags = last_data
            how = "as the tail of the last entry"
        else:
            if kwh > totals["ev_kwh"] * UNBOOKED_PLAUSIBLE_FACTOR + UNBOOKED_PLAUSIBLE_MARGIN:
                return self._unbooked_unexplained(last_key, meter, f"the meter shows {kwh:.1f} kWh, the power {totals['ev_kwh']:.1f} kWh")
            price = totals["grid_cost"] + totals["solar_cost"] + totals["powerwall_cost"]
            solar_kwh, powerwall_kwh = kwh * totals["solar"], kwh * totals["powerwall"]
            exact = self._first_charging_moment(totals["first"], totals["last"])
            candidate, ended = exact or totals["first"], totals["last"]
            how = "by the price of the intervals it charged in"
            if exact is not None and exact - last_end <= datetime.timedelta(minutes=UNBOOKED_CONTINUES_MINUTES) and not public:
                # the charging goes on from the last entry: the stop reached the charger late. It is what that entry was
                charging_type = self._types_of(last)
                emoji = last.get("emoji") or emoji
                flags = last_data
                how += ", going on from the last entry"
        if not _finite(price):
            return self._unbooked_unexplained(last_key, meter, "no price")

        local = min(solar_kwh + powerwall_kwh, kwh)
        connection = self._connection_start(ended)
        if connection is not None and candidate < connection <= ended:
            candidate = connection  # a price interval starts before the plug-in: the entry belongs to the connection
        if since is not None and candidate < since:
            candidate = since  # booked no earlier than the change of the kWh meter: the entry is the new meter's
        # before now (a session that starts in this job is keyed now), and after the newest entry; never over another entry
        key = max(min(candidate.replace(microsecond=0), now - datetime.timedelta(seconds=1)), max(keys) + datetime.timedelta(seconds=1))
        while key in db:
            key += datetime.timedelta(seconds=1)
        entry = {
            "ended": ended.strftime("%H:%M"),
            "emoji": emoji_sorting(emoji_update_local_energy(emojis=emoji, kwh_from_local_energy=local, solar_kwh_of_local_energy=solar_kwh, powerwall_kwh_of_local_energy=powerwall_kwh)),
            "percentage": 0.0 if self.charger_guest() else round(self.kwh_to_percentage(kwh, include_charging_loss=True), 1),
            "kWh": round(kwh, 3),
            "kWh_from_public": 0.0,
            "kWh_from_grid": round(max(kwh - local, 0.0), 3),
            "kWh_from_local_energy": round(local, 3),
            "solar_kwh_of_local_energy": round(solar_kwh, 3),
            "powerwall_kwh_of_local_energy": round(powerwall_kwh, 3),
            "cost": round(round(kwh * price, price_decimals(self.config)), 3),
            "public_cost": 0.0,
            "unit": round(price, 3),
            "start_charger_meter": from_meter,
            "end_charger_meter": meter,
            "charging_type": charging_type,
            "booked_late": True,
            **({"guest": True} if self.charger_guest() else {}),
        }
        # the car does not move while it charges, but it drove after the last entry: the odometer now when this is booked soon
        # after the charging, else the one of the entry before
        recent = now - key <= datetime.timedelta(hours=2)
        odometer = (self._odometer() if recent else None) or last.get("odometer") or self._odometer()
        if odometer:
            entry["odometer"] = int(odometer)
        db[key] = entry
        if not self.charger_guest():  # a guest's charge is no deviation of this car (deviations.py)
            self.record_entry_deviation(key, entry, flags)  # for the monthly summary (deviations.py)
        self._unbooked_judged = None
        self._unbooked_floor = None
        _LOGGER.info("Booked %.2f kWh that no session booked (%s) at %s: %.3f/kWh, %.2f", kwh, how, key, price, kwh * price)
        self.charging_history_combine_and_set()
        return True

    def _unbooked_unexplained(self, last_key: datetime.datetime, meter: float, reason: str) -> bool:
        """Left as it was (carried into the next session): looked at once for this meter reading, so the cron does not read the
        window again until the meter moves."""
        self._unbooked_judged = (last_key, round(meter, 2))
        _LOGGER.info("The charger meter is above the history, but it is not booked as an entry of its own: %s", reason)
        return False

    def _unbooked_settled(self, now: datetime.datetime, last_end: datetime.datetime) -> bool:
        """The charger's power has been idle for the window of charging_without_rule, so the meter has caught up with what
        was charged. Without a reading of the power: the last entry ended UNBOOKED_UNREAD_MINUTES ago."""
        idle = self._charger_power_idle()
        if idle is not None:
            return idle
        minutes = self._minutes_since(last_end)
        return minutes is not None and minutes >= UNBOOKED_UNREAD_MINUTES

    @staticmethod
    def _types_of(entry: dict) -> list:
        types = entry.get("charging_type")
        types = list(types) if isinstance(types, (list, tuple)) else [types] if types else []
        return types or ["no_rule"]

    @staticmethod
    def _entry_end_time(key: datetime.datetime, entry: dict) -> datetime.datetime:
        """When an entry ended (naive local time like the keys): its ``ended`` hour and minute after its start, else its start.
        The seconds of the start are kept, so an entry that ends in the minute it started never ends before its key."""
        ended = entry.get("ended")
        try:
            hour, minute = (int(part) for part in str(ended).split(":")[:2])
            end = key.replace(hour=hour, minute=minute, second=0, microsecond=0)
        except (TypeError, ValueError):
            return key
        if end + datetime.timedelta(minutes=5) < key:  # a session over midnight (a key pushed seconds on is not one)
            end += datetime.timedelta(days=1)
        return max(end, key)

    def _first_charging_moment(self, cut_start: datetime.datetime, cut_end: datetime.datetime) -> datetime.datetime | None:
        """The first moment at or after cut_start at which the charger's power is above its standby (the voltage in W), from the
        readings; None when they can't tell. cut_start is the start of a price interval, not of the charging, so without the
        readings the charging is not taken to go on from the last entry."""
        entity_id = self.config["charger"]["entity_ids"]["charger_power_entity_id"]
        try:
            # a price interval is at most an hour: the readings are sampled at 100 points, so a longer stretch would be coarse
            cut_end = min(cut_end, cut_start + datetime.timedelta(hours=1))
            rows = self.history.get_values(entity_id, cut_start, cut_end, float_type=True, convert_to="W", include_timestamps=True, error_state=None)
            if not isinstance(rows, dict):
                return None
            limit = float(self.config["charger"]["power_voltage"])
            active = [moment for moment, value in rows.items() if abs(float(value)) > limit]  # keys: naive local times
            return max(cut_start, min(active)) if active else None
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not find when the charging began: %s %s", err, type(err))
            return None

    def _connection_start(self, at: datetime.datetime) -> datetime.datetime | None:
        """The start of the newest connection that began at or before ``at`` (naive local time), None without one."""
        windows = (getattr(self, "economy_db", None) or {}).get("windows") or []
        stamp = self._economy_ts(at)
        starts = [window["start"] for window in windows if isinstance(window, dict) and _finite(window.get("start")) and window["start"] <= stamp]
        return self._economy_local(max(starts)) if starts else None

    def _highest_buy_price(self, start: datetime.datetime, now: datetime.datetime) -> float | None:
        """The highest buy price (less the refund) of the hours of the window: the price list where it has the hour, else the
        price history. An hour with no price at all is left out; no price at all gives None: nothing is booked on no price."""
        start_naive, now_naive = start.replace(tzinfo=None), now.replace(tzinfo=None)
        listed: list[tuple[datetime.datetime, datetime.datetime, float]] = []
        try:
            listed = [(first, end, price) for first, end, price in price_intervals(self.get_grid_prices()) if first < now_naive and end > start_naive]
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("No price list for the charging that no session booked: %s %s", err, type(err))
        prices: list[float] = [self.buy_value(price) for _first, _end, price in listed]
        hour = reset_time_to_hour(start_naive)
        while hour < now_naive:
            if not any(first < hour + datetime.timedelta(hours=1) and end > hour for first, end, _price in listed):
                price = self._buy_price_of_hour({}, hour)
                if price is not None:
                    prices.append(price)
            hour += datetime.timedelta(hours=1)
        prices = [price for price in prices if _finite(price)]
        return max(prices) if prices else None
