"""Cable Juice Planner - EV charging planner for Home Assistant."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry, ConfigEntryChange
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.restore_state import async_get as async_get_restore_data
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType

from .management.automation_inputs import automations_using_entity
from .management.blueprint_recipe import recipe_name, remove_recipe
from .management.backup import BACKUP_DIR, async_export, async_get_stored_state, async_import
from .charger_unit import ChargerUnit, async_link_car, async_refresh_devices, async_unlink_charger, car_automation_issue_id, car_label, old_blueprint_issue_id, reload_key, shared_issue_id
from .upgrade_notice import async_note_upgraded_car, refresh_stored_notice
from .const import (
    CONF_ENTITY_PREFIX,
    CONF_NEEDS_CHARGER,
    CONF_SITE,
    DOMAIN,
    SIGNAL_CHARGER_LINKS,
    is_car_entry,
    is_charger_entry,
    PLATFORMS,
    SERVICE_ADD_PUBLIC_CHARGING,
    SERVICE_CHOOSE_HOURS,
    SERVICE_DEBUG_INFO,
    SERVICE_ENFORCE_PLANNING,
    SERVICE_EXPORT_DEBUG,
    SERVICE_EXPORT_DATA,
    SERVICE_EXPORT_COMPANY_CAR,
    SERVICE_EXPORT_HISTORY,
    SERVICE_IMPORT_DATA,
    SERVICE_IMPORT_HISTORY,
)
from .coordinator import CJPCoordinator
from .engine.planner.hour_rules import HOUR_CHOICES, MAX_HOURS
from .const import (
    CHARGING_METHOD_WEEKLY,
    FILL_UP_REMOVED_ISSUE,
    FILL_UP_UNUSED_ISSUE,
    HISTORY_DAYS_VERSION,
    MANUFACTURER,
    MIGRATED_CHARGING_METHOD,
    MIGRATED_LAST_FULL_CHARGE,
    normalize_prefix,
    object_prefix,
    strip_removed_options,
    upgrade_history_days,
    upgrade_options,
)
from .management.blueprint_install import async_install_blueprints
from .management.company_car import async_export_company_car, notify_company_car
from .management.dashboard_build import async_remove_dashboard_file, async_setup_dashboard, dashboard_issue_id
from .management.dependency_checks import remove_issues
from .management.frontend import async_load_cards, async_unload_cards
from .management.downgrade import CHARGER_UNITS_MINOR, async_check_downgrade, async_remove_downgrade_issue
from .management.voltage_issue import async_check_voltage, async_remove_voltage_issue
from .management.wh_history import async_remove_wh_history_issue
from .management.health_checks import async_remove_health_store
from .management.debug_export import DEBUG_DIR, DebugDownloadView, async_export_debug, async_notify_debug, install_log_buffer
from .management.history_transfer import HISTORY_DIR, HistoryDownloadView, async_export_history, async_import_history, forget_history_lock, notify_export, notify_import
from .utils.battmind import BATTMIND_DOMAIN, battmind_site
from .utils.helpers import float_or_none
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

_LOGGER = logging.getLogger(__name__)

# the AI lookup tools (llm_tools.py), imported with the integration: a failure is logged here and never stops a car's setup
try:
    from .llm_tools import async_register_llm_api, async_unregister_llm_api_if_unused
except Exception:  # noqa: BLE001
    _LOGGER.exception("Could not load the Cable Juice Planner AI tools")
    async_register_llm_api = None  # type: ignore[assignment]
    async_unregister_llm_api_if_unused = None  # type: ignore[assignment]
# the AI control tools (llm_control.py), a second API of their own: a failure is logged, and the read-only API is not affected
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
REMOVED_ENTITIES = (("number", "solar_sell_fixed_price"), ("switch", "deactivate_script"), ("button", "restart_script"))

SERVICE_SCHEMA = vol.Schema({vol.Optional("config_entry_id"): cv.string})
IMPORT_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("file"): cv.string,
        vol.Optional("restore_configuration", default=False): cv.boolean,
    }
)
IMPORT_HISTORY_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("file"): cv.string,
        vol.Optional("dry_run", default=True): cv.boolean,
        # SHA-256; an empty one is refused, never taken as "do not check"
        vol.Optional("file_hash"): vol.All(cv.string, vol.Match(r"[0-9A-Fa-f]{64}\Z", msg="expected the file_hash from the response of the dry run")),
    }
)
COMPANY_CAR_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        # a month that does not exist, or has not begun, is refused with a translated message (management/company_car.py)
        vol.Optional("month"): cv.string,
        vol.Optional("rate"): vol.Coerce(float),
    }
)
# vol.Range rejects nan and inf as well (their comparisons are false), a bare vol.Coerce(float) does not.
# The cost is an amount in the user's own currency and is never scaled: the cap only keeps out an absurd value and is high
# enough for currencies worth much less than a krone (JPY, KRW, HUF, IDR, VND ...).
PUBLIC_CHARGING_MAX_COST = 1_000_000_000
PUBLIC_CHARGING_MAX_KWH = 1000
_PERCENT = vol.All(vol.Coerce(float), vol.Range(min=0, max=100))
PUBLIC_CHARGING_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        vol.Required("charging_session_start"): cv.datetime,
        vol.Optional("battery_level_begin"): _PERCENT,
        vol.Optional("battery_level_end"): _PERCENT,
        vol.Optional("battery_level_added"): _PERCENT,
        vol.Optional("battery_kwh_added"): vol.All(vol.Coerce(float), vol.Range(min=0, max=PUBLIC_CHARGING_MAX_KWH)),
        vol.Required("total_charging_cost"): vol.All(vol.Coerce(float), vol.Range(min=0, max=PUBLIC_CHARGING_MAX_COST)),
        vol.Optional("include_charging_loss", default=True): cv.boolean,
        vol.Optional("add_to_history", default=False): cv.boolean,
    }
)

CHOOSE_HOURS_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        # without a start (only with "automatic") every choice is taken away
        vol.Optional("start"): cv.datetime,
        vol.Optional("hours", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_HOURS)),
        vol.Required("choice"): vol.In(HOUR_CHOICES),
    }
)


def _validation_error(err: HomeAssistantError) -> ServiceValidationError:
    """A translated ServiceValidationError for an error from a service action."""
    if err.translation_domain == DOMAIN and err.translation_key:
        return ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=err.translation_key,
            translation_placeholders=err.translation_placeholders,
        )
    return ServiceValidationError(translation_domain=DOMAIN, translation_key="action_failed", translation_placeholders={"error": str(err)})


def _coordinators(hass: HomeAssistant, call: ServiceCall) -> list[CJPCoordinator]:
    entry_id = call.data.get("config_entry_id")
    entries = [entry for entry in hass.config_entries.async_loaded_entries(DOMAIN) if isinstance(entry.runtime_data, CJPCoordinator)]
    if entry_id:
        entries = [entry for entry in entries if entry.entry_id == entry_id]
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="entry_not_loaded", translation_placeholders={"entry_id": entry_id}
            )
    return [entry.runtime_data for entry in entries]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the Cable Juice Planner services."""
    from .flow.entry import CJPConfigFlow  # noqa: PLC0415 - (the version this one knows)

    if CJPConfigFlow.MINOR_VERSION < CHARGER_UNITS_MINOR:
        # the notice of 2.0 about the conversion to charger entries has no text in a version that does not know chargers
        ir.async_delete_issue(hass, DOMAIN, "cjp_upgrade_charger_units")
    else:
        refresh_stored_notice(hass)

    async def _debug_info(call: ServiceCall) -> ServiceResponse:
        output = {}
        for coordinator in _coordinators(hass, call):
            output[coordinator.object_prefix] = await coordinator.async_debug_info()
        return {"debug_info": output} if call.return_response else None

    async def _export_debug(call: ServiceCall) -> ServiceResponse:
        files = {}
        for coordinator in _coordinators(hass, call):
            name = await async_export_debug(hass, coordinator)
            await async_notify_debug(hass, coordinator, name)
            files[coordinator.object_prefix] = f"{DEBUG_DIR}/{name}"
        return {"files": files} if call.return_response else None

    async def _enforce_planning(call: ServiceCall) -> None:
        for coordinator in _coordinators(hass, call):
            coordinator.async_enforce_planning()

    async def _choose_hours(call: ServiceCall) -> ServiceResponse:
        coordinators = _coordinators(hass, call)
        if len(coordinators) != 1:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="choose_instance")
        result = await coordinators[0].async_choose_hours(call.data.get("start"), call.data["hours"], call.data["choice"])
        return result if call.return_response else None

    async def _add_public_charging(call: ServiceCall) -> ServiceResponse:
        coordinators = _coordinators(hass, call)
        if len(coordinators) != 1:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="choose_instance")
        data = {key: value for key, value in call.data.items() if key != "config_entry_id"}
        return await coordinators[0].async_add_public_charging_session(**data)

    async def _export_data(call: ServiceCall) -> ServiceResponse:
        files = {}
        for coordinator in _coordinators(hass, call):
            files[coordinator.object_prefix] = f"{BACKUP_DIR}/{await async_export(hass, coordinator.entry)}"
        return {"files": files} if call.return_response else None

    async def _import_data(call: ServiceCall) -> None:
        entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
        if entry is None or entry.domain != DOMAIN or not is_car_entry(entry):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="not_an_instance",
                translation_placeholders={"entry_id": call.data["config_entry_id"]},
            )
        try:
            await async_import(hass, entry, call.data["file"].split("/")[-1], call.data["restore_configuration"])
        except HomeAssistantError as err:
            raise _validation_error(err) from err

    async def _export_history(call: ServiceCall) -> ServiceResponse:
        coordinators = _coordinators(hass, call)
        files, rows = {}, {}
        for coordinator in coordinators:
            try:
                name, count = await async_export_history(hass, coordinator)
            except HomeAssistantError as err:
                if err.translation_key != "history_empty" or len(coordinators) == 1:
                    raise _validation_error(err) from err
                rows[coordinator.object_prefix] = 0  # one of several cars has not charged yet: the others get their file
                continue
            notify_export(hass, coordinator, name, count, link=bool(call.context.user_id))
            files[coordinator.object_prefix] = f"{HISTORY_DIR}/{name}"
            rows[coordinator.object_prefix] = count
        if coordinators and not files:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="history_empty",
                translation_placeholders={"title": ", ".join(coordinator.title for coordinator in coordinators)},
            )
        return {"files": files, "rows": rows} if call.return_response else None

    async def _export_company_car(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinators(hass, call)[0]
        try:
            result = await async_export_company_car(hass, coordinator, call.data.get("month"), call.data.get("rate"))
        except HomeAssistantError as err:
            raise _validation_error(err) from err
        notify_company_car(hass, coordinator, result, link=bool(call.context.user_id))
        return result if call.return_response else None

    async def _import_history(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinators(hass, call)[0]
        try:
            result = await async_import_history(hass, coordinator, call.data["file"].removeprefix(f"{HISTORY_DIR}/"), call.data["dry_run"], call.data.get("file_hash"))
        except HomeAssistantError as err:
            raise _validation_error(err) from err
        notify_import(hass, coordinator, result)
        return result if call.return_response else None

    # they write or show the data of the home, or replace it: administrators only
    for service, handler in (
        (SERVICE_EXPORT_DATA, _export_data),
        (SERVICE_DEBUG_INFO, _debug_info),
        (SERVICE_EXPORT_DEBUG, _export_debug),
        (SERVICE_EXPORT_HISTORY, _export_history),
    ):
        async_register_admin_service(hass, DOMAIN, service, handler, schema=SERVICE_SCHEMA, supports_response=SupportsResponse.OPTIONAL)
    # replaces the databases and can rewrite the entry options
    async_register_admin_service(hass, DOMAIN, SERVICE_IMPORT_DATA, _import_data, schema=IMPORT_SCHEMA)
    async_register_admin_service(
        hass, DOMAIN, SERVICE_IMPORT_HISTORY, _import_history, schema=IMPORT_HISTORY_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    async_register_admin_service(
        hass, DOMAIN, SERVICE_EXPORT_COMPANY_CAR, _export_company_car, schema=COMPANY_CAR_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    install_log_buffer()
    if getattr(hass, "http", None) is not None:
        hass.http.register_view(DebugDownloadView())
        hass.http.register_view(HistoryDownloadView())
    hass.services.async_register(DOMAIN, SERVICE_ENFORCE_PLANNING, _enforce_planning, schema=SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_CHOOSE_HOURS, _choose_hours, schema=CHOOSE_HOURS_SCHEMA, supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(
        DOMAIN, SERVICE_ADD_PUBLIC_CHARGING, _add_public_charging, schema=PUBLIC_CHARGING_SCHEMA, supports_response=SupportsResponse.ONLY
    )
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
    """The AI lookup tools (llm_tools.py) and the AI control tools (llm_control.py), each its own API, once for Home Assistant.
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
    """A charger: its device and the sensors that show its cars (charger_unit.py)."""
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


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Version 2: the stored prefix no longer contains the fixed cjp_ (cjp_tesla -> tesla)."""
    from .flow.entry import CJPConfigFlow  # (the version the entries are migrated to)

    upgrading = is_car_entry(entry) and (entry.version, entry.minor_version) < (CJPConfigFlow.VERSION, CJPConfigFlow.MINOR_VERSION)
    backup = await _async_backup_before_migration(hass, entry) if upgrading else None
    if entry.version == 1:
        data = dict(entry.data)
        if CONF_ENTITY_PREFIX in data:
            data[CONF_ENTITY_PREFIX] = normalize_prefix(data[CONF_ENTITY_PREFIX])
        hass.config_entries.async_update_entry(entry, data=data, version=2)
        _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2 (prefix %r)", entry.title, data.get(CONF_ENTITY_PREFIX))
    if entry.version == 2 and entry.minor_version < 2:
        _async_migrate_removed_entities(hass, entry)
    if entry.version == 2 and entry.minor_version < 3:
        _async_migrate_last_full_charge(hass, entry)
    if entry.version == 2 and entry.minor_version < 4:
        _async_migrate_removed_testing_mode(hass, entry)
    if entry.version == 2 and entry.minor_version < 5:
        _async_migrate_renamed_charger_power(hass, entry)
    if entry.version == 2 and entry.minor_version < 6:
        _async_migrate_removed_co2(hass, entry)
    if entry.version == 2 and entry.minor_version < 7:
        await _async_migrate_removed_fill_up(hass, entry)
    if entry.version == 2 and entry.minor_version < HISTORY_DAYS_VERSION:
        # 2.8: the old default of 15 days of consumption history becomes 56 (the forecast reads the same weekday)
        hass.config_entries.async_update_entry(
            entry, options=upgrade_history_days(entry.options, entry.minor_version), minor_version=HISTORY_DAYS_VERSION
        )
    if entry.version == 2 and entry.minor_version < 9:
        _async_migrate_charger_units(hass, entry)
    if upgrading:
        # once for the whole setup: what was done and what is new (upgrade_notice.py), never for a new car
        await async_note_upgraded_car(hass, entry.entry_id, car_label(entry), entry.options.get("language"), backup)
    return True


async def _async_backup_before_migration(hass: HomeAssistant, car: ConfigEntry) -> str | None:
    """Before a car is migrated, its settings and databases are exported (the same file as the export service, reason
    before_migration), so the old state can be restored with the import service. A failing backup must not stop the
    migration. The name of the file, None when none could be made."""
    try:
        return await async_export(hass, car, "before_migration")
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Could not back up %s before the migration: it goes on without", car.title, exc_info=True)
        return None


@callback
def _async_migrate_charger_units(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.9: chargers are entries of their own. A car is marked and gets its charger when it is set up."""
    data = dict(entry.data)
    if is_car_entry(entry):
        data[CONF_NEEDS_CHARGER] = True
    hass.config_entries.async_update_entry(entry, data=data, minor_version=9)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.9 (charger entries)", entry.title)


async def _async_migrate_removed_fill_up(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.7: the fill_up switch is gone, Optimal weekly charging is a charging method (select). A switch that was on
    gives the method weekly (kept in the entry until the select has applied it). A repair says what changed, for the automations
    and dashboards that used the switch: when it was on, and also when an automation in automations.yaml mentions it, on or off
    (the repair lists them). The stored state is read before the entity is removed."""
    data = dict(entry.data)
    ent_reg = er.async_get(hass)
    if entity_id := ent_reg.async_get_entity_id("switch", DOMAIN, f"{entry.entry_id}_fill_up"):
        stored = async_get_stored_state(hass, entity_id)
        state = hass.states.get(entity_id)
        was_on = (stored.state.state if stored else state.state if state else None) == "on"
        if was_on:
            data[MIGRATED_CHARGING_METHOD] = CHARGING_METHOD_WEEKLY
        # (also by the registry id: the device-based steps of the automation editor keep that instead of the entity id)
        used_by = await hass.async_add_executor_job(
            automations_using_entity, hass.config.path(AUTOMATION_CONFIG_PATH), entity_id, ent_reg.async_get(entity_id).id
        )
        if was_on or used_by:
            select_id = f"select.{object_prefix(entry.data.get(CONF_ENTITY_PREFIX))}_charging_method"
            ir.async_create_issue(
                hass,
                DOMAIN,
                f"{FILL_UP_REMOVED_ISSUE}_{entry.entry_id}",
                config_entry_id=entry.entry_id,
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=FILL_UP_REMOVED_ISSUE if was_on else FILL_UP_UNUSED_ISSUE,
                translation_placeholders={
                    "car": entry.title, "switch": entity_id, "select": select_id,
                    "automations": "\n" + "\n".join(f"- {name}" for name in used_by) if used_by else "-",
                },
            )
        ent_reg.async_remove(entity_id)
    hass.config_entries.async_update_entry(entry, data=data, minor_version=7)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.7 (fill_up switch removed, method %s)", entry.title, data.get(MIGRATED_CHARGING_METHOD))


@callback
def _async_migrate_removed_co2(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.6: CO2 is gone: the option co2_entity_id is dropped and so is the sensor co2_emitted (its stored value is not used)."""
    ent_reg = er.async_get(hass)
    if entity_id := ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_co2_emitted"):
        ent_reg.async_remove(entity_id)
    hass.config_entries.async_update_entry(entry, options=strip_removed_options(entry.options), minor_version=6)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.6 (CO2 removed)", entry.title)


@callback
def _async_migrate_renamed_charger_power(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.5: the option power_consumtion_entity_id (the charger's power sensor) is now charger_power_entity_id."""
    hass.config_entries.async_update_entry(entry, options=upgrade_options(entry.options), minor_version=5)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.5 (charger power option renamed)", entry.title)


@callback
def _async_migrate_removed_testing_mode(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.4: the testing mode option is gone, a stored value is dropped (it is no longer read)."""
    hass.config_entries.async_update_entry(entry, options=strip_removed_options(entry.options), minor_version=4)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.4 (testing mode removed)", entry.title)


@callback
def _async_migrate_last_full_charge(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.3: last_full_charge is a sensor set by the integration, no longer a datetime entity."""
    data = dict(entry.data)
    ent_reg = er.async_get(hass)
    if entity_id := ent_reg.async_get_entity_id("datetime", DOMAIN, f"{entry.entry_id}_last_full_charge"):
        stored = async_get_stored_state(hass, entity_id)
        if stored and stored.state.state not in ("unknown", "unavailable"):
            data[MIGRATED_LAST_FULL_CHARGE] = stored.state.state
        ent_reg.async_remove(entity_id)
    hass.config_entries.async_update_entry(entry, data=data, minor_version=3)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.3 (last full charge %s)", entry.title, data.get(MIGRATED_LAST_FULL_CHARGE))


@callback
def _async_migrate_removed_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Version 2.2: solar_sell_fixed_price moved from a number entity into the options,
    deactivate_script and restart_script are gone."""
    options = dict(entry.options)
    ent_reg = er.async_get(hass)
    for platform, key in REMOVED_ENTITIES:
        entity_id = ent_reg.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")
        if entity_id is None:
            continue
        if key == "solar_sell_fixed_price" and (stored := async_get_stored_state(hass, entity_id)):
            if (value := float_or_none(stored.state.state)) is not None:
                options[key] = value
        ent_reg.async_remove(entity_id)
    hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    _LOGGER.info("Migrated Cable Juice Planner entry %s to version 2.2 (solar sell price %s)", entry.title, options.get("solar_sell_fixed_price"))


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
