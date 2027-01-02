"""Every price of the integration, from all the configured price providers."""
from __future__ import annotations

import datetime
import logging
import math
from collections.abc import Mapping
from typing import Any

from ..const import ENTITY_UNAVAILABLE_STATES, PRICE_ADDER_DAY_BETWEEN_DIVIDER
from ..management.value_checks import price_unit_wrong
from ..utils.helpers import days_between, float_or_none, reset_time_to_hour
from .verification import check_provider, sensor_keys
from .intervals import common_interval_minutes, interval_slots, price_interval_at, provider_intervals
from .base import (
    TARIFF_STATE_KEYS,
    WATTCAST_BUY_KEY,
    WATTCAST_FORECAST_KEY,
    _ZERO_TARIFFS,
    BasePriceProvider,
    GetState,
    is_number,
    _naive,
    price_unit_divisor,
    price_unit_error,
)

_LOGGER = logging.getLogger(__name__)


class CombinedPriceProvider(BasePriceProvider):
    """Every price of the integration, from the configured providers in PRICE_PROVIDER_PRIORITY
    order (Strømligning before Energi Data Service).

    For each timestamp the first provider with a price wins, and real prices always win over
    forecasts. The rest of the integration only asks this class: the coordinator which
    entities to read (snapshot, recorded history), the engine the prices.

    The Home Assistant side methods only read the configuration, so the coordinator can call
    them on the event loop while the worker updates the prices.
    """

    source_name = "combined"

    def __init__(self, config: dict, providers: list[BasePriceProvider]) -> None:
        super().__init__(config)
        self.providers = providers
        # the self test of the providers (check_providers): the country, the price entities without a usable state, the providers whose last update failed
        self.country = config.get("prices", {}).get("country") or "DK"
        self.unavailable: set[str] = set()
        self.failed_providers: set[str] = set()
        self.processed_version = -1
        self.buy_prices: dict = {}
        self.sell_prices: dict = {}
        self.buy_price_sources: dict = {}
        self.sell_price_sources: dict = {}
        self.last_update = None
        for provider in providers:
            provider.shared_data = self.shared_data

    # Home Assistant side ------------------------------------------------- #

    def price_entity_ids(self) -> list[str]:
        """Every configured price entity (each once)."""
        return list(dict.fromkeys(entity_id for entity_id in self.entity_ids.values() if entity_id))

    def price_unit_problems(self, get_state: GetState) -> tuple[list[tuple[str, str]], bool]:
        """The configured price entities in a unit the prices are not read in: (entity id, unit) of each, and whether every entity
        was judged. A state that is missing, or unavailable or unknown without a unit, is not judged.

        A price sensor is judged by the rules of the key it is configured under (price_unit_error: Energy Price Forecast converts its
        own price per MWh, Wattcast gives ct/kWh); any other entity of a price integration (Strømligning's and Octopus Energy's sensors,
        the tariffs) by its unit alone (price_unit_wrong). Wattcast's forecast sensor has a unit of its own that its provider checks."""
        from .currency import PRICE_SENSOR_KEYS  # noqa: PLC0415 (currency.py imports this module)

        def wrong(key: str, unit: Any) -> bool:
            if key in PRICE_SENSOR_KEYS:
                return price_unit_error(key, unit)
            return price_unit_wrong(unit)

        keys_of: dict[str, list[str]] = {}
        for key, entity_id in self.entity_ids.items():
            if entity_id:
                keys_of.setdefault(entity_id, []).append(key)
        problems: list[tuple[str, str]] = []
        judged = True
        for entity_id, keys in keys_of.items():
            if keys == [WATTCAST_FORECAST_KEY]:
                continue  # its provider checks its unit: it neither names a repair nor keeps one open
            state = get_state(entity_id)
            if state is None:
                judged = False
                continue
            unit = state.attributes.get("unit_of_measurement")
            if unit is None and state.state in ENTITY_UNAVAILABLE_STATES:
                judged = False
                continue
            if any(wrong(key, unit) for key in keys):
                problems.append((entity_id, unit))
        return problems, judged

    def buy_price_entity_ids(self) -> list[str]:
        """The buy price entities of the providers, in priority order."""
        return [entity_id for entity_id in (p.get_buy_price_entity_id() for p in self.providers if p.records_history) if entity_id]

    def snapshot(self, get_state: GetState) -> dict:
        """The price entities for set_snapshot(): {"attributes": {...}, "values": {...}, "unavailable": [the entities without a usable state]}."""
        attributes: dict[str, dict] = {}
        values: dict[str, float] = {}
        unavailable: list[str] = []
        tariff_entities = {self.entity_ids.get(key) for key in TARIFF_STATE_KEYS} - {None, ""}
        for entity_id in self.price_entity_ids():
            state = get_state(entity_id)
            if state is None or getattr(state, "state", None) in ("unavailable", "unknown"):
                unavailable.append(entity_id)  # the self test of the providers can't judge it
            if state is None:
                if entity_id in tariff_entities:
                    values[entity_id] = math.nan  # a selected tariff sensor that is gone: the tariff is unknown, not 0
                continue
            attributes[entity_id] = dict(state.attributes)
            if entity_id in tariff_entities:
                value = float_or_none(state.state)
                # unavailable, unknown or text: the tariff is unknown, not 0. NaN (like NaN or infinity from the sensor itself)
                # gives a sell price that is dropped (_combine), not a too high one
                values[entity_id] = value if value is not None else math.nan
        return {"attributes": attributes, "values": values, "unavailable": unavailable}


    def tariff_values_missing(self, new: dict | None) -> bool:
        """A tariff value (a sensor's number, e.g. a sell tariff sensor) the stored snapshot had is missing now, or is not a number:
        the sell prices would be too high without it, so a read that lacks it is not stored (engine price_trial). An Energi Data
        Service sensor that lost the tariffs in its attributes is NOT a value loss: it is judged on its corrected prices.

        The stored snapshot is shared_data (the last stored read); new is the snapshot of the trial ({"attributes": ..., "values": ...})."""
        stored, new = self.shared_data or {}, new or {}
        new_values = new.get("values") or {}
        for key, value in (stored.get("values") or {}).items():
            # a tariff sensor that gave no number at the last read (nan) is no loss; one that gave a number now gives none
            if is_number(value) and not is_number(new_values.get(key)):
                return True
        return False

    def tariff_lost_starts(self) -> set:
        """The hours whose buy price is left out of the read because its Energi Data Service tariffs are lost (the providers' own)."""
        starts: set = set()
        for provider in self.providers:
            if hasattr(provider, "tariff_lost_starts"):
                starts |= provider.tariff_lost_starts()
        return starts

    def has_unknown_tariff(self, get_state: GetState) -> bool:
        """True while a tariff sensor you selected gives no number (snapshot() has NaN for it): the sell prices that need it are dropped."""
        return any(math.isnan(value) for value in self.snapshot(get_state)["values"].values())

    def price_unit_divisors(self, get_state: GetState) -> dict[str, float | None]:
        """{entity_id: divisor} of the Energy Price Forecast, Energi Data Service, EPEX Spot, GE-Spot and Nord Pool sensors whose recorded history (the statistics
        and states of the sensor itself) is not a price per kWh as it is: 1000.0 for a price per MWh of Energy Price Forecast, and
        None where the history is left out, never read as kWh: an Energy Price Forecast sensor that is not in Home Assistant (its
        unit is not known) and a sensor whose unit makes its prices 100 or 1000 times too large (price_unit_error: ct/kWh, or per
        MWh for Energi Data Service). The unit is the sensor's unit now; the recorder keeps no unit for the states, so a sensor
        that changed its unit has its old history read in the new one."""
        divisors: dict[str, float | None] = {}
        for provider in self.providers:
            source = getattr(provider, "source_name", "")
            if source not in ("energypriceforecast", "energidataservice", "epexspot", "gespot", "nordpool"):
                continue
            for entity_id in (provider.buy_entity_id, provider.sell_entity_id):
                if not entity_id:
                    continue
                state = get_state(entity_id)
                if state is None:
                    if source == "energypriceforecast":
                        divisors[entity_id] = None
                    continue
                unit = getattr(state, "attributes", {}).get("unit_of_measurement")
                if price_unit_error(provider.buy_key, unit):
                    divisors[entity_id] = None
                elif source == "energypriceforecast" and (divisor := price_unit_divisor(unit)) != 1.0:
                    divisors[entity_id] = divisor
        return divisors

    def sell_price_entity_ids(self) -> list[str]:
        """The sell price entities of the providers that have one, in priority order."""
        return list(dict.fromkeys(entity_id for entity_id in (p.get_sell_price_entity_id() for p in self.providers if p.records_history) if entity_id))

    def combine_history(self, history: Mapping[str, Mapping]) -> dict:
        """Recorded buy prices {entity_id: {timestamp: price}} -> {timestamp: price}: per
        timestamp the price of the first provider that has one."""
        combined: dict = {}
        for entity_id in self.buy_price_entity_ids():
            for timestamp, price in (history.get(entity_id) or {}).items():
                combined.setdefault(timestamp, price)
        return combined

    # prices (worker) ----------------------------------------------------- #

    def check_providers(self, now: datetime.datetime, tz: datetime.tzinfo | None = None) -> dict[str, dict]:
        """The self test of every configured provider on its own prices (prices/verification.py), by provider name. It only reads."""
        from .currency import PRICE_SENSOR_KEYS  # noqa: PLC0415 (currency.py imports this module)

        def unit_error(key: str, unit: Any) -> bool:
            if key == WATTCAST_BUY_KEY and not unit:
                return True  # Wattcast's provider takes ct/kWh and nothing else
            # as price_unit_problems judges it: a price sensor by the rules of its key, any other (Strømligning's) by its unit
            return price_unit_error(key, unit) if key in PRICE_SENSOR_KEYS else price_unit_wrong(unit)

        return {
            provider.source_name: check_provider(
                provider, self.country, now, tz, self.entity_ids, self.shared_data["attributes"], self.unavailable,
                provider.source_name in self.failed_providers, unit_error,
            )
            for provider in self.providers
        }

    def set_now(self, now: datetime.datetime, tz: datetime.tzinfo | None = None) -> None:
        """now: local time without tzinfo; tz: Home Assistant's time zone (None = drop the offset of a price row as it is)."""
        self.now = now
        self.tz = tz
        for provider in self.providers:
            provider.now = now
            provider.tz = tz

    def set_known_tariff_days(self, days) -> None:
        """The tariffs kept per price sensor, the engine's economy_db["sell_tariff_days"] ({entity: {local date: record}}), given to
        every provider before it reads its prices: a sensor that lost its tariffs is priced with the last complete day kept for it."""
        for provider in self.providers:
            provider.known_tariff_days = days if isinstance(days, dict) else {}

    def set_tariff_memory(self, memory: dict, record: bool = True) -> None:
        """The good reads of the price sensors (the engine's memory, energidataservice._judge_tariffs), given to every provider. A trial
        judges on them but records nothing (record=False)."""
        for provider in self.providers:
            provider.tariff_memory = memory if isinstance(memory, dict) else {}
            provider.record_tariff_reads = record

    def set_snapshot(self, price_data: dict) -> None:
        """New HA snapshot (replaces _update_shared_price_data)."""
        self.shared_data["attributes"] = dict(price_data.get("attributes", {}))
        self.shared_data["values"] = dict(price_data.get("values", {}))
        self.unavailable = set(price_data.get("unavailable", ()))
        self.shared_data["version"] += 1

    def update_prices(self, force=False) -> None:
        self._sync_prices()

    def _sync_prices(self) -> None:
        if self.processed_version == self.shared_data["version"] or self.shared_data["version"] == 0:
            return
        failed: set[str] = set()
        for provider in self.providers:
            try:
                provider.update_prices()
            except Exception as err:  # noqa: BLE001
                failed.add(provider.source_name)
                _LOGGER.warning("Can't update prices from %s: %s %s", provider.source_name, err, type(err))
        self.failed_providers = failed
        self.buy_prices, self.buy_real_prices, self.buy_price_sources, _ = self._combine_or_empty("buy")
        self.sell_prices, self.sell_real_prices, self.sell_price_sources, self.sell_price_details = self._combine_or_empty("sell")
        self._apply_sells_nothing()
        self.last_update = self.now
        self.processed_version = self.shared_data["version"]

    def prices_loaded(self) -> bool:
        """Whether a price snapshot has arrived (before it, no prices is just the start; after it, no online prices is a problem)."""
        return self.shared_data["version"] != 0

    def sell_sensor_chosen(self) -> bool:
        """Whether the user chose a sell price sensor: without one the sell price is made from the buy price, and has nothing to miss."""
        if any(getattr(provider, "sells_nothing", False) for provider in self.providers):
            return False
        return any(self.entity_ids.get(sensor_keys(provider.source_name, provider.buy_key)[1]) for provider in self.providers)

    def _combine_or_empty(self, kind: str) -> tuple[dict, dict, dict, dict]:
        """_combine, but no prices at all (every sensor of the kind is down or in the wrong unit) is an empty result, not an error:
        the prices of the other kind stay, and the engine falls back to the cached prices and the price history (get_hour_prices)."""
        try:
            return self._combine(kind)
        except ValueError as err:
            _LOGGER.warning("No %s prices from the configured price providers: %s", kind, err)
            return {}, {}, {}, {}

    def _apply_sells_nothing(self) -> None:
        """A provider that says a sale is worth nothing (Octopus without an export tariff) makes it so in every hour of the buy prices: the sell
        prices of a provider with a forecast, for the days after tomorrow, are not a price this user can get."""
        provider = next((p for p in self.providers if getattr(p, "sells_nothing", False)), None)
        if provider is None or not self.buy_prices:
            return
        self.sell_prices = {timestamp: round(provider.calculate_sell_price(timestamp, 0.0), self.decimals) for timestamp in self.buy_prices}
        self.sell_real_prices = {timestamp: self.sell_prices[timestamp] for timestamp in self.buy_real_prices}
        self.sell_price_sources = {timestamp: f"{provider.source_name}:{'real' if timestamp in self.buy_real_prices else 'forecast'}" for timestamp in self.buy_prices}
        self.sell_price_details = {timestamp: provider.sell_price_details[timestamp].copy() for timestamp in self.buy_prices if timestamp in provider.sell_price_details}

    def _combine(self, kind: str) -> tuple[dict, dict, dict, dict]:
        """The prices of every provider on one common interval (the finest all of them fit on).

        A provider's price covers the interval to its next timestamp (an hourly price the whole hour) and is
        repeated over every slot of it. Per slot the first provider with a real price wins, then the first with a
        forecast, so one hour never gets a falsely cheap quarter from an hourly price next to another provider's
        quarters. A price that is no finite number covers its slots without a price, so another provider fills them."""
        prices: dict = {}
        real_prices: dict = {}
        sources: dict = {}
        details: dict = {}
        sell = kind == "sell"
        layers = []
        for provider in self.providers:
            entries: dict = {}
            real_starts: set = set()
            for label in ("forecast", "real"):
                try:
                    for timestamp, price in getattr(provider, f"get_{kind}_{label}_prices")().items():
                        timestamp = _naive(timestamp)
                        if label == "real" and not is_number(price) and is_number(entries.get(timestamp)):
                            continue  # a real price that is no number leaves the provider's forecast for it, as before
                        entries[timestamp] = price
                        if label == "real":
                            real_starts.add(timestamp)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Can't get %s prices from %s: %s %s", label, provider.source_name, err, type(err))
            try:
                layers.append((provider, provider_intervals(entries), real_starts))
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Can't read the %s prices of %s: %s %s", kind, provider.source_name, err, type(err))
        grid = common_interval_minutes(end - start for _provider, intervals, _real in layers for start, end, _price in intervals)
        for want_real in (True, False):
            label = "real" if want_real else "forecast"
            for provider, intervals, real_starts in layers:
                for start, end, price in intervals:
                    if (start in real_starts) != want_real or not is_number(price):
                        continue  # NaN/infinity is no price: the slots get another provider's price, else the price history's, else none
                    price = round(price, self.decimals)
                    for slot in interval_slots(start, end, grid):
                        if slot in prices:
                            continue
                        prices[slot] = price
                        if want_real:
                            real_prices[slot] = price
                        # a real price made with tariffs that were kept (not the sensor's own): "corrected", never stored as published
                        corrected = want_real and start in getattr(provider, f"corrected_{kind}_starts", ())
                        sources[slot] = f"{provider.source_name}:{'corrected' if corrected else label}"
                        if sell and start in provider.sell_price_details:
                            details[slot] = provider.sell_price_details[start].copy()
        if not prices:
            raise ValueError("No prices available from configured price providers")
        return (
            dict(sorted(prices.items())),
            dict(sorted(real_prices.items())),
            dict(sorted(sources.items())),
            dict(sorted(details.items())),
        )

    def get_buy_prices(self) -> dict:
        self._sync_prices()
        return self.buy_prices

    def buy_price_missing_at(self, moment: datetime.datetime) -> bool | None:
        """Whether no provider has a buy price (real or forecast) for the interval of moment, a local time without zone.

        None when that is not judged: no price snapshot yet (the start), or the hour's tariffs are lost at Energi Data Service
        (its own case: the hour is left out of the read on purpose, and the price history fills it). Only reads the prices."""
        if not self.prices_loaded():
            return None
        if self.processed_version != self.shared_data["version"]:
            return None  # out of date: the event loop must not update the prices here (the next update does)
        moment = moment.replace(tzinfo=None)
        lost = self.tariff_lost_starts()
        hour_start = moment.replace(minute=0, second=0, microsecond=0)
        interval = price_interval_at(self.buy_prices, moment)
        if hour_start in lost or (interval is not None and interval[0] in lost):
            return None
        if interval is None:
            return True
        return not is_number(interval[2])

    def get_sell_prices(self) -> dict:
        self._sync_prices()
        return self.sell_prices

    def get_buy_real_prices(self) -> dict:
        self._sync_prices()
        return self.buy_real_prices

    def get_sell_real_prices(self) -> dict:
        self._sync_prices()
        return self.sell_real_prices

    def get_buy_forecast_prices(self, adder: bool = True) -> dict:
        """The forecast buy prices; adder=False without the penalty per day ahead the providers
        add to prefer known prices."""
        self._sync_prices()
        return self._forecast(self.buy_prices, self.buy_price_sources, adder, 1.0)

    def get_sell_forecast_prices(self, adder: bool = True) -> dict:
        """The forecast sell prices; adder=False without the penalty (which makes a sale worth less)."""
        self._sync_prices()
        return self._forecast(self.sell_prices, self.sell_price_sources, adder, self.sell_adder_sign)

    def _forecast(self, prices: dict, sources: dict, adder: bool, sign: float) -> dict:
        current_hour = reset_time_to_hour(self.now)
        return {
            timestamp: price if adder else price - sign * days_between(current_hour, timestamp) / PRICE_ADDER_DAY_BETWEEN_DIVIDER * self.price_scale
            for timestamp, price in prices.items()
            if str(sources.get(timestamp, "")).endswith(":forecast")
        }

    def get_price_sources(self, sell_prices: bool = False) -> dict:
        """{timestamp: "<provider>:real" or "<provider>:forecast"}. Shared - do not modify."""
        self._sync_prices()
        return self.sell_price_sources if sell_prices else self.buy_price_sources

    def price_source(self, timestamp, sell_prices: bool = False) -> str:
        """The source ("<provider>:real", "<provider>:forecast" or "") of the price at exactly timestamp."""
        return self.get_price_sources(sell_prices).get(_naive(timestamp), "")

    def is_forecast(self, timestamp, sell_prices: bool = False) -> bool:
        return self.price_source(timestamp, sell_prices).endswith(":forecast")

    def get_buy_price(self, timestamp=None) -> float:
        self._sync_prices()
        timestamp = _naive(timestamp if timestamp is not None else self.now)
        # the real price, else the forecast of the hour (e.g. after midnight before the next price update): a missing price
        # would book the charging at 0
        result = self.get_price_at_timestamp(self.buy_prices, timestamp)
        if result is None:
            raise ValueError(f"No buy price available for {timestamp}")
        return result["price"]

    def get_sell_price(self, timestamp=None) -> dict:
        self._sync_prices()
        timestamp = _naive(timestamp if timestamp is not None else self.now)
        result = self.get_price_at_timestamp(self.sell_prices, timestamp)
        if result is None:
            raise ValueError(f"No sell price available for {timestamp}")
        start = result["price_timestamp"]
        details = self.sell_price_details.get(start)
        if details is None:
            return {"price": result["price"], "details": {"price_timestamp": start, "solar_sell_price": result["price"]}}
        return {"price": result["price"], "details": details.copy()}

    def buy_prices_available(self) -> bool:
        self._sync_prices()
        return bool(self.buy_prices)

    def get_buy_price_entity_id(self) -> str:
        return ", ".join(provider.get_buy_price_entity_id() for provider in self.providers if provider.get_buy_price_entity_id())

    def get_tariffs(self, hour, day_of_week, timestamp=None) -> dict:
        self._sync_prices()
        if timestamp is None:
            timestamp = self.now.replace(hour=hour, minute=0, second=0, microsecond=0)
        result = self.get_price_at_timestamp(self.sell_price_details, _naive(timestamp))
        if result is not None:
            details = result["price"]
            return {key: details.get(key, 0.0) for key in _ZERO_TARIFFS}
        return dict(_ZERO_TARIFFS)

    def sell_tariff_days(self) -> dict[str, tuple[str, dict]]:
        """{sell entity: (local date, record)}: today's tariffs of the sell price of every provider with a recorded
        sell entity that knows them in full (see BasePriceProvider.sell_tariff_day)."""
        days: dict[str, tuple[str, dict]] = {}
        for provider in self.providers:
            entity_id = provider.get_sell_price_entity_id()
            if not entity_id or entity_id in days:
                continue
            try:
                day = provider.sell_tariff_day()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Can't read today's sell tariffs from %s: %s %s", provider.source_name, err, type(err))
                continue
            if day is not None:
                days[entity_id] = day
        return days

    def buy_tariff_days(self) -> dict[str, tuple[str, dict]]:
        """{buy entity: (local date, record)} of today's tariffs of each buy sensor that keeps them (BasePriceProvider.buy_tariff_day),
        for pricing a buy sensor that loses them later (set_known_tariff_days)."""
        days: dict[str, tuple[str, dict]] = {}
        for provider in self.providers:
            entity_id = provider.get_buy_price_entity_id()
            if not entity_id or entity_id in days or not hasattr(provider, "buy_tariff_day"):
                continue
            try:
                day = provider.buy_tariff_day()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Can't read today's buy tariffs from %s: %s %s", provider.source_name, err, type(err))
                continue
            if day is not None:
                days[entity_id] = day
        return days

    def without_corrected(self, prices: dict, sell_prices: bool = False) -> dict:
        """The prices without the corrected ones (made with kept tariffs, see _combine): what is stored as published prices."""
        sources = self.get_price_sources(sell_prices)
        return {timestamp: price for timestamp, price in prices.items() if not str(sources.get(timestamp, "")).endswith(":corrected")}

    def convert_recorded_sell_price(self, entity_id: str, moment: datetime.datetime, price: float, day: Any) -> float | None:
        """A recorded price of the sell entity at the local moment as the sell price, with the tariffs kept for its
        day (a record of sell_tariff_days()). None without such a record: never with another day's tariffs or none."""
        provider = next((p for p in self.providers if p.get_sell_price_entity_id() == entity_id), None) if entity_id else None
        if provider is None or not isinstance(day, Mapping) or not is_number(price):
            return None
        try:
            value = provider.sell_price_from_tariff_day(_naive(moment), price, day)
        except Exception:  # noqa: BLE001
            return None
        return value if is_number(value) else None

    def get_buy_periods_in_hour(self, timestamp) -> int:
        self._sync_prices()
        return self._periods_in_hour(self.buy_real_prices, timestamp) or 1

    def get_sell_periods_in_hour(self, timestamp) -> int:
        self._sync_prices()
        return self._periods_in_hour(self.sell_real_prices, timestamp) or 1

    def get_current_price_timestamp(self, timestamp=None, sell_prices: bool = False):
        self._sync_prices()
        timestamp = _naive(timestamp if timestamp is not None else self.now)
        result = self.get_price_at_timestamp(self.sell_real_prices if sell_prices else self.buy_real_prices, timestamp)
        return None if result is None else result["price_timestamp"]
