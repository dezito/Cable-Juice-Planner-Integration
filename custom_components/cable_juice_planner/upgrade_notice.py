"""A repair, once, for a setup that has been converted to charger entries (config version 2.9).

It is only made for cars that are migrated from an older version, never for a new car. It says what was done and what is
new, and is made again as each car is linked to its charger, so it ends up listing every car with its charger and backup.
The repair is persistent: it stays over a restart of Home Assistant until the user ignores it. Its text is in the
translations (issues.charger_upgrade); only the line of each car is made here, in the language of the car. A short
notification (the bell) with the same title and the cars says it too and points to the repair; it is made again with each car
that is linked, and is gone after a restart or when it is dismissed.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import AI_UPGRADE_URL, DOMAIN, normalize_language
from .utils.formatting import load_texts, translate

_LOGGER = logging.getLogger(__name__)

NOTICE_ID = "cjp_upgrade_charger_units"
NOTICE_KEY = "charger_upgrade"  # strings.json: issues.charger_upgrade
_KEY = "upgraded_cars"


def _upgraded(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    return hass.data.setdefault(DOMAIN, {}).setdefault(_KEY, {})


async def async_note_upgraded_car(hass: HomeAssistant, car_id: str, label: str, language: str | None, backup: str | None) -> None:
    """A car has been migrated: it is in the notice, with the backup that was made of it (None: none could be made)."""
    _upgraded(hass)[car_id] = {"car": label, "language": language, "backup": backup, "charger": None}
    await _async_show(hass)


async def async_note_linked_car(hass: HomeAssistant, car_id: str, charger_title: str) -> None:
    """A migrated car has got its charger: the notice names it."""
    item = _upgraded(hass).get(car_id)
    if item is None or item["charger"] == charger_title:
        return
    item["charger"] = charger_title
    await _async_show(hass)


def refresh_stored_notice(hass: HomeAssistant) -> None:
    """Give the notice a version of 2.0 stored before the link to the upgrade prompt the placeholder its text now has.

    The repair is persistent: after a restart it comes back with the placeholders stored with it, and the text of the translations
    would show {ai_upgrade_url} (the notice is only made again by a migration). Whether it was ignored is kept by the registry.
    """
    issue = ir.async_get(hass).async_get_issue(DOMAIN, NOTICE_ID)
    stored = (issue.translation_placeholders if issue else None) or {}
    if issue is None or "ai_upgrade_url" in stored:
        return
    ir.async_create_issue(
        hass, DOMAIN, NOTICE_ID, is_fixable=False, is_persistent=True, severity=ir.IssueSeverity.WARNING,
        translation_key=NOTICE_KEY, translation_placeholders={**stored, "ai_upgrade_url": AI_UPGRADE_URL},
    )


async def _async_show(hass: HomeAssistant) -> None:
    items = list(_upgraded(hass).values())
    if not items:
        return
    language = normalize_language(next((item["language"] for item in items if item["language"]), None), normalize_language(hass.config.language))
    try:
        texts = await hass.async_add_executor_job(load_texts, language)
    except Exception:  # noqa: BLE001 - the notice must never stop the migration
        _LOGGER.warning("Could not load the texts of the upgrade notice", exc_info=True)
        return

    def t(key: str, **fmt: str) -> str:
        return translate(texts, f"ui.charger_upgrade.{key}", **fmt)

    cars = "\n".join(
        t(
            "car_line",
            car=item["car"],
            charger=item["charger"] or t("pending"),
            backup=f"`{item['backup']}`" if item["backup"] else t("no_backup"),
        )
        for item in items
    )
    ir.async_create_issue(
        hass, DOMAIN, NOTICE_ID, is_fixable=False, is_persistent=True, severity=ir.IssueSeverity.WARNING,
        translation_key=NOTICE_KEY, translation_placeholders={"cars": cars, "ai_upgrade_url": AI_UPGRADE_URL},
    )
    persistent_notification.async_create(hass, t("notification_message", cars=cars), title=t("notification_title"), notification_id=NOTICE_ID)
