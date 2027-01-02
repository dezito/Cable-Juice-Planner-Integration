"""The health checks of units and values: a unit the code cannot read, a power in kW, a share for a percentage, a price in a subunit."""
from __future__ import annotations

# ruff: noqa: F811 - the fixtures come from health_helpers.py (pytest needs them by name)
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.engine.history.history import _CONVERSION_FACTORS
from custom_components.cable_juice_planner.management import health_checks
from custom_components.cable_juice_planner.management.health_checks import (
    ISSUE_BATTERY_FRACTION,
    ISSUE_POWER_UNIT,
    ISSUE_PRICE_SCALE,
    ISSUE_UNITS,
    store_key,
)
from custom_components.cable_juice_planner.prices.combined import CombinedPriceProvider
from custom_components.cable_juice_planner.utils.power import POWER_UNITS

from .conftest import PRICE as CAR_PRICE
from .health_helpers import (  # noqa: F401 - with the fixtures
    KW_HISTORY,
    POWER,
    PRICE,
    SETTLE_ONE_HOUR,
    advance,
    automations,
    config_dir,
    create_issue,
    entry,
    issue,
    make,
    recorder,
    rewind_history,
    seed,
    settle,
    start,
    storage,
    watcher_clock,
    watchers,
)


# ---------------------------------------------------------------------- #
# Units the code can't read
# ---------------------------------------------------------------------- #


def test_the_power_units_are_the_ones_power_convert_reads_as_watt() -> None:
    assert POWER_UNITS == ("mW", "W", "kW", "MW", "GW")
    assert all("W" in _CONVERSION_FACTORS[unit] for unit in POWER_UNITS)


@pytest.mark.parametrize(("unit", "accepted"), [("mW", True), ("W", True), ("kW", True), ("MW", True), ("GW", True), ("Wh", True), ("kWh", True), ("MWh", True), ("A", False), ("kVA", False)])
def test_a_power_sensor_accepts_the_units_every_reader_reads(unit: str, accepted: bool) -> None:
    """Every reader uses utils/power.py: a unit with an h is read as the unit without it (as in BattMind)."""
    assert health_checks._power_unit_ok(unit) is accepted


@pytest.mark.parametrize(("unit", "accepted"), [("kWh", True), ("Wh", True), ("MWh", True), ("MJ", True), ("kwh", True), ("kW", False), ("%", False), ("m³", False)])
def test_a_kwh_meter_accepts_every_energy_unit(unit: str, accepted: bool) -> None:
    """Every reader converts the meter to kWh (utils/energy.py); a unit that is no energy is not read."""
    assert health_checks._energy_unit_ok(unit) is accepted


def _open_charger_blueprint_update(hass: HomeAssistant) -> None:
    ir.async_create_issue(
        hass, DOMAIN, health_checks.CHARGER_BLUEPRINT_UPDATE_ISSUE, is_fixable=True, severity=ir.IssueSeverity.WARNING,
        translation_key="blueprint_update",
    )


@pytest.mark.parametrize(("unit", "accepted"), [("W", True), ("kW", True), ("kWh", True), ("Wh", True), ("mW", True), ("MW", True), ("A", False)])
async def test_the_charger_power_accepts_the_power_units_with_the_bundled_blueprint(hass, entry, automations, watchers, unit, accepted) -> None:
    watcher = make(hass, entry, automations, watchers)
    assert watcher._charger_power_unit_ok(unit) is accepted


@pytest.mark.parametrize(("unit", "accepted"), [("W", True), ("kW", True), ("kWh", False), ("Wh", False), ("mW", False), ("MW", False), ("A", False)])
async def test_the_charger_power_accepts_only_watt_and_kilowatt_with_an_older_blueprint(hass, entry, automations, watchers, unit, accepted) -> None:
    """While the blueprint update repair is open (also ignored), the installed blueprint reads any other unit as W."""
    _open_charger_blueprint_update(hass)
    watcher = make(hass, entry, automations, watchers)
    assert watcher._charger_power_unit_ok(unit) is accepted


async def test_a_unit_the_code_cannot_read_is_a_repair_until_the_sensors_read_right(hass, entry, automations, watchers) -> None:
    hass.states.async_set("sensor.power_amps", "0", {"unit_of_measurement": "A"})
    hass.states.async_set("sensor.power_none", "0")  # no unit: read as W, not flagged
    hass.states.async_set("sensor.power_kwh", "1", {"unit_of_measurement": "kWh"})  # read as kW: not flagged
    hass.states.async_set("sensor.battery", "50", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.meter", "1", {"unit_of_measurement": "kW"})  # a kWh meter in kW: flagged
    # the charger power in kWh while the installed blueprint is older: flagged
    _open_charger_blueprint_update(hass)
    hass.states.async_set("sensor.charger_power", "1", {"unit_of_measurement": "kWh"})
    watcher = await start(
        hass,
        make(
            hass,
            entry,
            automations,
            watchers,
            # the charger power also listed as a power sensor keeps the charger power's rule
            charger_power_entities=["sensor.charger_power"],
            power_entities=["sensor.power_amps", "sensor.power_none", "sensor.power_kwh", "sensor.charger_power"],
            battery_entities=["sensor.battery"],
            energy_entities=["sensor.meter"],
        ),
    )

    found = issue(hass, entry, ISSUE_UNITS)
    assert found is not None
    entities = found.translation_placeholders["entities"]
    assert "- sensor.power_amps (A)" in entities and "- sensor.battery (kWh)" in entities and "- sensor.meter (kW)" in entities
    assert "sensor.power_kwh" not in entities
    assert "- sensor.charger_power (kWh)" in entities
    assert "sensor.power_none" not in entities
    assert found.translation_placeholders["power_units"] == "mW, W, kW, MW, GW"
    assert found.translation_placeholders["energy_units"].startswith("Wh, kWh, MWh, ")

    # the blueprint was updated (the fix deletes its repair and reloads the automations): the charger power in kWh is read
    ir.async_delete_issue(hass, DOMAIN, health_checks.CHARGER_BLUEPRINT_UPDATE_ISSUE)
    hass.states.async_set("sensor.power_amps", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.battery", "50", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.meter", "1", {"unit_of_measurement": "kWh"})
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_UNITS) is None
    watcher.stop()


async def test_a_flagged_sensor_that_is_unavailable_keeps_its_verdict(hass, entry, automations, watchers) -> None:
    hass.states.async_set("sensor.battery", "50", {"unit_of_measurement": "kWh"})
    watcher = await start(hass, make(hass, entry, automations, watchers, battery_entities=["sensor.battery"]))
    assert issue(hass, entry, ISSUE_UNITS)

    hass.states.async_set("sensor.battery", "unavailable", {"unit_of_measurement": "kWh"})
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_UNITS), "unavailable is not a fix"

    hass.states.async_set("sensor.battery", "50", {"unit_of_measurement": "%"})
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_UNITS) is None
    watcher.stop()


async def test_a_sensor_unavailable_since_the_start_is_not_judged_so_the_repair_stays(hass, entry, automations, watchers) -> None:
    hass.states.async_set("sensor.power_ok", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.power_unknown", "unknown")  # never judged: nothing can be said yet
    create_issue(hass, entry, ISSUE_UNITS)
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=["sensor.power_ok", "sensor.power_unknown"]))
    assert issue(hass, entry, ISSUE_UNITS), "the repair stays until every sensor has been judged"

    hass.states.async_set("sensor.power_unknown", "0", {"unit_of_measurement": "W"})
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_UNITS) is None
    watcher.stop()


# ---------------------------------------------------------------------- #
# Sensors read in the wrong scale (value_checks): power without a unit, battery levels, price units
# ---------------------------------------------------------------------- #

POWER_B = "sensor.house_power_b"
BATTERY = "sensor.house_battery"

# a battery level that is a share (0..1)
SHARE_HISTORY = [0.85, 0.9, 0.5, 0.97, 0.12, 0.33, 0.6, 0.7, 0.8, 0.99]


async def test_a_power_without_a_unit_that_looks_like_kilowatts_is_a_repair(hass, entry, automations, watchers, recorder) -> None:
    recorder.numbers = {POWER: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER]))

    found = issue(hass, entry, ISSUE_POWER_UNIT)
    assert found is not None and found.severity == ir.IssueSeverity.WARNING
    assert found.translation_placeholders["entities"] == "- sensor.house_power (≤ 4.2)"
    assert found.translation_placeholders["max"] == "50"
    assert found.translation_placeholders["days"] == "3"


@pytest.mark.parametrize(("state", "attributes"), [("60", {}), ("0.8", {"unit_of_measurement": "kW"})])
async def test_a_power_above_fifty_or_with_a_unit_is_no_longer_a_repair(hass, entry, automations, watchers, recorder, state, attributes) -> None:
    recorder.numbers = {POWER: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER]))
    assert issue(hass, entry, ISSUE_POWER_UNIT)

    hass.states.async_set(POWER, state, attributes)
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None
    watcher.stop()


async def test_an_unclear_history_or_an_unavailable_sensor_keeps_the_power_repair(hass, entry, automations, watchers, recorder) -> None:
    recorder.numbers = {POWER: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER]))

    # too few numbers now: a verdict that can't be told keeps the previous one
    recorder.numbers = {POWER: [0.5, 0.7]}
    rewind_history(watcher, POWER)
    hass.states.async_set(POWER, "0.4")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT)

    # no recorder at all
    recorder.numbers = None
    rewind_history(watcher, POWER)
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT)

    hass.states.async_set(POWER, "unavailable")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT), "unavailable is not a fix"
    watcher.stop()


async def test_the_history_is_read_at_most_once_per_value_recheck_and_in_one_call(hass, entry, automations, watchers, recorder) -> None:
    recorder.numbers = {POWER: KW_HISTORY, POWER_B: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    hass.states.async_set(POWER_B, "0.9")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_B]))
    assert recorder.calls == [[POWER, POWER_B]], "both sensors in one read"

    await advance(hass, **SETTLE_ONE_HOUR)
    assert len(recorder.calls) == 1, "the history is not read again within VALUE_RECHECK"

    rewind_history(watcher, POWER)
    await advance(hass, **SETTLE_ONE_HOUR)
    assert recorder.calls[-1] == [POWER]
    assert len(recorder.calls) == 2
    watcher.stop()


async def test_the_power_repair_goes_only_when_every_flagged_sensor_is_fixed(hass, entry, automations, watchers, recorder) -> None:
    recorder.numbers = {POWER: KW_HISTORY, POWER_B: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    hass.states.async_set(POWER_B, "0.9")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_B]))
    hass.states.async_set(POWER, "60")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT), "the other sensor still looks like kW"

    hass.states.async_set(POWER_B, "60")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None
    watcher.stop()


async def test_a_battery_level_that_is_a_share_is_a_repair_until_it_reads_percent(hass, entry, automations, watchers, recorder) -> None:
    recorder.numbers = {BATTERY: SHARE_HISTORY}
    hass.states.async_set(BATTERY, "0.85", {"unit_of_measurement": "%"})
    watcher = await start(hass, make(hass, entry, automations, watchers, battery_entities=[BATTERY]))

    found = issue(hass, entry, ISSUE_BATTERY_FRACTION)
    assert found is not None
    assert found.translation_placeholders["entities"] == "- sensor.house_battery (≤ 0.99)"
    assert found.translation_placeholders["days"] == "3"

    hass.states.async_set(BATTERY, "85", {"unit_of_measurement": "%"})
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_BATTERY_FRACTION) is None
    watcher.stop()


async def test_a_battery_level_in_another_unit_is_no_share_repair(hass, entry, automations, watchers, recorder) -> None:
    recorder.numbers = {BATTERY: SHARE_HISTORY}
    hass.states.async_set(BATTERY, "0.85", {"unit_of_measurement": "kWh"})
    await start(hass, make(hass, entry, automations, watchers, battery_entities=[BATTERY]))
    assert issue(hass, entry, ISSUE_BATTERY_FRACTION) is None
    assert recorder.calls == [], "a sensor with another unit is not read"


async def test_a_price_in_a_subunit_is_a_repair_until_its_unit_is_fine(hass, entry, automations, watchers) -> None:
    answer: dict[str, Any] = {"value": ([(PRICE, "øre/kWh")], True)}
    watcher = await start(hass, make(hass, entry, automations, watchers, price_problems=lambda: answer["value"]))
    found = issue(hass, entry, ISSUE_PRICE_SCALE)
    assert found is not None
    assert found.translation_placeholders["entities"] == "- sensor.price_kwh (øre/kWh)"

    answer["value"] = ([], True)
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_SCALE) is None
    watcher.stop()


async def test_no_price_provider_or_unjudged_prices_keep_the_price_repair(hass, entry, automations, watchers) -> None:
    create_issue(hass, entry, ISSUE_PRICE_SCALE)
    answer: dict[str, Any] = {"value": None}
    watcher = await start(hass, make(hass, entry, automations, watchers, price_problems=lambda: answer["value"]))
    assert issue(hass, entry, ISSUE_PRICE_SCALE), "no provider yet is not judged"

    answer["value"] = ([], False)
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_SCALE), "a price that is not judged yet keeps the repair"
    watcher.stop()


def test_the_price_units_the_provider_judges() -> None:
    states = {
        "sensor.ore": SimpleNamespace(state="0.5", attributes={"unit_of_measurement": "øre/kWh"}),
        "sensor.kr": SimpleNamespace(state="0.5", attributes={"unit_of_measurement": "kr/kWh"}),
        "sensor.mwh": SimpleNamespace(state="1", attributes={"unit_of_measurement": "kr/MWh"}),
        "sensor.gone": SimpleNamespace(state="unavailable", attributes={}),
    }
    entity_ids = {"buy": "sensor.ore", "sell": "sensor.kr", "tariff": "sensor.mwh", "other": "sensor.gone"}
    provider = CombinedPriceProvider({"solar": {"production_price": -1}, "prices": {"entity_ids": entity_ids}}, [])
    problems, judged = provider.price_unit_problems(lambda entity_id: states.get(entity_id))
    assert problems == [("sensor.ore", "øre/kWh"), ("sensor.mwh", "kr/MWh")]
    assert judged is False, "an unavailable price without a unit is not judged"

    # a missing state is not judged either, and a price in kr/kWh is fine
    problems, judged = provider.price_unit_problems(lambda entity_id: states.get(entity_id) if entity_id != "sensor.gone" else None)
    assert [entity for entity, _ in problems] == ["sensor.ore", "sensor.mwh"]
    assert judged is False


def test_energy_price_forecast_converts_a_price_per_mwh_but_a_price_per_wh_is_wrong_on_it() -> None:
    from custom_components.cable_juice_planner.prices.base import price_unit_error

    key = "energypriceforecast_buy_entity_id"
    assert price_unit_error(key, "EUR/MWh") is False and price_unit_error(key, "EUR/kWh") is False
    assert price_unit_error(key, "EUR/Wh") is True and price_unit_error(key, "ct/kWh") is True


def test_the_price_unit_repair_judges_each_sensor_by_the_unit_rules_of_its_key() -> None:
    """A price per MWh is wrong on a sensor that is read per kWh, but Energy Price Forecast converts its own and Wattcast gives ct/kWh
    (euro cents): neither is named. A price per Wh is wrong on Energy Price Forecast too. Any other entity (a tariff) is judged by its
    unit alone, and Wattcast's forecast sensor, which its provider checks, is not judged here."""
    def state(value, unit):
        return SimpleNamespace(state=value, attributes={"unit_of_measurement": unit})

    entity_ids = {
        "energypriceforecast_buy_entity_id": "sensor.epf",
        "energypriceforecast_sell_entity_id": "sensor.epf_sell",
        "energidataservice_buy_entity_id": "sensor.eds",
        "energidataservice_sell_entity_id": "sensor.eds",  # one sensor under two keys: named once
        "nordpool_buy_entity_id": "sensor.nordpool",
        "wattcast_buy_entity_id": "sensor.wattcast",
        "wattcast_forecast_entity_id": "sensor.wattcast_forecast",
        "epexspot_buy_entity_id": "sensor.epex",
        "stromligning_buy_current_price": "sensor.sl",
    }
    states = {
        "sensor.epf": state("25", "EUR/MWh"),  # converted by its provider
        "sensor.epf_sell": state("0.2", "EUR/Wh"),
        "sensor.eds": state("2.0", "DKK/MWh"),
        "sensor.nordpool": state("unavailable", "EUR/MWh"),  # the unit stays while a sensor is down
        "sensor.wattcast": state("9.0", "ct/kWh"),  # its own unit
        "sensor.wattcast_forecast": state("9.0", "ct/kWh"),
        "sensor.epex": state("9.0", "ct/kWh"),
        "sensor.sl": state("1.0", "øre/kWh"),
    }
    provider = CombinedPriceProvider({"solar": {"production_price": -1}, "prices": {"entity_ids": entity_ids}}, [])
    problems, judged = provider.price_unit_problems(states.get)
    assert sorted(problems) == [
        ("sensor.eds", "DKK/MWh"), ("sensor.epex", "ct/kWh"), ("sensor.epf_sell", "EUR/Wh"), ("sensor.nordpool", "EUR/MWh"), ("sensor.sl", "øre/kWh"),
    ] and judged
    states["sensor.wattcast"] = state("9.0", "EUR/kWh")  # anything else is wrong for Wattcast
    assert ("sensor.wattcast", "EUR/kWh") in provider.price_unit_problems(states.get)[0]


# ---------------------------------------------------------------------- #
# The flagged list of the value repairs (store), the restart, the flapping state, a failing recorder, the numbers
# ---------------------------------------------------------------------- #

# whole numbers in W: a sensor they describe can't be judged (unclear) and is never flagged
POWER_WHOLE = "sensor.house_power_whole"
WHOLE_HISTORY = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]


async def test_a_flagged_sensor_fixed_while_another_sensor_was_never_judged_keeps_the_repair(hass, entry, automations, watchers, recorder) -> None:
    """A lost store with the repair open: the list of the flagged sensors is not known, so the whole-number sensor that was
    never judged keeps the repair (on a fresh install the list starts known, see the test above)."""
    create_issue(hass, entry, ISSUE_POWER_UNIT)
    recorder.numbers = {POWER: KW_HISTORY, POWER_WHOLE: WHOLE_HISTORY}
    hass.states.async_set(POWER, "0.8")
    hass.states.async_set(POWER_WHOLE, "30")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_WHOLE]))
    assert issue(hass, entry, ISSUE_POWER_UNIT)

    # the flagged sensor now reads 60 W; the whole-number sensor stays unclear and was never flagged
    hass.states.async_set(POWER, "60")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT), "POWER_WHOLE was never judged: the repair stays"
    watcher.stop()


async def test_a_fresh_install_clears_the_repair_when_the_flagged_sensor_gets_a_unit_though_another_is_never_judged(
    hass, entry, automations, watchers, recorder, storage
) -> None:
    """No store and no repair yet: the list of flagged sensors starts known and empty, so a sensor that is never judged (whole
    numbers under 50 W) does not keep the repair open once the flagged sensor is fixed."""
    recorder.numbers = {POWER: KW_HISTORY, POWER_WHOLE: WHOLE_HISTORY}
    hass.states.async_set(POWER, "0.8")
    hass.states.async_set(POWER_WHOLE, "30")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_WHOLE]))
    assert issue(hass, entry, ISSUE_POWER_UNIT), "POWER looks like kW"

    hass.states.async_set(POWER, "0.8", {"unit_of_measurement": "kW"})
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None, "POWER has a unit now: nothing is flagged and the list is known"
    watcher.stop()


async def test_a_flagged_list_is_known_only_once_one_check_judged_every_sensor(hass, entry, automations, watchers, recorder, storage) -> None:
    """The four steps of a lost store (the repair is open, the list is gone): no list is stored; POWER is flagged while POWER_B
    is unavailable, so the list is not known and not saved as known; POWER fixed keeps the repair (POWER_B was never judged);
    POWER_B judged fine removes it."""
    create_issue(hass, entry, ISSUE_POWER_UNIT)
    recorder.numbers = {POWER: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    hass.states.async_set(POWER_B, "unavailable")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_B]))
    assert issue(hass, entry, ISSUE_POWER_UNIT), "POWER is flagged"
    assert ISSUE_POWER_UNIT not in watcher._data["scale_flagged"], "one check judged only some sensors: not a known list"
    await settle(hass)
    saved = storage.get(store_key(entry.entry_id), {}).get("data", {}).get("scale_flagged", {})
    assert saved.get(ISSUE_POWER_UNIT) in (None, {POWER: "x"}), "the unknown list is not saved as known"

    hass.states.async_set(POWER, "60")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT), "POWER_B was never judged: the repair stays"

    hass.states.async_set(POWER_B, "60")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None, "every sensor is judged fine"
    watcher.stop()


@pytest.mark.parametrize("stored", [None, {ISSUE_POWER_UNIT: {POWER: "x"}}], ids=["no-store-repair-open", "unreadable-highest-value"])
async def test_a_lost_or_unreadable_list_stays_unknown_until_every_sensor_is_judged(hass, entry, automations, watchers, recorder, storage, stored) -> None:
    create_issue(hass, entry, ISSUE_POWER_UNIT)  # the store is lost or unreadable, the repair is open
    if stored is not None:
        seed(storage, entry, {"scale_flagged": stored})
    recorder.numbers = {POWER: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    hass.states.async_set(POWER_B, "unavailable")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_B]))
    assert issue(hass, entry, ISSUE_POWER_UNIT)
    assert ISSUE_POWER_UNIT not in watcher._data["scale_flagged"]
    hass.states.async_set(POWER, "60")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT), "POWER_B was never judged: the repair stays"
    hass.states.async_set(POWER_B, "60")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None
    watcher.stop()


async def test_a_known_list_goes_when_nothing_is_flagged_even_if_a_sensor_turns_unavailable(hass, entry, automations, watchers, recorder) -> None:
    """Once known (every sensor judged in one check), the list stays known: an unavailable sensor does not hold the repair."""
    recorder.numbers = {POWER: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    hass.states.async_set(POWER_B, "60")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_B]))
    assert issue(hass, entry, ISSUE_POWER_UNIT)
    assert ISSUE_POWER_UNIT in watcher._data["scale_flagged"], "every sensor was judged in one check: known"

    hass.states.async_set(POWER, "60")
    hass.states.async_set(POWER_B, "unavailable")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None
    watcher.stop()


async def test_without_a_stored_list_an_unclear_sensor_keeps_the_repair(hass, entry, automations, watchers, recorder) -> None:
    """The store is lost: the list of the flagged sensors is not known, so an unclear sensor keeps the repair."""
    create_issue(hass, entry, ISSUE_POWER_UNIT)
    recorder.numbers = {POWER_WHOLE: WHOLE_HISTORY}
    hass.states.async_set(POWER, "60")
    hass.states.async_set(POWER_WHOLE, "30")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_WHOLE]))
    assert issue(hass, entry, ISSUE_POWER_UNIT), "the unclear sensor keeps the repair"
    watcher.stop()


async def test_a_flagged_sensor_stays_flagged_over_a_restart_until_it_is_judged_fine(hass, entry, automations, watchers, recorder, storage) -> None:
    # POWER_WHOLE reaches 80 in its history (judged fine in the first check): the list is known and kept in the store
    recorder.numbers = {POWER: KW_HISTORY, POWER_WHOLE: [*WHOLE_HISTORY, 80.0]}
    hass.states.async_set(POWER, "0.8")
    hass.states.async_set(POWER_WHOLE, "30")
    first = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_WHOLE]))
    assert issue(hass, entry, ISSUE_POWER_UNIT)
    await settle(hass)  # the flagged list is written to the store
    stored = storage[store_key(entry.entry_id)]["data"]["scale_flagged"][ISSUE_POWER_UNIT]
    assert POWER in stored and POWER_WHOLE not in stored, "the flagged list (with its highest value) is what the store keeps"
    first.stop()

    # after the restart the flagged sensor is unavailable: restored from the store, the repair stays
    hass.states.async_set(POWER, "unavailable")
    second = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER, POWER_WHOLE]))
    assert issue(hass, entry, ISSUE_POWER_UNIT), "restored from the store: an unavailable flagged sensor keeps the repair"

    # the flagged sensor reads 60 W: the list is known from the store, so nothing flagged removes the repair
    hass.states.async_set(POWER, "60")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None, "the stored list is known and nothing is flagged any more"
    second.stop()


async def test_a_stored_flag_of_a_removed_sensor_is_dropped_and_the_repair_goes(hass, entry, automations, watchers, recorder, storage) -> None:
    create_issue(hass, entry, ISSUE_POWER_UNIT)
    seed(storage, entry, {"scale_flagged": {ISSUE_POWER_UNIT: {"sensor.removed_house_power": 4.2}}})
    hass.states.async_set(POWER, "60")  # judged fine now: a value above the limit
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER]))
    assert watcher._data["scale_flagged"][ISSUE_POWER_UNIT] == {}, "the removed sensor is no longer flagged"
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None, "nothing is flagged and the list is known: the repair goes"
    watcher.stop()


async def test_a_stored_value_that_cannot_be_read_keeps_the_repair(hass, entry, automations, watchers, recorder, storage) -> None:
    """A configured sensor whose stored highest value can't be read: the flagged list is not known, so the repair is not taken
    as known and empty (it stays until the sensor is judged)."""
    create_issue(hass, entry, ISSUE_POWER_UNIT)
    seed(storage, entry, {"scale_flagged": {ISSUE_POWER_UNIT: {POWER: "x"}}})
    hass.states.async_set(POWER, "unavailable")  # not judged now
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER]))
    assert issue(hass, entry, ISSUE_POWER_UNIT), "an unknown flagged list keeps the repair"
    assert ISSUE_POWER_UNIT not in watcher._data["scale_flagged"], "the list is not restored as known"
    watcher.stop()


async def test_a_value_that_is_fine_again_is_no_repair_an_hour_later(hass, entry, automations, watchers, recorder) -> None:
    """Raised, then a spike of 1200 (cleared), then 1.5 an hour later: the fine verdict stands, the repair is not raised again."""
    recorder.numbers = {POWER: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER]))
    assert issue(hass, entry, ISSUE_POWER_UNIT)

    recorder.numbers = {POWER: [*KW_HISTORY, 1200.0]}
    hass.states.async_set(POWER, "1200")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None

    hass.states.async_set(POWER, "1.5")
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_POWER_UNIT) is None, "a stale True must not raise it again"
    watcher.stop()


async def test_a_failing_recorder_is_logged_once_and_not_read_every_hour(hass, entry, automations, watchers, recorder, monkeypatch, caplog) -> None:
    recorder.numbers = {POWER: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER]))
    assert issue(hass, entry, ISSUE_POWER_UNIT)

    calls: list[list[str]] = []

    async def broken(_hass, entity_ids, _days):
        calls.append(list(entity_ids))
        raise RuntimeError("database is locked")

    monkeypatch.setattr(health_checks.units, "async_recorded_numbers", broken)
    hass.states.async_set(POWER, "0.5")  # could be kW: its history is read, and the read fails
    rewind_history(watcher, POWER)
    await advance(hass, **SETTLE_ONE_HOUR)
    assert calls == [[POWER]]
    assert issue(hass, entry, ISSUE_POWER_UNIT), "the verdict is kept"

    await advance(hass, **SETTLE_ONE_HOUR)
    assert len(calls) == 1, "the failed read counts as the read: no retry every hour"
    warnings = [record for record in caplog.records if record.levelname == "WARNING" and "value checks" in record.getMessage()]
    assert len(warnings) == 1
    watcher.stop()


async def test_a_price_per_wh_from_the_car_entrys_provider_is_a_repair(hass, loaded_entry) -> None:
    """The price check reads the car's own CombinedPriceProvider (lifecycle._price_unit_problems), not the price entity itself."""
    watcher = loaded_entry.runtime_data.health_watcher
    await watcher.async_check()
    assert issue(hass, loaded_entry, ISSUE_PRICE_SCALE) is None, "kr/kWh is fine"

    state = hass.states.get(CAR_PRICE)
    hass.states.async_set(CAR_PRICE, state.state, {**state.attributes, "unit_of_measurement": "DKK/Wh"})
    await watcher.async_check()
    found = issue(hass, loaded_entry, ISSUE_PRICE_SCALE)
    assert found is not None
    assert found.translation_placeholders["entities"] == f"- {CAR_PRICE} (DKK/Wh)"

    hass.states.async_set(CAR_PRICE, state.state, {**state.attributes, "unit_of_measurement": "kr/kWh"})
    await watcher.async_check()
    assert issue(hass, loaded_entry, ISSUE_PRICE_SCALE) is None, "a provider that judges the price fine removes the repair"


async def test_without_a_price_provider_the_price_repair_is_not_judged(hass, loaded_entry, monkeypatch) -> None:
    watcher = loaded_entry.runtime_data.health_watcher
    state = hass.states.get(CAR_PRICE)
    hass.states.async_set(CAR_PRICE, state.state, {**state.attributes, "unit_of_measurement": "DKK/Wh"})
    await watcher.async_check()
    assert issue(hass, loaded_entry, ISSUE_PRICE_SCALE) is not None

    # no provider (the engine is not there yet): not judged, so the repair stays even though the unit is now fine
    monkeypatch.setattr(type(loaded_entry.runtime_data), "price_provider", property(lambda _self: None))
    hass.states.async_set(CAR_PRICE, state.state, {**state.attributes, "unit_of_measurement": "kr/kWh"})
    await watcher.async_check()
    assert issue(hass, loaded_entry, ISSUE_PRICE_SCALE) is not None, "no provider: not judged"


async def test_the_numbers_of_the_repair_text_follow_the_language(hass, entry, automations, watchers, recorder) -> None:
    hass.config.language = "da"
    recorder.numbers = {POWER: KW_HISTORY}
    hass.states.async_set(POWER, "0.8")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER]))
    found = issue(hass, entry, ISSUE_POWER_UNIT)
    assert found.translation_placeholders["entities"] == "- sensor.house_power (≤ 4,2)"
    assert found.translation_placeholders["max"] == "50"
    watcher.stop()


async def test_the_highest_value_in_a_repair_text_is_rounded_up_never_below_the_real_one(hass, entry, automations, watchers, recorder) -> None:
    recorder.numbers = {POWER: [*KW_HISTORY, 4.2649]}
    hass.states.async_set(POWER, "0.8")
    watcher = await start(hass, make(hass, entry, automations, watchers, power_entities=[POWER]))
    found = issue(hass, entry, ISSUE_POWER_UNIT)
    assert found.translation_placeholders["entities"] == "- sensor.house_power (≤ 4.27)", "4.2649 shown with 3 digits, rounded up"
    watcher.stop()


async def test_a_meter_that_lost_its_unit_is_a_repair_until_it_has_one(hass, entry, automations, watchers) -> None:
    """It is still read in the unit it had: when it is in kWh now, that is 1000 times too little, with no other sign of it."""
    lost: dict = {"unit": None}
    hass.states.async_set("sensor.meter", "1234567")
    create_issue(hass, entry, ISSUE_UNITS)
    watcher = await start(hass, make(hass, entry, automations, watchers, energy_entities=["sensor.meter"], lost_unit=lambda entity_id: lost["unit"]))
    assert issue(hass, entry, ISSUE_UNITS), "the engine has not loaded the record yet: not judged"
    lost["unit"] = ""
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_UNITS) is None
    lost["unit"] = "Wh"
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_UNITS).translation_placeholders["entities"] == "- sensor.meter (Wh?)"
    hass.states.async_set("sensor.meter", "1234567", {"unit_of_measurement": "Wh"})
    await advance(hass, **SETTLE_ONE_HOUR)
    assert issue(hass, entry, ISSUE_UNITS) is None
    watcher.stop()
