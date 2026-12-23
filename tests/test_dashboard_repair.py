"""The repair for a saved copy of the dashboard that still uses cards of earlier versions (the copy is shown as it is).

It is raised while the copy names such a card and goes once the copy is clean or the dashboard is reset. It is kept over an
unload, deleted with the entry's dashboard file, and an Ignore survives a new raise.
"""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.management import dashboard_build
from custom_components.cable_juice_planner.management.dashboard_build import custom_store, dashboard_issue_id, uses_old_cards

from .conftest import MOCK_OPTIONS, OBJECT_PREFIX, async_setup, async_unload_and_join, make_entry, set_source_states

OLD = {"views": [{"title": "Mine", "cards": [{"type": "custom:apexcharts-card"}]}]}
CLEAN = {"views": [{"title": "Mine", "cards": [{"type": "custom:cjp-chart-card"}]}]}


def _issue(hass: HomeAssistant, entry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, dashboard_issue_id(entry.entry_id))


@pytest.mark.parametrize(
    "config",
    [
        {"views": [{"cards": [{"type": "custom:apexcharts-card"}]}]},
        {"views": [{"cards": [{"type": "custom:config-template-card"}]}]},
        {"views": [{"cards": [{"type": "custom:timer-bar-card"}]}]},
    ],
)
def test_a_copy_with_a_card_of_an_earlier_version_is_recognised(config: dict) -> None:
    assert uses_old_cards(config)


@pytest.mark.parametrize(
    "config",
    [
        {"views": [{"cards": [{"type": "custom:mushroom-entity-card", "entity": "sensor.x"}]}]},
        {"views": [{"cards": [{"type": "entities", "card_mod": {"style": "ha-card {}"}}]}]},
        {"views": [{"cards": [{"type": "custom:cjp-markdown-card", "content": "Mushroom and card-mod are names of cards"}]}]},
    ],
)
def test_the_users_own_mushroom_or_card_mod_cards_do_not_raise_the_repair(config: dict) -> None:
    """Only the cards of earlier generated dashboards count: a card the user added with Mushroom or card-mod is theirs."""
    assert not uses_old_cards(config)


async def test_the_dashboard_option_off_clears_the_repair(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "dashboard": False})
    await custom_store(hass, entry.entry_id).async_save({"config": OLD})
    ir.async_create_issue(
        hass, DOMAIN, dashboard_issue_id(entry.entry_id), is_fixable=False, is_persistent=False,
        severity=ir.IssueSeverity.WARNING, translation_key=dashboard_build.DASHBOARD_ISSUE, translation_placeholders={"name": "x"},
    )
    await async_setup(hass, entry)  # the dashboard is off: no dashboard, so no repair for its saved copy
    assert _issue(hass, entry) is None
    await async_unload_and_join(hass, entry)


async def test_removing_the_entry_clears_the_repair_even_when_the_backup_fails(hass: HomeAssistant, tmp_path, monkeypatch) -> None:
    from custom_components.cable_juice_planner import async_remove_entry

    hass.config.config_dir = str(tmp_path)
    entry = make_entry(options={**MOCK_OPTIONS, "dashboard": True})
    ir.async_create_issue(
        hass, DOMAIN, dashboard_issue_id(entry.entry_id), is_fixable=False, is_persistent=False,
        severity=ir.IssueSeverity.WARNING, translation_key=dashboard_build.DASHBOARD_ISSUE, translation_placeholders={"name": "x"},
    )

    async def failing_export(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("custom_components.cable_juice_planner.async_export", failing_export)
    await async_remove_entry(hass, entry)
    assert _issue(hass, entry) is None


def test_a_clean_copy_is_not_recognised() -> None:
    assert not uses_old_cards(CLEAN)
    assert not uses_old_cards({"views": [{"cards": [{"type": "entities", "entities": ["sensor.x"]}]}]})


async def test_a_saved_copy_with_old_cards_raises_the_repair_until_the_copy_is_clean_or_reset(hass: HomeAssistant, hass_ws_client, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "dashboard": True})
    await async_setup(hass, entry)
    assert _issue(hass, entry) is None  # the generated dashboard uses no old card
    client = await hass_ws_client(hass)

    async def save(config: dict) -> None:
        await client.send_json_auto_id({"url_path": "cjp-test", "type": "lovelace/config/save", "config": config})
        assert (await client.receive_json())["success"]

    await save(OLD)
    issue = _issue(hass, entry)
    assert issue is not None and issue.translation_key == dashboard_build.DASHBOARD_ISSUE
    assert issue.translation_placeholders == {"name": entry.title}
    assert issue.config_entry_id == entry.entry_id  # removed with the entry

    await save(CLEAN)
    assert _issue(hass, entry) is None

    await save(OLD)
    assert _issue(hass, entry) is not None
    await hass.services.async_call("button", "press", {"entity_id": f"button.{OBJECT_PREFIX}_reset_dashboard"}, blocking=True)
    assert _issue(hass, entry) is None
    await async_unload_and_join(hass, entry)


async def test_the_repair_is_raised_at_setup_from_the_saved_copy_and_kept_over_an_unload(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "dashboard": True})
    await custom_store(hass, entry.entry_id).async_save({"config": OLD})
    await async_setup(hass, entry)
    assert _issue(hass, entry) is not None
    await async_unload_and_join(hass, entry)
    assert _issue(hass, entry) is not None  # an unload keeps the repair: the copy is still there


async def test_an_ignored_repair_stays_ignored_when_it_is_raised_again(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "dashboard": True})
    await custom_store(hass, entry.entry_id).async_save({"config": OLD})
    await async_setup(hass, entry)
    ir.async_ignore_issue(hass, DOMAIN, dashboard_issue_id(entry.entry_id), True)
    assert _issue(hass, entry).dismissed_version is not None
    await async_unload_and_join(hass, entry)
    await async_setup(hass, entry)
    assert _issue(hass, entry) is not None and _issue(hass, entry).dismissed_version is not None
    await async_unload_and_join(hass, entry)


async def test_removing_the_dashboard_file_removes_the_repair(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    entry_id = "entry-old-cards"
    ir.async_create_issue(
        hass, DOMAIN, dashboard_issue_id(entry_id), is_fixable=False, is_persistent=False, severity=ir.IssueSeverity.WARNING,
        translation_key=dashboard_build.DASHBOARD_ISSUE, translation_placeholders={"name": "Tesla"},
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, dashboard_issue_id(entry_id)) is not None
    await dashboard_build.async_remove_dashboard_file(hass, entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, dashboard_issue_id(entry_id)) is None


async def test_no_repair_for_an_entry_home_assistant_no_longer_knows(hass: HomeAssistant) -> None:
    """A check that ends after the entry was removed raises nothing: Home Assistant would never clear that repair."""
    dashboard_build._async_check_custom_copy(hass, "entry-removed", "Tesla", OLD)
    assert ir.async_get(hass).async_get_issue(DOMAIN, dashboard_issue_id("entry-removed")) is None


def test_the_repair_has_texts_in_every_language() -> None:
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "custom_components" / "cable_juice_planner"
    files = [root / "strings.json", *sorted((root / "translations").glob("*.json"))]
    assert len(files) == 14
    for path in files:
        issue = json.loads(path.read_text(encoding="utf-8"))["issues"][dashboard_build.DASHBOARD_ISSUE]
        assert issue["title"] and "{name}" in issue["description"], path.name
        assert issue["description"].count("{") == 1, path.name
