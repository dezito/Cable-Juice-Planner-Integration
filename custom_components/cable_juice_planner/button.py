"""Cable Juice Planner buttons (replace the input_button helpers)."""
from __future__ import annotations

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .management.backup import BACKUP_DIR, async_export
from .const import BUTTON_KEYS, DOMAIN, EV_BUTTON_KEYS, VIRTUAL_BUTTON_KEYS, is_ev_configured
from .coordinator import CJPCoordinator
from .engine.planner.hour_rules import AUTOMATIC
from .management.company_car import async_export_company_car, notify_company_car
from .management.dashboard_build import async_reset_dashboard
from .management.debug_export import async_export_debug, async_notify_debug
from .management.history_transfer import async_export_history, notify_export
from .entity import CJPEntity, requirement_met

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0

# buttons that no longer exist: removed from the registry at start so no unavailable entity is left behind
RETIRED_BUTTONS = ("stop_what_if",)
COMPANY_CAR_BUTTON = "export_company_car_report"  # only with a rate per kWh


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: CJPCoordinator = entry.runtime_data
    ent_reg = er.async_get(hass)
    keys = [*BUTTON_KEYS, *(EV_BUTTON_KEYS if is_ev_configured(coordinator.config) else VIRTUAL_BUTTON_KEYS)]
    # also the virtual EV's button, left behind when a car integration is added
    company_car = requirement_met(coordinator, "company_car")
    gone = () if company_car else (COMPANY_CAR_BUTTON,)
    for key in (*RETIRED_BUTTONS, *gone, *(key for key in VIRTUAL_BUTTON_KEYS if key not in keys)):
        if entity_id := ent_reg.async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_{key}"):
            ent_reg.async_remove(entity_id)
    entities = [*(CJPButton(coordinator, "button", key) for key in keys), CJPExportButton(coordinator, "button", "export_data")]
    entities.append(CJPExportDebugButton(coordinator, "button", "export_debug"))
    entities.append(CJPExportHistoryButton(coordinator, "button", "export_history"))
    if company_car:
        entities.append(CJPExportCompanyCarButton(coordinator, "button", COMPANY_CAR_BUTTON))
    entities += [CJPChosenHourButton(coordinator, "button", key) for key in ("apply_chosen_hour", "clear_chosen_hours")]
    if coordinator.config.get("dashboard"):
        entities.append(CJPResetDashboardButton(coordinator, "button", "reset_dashboard"))
    async_add_entities(entities)


class CJPButton(CJPEntity, ButtonEntity):
    """enforce_planning (plan now, ignoring the unchanged-input shortcut), trip_reset,
    recalculate_charging_loss (forget the measurements and read the history again) and, for a virtual EV,
    reset_charging_curve (forget what the charging curve was learned from)."""

    async def async_press(self) -> None:
        self.coordinator.async_press(self._key)


class CJPChosenHourButton(CJPEntity, ButtonEntity):
    """apply_chosen_hour: give the hour of the select chosen_hour the choice of chosen_hour_action. clear_chosen_hours: take every
    choice away. The same as the action choose_hours, for one hour; a refusal is shown to the one who pressed."""

    async def async_press(self) -> None:
        coordinator = self.coordinator
        if self._key == "clear_chosen_hours":
            await coordinator.async_choose_hours(None, 1, AUTOMATIC)
        elif (hour := coordinator.chosen_hour()) is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="hours_not_picked")
        else:
            await coordinator.async_choose_hours(hour, 1, coordinator.chosen_hour_action)


class _AdminButton(CJPEntity, ButtonEntity):
    """A button only an administrator may press (it writes an export or deletes edits): button.press is not admin checked."""

    async def _async_require_admin(self) -> None:
        context = self._context
        if context is None or not context.user_id:
            return  # no user: an automation, as for an admin service
        user = await self.hass.auth.async_get_user(context.user_id)
        if user is None:
            raise UnknownUser(context=context)
        if not user.is_admin:
            raise Unauthorized(context=context)


class CJPExportButton(_AdminButton):
    """Write a backup of the databases and settings to cable_juice_planner_backups."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self._async_require_admin()
        name = await async_export(self.hass, self.coordinator.entry)
        persistent_notification.async_create(
            self.hass,
            self.coordinator.t("ui.backup.exported", file=f"{BACKUP_DIR}/{name}"),
            title=f"📟{self.coordinator.title}",
            notification_id=f"{self.coordinator.object_prefix}_backup",
        )


class CJPExportDebugButton(_AdminButton):
    """Write the anonymised debug file for a GitHub issue to cable_juice_planner_debug."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self._async_require_admin()
        name = await async_export_debug(self.hass, self.coordinator)
        await async_notify_debug(self.hass, self.coordinator, name)


class CJPExportHistoryButton(_AdminButton):
    """Write the charging history as a CSV file for a spreadsheet to cable_juice_planner_history."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self._async_require_admin()
        name, rows = await async_export_history(self.hass, self.coordinator)
        pressed = self._context is not None and bool(self._context.user_id)
        notify_export(self.hass, self.coordinator, name, rows, link=pressed)


class CJPExportCompanyCarButton(_AdminButton):
    """Write the company car report of last month as a CSV file to cable_juice_planner_history."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self._async_require_admin()
        result = await async_export_company_car(self.hass, self.coordinator)
        pressed = self._context is not None and bool(self._context.user_id)
        notify_company_car(self.hass, self.coordinator, result, link=pressed)


class CJPResetDashboardButton(_AdminButton):
    """Throw away the edits made to the sidebar dashboard in the UI."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self._async_require_admin()
        await async_reset_dashboard(self.hass, self.coordinator.prefix)
