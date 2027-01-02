"""The Lovelace dashboard of an instance: added to the sidebar, edited, reset and removed, and the repair of an old saved copy."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import yaml

from homeassistant.components import frontend
from homeassistant.components.lovelace import dashboard as lovelace_dashboard
from homeassistant.components.lovelace.const import LOVELACE_DATA, MODE_STORAGE
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.json import cached_json_fragment, json_fragment
from homeassistant.helpers.storage import Store

from ...const import CONF_CAR_NAME, DOMAIN, dashboard_icon, normalize_prefix, object_prefix, sidebar_title
from .render import render_dashboard

_LOGGER = logging.getLogger(__name__)

# the cards and styles of earlier versions: a saved copy of the dashboard that still has one needs a reset (repair)
OLD_CARD_MARKERS = ("custom:apexcharts-card", "custom:config-template-card", "custom:timer-bar-card")
DASHBOARD_ISSUE = "dashboard_custom_old_cards"


def dashboard_url(prefix: str) -> str:
    """Frontend url of the dashboard (Lovelace requires a '-' in it)."""
    prefix = normalize_prefix(prefix)
    return f"cjp-{prefix.replace('_', '-')}" if prefix else "cjp-planner"


def dashboard_file(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(".storage", f"{DOMAIN}.{entry_id}.dashboard.yaml"))


def custom_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """The user's edited copy of the dashboard."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.dashboard_custom")


class CJPDashboard(lovelace_dashboard.LovelaceYAML):
    """The generated YAML file, but editable: the frontend only offers editing in storage mode."""

    def __init__(
        self, hass: HomeAssistant, url_path: str, config: dict[str, Any], store: Store[dict[str, Any]], custom: dict[str, Any] | None,
        *, entry_id: str, name: str,
    ) -> None:
        super().__init__(hass, url_path, config)
        self._store = store
        self._custom = custom
        self._entry_id = entry_id
        self._name = name
        self._custom_json: json_fragment | None = None

    @property
    def mode(self) -> str:
        return MODE_STORAGE

    @property
    def customized(self) -> bool:
        return self._custom is not None

    async def async_get_info(self) -> dict[str, Any]:
        info = await super().async_get_info()
        return {**info, "mode": self.mode}

    async def async_load(self, force: bool) -> dict[str, Any]:
        if self._custom is not None:
            return self._custom
        return await super().async_load(force)

    async def async_json(self, force: bool) -> json_fragment:
        if self._custom is not None:
            if self._custom_json is None:
                self._custom_json = cached_json_fragment(self._custom)
            return self._custom_json
        return await super().async_json(force)

    async def async_save(self, config: dict[str, Any]) -> None:
        self._custom = config
        self._custom_json = None
        await self._store.async_save({"config": config})
        _async_check_custom_copy(self.hass, self._entry_id, self._name, config)
        self._config_updated()

    async def async_delete(self) -> None:
        """Back to the generated dashboard."""
        self._custom = None
        self._custom_json = None
        await self._store.async_remove()
        ir.async_delete_issue(self.hass, DOMAIN, dashboard_issue_id(self._entry_id))
        self._config_updated()


def _write_if_changed(path: Path, content: str) -> bool:
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def dashboard_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{DASHBOARD_ISSUE}"


def uses_old_cards(config: dict[str, Any]) -> bool:
    """A saved copy that names a card or a style of an earlier version (the generated dashboard has none)."""
    text = json.dumps(config, ensure_ascii=False)
    return any(marker in text for marker in OLD_CARD_MARKERS)


@callback
def _async_check_custom_copy(hass: HomeAssistant, entry_id: str, name: str, config: dict[str, Any] | None) -> None:
    """Raise the repair while the saved copy of the dashboard uses cards of earlier versions, delete it once the copy is
    clean or the dashboard is reset. It only informs: a fix would drop the user's edits. Re-raising keeps an Ignore."""
    issue_id = dashboard_issue_id(entry_id)
    if config is not None and uses_old_cards(config):
        if hass.config_entries.async_get_entry(entry_id) is None:
            return  # the entry is being removed: Home Assistant would never clear a repair raised now
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=entry_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=DASHBOARD_ISSUE,
            translation_placeholders={"name": name},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_setup_dashboard(hass: HomeAssistant, entry: ConfigEntry, config: dict[str, Any], prefix: str) -> None:
    """Render the dashboard and add it to the sidebar until the entry unloads."""
    lovelace = hass.data.get(LOVELACE_DATA)
    if lovelace is None:
        _LOGGER.warning("Lovelace is not loaded, the Cable Juice Planner dashboard is not available")
        return
    url_path = dashboard_url(prefix)
    existing_dashboard = lovelace.dashboards.get(url_path)
    if existing_dashboard is not None and not isinstance(existing_dashboard, CJPDashboard):
        _LOGGER.warning("A dashboard already uses /%s, the Cable Juice Planner dashboard is not added", url_path)
        return

    path = dashboard_file(hass, entry.entry_id)
    existing = set(hass.states.async_entity_ids())
    existing.update(entity.entity_id for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id))
    # the select of the charger the car is on is always there (unavailable while the car has one charger, and the status card
    # leaves its row out then): its row is always built
    existing.add(f"select.{object_prefix(prefix)}_charger")
    forecast_entity = config["solar"]["entity_ids"]["forecast_entity_id"]
    forecast_entry = er.async_get(hass).async_get(forecast_entity) if forecast_entity else None
    forecast_platform = forecast_entry.platform if forecast_entry else None

    def _render() -> bool:
        return _write_if_changed(
            path,
            render_dashboard(
                config, prefix, entry.entry_id, existing, hass.config.currency, str(hass.config.units.length_unit), forecast_platform
            ),
        )

    try:
        changed = await hass.async_add_executor_job(_render)
    except (OSError, yaml.YAMLError) as err:
        _LOGGER.error("Could not create the Cable Juice Planner dashboard: %s", err)
        return

    store = custom_store(hass, entry.entry_id)
    stored = await store.async_load()
    _async_check_custom_copy(hass, entry.entry_id, entry.title, stored["config"] if stored else None)
    title = sidebar_title(prefix, entry.data.get(CONF_CAR_NAME))
    icon = dashboard_icon(config.get("dashboard_icon"))
    cjp_dashboard = CJPDashboard(
        hass,
        url_path,
        {"mode": MODE_STORAGE, "filename": str(path), "title": title, "icon": icon, "show_in_sidebar": True, "require_admin": False},
        store,
        stored["config"] if stored else None,
        entry_id=entry.entry_id,
        name=entry.title,
    )
    lovelace.dashboards[url_path] = cjp_dashboard
    frontend.async_register_built_in_panel(
        hass,
        "lovelace",
        frontend_url_path=url_path,
        sidebar_title=title,
        sidebar_icon=icon,
        require_admin=False,
        config={"mode": MODE_STORAGE},
        update=existing_dashboard is not None,
    )
    _LOGGER.info("Dashboard available at /%s%s", url_path, " (edited in the UI)" if cjp_dashboard.customized else " (updated)" if changed else "")

    @callback
    def _remove() -> None:
        if lovelace.dashboards.get(url_path) is cjp_dashboard:
            lovelace.dashboards.pop(url_path)
            frontend.async_remove_panel(hass, url_path)

    entry.async_on_unload(_remove)


async def async_reset_dashboard(hass: HomeAssistant, prefix: str) -> None:
    """Drop the user's edits: the generated dashboard is shown again."""
    lovelace = hass.data.get(LOVELACE_DATA)
    dashboard = lovelace.dashboards.get(dashboard_url(prefix)) if lovelace else None
    if isinstance(dashboard, CJPDashboard):
        await dashboard.async_delete()


async def async_remove_dashboard_file(hass: HomeAssistant, entry_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, dashboard_issue_id(entry_id))
    await hass.async_add_executor_job(dashboard_file(hass, entry_id).unlink, True)
    await custom_store(hass, entry_id).async_remove()
