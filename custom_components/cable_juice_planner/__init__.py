"""Cable Juice Planner - EV charging planner for Home Assistant."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import logging
from typing import Any

from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry, ConfigEntryChange
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.restore_state import async_get as async_get_restore_data
from homeassistant.helpers.typing import ConfigType

from .management.blueprint_recipe import recipe_name, remove_recipe
from .management.backup import async_export
from .charger_unit import ChargerUnit, async_link_car, async_refresh_devices, async_unlink_charger, car_automation_issue_id, old_blueprint_issue_id, reload_key, shared_issue_id
from .upgrade_notice import refresh_stored_notice
from .const import CONF_ENTITY_PREFIX, CONF_SITE, DOMAIN, SIGNAL_CHARGER_LINKS, is_charger_entry, PLATFORMS
from .coordinator import CJPCoordinator
from .const import FILL_UP_REMOVED_ISSUE, MANUFACTURER, MIGRATED_CHARGING_METHOD, normalize_prefix
from .management.blueprint_install import async_install_blueprints
from .management.dashboard_build import async_remove_dashboard_file, async_setup_dashboard, dashboard_issue_id
from .management.dependency_checks import remove_issues
from .management.frontend import async_load_cards, async_unload_cards
from .management.downgrade import CHARGER_UNITS_MINOR, async_check_downgrade, async_remove_downgrade_issue
from .management.voltage_issue import async_check_voltage, async_remove_voltage_issue
from .management.wh_history import async_remove_wh_history_issue
from .management.health_checks import async_remove_health_store
from .management.history_transfer import forget_history_lock
from .utils.battmind import BATTMIND_DOMAIN, battmind_site
from .site import (
    ISSUE_PHASE_METER_EXTRA,
    ISSUE_PHASE_METER_MISSING,
    CJPSite,
    battmind_issue_id,
    fuse_issue_id,
    phase_meter_issue_id,
    grid_power_issue_id,
    phase_units_issue_id,
)
from .migration import async_migrate_entry  # noqa: F401 (Home Assistant calls it here)
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

# the AI lookup tools (llm_tools/), imported with the integration: a failure is logged here and never stops a car's setup
try:
    from .llm_tools import async_register_llm_api, async_unregister_llm_api_if_unused
except Exception:  # noqa: BLE001
    _LOGGER.exception("Could not load the Cable Juice Planner AI tools")
    async_register_llm_api = None  # type: ignore[assignment]
    async_unregister_llm_api_if_unused = None  # type: ignore[assignment]
# the AI control tools (llm_control/), a second API of their own: a failure is logged, and the read-only API is not affected
try:
    from .llm_control import async_register_control_api, async_unregister_control_api_if_unused as async_unregister_control_if_unused
except Exception:  # noqa: BLE001
    _LOGGER.exception("Could not load the Cable Juice Planner AI control tools")
    async_register_control_api = None  # type: ignore[assignment]
    async_unregister_control_if_unused = None  # type: ignore[assignment]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

CJPConfigEntry = ConfigEntry[CJPCoordinator]
SITE_PLATFORMS = ["sensor", "binary_sensor"]
CHARGER_PLATFORMS = ["sensor", "select", "switch"]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the Cable Juice Planner services."""
    from .flow.entry import CJPConfigFlow  # noqa: PLC0415 - (the version this one knows)

    if CJPConfigFlow.MINOR_VERSION < CHARGER_UNITS_MINOR:
        # the notice of 2.0 about the conversion to charger entries has no text in a version that does not know chargers
        ir.async_delete_issue(hass, DOMAIN, "cjp_upgrade_charger_units")
    else:
        refresh_stored_notice(hass)

    async_setup_services(hass)
    await async_install_blueprints(hass)
    return True


async def _async_run_after_home_assistant_started(
    hass: HomeAssistant,
    entry: ConfigEntry,
    action: Callable[[], Coroutine[Any, Any, None]],
    name: str,
) -> None:
    """Run post-setup work after every integration has had its startup turn."""
    if hass.state is CoreState.running:
        await action()
        return

    async def _async_run() -> None:
        # Let all other homeassistant_started listeners run before inspecting
        # their entities. This keeps generated dashboards independent of setup order.
        await asyncio.sleep(0)
        await action()

    unsub: Callable[[], None] | None = None

    @callback
    def _started(_event: Event) -> None:
        # HA removed the fired one-time listener, removing it again on unload logs an error
        nonlocal unsub
        unsub = None
        entry.async_create_task(hass, _async_run(), name=name)

    @callback
    def _cancel() -> None:
        if unsub is not None:
            unsub()

    unsub = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _started)
    entry.async_on_unload(_cancel)


async def async_setup_entry(hass: HomeAssistant, entry: CJPConfigEntry) -> bool:
    if entry.data.get(CONF_SITE):
        return await _async_setup_site(hass, entry)
    if is_charger_entry(entry):
        return await _async_setup_charger(hass, entry)
    # the AI tools first: a conversation agent that ticks the API fails when it is not registered, so it stays registered
    # over unload, reload and a failed setup (removed only with the last car, async_remove_entry)
    _ai_tools_register(hass)
    coordinator = CJPCoordinator(hass, entry)
    entry.runtime_data = coordinator
    await coordinator.async_setup()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # the bundled dashboard cards: served and loaded on every page, whatever the dashboard option says. The cleanup is
    # registered first, so it also runs when the loading or a later setup step fails (Home Assistant runs on_unload then)
    entry.async_on_unload(lambda: async_unload_cards(hass, entry.entry_id))
    await async_load_cards(hass, entry.entry_id)
    if MIGRATED_CHARGING_METHOD in entry.data:
        # the select has applied it: it is a start value, not a setting (the method is the select's own state from now on).
        # The select's state is written now, not at the next dump of the restore states (15 minutes: a power cut before it
        # would start the default method with a repair that says weekly). Before the update listener, so it does not reload
        if dump_states := getattr(async_get_restore_data(hass), "async_dump_states", None):
            await dump_states()
        hass.config_entries.async_update_entry(entry, data={key: value for key, value in entry.data.items() if key != MIGRATED_CHARGING_METHOD})
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    # checked on every setup: a changed voltage reloads the entry (management/voltage_issue.py)
    async_check_voltage(hass, entry)
    # an entry that a newer version (2.0) upgraded: the repair that offers the backup from before it
    from .flow.entry import CJPConfigFlow  # noqa: PLC0415 - (the version this one knows)

    await async_check_downgrade(hass, entry, CJPConfigFlow.MINOR_VERSION)
    if coordinator.config.get("dashboard"):
        await _async_run_after_home_assistant_started(
            hass,
            entry,
            lambda: async_setup_dashboard(hass, entry, coordinator.config, coordinator.prefix),
            f"cjp_{coordinator.prefix}_dashboard_startup",
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, dashboard_issue_id(entry.entry_id))
    coordinator.async_start()
    # after the update listener is added: writing the link must not reload the car. The entry's task: an unload waits for it
    entry.async_create_task(hass, async_link_car(hass, entry.entry_id), name=f"cjp_{coordinator.prefix}_link_charger")
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    return True


def _ai_tools_register(hass: HomeAssistant) -> None:
    """The AI lookup tools (llm_tools/) and the AI control tools (llm_control/), each its own API, once for Home Assistant.
    A failure is logged and never stops the car's setup."""
    if async_register_llm_api is not None:
        async_register_llm_api(hass)
    if async_register_control_api is not None:
        async_register_control_api(hass)


def _ai_tools_unregister(hass: HomeAssistant, entry_id: str) -> None:
    """Removed with the last car entry: the entry being removed is not counted. Each API is removed on its own."""
    if async_unregister_llm_api_if_unused is not None:
        async_unregister_llm_api_if_unused(hass, entry_id)
    if async_unregister_control_if_unused is not None:
        async_unregister_control_if_unused(hass, entry_id)


async def _async_setup_charger(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """A charger: its device and the sensors that show its cars (charger_unit/)."""
    unit = entry.runtime_data = ChargerUnit(hass, entry)
    await unit.async_load_log()
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_CHARGER_LINKS, unit.async_check_active_car))
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_CHARGER_LINKS, unit.async_check_shared_issue))
    for unsub in unit.async_start_watching():
        entry.async_on_unload(unsub)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer=MANUFACTURER,
        model="Charger",
        entry_type=dr.DeviceEntryType.SERVICE,
    )
    async_refresh_devices(hass)
    await hass.config_entries.async_forward_entry_setups(entry, CHARGER_PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_charger_updated))
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    return True


async def _async_charger_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload for everything but the chosen car, which the entities read as they are."""
    if (unit := getattr(entry, "runtime_data", None)) is None or reload_key(entry) != unit.loaded:
        hass.config_entries.async_schedule_reload(entry.entry_id)


async def _async_setup_site(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """The shared grid connection: load balancing between the car instances."""
    site = CJPSite(hass, entry)

    @callback
    def _battmind_changed(change: ConfigEntryChange, changed: ConfigEntry) -> None:
        # BattMind's main fuse was added, changed, disabled or removed: the site uses its values or its own again. Only a
        # change of what the site uses reloads it (every entry's start and stop sends this too)
        if changed.domain == BATTMIND_DOMAIN and battmind_site(hass) != site.battmind:
            hass.config_entries.async_schedule_reload(entry.entry_id)

    # before the first await: a change of BattMind's main fuse while the site starts is not missed
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _battmind_changed))
    entry.runtime_data = site
    hass.data.setdefault(DOMAIN, {})["site"] = site
    for other in hass.config_entries.async_loaded_entries(DOMAIN):
        if isinstance(other.runtime_data, CJPCoordinator):
            site.register(other.runtime_data)
    await hass.config_entries.async_forward_entry_setups(entry, SITE_PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_on_update))
    site.set_battmind_issue()
    await _async_run_after_home_assistant_started(hass, entry, site.async_start, "cjp_site_startup")
    async_refresh_devices(hass)
    return True


async def _async_reload_on_update(hass: HomeAssistant, entry: ConfigEntry) -> None:
    hass.config_entries.async_schedule_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: CJPConfigEntry) -> bool:
    if entry.data.get(CONF_SITE):
        unloaded = await hass.config_entries.async_unload_platforms(entry, SITE_PLATFORMS)
        if unloaded:
            hass.data.get(DOMAIN, {}).pop("site", None)
            await entry.runtime_data.async_stop()
        return unloaded
    if is_charger_entry(entry):
        unloaded = await hass.config_entries.async_unload_platforms(entry, CHARGER_PLATFORMS)
        if unloaded:
            async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)  # disabled or removed: the cars' charger select and sensor follow
        return unloaded
    # a running test of the charger automation puts the plan back first: with the entities gone nothing can publish it
    if (coordinator := getattr(entry, "runtime_data", None)) is not None:
        await coordinator.async_unload_charger_test()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_unload()
        # also a car that was disabled: its charger has one car less
        async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: CJPConfigEntry) -> None:
    if entry.data.get(CONF_SITE):
        # the site's own repair (an unload keeps it, like every repair)
        ir.async_delete_issue(hass, DOMAIN, phase_units_issue_id(entry.entry_id))
        ir.async_delete_issue(hass, DOMAIN, fuse_issue_id(entry.entry_id))
        ir.async_delete_issue(hass, DOMAIN, grid_power_issue_id(entry.entry_id))
        ir.async_delete_issue(hass, DOMAIN, battmind_issue_id(entry.entry_id))
        async_refresh_devices(hass)
        return
    if is_charger_entry(entry):
        ir.async_delete_issue(hass, DOMAIN, shared_issue_id(entry.entry_id))
        async_unlink_charger(hass, entry.entry_id)
        return
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    # the AI tools go with the last car, not with an unload (they answer "not_loaded" meanwhile)
    _ai_tools_unregister(hass, entry.entry_id)
    ir.async_delete_issue(hass, DOMAIN, car_automation_issue_id(entry.entry_id))
    for issue in (ISSUE_PHASE_METER_MISSING, ISSUE_PHASE_METER_EXTRA):
        ir.async_delete_issue(hass, DOMAIN, phase_meter_issue_id(entry.entry_id, issue))
    ir.async_delete_issue(hass, DOMAIN, old_blueprint_issue_id(entry.entry_id))
    await hass.async_add_executor_job(remove_recipe, hass.config.path(recipe_name(normalize_prefix(entry.data.get(CONF_ENTITY_PREFIX)))))
    from .management.storage import CJPStorage  # noqa: PLC0415

    remove_issues(hass, entry.entry_id)
    ir.async_delete_issue(hass, DOMAIN, f"{FILL_UP_REMOVED_ISSUE}_{entry.entry_id}")
    async_remove_voltage_issue(hass, entry.entry_id)
    async_remove_wh_history_issue(hass, entry.entry_id)
    async_remove_downgrade_issue(hass, entry.entry_id)
    try:
        await async_remove_health_store(hass, entry.entry_id)
    except Exception:  # noqa: BLE001 - a health store that can't be deleted must not stop the backup below
        _LOGGER.exception("Could not delete the health state of %s", entry.title)
    # the unload has closed the history; it is still open only when the unload failed: no import may write a database that is deleted
    if isinstance(coordinator := getattr(entry, "runtime_data", None), CJPCoordinator):
        await coordinator.async_close_history()
    # the data can be imported again (config flow of a new instance, or import_data)
    try:
        await async_export(hass, entry, "deleted")
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not back up %s, its databases are kept in .storage", entry.title)
        return
    await CJPStorage(hass, entry.entry_id).async_remove()
    forget_history_lock(hass, entry.entry_id)
    await async_remove_dashboard_file(hass, entry.entry_id)


async def _async_update_listener(hass: HomeAssistant, entry: CJPConfigEntry) -> None:
    coordinator: CJPCoordinator = entry.runtime_data
    if coordinator.ignore_next_update:
        # the learned charging loss was written to the options, no reload needed
        coordinator.ignore_next_update = False
        return
    hass.config_entries.async_schedule_reload(entry.entry_id)
