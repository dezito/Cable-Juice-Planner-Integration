"""The sidebar dashboard: what the setup reads from Home Assistant, and editing, resetting and its icon."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner import const

from .conftest import (
    MOCK_OPTIONS,
    OBJECT_PREFIX,
    async_setup,
    async_unload_and_join,
    make_entry,
    set_source_states,
)


async def test_the_dashboard_setup_reads_the_integration_of_the_forecast_sensor(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """async_setup_dashboard looks the forecast sensor up in the entity registry (on the event loop) and hands its
    platform to the render in the executor."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.cable_juice_planner.management import dashboard_build

    er.async_get(hass).async_get_or_create("sensor", "forecast_solar", "plane_today", suggested_object_id="energy_production_today")
    seen: list[str | None] = []
    monkeypatch.setattr(dashboard_build.setup, "render_dashboard", lambda *args, **kwargs: seen.append(args[6] if len(args) > 6 else kwargs.get("forecast_platform")) or "")
    monkeypatch.setattr(dashboard_build.setup, "_write_if_changed", lambda path, content: False)
    hass.data[LOVELACE_DATA] = SimpleNamespace(dashboards={})
    entry = make_entry(options={**MOCK_OPTIONS, "production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.energy_production_today"})
    entry.add_to_hass(hass)
    config = const.build_config(dict(entry.options))
    await dashboard_build.async_setup_dashboard(hass, entry, config, "test")
    assert seen == ["forecast_solar"]


async def test_the_dashboard_setup_builds_the_row_of_the_cars_charger_select(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """The select of the charger the car is on exists only for a car with several chargers and comes and goes without a new
    dashboard: its row is always built (the status card shows a row only while the entity has a state)."""
    from custom_components.cable_juice_planner.management import dashboard_build

    seen: list[set[str]] = []
    monkeypatch.setattr(dashboard_build.setup, "render_dashboard", lambda config, prefix, entry_id, existing, *args: seen.append(set(existing)) or "")
    monkeypatch.setattr(dashboard_build.setup, "_write_if_changed", lambda path, content: False)
    hass.data[LOVELACE_DATA] = SimpleNamespace(dashboards={})
    entry = make_entry()
    entry.add_to_hass(hass)
    await dashboard_build.async_setup_dashboard(hass, entry, const.build_config(dict(entry.options)), "test")
    assert "select.cjp_test_charger" in seen[0] and hass.states.get("select.cjp_test_charger") is None


async def test_sidebar_dashboard_can_be_edited_and_reset(hass: HomeAssistant, hass_ws_client, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "dashboard": True})
    await async_setup(hass, entry)
    client = await hass_ws_client(hass)

    async def command(message: dict) -> dict:
        await client.send_json_auto_id({"url_path": "cjp-test", **message})
        response = await client.receive_json()
        assert response["success"], response
        return response["result"]

    generated = await command({"type": "lovelace/config"})
    assert generated["views"]
    # storage mode: the frontend offers the edit UI and the raw configuration editor
    panel = hass.data["frontend_panels"]["cjp-test"]
    assert panel.config == {"mode": "storage"}

    await command({"type": "lovelace/config/save", "config": {"views": [{"title": "Mine"}]}})
    assert await command({"type": "lovelace/config"}) == {"views": [{"title": "Mine"}]}

    # the edits survive a reload, the generated dashboard is not shown over them
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await command({"type": "lovelace/config"}) == {"views": [{"title": "Mine"}]}

    await hass.services.async_call("button", "press", {"entity_id": f"button.{OBJECT_PREFIX}_reset_dashboard"}, blocking=True)
    assert await command({"type": "lovelace/config"}) == generated
    await async_unload_and_join(hass, entry)


async def test_sidebar_icon_follows_the_dashboard_icon_option(hass: HomeAssistant, tmp_path) -> None:
    hass.config.config_dir = str(tmp_path)
    set_source_states(hass)
    entry = make_entry(options={**MOCK_OPTIONS, "dashboard": True})
    await async_setup(hass, entry)
    # no choice yet: the default icon
    assert hass.data["frontend_panels"]["cjp-test"].sidebar_icon == "mdi:ev-station"

    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard_icon": "mdi:car-electric"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data["frontend_panels"]["cjp-test"].sidebar_icon == "mdi:car-electric"
    assert hass.data[LOVELACE_DATA].dashboards["cjp-test"].config["icon"] == "mdi:car-electric"

    # a stored value that is not an icon name falls back to the default instead of breaking the sidebar
    hass.config_entries.async_update_entry(entry, options={**entry.options, "dashboard_icon": "not an icon"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data["frontend_panels"]["cjp-test"].sidebar_icon == "mdi:ev-station"
    await async_unload_and_join(hass, entry)
