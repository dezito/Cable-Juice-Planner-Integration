"""The repair price_missing (management/health_checks.py, _check_price_hour): no price for the current hour from any provider for
PRICE_MISSING_HOURS hours or more. One repair per outage, removed when the hour has a price again, kept while it is not judged,
and not raised by a restart (the grace starts again, a repair that is there stays)."""
from __future__ import annotations

# ruff: noqa: F811 - the test module's fixtures are imported from the health check tests (pytest needs them by name)
from typing import Any

from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner.management import health_checks
from custom_components.cable_juice_planner.management.health_checks import ISSUE_PRICE_MISSING, PRICE_MISSING_HOURS

from .test_health_checks import (  # noqa: F401 - the fixtures of the health check tests
    automations,
    config_dir,
    entry,
    issue,
    make,
    start,
    advance,
    storage,
    watcher_clock,
    watchers,
)

ONE_HOUR = {"hours": 1}


def _create(hass: HomeAssistant, entry) -> None:
    from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

    ir.async_create_issue(
        hass, health_checks.DOMAIN, f"{entry.entry_id}_{ISSUE_PRICE_MISSING}", config_entry_id=entry.entry_id, is_fixable=False,
        severity=ir.IssueSeverity.WARNING, translation_key=ISSUE_PRICE_MISSING, translation_placeholders={"prefix": "car", "hours": "3"},
    )


async def test_no_price_for_the_current_hour_for_the_grace_time_raises_the_repair(hass: HomeAssistant, entry, automations, watchers) -> None:
    answer: dict[str, Any] = {"value": True}
    watcher = await start(hass, make(hass, entry, automations, watchers, price_hour_missing=lambda: answer["value"]))
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is None, "the first observation starts the grace"
    await advance(hass, **ONE_HOUR)
    await advance(hass, **ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is None, "two hours is short of the grace"
    await advance(hass, **ONE_HOUR)
    found = issue(hass, entry, ISSUE_PRICE_MISSING)
    assert found is not None
    assert found.translation_placeholders["hours"] == str(PRICE_MISSING_HOURS)
    watcher.stop()


async def test_a_short_outage_raises_nothing(hass: HomeAssistant, entry, automations, watchers) -> None:
    answer: dict[str, Any] = {"value": True}
    watcher = await start(hass, make(hass, entry, automations, watchers, price_hour_missing=lambda: answer["value"]))
    await advance(hass, **ONE_HOUR)
    answer["value"] = False
    await advance(hass, **ONE_HOUR)
    await advance(hass, **ONE_HOUR)
    await advance(hass, **ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is None
    watcher.stop()


async def test_the_repair_goes_when_the_current_hour_has_a_price_again(hass: HomeAssistant, entry, automations, watchers) -> None:
    answer: dict[str, Any] = {"value": True}
    watcher = await start(hass, make(hass, entry, automations, watchers, price_hour_missing=lambda: answer["value"]))
    for _ in range(3):
        await advance(hass, **ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is not None
    answer["value"] = False
    await advance(hass, **ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is None
    watcher.stop()


async def test_one_repair_per_outage(hass: HomeAssistant, entry, automations, watchers, monkeypatch) -> None:
    answer: dict[str, Any] = {"value": True}
    watcher = await start(hass, make(hass, entry, automations, watchers, price_hour_missing=lambda: answer["value"]))
    raised: list[str] = []
    original = watcher._set_issue

    def count(name: str, found: bool, placeholders: dict[str, str]) -> None:
        if name == ISSUE_PRICE_MISSING and found:
            raised.append(name)
        original(name, found, placeholders)

    monkeypatch.setattr(watcher, "_set_issue", count)
    for _ in range(6):
        await advance(hass, **ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is not None
    assert len(raised) == 1
    watcher.stop()


async def test_a_price_that_is_not_judged_keeps_the_repair_and_the_grace(hass: HomeAssistant, entry, automations, watchers) -> None:
    answer: dict[str, Any] = {"value": None}
    watcher = await start(hass, make(hass, entry, automations, watchers, price_hour_missing=lambda: answer["value"]))
    _create(hass, entry)
    await advance(hass, **ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is not None, "not judged: the repair stays"
    answer["value"] = False
    await advance(hass, **ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is None
    watcher.stop()


async def test_a_restart_keeps_an_open_repair_while_the_hour_is_still_unpriced(hass: HomeAssistant, entry, automations, watchers) -> None:
    _create(hass, entry)
    watcher = await start(hass, make(hass, entry, automations, watchers, price_hour_missing=lambda: True))
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is not None
    watcher.stop()


async def test_no_price_provider_does_not_judge(hass: HomeAssistant, entry, automations, watchers) -> None:
    watcher = await start(hass, make(hass, entry, automations, watchers))
    for _ in range(4):
        await advance(hass, **ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is None
    watcher.stop()


def test_buy_price_missing_at_judges_the_interval_of_the_moment() -> None:
    """No snapshot yet: not judged. Else the interval's price (real or forecast): missing when there is none or it is no number;
    an hour whose tariffs are lost is not judged (Energi Data Service's own case)."""
    import datetime  # noqa: PLC0415

    from custom_components.cable_juice_planner.prices.base import CombinedPriceProvider  # noqa: PLC0415

    provider = CombinedPriceProvider({"solar": {"production_price": -1}, "prices": {"entity_ids": {}}}, [])
    moment = datetime.datetime(2026, 6, 1, 12, 30)
    assert provider.buy_price_missing_at(moment) is None, "no price snapshot yet"
    provider.shared_data["version"] = 1
    provider.processed_version = 1
    provider.buy_prices = {datetime.datetime(2026, 6, 1, 12): 1.2, datetime.datetime(2026, 6, 1, 13): 1.3}
    assert provider.buy_price_missing_at(moment) is False
    assert provider.buy_price_missing_at(datetime.datetime(2026, 6, 1, 14, 5)) is True, "no interval covers the hour"
    provider.buy_prices = {datetime.datetime(2026, 6, 1, 12): float("nan")}
    assert provider.buy_price_missing_at(moment) is True, "a price that is no number is no price"
    provider.buy_prices = {datetime.datetime(2026, 6, 1, 12): 1.2}
    provider.tariff_lost_starts = lambda: {datetime.datetime(2026, 6, 1, 12)}
    assert provider.buy_price_missing_at(moment) is None, "the hour's tariffs are lost: not judged here"


async def test_a_new_outage_after_a_recovery_starts_its_own_grace(hass: HomeAssistant, entry, automations, watchers) -> None:
    answer: dict[str, Any] = {"value": True}
    watcher = await start(hass, make(hass, entry, automations, watchers, price_hour_missing=lambda: answer["value"]))
    await advance(hass, **ONE_HOUR)
    answer["value"] = False
    await advance(hass, **ONE_HOUR)  # recovered: the grace of the first outage is gone
    answer["value"] = True
    for _ in range(3):
        await advance(hass, **ONE_HOUR)  # the new outage is 2 hours old: short of the grace
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is None, "a second outage gets its own grace"
    await advance(hass, **ONE_HOUR)
    assert issue(hass, entry, ISSUE_PRICE_MISSING) is not None
    watcher.stop()


async def test_after_a_restart_an_inactive_repair_comes_back_at_once(hass: HomeAssistant, entry, automations, watchers) -> None:
    """After a restart a non-persistent repair loads inactive (active=False); async_get_issue still returns it. An open repair
    whose hour is still unpriced must show again at once, not after another grace."""
    import dataclasses  # noqa: PLC0415

    from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415

    _create(hass, entry)
    registry = ir.async_get(hass)
    key = (health_checks.DOMAIN, f"{entry.entry_id}_{ISSUE_PRICE_MISSING}")
    registry.issues[key] = dataclasses.replace(registry.issues[key], active=False)  # the state after a restart
    watcher = await start(hass, make(hass, entry, automations, watchers, price_hour_missing=lambda: True))
    found = issue(hass, entry, ISSUE_PRICE_MISSING)
    assert found is not None and found.active
    watcher.stop()
