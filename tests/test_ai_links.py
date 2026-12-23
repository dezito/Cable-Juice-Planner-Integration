"""The links to the AI prompts: the first set-up page and the repairs of the upgrade point to docs/ai-setup.md and
docs/ai-upgrade.md, in every language, and the URLs come from placeholders (hassfest wants no URL in the translations)."""
from __future__ import annotations

import json
import pathlib

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.cable_juice_planner.const import AI_SETUP_URL, AI_UPGRADE_URL, DOCS_URL, DOMAIN
from custom_components.cable_juice_planner.upgrade_notice import NOTICE_ID, refresh_stored_notice

from .conftest import async_unload_and_join, set_source_states

ROOT = pathlib.Path(__file__).parents[1]
SOURCES = ROOT / "custom_components" / "cable_juice_planner"
FILES = ["strings.json", *(f"translations/{code}.json" for code in ("da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"))]


def _load(file: str) -> dict:
    return json.loads((SOURCES / file).read_text(encoding="utf-8"))


def test_the_urls_point_to_the_two_prompt_pages() -> None:
    assert DOCS_URL.startswith("https://github.com/dezito/Cable-Juice-Planner-Integration/blob/") and DOCS_URL.endswith("/docs/")
    assert AI_SETUP_URL == DOCS_URL + "ai-setup.md" and AI_UPGRADE_URL == DOCS_URL + "ai-upgrade.md"
    assert (ROOT / "docs" / "ai-setup.md").is_file() and (ROOT / "docs" / "ai-upgrade.md").is_file()


@pytest.mark.parametrize("file", FILES)
def test_the_upgrade_repairs_link_to_the_upgrade_prompt(file: str) -> None:
    issues = _load(file)["issues"]
    for key in ("charger_upgrade", "old_blueprint_in_use"):
        description = issues[key]["description"]
        assert "]({ai_upgrade_url})" in description, (file, key)
        assert "http" not in description, (file, key)


@pytest.mark.parametrize("file", FILES)
def test_the_first_set_up_page_links_to_the_set_up_prompt(file: str) -> None:
    description = _load(file)["config"]["step"]["instance"]["description"]
    assert "]({ai_setup_url})" in description and "http" not in description, file


def _stored_notice(hass, placeholders):
    """The notice as a 2.0 beta stored it: persistent, with only the cars in its placeholders."""
    ir.async_create_issue(
        hass, DOMAIN, NOTICE_ID, is_fixable=False, is_persistent=True, severity=ir.IssueSeverity.WARNING,
        translation_key="charger_upgrade", translation_placeholders=placeholders,
    )


def test_a_stored_upgrade_notice_gets_the_link_placeholder(hass: HomeAssistant) -> None:
    """The repair is persistent and comes back after a restart with the placeholders stored with it: without the one for
    the link its text would show {ai_upgrade_url}. Ignoring it is kept."""
    _stored_notice(hass, {"cars": "- **Tesla**"})
    ir.async_ignore_issue(hass, DOMAIN, NOTICE_ID, True)
    refresh_stored_notice(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, NOTICE_ID)
    assert issue.translation_placeholders == {"cars": "- **Tesla**", "ai_upgrade_url": AI_UPGRADE_URL}
    assert issue.dismissed_version is not None and issue.is_persistent


def test_a_notice_with_the_link_or_none_at_all_is_left_alone(hass: HomeAssistant) -> None:
    refresh_stored_notice(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, NOTICE_ID) is None
    _stored_notice(hass, {"cars": "x", "ai_upgrade_url": "https://example.test/own"})
    refresh_stored_notice(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, NOTICE_ID).translation_placeholders["ai_upgrade_url"] == "https://example.test/own"


async def test_setting_up_the_integration_refreshes_the_stored_notice(hass: HomeAssistant, mock_entry) -> None:
    _stored_notice(hass, {"cars": "- **Tesla**"})
    mock_entry.add_to_hass(hass)
    set_source_states(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, NOTICE_ID).translation_placeholders["ai_upgrade_url"] == AI_UPGRADE_URL
    await async_unload_and_join(hass, mock_entry)
