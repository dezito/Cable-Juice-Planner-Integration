"""Energi Data Service price provider."""
from __future__ import annotations

import datetime
import logging
import math

from ..utils.helpers import days_between, reset_time_to_hour
from .base import BasePriceProvider, _ZERO_TARIFFS, is_number, price_timestamp, sell_price_parts

_LOGGER = logging.getLogger(__name__)

# The tariffs of a sensor that lost them: its tariffs attribute is there but empty or not complete for all 24 hours. The sensor
# then prices WITHOUT tariffs (EDS sets the tariff data to empty when its fetch fails, and the price is made with tariff 0). Such
# a price is too low by the grid tariff, so the last complete tariffs kept for that sensor (economy_db["sell_tariff_days"], one
# record per local day) are added to it, while that day is at most TARIFF_KEEP_DAYS old. Tariffs change by month and season, so a
# kept day is not exact on such a boundary; an old tariff is still far nearer the real one than no tariff at all. One calendar
# month is the limit: the tariffs are set per month, and a day older than that is not the tariff of the hours it would price.
TARIFF_KEEP_DAYS = 31
# Judging a read whose tariffs are lost (see _judge_tariffs): per hour the difference of the good read and the new read must be the
# tariff amount within the tolerance (_judge_limits: 4 units of the last decimal the prices are rounded to); a category must be worth
# at least twice that on average and fit at least TARIFF_JUDGE_MIN_HOURS hours; a drop of a complete read is accepted as the real
# price after TARIFF_JUDGE_MAX_DROP, so a wrong judgement can never lock the prices.
TARIFF_JUDGE_MIN_HOURS = 4
TARIFF_JUDGE_MAX_DROP = datetime.timedelta(hours=24)
TARIFF_CATEGORIES = ("all", "grid", "fixed")  # all tariffs of the hour, the grid tariff only, the fixed (additional) tariffs only

# the states of a sensor's tariffs (_state)
ABSENT = "absent"  # no tariffs attribute: the tariffs are not in use (EDS with tariffs disabled), as it always was
COMPLETE = "complete"  # all three additional tariffs and the grid tariff of all 24 hours, as numbers
LOST = "lost"  # the attribute is there but empty or incomplete


class EnergiDataServicePriceProvider(BasePriceProvider):
    """https://github.com/MTrab/energidataservice (raw_today / raw_tomorrow / forecast)."""

    source_name = "energidataservice"
    display_name = "Energi Data Service"
    buy_key = "energidataservice_buy_entity_id"
    # the regions of the Energi Data Service integration (its REGIONS): DK1/DK2, FI, EE, LT, LV, NO1-5, SE1-4, FR, NL, BE, AT, DE, LU
    countries = frozenset({"DK", "FI", "EE", "LT", "LV", "NO", "SE", "FR", "NL", "BE", "AT", "DE", "LU"})
    confirmed_countries = frozenset({"DK"})

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.buy_entity_id = self.entity_ids.get(self.buy_key, "")
        self.sell_entity_id = self.entity_ids.get("energidataservice_sell_entity_id", "") or self.buy_entity_id
        self._tariff_logged: dict[str, str] = {}  # the state of each entity's tariffs as last logged (_note_tariff_states)
        self._dropped: dict[str, dict] = {}  # entity -> the judged drop of this read (_judge_tariffs), see _state
        self.lost_buy_starts: set = set()  # the hours whose buy price is left out because its tariffs are lost (tariff_lost_starts)
        self._judge_logged: dict[str, str] = {}  # entity -> the judged state as last logged
        self.tariff_memory: dict = {}  # the good reads per entity, given by the engine (set_tariff_memory); memory only
        self.record_tariff_reads = True  # a price trial judges, but does not record a good read

    def update_prices(self) -> None:
        self.corrected_buy_starts = set()
        self.corrected_sell_starts = set()
        self.lost_buy_starts = set()
        self._judge_tariffs()
        if self.record_tariff_reads:  # a price trial (engine price_trial) is not a state change: it logs nothing
            self._note_tariff_states()
        super().update_prices()

    def get_buy_price_entity_id(self) -> str:
        return self.buy_entity_id

    def get_sell_price_entity_id(self) -> str:
        return self.sell_entity_id

    def _load_buy_real_prices(self):
        return self._corrected_buy(self._get_real_prices(self.buy_entity_id))

    def _load_buy_forecast_prices(self):
        return self._corrected_buy(self._get_forecast_prices(self.buy_entity_id))

    def _load_sell_real_prices(self):
        return self._calculated_sell(self._get_real_prices(self.sell_entity_id))

    def _load_sell_forecast_prices(self):
        return self._calculated_sell(self._get_forecast_prices(self.sell_entity_id, sell=True))

    def _calculated_sell(self, prices: dict) -> dict:
        lost = self._state(self.sell_entity_id)[0] == LOST
        # a raw sell sensor whose selling costs come from a buy sensor that lost its tariffs is corrected the same way
        lost = lost or (self._state(self.sell_entity_id)[0] == ABSENT and self._state(self.buy_entity_id)[0] == LOST)
        for timestamp, price in prices.items():
            prices[timestamp] = self.calculate_sell_price(timestamp, price)
            if lost:
                self.corrected_sell_starts.add(timestamp)  # the costs are the kept ones (get_sell_costs), see corrected_buy_starts
        return prices

    def _corrected_buy(self, prices: dict) -> dict:
        """The buy prices of a sensor whose tariffs are lost. A judged read (_judge_tariffs) is corrected from the good read: its own
        price for an hour the good read had (a real price, not marked), else the amount added (marked: corrected_buy_starts). Without
        one: EDS adds no tariffs to the price while the hourly tariffs are empty, whatever the additional ones show, so the kept day
        (up to TARIFF_KEEP_DAYS old) is added. With hourly tariffs there and no good read, nothing tells which tariffs are in the
        price, so the hours have no price (lost_buy_starts). Nothing is ever priced without tariffs."""
        if self._state(self.buy_entity_id)[0] != LOST:
            return prices
        dropped = self._dropped.get(self.buy_entity_id)
        if dropped is not None:
            corrected = {}
            for timestamp, price in prices.items():
                if timestamp in dropped["rows"]:
                    corrected[timestamp] = dropped["rows"][timestamp]  # the good read's own price: a real one
                else:
                    corrected[timestamp] = price + self._missing_amount(dropped["category"], timestamp.hour, dropped["fixed"], dropped["grid"])
                    self.corrected_buy_starts.add(timestamp)
            return corrected
        kept = self._kept(self.buy_entity_id)
        if kept is None:
            self.lost_buy_starts.update(prices)
            return {}
        corrected = {}
        for timestamp, price in prices.items():
            corrected[timestamp] = price + _tariffs_of_hour(kept[1], timestamp.hour)["tariff_sum"]
            self.corrected_buy_starts.add(timestamp)
        return corrected

    def tariff_lost_starts(self) -> set:
        """The hours whose buy price is left out of this read because its tariffs are lost (see _corrected_buy)."""
        return set(self.lost_buy_starts)

    def _included_tariff_sum(self, entity_id: str, hour: int) -> float:
        """The tariff sum that the raw price of a sensor that lost its tariffs still has in it. A judged drop (_judge_tariffs): the
        tariffs of the good read less the dropped category. Else none: only a sensor with empty hourly tariffs is priced (_kept), and
        EDS adds no tariffs then (sensor.py _calculate)."""
        dropped = self._dropped.get(entity_id)
        if dropped is not None:
            return (self._missing_amount("all", hour, dropped["fixed"], dropped["grid"])
                    - self._missing_amount(dropped["category"], hour, dropped["fixed"], dropped["grid"]))
        return 0.0

    def _rows(self, rows):
        for raw in rows or []:
            timestamp = price_timestamp(raw["hour" if "hour" in raw else "time"], self.tz)
            price = raw["price"]
            if isinstance(timestamp, datetime.datetime) and is_number(price):
                yield timestamp, price

    def _get_real_prices(self, entity_id) -> dict:
        current_hour = reset_time_to_hour(self.now)
        if not self._entity_exists(entity_id):
            raise ValueError(f"{entity_id} not loaded")
        if self._wrong_unit(entity_id):
            return {}
        attr = self._get_entity_attr(entity_id)
        prices = {ts: p for ts, p in self._rows(attr.get("raw_today", [])) if days_between(current_hour, ts) == 0}
        if attr.get("tomorrow_valid"):
            prices.update(self._rows(attr.get("raw_tomorrow", [])))
        return dict(sorted(prices.items()))

    def _get_forecast_prices(self, entity_id, sell=False) -> dict:
        current_hour = reset_time_to_hour(self.now)
        if not self._entity_exists(entity_id):
            raise ValueError(f"{entity_id} not loaded")
        if self._wrong_unit(entity_id):
            return {}
        prices = {}
        for timestamp, price in self._rows(self._get_entity_attr(entity_id).get("forecast", [])):
            if days_between(current_hour, timestamp) > 0:
                prices[timestamp] = price + self._forecast_adder(timestamp, sell)
        return dict(sorted(prices.items()))

    def _state(self, entity_id: str) -> tuple[str, dict | None]:
        """The tariffs of a price sensor: (ABSENT, None) without a tariffs attribute, (COMPLETE, schedule), or (LOST, None) when the
        attribute is there but empty or not complete for all 24 hours (eds_tariff_schedule), or when this read's prices were judged to
        lack tariffs although the attribute is complete (_judge_tariffs)."""
        if not self._entity_exists(entity_id) or "tariffs" not in self._get_entity_attr(entity_id):
            return ABSENT, None
        schedule = eds_tariff_schedule(self._get_entity_attr(entity_id)["tariffs"])
        if schedule is None or entity_id in self._dropped:
            return LOST, None
        return COMPLETE, schedule

    # judged drops ------------------------------------------------------ #

    def _all_rows(self, entity_id: str) -> dict:
        """Every raw row of the sensor (today, and tomorrow when it is valid), by local hour."""
        attr = self._get_entity_attr(entity_id)
        rows = dict(self._rows(attr.get("raw_today", [])))
        if attr.get("tomorrow_valid"):
            rows.update(self._rows(attr.get("raw_tomorrow", [])))
        return rows

    def _hourly_tariffs_empty(self, entity_id: str) -> bool:
        """True when the hourly tariffs of the attribute have no number. EDS then adds no tariffs at all to the price (sensor.py),
        whatever the additional tariffs show, so the price has none in it."""
        hourly = (self._get_entity_attr(entity_id).get("tariffs") or {}).get("tariffs") or {}
        return not any(is_number(value) for value in hourly.values())

    @staticmethod
    def _missing_amount(category: str, hour: int, fixed: float, grid: dict) -> float:
        """The tariff amount (with VAT) a price lacks when the category is dropped: all tariffs, the grid tariff, or the fixed ones."""
        if category == "all":
            return fixed + grid[str(hour)]
        if category == "grid":
            return grid[str(hour)]
        return fixed

    def _verdict(self, good: dict, rows: dict) -> str | None:
        """The category of tariffs that a read lacks compared with the good read: every compared hour (today, that both reads have)
        must lack the same category, by its amount. None: an ordinary change, or too few hours to tell. The tolerance follows the
        rounding of the decimals in play (_judge_limits)."""
        today = self.now.date()
        compared = [moment for moment in rows if moment.date() == today and moment in good["rows"]]
        if len(compared) < TARIFF_JUDGE_MIN_HOURS:
            return None
        tolerance, min_amount = _judge_limits(max(good.get("decimals", 0), _decimals(rows.values())))
        differences = {moment: good["rows"][moment] - rows[moment] for moment in compared}
        for category in TARIFF_CATEGORIES:
            amounts = [self._missing_amount(category, moment.hour, good["fixed"], good["grid"]) for moment in compared]
            if sum(amounts) / len(amounts) < min_amount:
                continue
            if all(abs(differences[moment] - amount) <= tolerance for moment, amount in zip(compared, amounts)):
                return category
        return None

    @staticmethod
    def _good_record(rows: dict, schedule: dict) -> dict:
        """What is kept of a good read (memory only): its published rows, its tariffs and the decimals they are rounded to."""
        fixed = sum(schedule[key] for key in ("transmissions_nettarif", "systemtarif", "elafgift"))
        numbers = [*rows.values(), *schedule["hours"].values(), *(schedule[key] for key in ("transmissions_nettarif", "systemtarif", "elafgift"))]
        costs = {"transmissions_nettarif": schedule["transmissions_nettarif"], "systemtarif": schedule["systemtarif"]}
        return {"rows": rows, "fixed": fixed, "grid": dict(schedule["hours"]), "since": None, "decimals": _decimals(numbers), "costs": costs}

    def _good_judgement(self, entity_id: str) -> dict | None:
        """The judged drop of a sensor's read (_judge_tariffs), which gives the amounts the lost tariffs are corrected with."""
        return self._dropped.get(entity_id)

    def _judge_tariffs(self) -> None:
        """Judges, per price sensor, each read against the last good read: the published rows of the last read whose tariffs were
        complete and not dropped. Kept in memory only; a price trial records nothing. EDS prices every hour of a read with one
        connector, so while a fetch runs the connector is empty and the prices lack tariffs although the attribute may still look
        complete; EDS writes the price and the attribute together, so a lost attribute comes with prices that lack them too. A read
        that lacks a category of tariffs is priced as lost, from the good read's amounts (_dropped). Without a good read, or with too
        few hours to tell, nothing is judged here. A drop of a complete read lasting longer than TARIFF_JUDGE_MAX_DROP is accepted."""
        self._dropped = {}
        memory = self.tariff_memory
        for entity_id in dict.fromkeys(entity for entity in (self.buy_entity_id, self.sell_entity_id) if entity):
            if not self._entity_exists(entity_id) or "tariffs" not in self._get_entity_attr(entity_id):
                continue
            schedule = eds_tariff_schedule(self._get_entity_attr(entity_id)["tariffs"])
            rows = self._all_rows(entity_id)
            good = memory.get(entity_id)
            verdict = self._verdict(good, rows) if good else None
            since = good.get("since") if good else None
            if verdict is not None:
                since = since or self.now
                if self.now - since <= TARIFF_JUDGE_MAX_DROP:
                    self._judge_state(entity_id, "dropped")
                    if self.record_tariff_reads:
                        good["since"] = since
                    self._dropped[entity_id] = {"category": verdict, "fixed": good["fixed"], "grid": good["grid"], "rows": good["rows"], "costs": good["costs"]}
                    continue
                if schedule is None:  # a lost read is no price to accept: its hours are corrected as lost (_corrected_buy)
                    continue
                self._judge_state(entity_id, "accepted")
            elif schedule is None:
                continue
            else:
                self._judge_state(entity_id, "back" if since else None)
            if self.record_tariff_reads:
                memory[entity_id] = self._good_record(rows, schedule)

    def _judge_state(self, entity_id: str, state: str | None) -> None:
        """One log line per change of the judged state of a sensor (not per read). A price trial (record_tariff_reads False) logs nothing."""
        if not self.record_tariff_reads:
            return
        if state is None:
            state = "none"
        if self._judge_logged.get(entity_id, "none") == state:
            return
        self._judge_logged[entity_id] = state
        if state == "dropped":
            _LOGGER.info("%s has no tariffs in its prices while its read is judged a drop (a fetch in progress or a lost attribute): corrected with the tariffs of the last good read", entity_id)
        elif state == "accepted":
            _LOGGER.info("%s has lacked its tariffs for more than 24 hours: the read is taken as its price", entity_id)
        elif state == "back":
            _LOGGER.info("%s has its tariffs again: its prices use them", entity_id)

    def _kept(self, entity_id: str) -> tuple[str, dict] | None:
        """(local date, schedule) of the newest complete tariffs kept for the entity (economy_db records with tariffs, see
        known_tariff_days), when that day is today or at most TARIFF_KEEP_DAYS old. Older records, and any that are not complete
        (older versions kept other shapes), are not used. None too while the attribute has hourly tariffs: the price of such a lost read
        may or may not have tariffs in it, so no kept day can correct it."""
        if not self._hourly_tariffs_empty(entity_id):
            return None  # nothing tells which tariffs are in the price
        table = (self.known_tariff_days or {}).get(entity_id) if isinstance(self.known_tariff_days, dict) else None
        if not isinstance(table, dict):
            return None
        # the newest USABLE day: a damaged, invalid or future record is skipped, never hides the older good ones
        for day_text in sorted((day for day in table if isinstance(day, str)), reverse=True):
            record = table[day_text]
            if not isinstance(record, dict) or not isinstance(record.get("tariffs"), dict):
                continue
            try:
                day = datetime.date.fromisoformat(day_text)
            except ValueError:
                continue
            age = (self.now.date() - day).days
            if age < 0:
                continue
            if age > TARIFF_KEEP_DAYS:
                return None  # sorted: every older day is older still
            schedule = _schedule_of_record(record["tariffs"])
            if schedule is not None:
                return day_text, schedule
        return None

    def _note_tariff_states(self) -> None:
        """One log line when the tariffs of a sensor change state: lost (with the kept day used, or none), and back. Not one per read."""
        for entity_id in dict.fromkeys(entity for entity in (self.buy_entity_id, self.sell_entity_id) if entity):
            state = self._state(entity_id)[0]
            if state == ABSENT or entity_id in self._dropped:  # a judged drop is logged by _judge_state
                continue
            if state == COMPLETE:
                current = COMPLETE
            else:
                kept = self._kept(entity_id)
                current = f"kept {kept[0]}" if kept else "missing"
            previous, self._tariff_logged[entity_id] = self._tariff_logged.get(entity_id, COMPLETE), current
            if current == previous:
                continue
            if current == COMPLETE:
                _LOGGER.info("%s has its tariffs again: its prices use them", entity_id)
            elif current == "missing":
                _LOGGER.warning("%s has empty or incomplete tariffs, and no kept ones can be used: the prices of the hours that need them are left out", entity_id)
            else:
                _LOGGER.info("%s has empty or incomplete tariffs: its prices are corrected with the tariffs of the last complete day kept (%s)", entity_id, current[len("kept "):])

    def get_tariffs(self, hour, day_of_week, timestamp=None) -> dict:
        """The tariffs in the sell sensor's price for the hour. A sensor without tariffs gives zero. One that lost them subtracts what its
        own attribute still shows in its price (_included_tariff_sum: none when empty); the selling costs are get_sell_costs(). Without a
        kept day its sell price is NaN."""
        state, schedule = self._state(self.sell_entity_id)
        if state == ABSENT:
            if self._buy_tariffs_lost_without_kept_day():
                return {key: math.nan for key in _ZERO_TARIFFS}
            return dict(_ZERO_TARIFFS)
        if state == COMPLETE:
            return _tariffs_of_hour(schedule, hour)
        if self._good_judgement(self.sell_entity_id) is not None or self._kept(self.sell_entity_id) is not None:
            return {**_ZERO_TARIFFS, "tariff_sum": self._included_tariff_sum(self.sell_entity_id, hour)}
        return {key: math.nan for key in _ZERO_TARIFFS}

    def _buy_tariffs_lost_without_kept_day(self) -> bool:
        """A raw sell sensor takes its selling costs from the buy sensor: with that sensor's tariffs lost and no kept day there is no cost."""
        return (self._state(self.buy_entity_id)[0] == LOST and self._good_judgement(self.buy_entity_id) is None
                and self._kept(self.buy_entity_id) is None)

    def get_sell_costs(self, hour, day_of_week, timestamp=None) -> dict | None:
        """A sensor without tariffs (raw) includes none, but selling still costs Energinet's net and system tariff: those of the buy
        sensor. A sensor that lost its tariffs has the kept net and system tariff; with no kept day there is no cost (NaN sell price)."""
        state = self._state(self.sell_entity_id)[0]
        if state == ABSENT:
            if self._state(self.buy_entity_id)[0] == LOST:  # the buy sensor's own costs are lost: its good read or kept day gives them
                judged = self._good_judgement(self.buy_entity_id)
                if judged is not None:
                    return dict(judged["costs"])
                kept = self._kept(self.buy_entity_id)
                if kept is None:
                    return None
                return {"transmissions_nettarif": kept[1]["transmissions_nettarif"], "systemtarif": kept[1]["systemtarif"]}
            return eds_sell_costs(self._get_entity_attr(self.buy_entity_id))
        if state == COMPLETE:
            return None
        judged = self._good_judgement(self.sell_entity_id)
        if judged is not None:
            return dict(judged["costs"])
        kept = self._kept(self.sell_entity_id)
        if kept is None:
            return None
        return {"transmissions_nettarif": kept[1]["transmissions_nettarif"], "systemtarif": kept[1]["systemtarif"]}

    def sell_tariff_day(self) -> tuple[str, dict] | None:
        """Today's tariffs of the sell price, kept per day because Energi Data Service does not record its tariffs
        attribute in the recorder: the recorded sell price of an earlier day can only be converted with this record.

        Only when the sell sensor's prices are today's, so attributes from before midnight are never kept as the new
        day's. A sensor with the tariffs attribute: the tariffs in its price per hour, and its net and system tariff as
        the selling costs. A raw sensor (no tariffs attribute): no tariffs in the price, the selling costs from the buy
        sensor. A sensor that lost its tariffs keeps nothing: the kept day stays. Nothing is kept unless every value is a
        number (a missing tariff is never kept as 0)."""
        if not self._entity_exists(self.sell_entity_id):
            return None
        attr = self._get_entity_attr(self.sell_entity_id)
        today = self.now.date()
        if {timestamp.date() for timestamp, _ in self._rows(attr.get("raw_today"))} != {today}:
            return None
        state, in_price = self._state(self.sell_entity_id)
        if state == LOST:
            return None
        if state == COMPLETE:
            costs = {key: in_price[key] for key in ("transmissions_nettarif", "systemtarif")}
        else:
            in_price = None
            costs = eds_sell_costs(self._get_entity_attr(self.buy_entity_id)) if self._entity_exists(self.buy_entity_id) else None
            if costs is None or not all(is_number(value) for value in costs.values()):
                return None
        return today.isoformat(), {"tariffs": in_price, "sell_costs": costs, "sell_fee": self.sell_fee}

    def buy_tariff_day(self) -> tuple[str, dict] | None:
        """Today's tariffs of the buy sensor, kept for the buy prices of a sensor that loses them (_corrected_buy). Not kept
        for a sensor that is also the sell sensor (sell_tariff_day keeps the same tariffs), nor when they are not complete."""
        if not self.buy_entity_id or self.buy_entity_id == self.sell_entity_id or not self._entity_exists(self.buy_entity_id):
            return None
        attr = self._get_entity_attr(self.buy_entity_id)
        today = self.now.date()
        if {timestamp.date() for timestamp, _ in self._rows(attr.get("raw_today"))} != {today}:
            return None
        state, schedule = self._state(self.buy_entity_id)
        if state != COMPLETE:
            return None
        return today.isoformat(), {"tariffs": schedule, "sell_costs": None, "sell_fee": None}

    def sell_price_from_tariff_day(self, moment, price, day) -> float | None:
        """calculate_sell_price() with the tariffs of a sell_tariff_day() record instead of today's attributes."""
        in_price, costs, fee = day.get("tariffs"), day.get("sell_costs"), day.get("sell_fee")
        if not isinstance(costs, dict) or not is_number(fee) or not all(is_number(costs.get(key)) for key in ("transmissions_nettarif", "systemtarif")):
            return None
        if in_price is None:
            tariff = dict(_ZERO_TARIFFS)  # a raw sell sensor: no tariffs in its price
        elif isinstance(in_price, dict) and isinstance(in_price.get("hours"), dict):
            values = [in_price.get("transmissions_nettarif"), in_price.get("systemtarif"), in_price.get("elafgift"), in_price["hours"].get(str(moment.hour))]
            if not all(is_number(value) for value in values):
                return None
            # the same keys and sum (in the same order) as get_tariffs()
            tariff = {"transmissions_nettarif": values[0], "systemtarif": values[1], "elafgift": values[2], "tariffs": values[3], "surcharge": 0.0, "tariff_sum": sum(values)}
        else:
            return None
        return sell_price_parts(price, tariff, costs, abs(fee), self.decimals)[2]


def _decimals(values) -> int:
    """The most decimal places of the numbers (trailing zeros left out): the rounding that EDS applies to prices and tariffs."""
    places = 0
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        text = repr(float(value))
        if "e" in text or "." not in text:
            continue
        places = max(places, len(text.split(".")[1].rstrip("0")))
    return places


def _judge_limits(decimals: int) -> tuple[float, float]:
    """(tolerance, minimum mean amount) of a judgement, in units of the last decimal. Each compared hour carries at most six roundings
    of half a unit (two rounded prices, the tariffs of the amount: 6 half units = 3 units), so 4 units is the tolerance with a little
    to spare; a category must be worth twice that on average to count (every hour must still fit it)."""
    tolerance = 4 * 10 ** -decimals
    return tolerance, 2 * tolerance


def _tariffs_of_hour(schedule: dict, hour) -> dict:
    """The tariffs of one hour from a complete schedule, with the keys and the sum (in the same order) get_tariffs() gives."""
    additional = [schedule["transmissions_nettarif"], schedule["systemtarif"], schedule["elafgift"]]
    tariffs = schedule["hours"][str(hour)]
    return {
        "transmissions_nettarif": additional[0],
        "systemtarif": additional[1],
        "elafgift": additional[2],
        "tariffs": tariffs,
        "surcharge": 0.0,
        "tariff_sum": sum([*additional, tariffs]),
    }


def eds_tariff_schedule(tariffs) -> dict | None:
    """The tariffs attribute of an Energi Data Service sensor as {net, system tariff, elafgift, hours: {"0".."23"}};
    None unless all of it is there as numbers (the keys get_tariffs() reads)."""
    try:
        additional = tariffs["additional_tariffs"]
        hourly = tariffs["tariffs"]
        schedule = {key: additional[key] for key in ("transmissions_nettarif", "systemtarif", "elafgift")}
        hours = {str(hour): hourly[str(hour)] for hour in range(24)}
    except (KeyError, TypeError):
        return None
    if not all(is_number(value) for value in (*schedule.values(), *hours.values())):
        return None
    return {**{key: float(value) for key, value in schedule.items()}, "hours": {key: float(value) for key, value in hours.items()}}


def _schedule_of_record(tariffs) -> dict | None:
    """A kept day's tariffs (the "tariffs" of a kept record: the same shape as eds_tariff_schedule()) with every number as a float;
    None unless all of it is there."""
    try:
        schedule = {key: tariffs[key] for key in ("transmissions_nettarif", "systemtarif", "elafgift")}
        hours = {str(hour): tariffs["hours"][str(hour)] for hour in range(24)}
    except (KeyError, TypeError):
        return None
    if not all(is_number(value) for value in (*schedule.values(), *hours.values())):
        return None
    return {**{key: float(value) for key, value in schedule.items()}, "hours": {key: float(value) for key, value in hours.items()}}


def eds_sell_costs(attributes: dict | None) -> dict[str, float] | None:
    """Energinet's net and system tariff from an Energi Data Service tariffs attribute, else None."""
    try:
        additional = (attributes or {})["tariffs"]["additional_tariffs"]
        return {
            "transmissions_nettarif": float(additional["transmissions_nettarif"]),
            "systemtarif": float(additional["systemtarif"]),
        }
    except (KeyError, TypeError, ValueError):
        return None
