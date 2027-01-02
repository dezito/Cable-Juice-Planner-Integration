"""Shared price helpers and the base provider (the combined provider: combined.py)."""
from __future__ import annotations

import datetime
import logging
import math
from collections.abc import Callable, Mapping
from typing import Any

from ..const import CURRENCY_PRICE_SCALE, PRICE_ADDER_DAY_BETWEEN_DIVIDER, price_decimals, price_scale
from ..management.value_checks import is_price_per_mwh, is_price_per_wh, is_price_subunit
from ..utils.helpers import days_between, reset_time_to_hour, to_local_datetime

_LOGGER = logging.getLogger(__name__)

TARIFF_STATE_KEYS = (
    "stromligning_sell_electricity_tax",
    "stromligning_sell_nettariff",
    "stromligning_sell_systemtariff",
    "stromligning_sell_surcharge",
)

_ZERO_TARIFFS = {
    "transmissions_nettarif": 0.0,
    "systemtarif": 0.0,
    "elafgift": 0.0,
    "tariffs": 0.0,
    "surcharge": 0.0,
    "tariff_sum": 0.0,
}


# hass.states.get (or anything returning an object with .state and .attributes, or None)
GetState = Callable[[str], Any]


def sell_adder_sign(config: dict) -> float:
    """+1 or -1: how the forecast adder moves a SELL price so that a sale is worth less.

    A sold kWh is worth the hourly sell price, so a forecast sell price gets the adder subtracted (-1). With a
    fixed solar sell price (production_price != -1) it is worth fixed price minus the hourly price, so the
    hourly price has to be raised (+1) to make the sale worth less.
    """
    try:
        return 1.0 if float(config["solar"]["production_price"]) != -1.0 else -1.0
    except (TypeError, ValueError):
        # not a number: like the default (-1, no fixed price), so the buy prices still work
        return -1.0


def _naive(timestamp):
    return timestamp.replace(tzinfo=None) if isinstance(timestamp, datetime.datetime) else timestamp


def price_timestamp(value, tz: datetime.tzinfo | None = None):
    """The start of a price row from an entity attribute (ISO string or datetime) as naive local time.

    An aware timestamp, with any offset (UTC from Nord Pool, EPEX, ...), is converted to tz (Home Assistant's
    time zone) before the offset is dropped; a naive one is taken as local time already. Without a tz the offset
    is just dropped. Anything that is no timestamp is returned unchanged (the providers skip such rows).
    """
    return to_local_datetime(value, tz)


def is_number(value) -> bool:
    """A usable price: a finite number (not None, text, a bool, NaN or infinity)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def price_unit_divisor(unit) -> float:
    """What the numbers of a price sensor are divided by to get the price per kWh: 1000 for a price per MWh, else 1."""
    return 1000.0 if is_price_per_mwh(unit) else 1.0


def _is_subunit_code(currency: str) -> bool:
    """GBp, EUr...: an ISO code of the table with a lower-case last letter (the currency code spelled as its subunit)."""
    return len(currency) > 1 and currency[:-1].isupper() and currency[-1].islower() and currency.upper() in CURRENCY_PRICE_SCALE


WATTCAST_BUY_KEY = "wattcast_buy_entity_id"
WATTCAST_FORECAST_KEY = "wattcast_forecast_entity_id"


def price_unit_error(key: str, unit: Any) -> bool:
    """A price sensor whose unit makes its prices 100 or 1000 times off: a price in a subunit of the currency (ct/kWh,
    p/kWh) on any price key, a price per MWh or per Wh on an Energi Data Service, Spot Forecast, Elprisprognos, EPEX Spot, GE-Spot, Octopus or Nord Pool key (Energy Price Forecast converts its own
    price per MWh, see price_unit_divisor(); a price per Wh is wrong there too)."""
    if key == WATTCAST_BUY_KEY:
        # Wattcast gives ct/kWh (euro) and nothing else: that unit is its own and known, any other is wrong
        return isinstance(unit, str) and bool(unit.strip()) and unit.strip().lower() != "ct/kwh"
    if key.startswith("energypriceforecast_"):
        return is_price_subunit(unit) or is_price_per_wh(unit)  # it converts a price per MWh itself, never one per Wh
    return is_price_subunit(unit) or (key.startswith(("energidataservice_", "spotforecast_", "elprognos_", "epexspot_", "gespot_", "octopus_", "nordpool_")) and (is_price_per_mwh(unit) or is_price_per_wh(unit)))


def sell_price_parts(price: float, tariff: Mapping, costs: Mapping, sell_fee: float, decimals: int = 2) -> tuple[float, float, float]:
    """The sell price formula (see calculate_sell_price): (price without the tariffs in it, selling costs, sell price).

    decimals: what the sell price is rounded to (price_decimals of the config)."""
    raw_price = price - tariff["tariff_sum"]
    sell_tariffs = sum((sell_fee, costs["transmissions_nettarif"], costs["systemtarif"]))
    return raw_price, sell_tariffs, round(raw_price - sell_tariffs, decimals)


class BasePriceProvider:
    source_name = "base"
    display_name = ""
    # config key of the buy price entity
    buy_key = ""
    # the countries (ISO 3166-1 alpha-2) the provider gives prices in (None: any, it has its own list), and whether it gives a forecast
    countries: frozenset[str] | None = None
    has_forecast = True
    # the countries where the provider has been seen to work with real data: the price page names the others as not confirmed yet.
    # A country is added only by hand, when someone has seen it work; a passed self test alone does not do it
    confirmed_countries: frozenset[str] = frozenset()
    # whether the recorded state of its sensor is a buy price (the economy and the price history read it); the wholesale sensors are not
    records_history = True

    def __init__(self, config: dict) -> None:
        prices_config = config.get("prices", {})
        self.entity_ids = dict(prices_config.get("entity_ids", {}))
        self.refund = abs(prices_config.get("refund", 0.0))
        self.sell_fee = abs(prices_config.get("sell_fee", 0.0))
        self.sell_adder_sign = sell_adder_sign(config)
        # the money limits are for kroner: prices in another currency scale them (const/base.py price_scale)
        self.price_scale = price_scale(config)
        self.decimals = price_decimals(config)
        self.buy_real_prices: dict = {}
        self.buy_forecast_prices: dict = {}
        self.sell_real_prices: dict = {}
        self.sell_forecast_prices: dict = {}
        self.sell_price_details: dict = {}
        # {local date: record} of this provider's price sensors, kept by the engine (CombinedPriceProvider.set_known_tariff_days): the
        # tariffs a sensor that lost them is priced with (Energi Data Service)
        self.known_tariff_days: dict = {}
        # the starts of the real prices made with kept tariffs instead of the sensor's own (see _combine: "corrected")
        self.corrected_buy_starts: set = set()
        self.corrected_sell_starts: set = set()
        self.shared_data: dict = {"attributes": {}, "values": {}, "version": 0}
        self.now = datetime.datetime.now().replace(microsecond=0)
        # Home Assistant's time zone (set_now): the offset of a price row is converted to it, see price_timestamp()
        self.tz: datetime.tzinfo | None = None
        self._wrong_unit_logged: set[str] = set()

    @staticmethod
    def get_price_at_timestamp(prices: dict, timestamp):
        """Latest price at or before timestamp on the same day."""
        if not prices:
            return None
        timestamp = _naive(timestamp)
        best = None
        for start in prices:
            start = _naive(start)
            if start.date() == timestamp.date() and start <= timestamp:
                if best is None or start > best:
                    best = start
        if best is None:
            return None
        return {"price_timestamp": best, "price": prices[best]}

    def update_prices(self) -> None:
        old_details = self.sell_price_details
        self.sell_price_details = {}
        try:
            buy_real = self._load_buy_real_prices()
            buy_forecast = self._load_buy_forecast_prices()
            sell_real = self._load_sell_real_prices()
            sell_forecast = self._load_sell_forecast_prices()
        except Exception:
            self.sell_price_details = old_details
            raise
        self.buy_real_prices = buy_real
        self.buy_forecast_prices = buy_forecast
        self.sell_real_prices = sell_real
        self.sell_forecast_prices = sell_forecast

    def _entity_exists(self, entity_id) -> bool:
        return bool(entity_id) and entity_id in self.shared_data["attributes"]

    def _get_entity_attr(self, entity_id) -> dict:
        return self.shared_data["attributes"].get(entity_id, {})

    def _wrong_unit(self, entity_id: str) -> bool:
        """A price sensor whose unit makes its prices 100 or 1000 times too large (price_unit_error) gives no prices at all, so
        the next provider or the stored prices fill in, never a price that is too high. The price page refuses such a sensor;
        this is for one whose unit changed later."""
        unit = self._get_entity_attr(entity_id).get("unit_of_measurement")
        if not price_unit_error(self.buy_key, unit):
            self._wrong_unit_logged.discard(entity_id)
            return False
        if entity_id not in self._wrong_unit_logged:
            self._wrong_unit_logged.add(entity_id)
            _LOGGER.warning("%s gives its price in %s, not per kWh in the currency: its prices are not used", entity_id, unit)
        return True

    def _get_cached_entity_state(self, entity_id):
        """The number the snapshot kept for a tariff sensor; None when it kept none (the snapshot gives NaN for a selected sensor
        without a number, so None is a sensor that is not in it at all). Never 0: a missing tariff is unknown, not free."""
        return self.shared_data["values"].get(entity_id)

    def get_buy_real_prices(self):
        return self.buy_real_prices

    def get_buy_forecast_prices(self):
        return self.buy_forecast_prices

    def get_sell_real_prices(self):
        return self.sell_real_prices

    def get_sell_forecast_prices(self):
        return self.sell_forecast_prices

    def get_buy_price_entity_id(self) -> str:
        return ""

    def get_sell_price_entity_id(self) -> str:
        """The entity whose recorded history is the provider's sell price (empty when there is no single one)."""
        return ""

    def _load_buy_real_prices(self):
        raise NotImplementedError

    def _load_buy_forecast_prices(self):
        return {}

    def _load_sell_real_prices(self):
        raise NotImplementedError

    def _load_sell_forecast_prices(self):
        return {}

    def get_tariffs(self, hour, day_of_week, timestamp=None) -> dict:
        raise NotImplementedError

    def _forecast_adder(self, timestamp, sell: bool = False) -> float:
        """Forecast prices get a small penalty per day ahead to prefer known prices.

        A forecast buy price is dearer, and a sale at a forecast sell price is worth less (sell_adder_sign)."""
        adder = days_between(reset_time_to_hour(self.now), timestamp) / PRICE_ADDER_DAY_BETWEEN_DIVIDER * self.price_scale
        return adder * self.sell_adder_sign if sell else adder

    def get_sell_costs(self, hour, day_of_week, timestamp=None) -> dict | None:
        """The net and system tariff paid when selling, None = those of get_tariffs()
        (a raw sell price includes no tariffs, but selling still costs these)."""
        return None

    def calculate_sell_price(self, timestamp, price) -> float:
        """Sell price: every tariff, tax and surcharge in the price is subtracted (leaving the spot
        price), and then what selling a kWh costs: the sell fee plus Energinet's net and system tariff."""
        timestamp = _naive(timestamp)
        tariff = self.get_tariffs(timestamp.hour, timestamp.weekday(), timestamp=timestamp)
        sell_costs = self.get_sell_costs(timestamp.hour, timestamp.weekday(), timestamp=timestamp)
        costs = tariff if sell_costs is None else sell_costs
        raw_price, sell_tariffs, sell_price = sell_price_parts(price, tariff, costs, self.sell_fee, self.decimals)
        self.sell_price_details[timestamp] = {
            "price": price,
            "price_timestamp": timestamp,
            "transmissions_nettarif": tariff["transmissions_nettarif"],
            "systemtarif": tariff["systemtarif"],
            "elafgift": tariff["elafgift"],
            "tariffs": tariff["tariffs"],
            "surcharge": tariff["surcharge"],
            "tariff_sum": tariff["tariff_sum"],
            "raw_price": raw_price,
            "sell_fee": self.sell_fee,
            "sell_transmissions_nettarif": costs["transmissions_nettarif"],
            "sell_systemtarif": costs["systemtarif"],
            "sell_tariffs": sell_tariffs,
            "solar_sell_price": sell_price,
        }
        return sell_price

    def sell_tariff_day(self) -> tuple[str, dict] | None:
        """(local date, record) of the tariffs the sell price of today is converted with, to keep for converting the
        recorded sell price of this day later (sell_price_from_tariff_day). None when today's tariffs are not known
        in full: a provider without a recorded sell entity, or one whose tariffs could be another day's."""
        return None

    def sell_price_from_tariff_day(self, moment: datetime.datetime, price: float, day: Mapping) -> float | None:
        """The sell price of a recorded price at the local moment, with the tariffs kept for its day
        (sell_tariff_day()); the same formula as calculate_sell_price(). None when the record can't convert it."""
        return None

    @staticmethod
    def _periods_in_hour(prices: dict, timestamp) -> int:
        hour_start = _naive(timestamp).replace(minute=0, second=0, microsecond=0)
        hour_end = hour_start + datetime.timedelta(hours=1)
        return sum(1 for start in prices if hour_start <= _naive(start) < hour_end)
