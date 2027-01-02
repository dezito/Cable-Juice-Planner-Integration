"""The services of Cable Juice Planner: their schemas and handlers."""
from __future__ import annotations

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .management.backup import BACKUP_DIR, async_export, async_import
from .const import (
    DOMAIN,
    is_car_entry,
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
from .management.company_car import async_export_company_car, notify_company_car
from .management.debug_export import DEBUG_DIR, DebugDownloadView, async_export_debug, async_notify_debug, install_log_buffer
from .management.history_transfer import HISTORY_DIR, HistoryDownloadView, async_export_history, async_import_history, notify_export, notify_import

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


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the services, with the log buffer and the download views of the exports."""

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
