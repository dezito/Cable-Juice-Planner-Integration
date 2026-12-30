"""Recalculation of the prices in the charging history."""
from __future__ import annotations

import logging
from pprint import pformat

from ...utils.formatting import emoji_sorting, emoji_update_local_energy, join_unique_emojis
from ...utils.helpers import hours_between

_LOGGER = logging.getLogger(__name__)


class HistoryRecalculate:
    """Recalculation of the prices in the charging history."""

    def charging_history_recalc_price(self) -> bool:
        db = self.charging_history_db
        if not db or self.charger_elsewhere():
            return False  # elsewhere: the shared charger's meter counts another car's charging
        now = self.now()
        sorted_keys = sorted(db.keys(), reverse=True)
        start = sorted_keys[0]
        last_session = dict(db[start])  # a copy: the entry is changed below, and the return says whether it changed
        remove_keys = [start]
        if not (hours_between(now, start) == 0 and now.hour == start.hour):
            return False
        try:
            ended = db[start]["ended"]
            emoji = db[start]["emoji"]
            if ended == ">":
                return False
            if "charging_type" in db[start] and "public_charging" in db[start]["charging_type"]:
                return False  # (its entry can lack the meter's values, session.py)
            start_charger_meter = db[start]["start_charger_meter"]
            if db[start].get("booked_late"):
                return False  # booked after the fact at the price of the intervals it charged in (unbooked.py): not this hour's price
            if len(sorted_keys) > 1:
                for i in range(1, min(len(sorted_keys), 20)):
                    if "public_charging" in (db[sorted_keys[i]].get("charging_type") or []):
                        # a public charge booked at its own end time in this hour is no part of the charge at home
                        break
                    if db[sorted_keys[i]].get("booked_late"):
                        break
                    if bool(db[sorted_keys[i]].get("guest")) != bool(last_session.get("guest")):
                        break  # a guest's charge and the car's own are never one entry
                    if hours_between(now, sorted_keys[i]) == 0 and now.hour == sorted_keys[i].hour:
                        start = sorted_keys[i]
                        _LOGGER.info("Found another charging session in current hour %s: %s", start, db[start])
                        start_charger_meter = db[start]["start_charger_meter"]
                        emoji = join_unique_emojis(emoji, db[sorted_keys[i]]["emoji"])
                        remove_keys.append(start)
                    else:
                        break

            end_charger_meter = self.charger_meter_kwh(try_history=True)
            if end_charger_meter is None:
                _LOGGER.warning("Not recalculating the current hour: the charger's kWh meter can't be read in kWh")
                return False
            added_kwh = end_charger_meter - start_charger_meter
            since = self.charger_meter_since()
            if self.charger_meter_pending() or (since is not None and start < since) or added_kwh < 0.0:
                # the entry counts the old kWh meter (a change of the meter, not read yet or before it), or the meter reads less than
                # its start: left as it is
                _LOGGER.warning("Not recalculating the current hour: the kWh meter reads %s, the entry started at %s with %s", end_charger_meter, start, start_charger_meter)
                return False
            added_percentage = self.kwh_to_percentage(added_kwh, include_charging_loss=True)

            kwh_from_local_energy = solar_kwh_of_local_energy = powerwall_kwh_of_local_energy = 0.0
            price = None
            try:
                kwh_from_local_energy, solar_kwh_of_local_energy, powerwall_kwh_of_local_energy = self.calc_local_energy_kwh(now.minute, added_kwh, solar_period_current_hour=True)
                price = self.calc_kwh_price(now.minute, solar_period_current_hour=True)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Error calculating local energy kWh or price: %s %s", err, type(err))
                self.persistent_notification(f"Error calculating local energy kWh or price: {err} {type(err)}", f"{self.title} error", f"{self.name}_charging_history_recalc_price")
            if price is None:
                return False  # the recalculation only refines: without a price the entries stay as they were booked

            if len(remove_keys) > 1:
                self.merge_session_deviations([(start, db[start]), *((key, db[key]) for key in remove_keys if key != start)], price)
            for key in remove_keys:  # (only now: their charge goes into the entry written below)
                if key != start:
                    _LOGGER.info("Removing key %s from CHARGING_HISTORY_DB", key)
                    del db[key]
            cost = added_kwh * price
            emoji = emoji_sorting(emoji_update_local_energy(emojis=emoji, kwh_from_local_energy=kwh_from_local_energy, solar_kwh_of_local_energy=solar_kwh_of_local_energy, powerwall_kwh_of_local_energy=powerwall_kwh_of_local_energy))
            db[start]["kWh"] = round(added_kwh, 3)
            db[start]["kWh_from_grid"] = max(round(added_kwh - kwh_from_local_energy, 3), 0.0)
            db[start]["kWh_from_local_energy"] = round(kwh_from_local_energy, 3)
            db[start]["solar_kwh_of_local_energy"] = solar_kwh_of_local_energy
            db[start]["powerwall_kwh_of_local_energy"] = powerwall_kwh_of_local_energy
            db[start]["percentage"] = 0.0 if db[start].get("guest") else round(added_percentage, 1)
            db[start]["unit"] = round(price, 3)
            if db[start].get("kWh_unpriced"):
                db[start]["kWh_unpriced"] = 0.0  # the price of the hour is known now: the whole charge is priced
            db[start]["cost"] = round(cost, 3)
            db[start]["emoji"] = emoji
            db[start]["ended"] = ended
            db[start]["start_charger_meter"] = start_charger_meter
            db[start]["end_charger_meter"] = end_charger_meter
            if last_session != db[start]:
                _LOGGER.info("Recalculated current hour charging sessions to: %s", pformat(db[start], width=200, compact=True))
                return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Cant calculate last charging session to CHARGING_HISTORY_DB(%s): %s %s", start, err, type(err))
            self.persistent_notification(
                f"Cant calculate last charging session to CHARGING_HISTORY_DB({start}): {err} {type(err)}",
                f"{self.title} error",
                f"{self.name}_charging_history_recalc_price_calculate_last_charging_session",
            )
        return False
