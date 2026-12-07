"""Cable Juice Planner select settings (replace input_select.<prefix>_forecast_type)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .charger_unit import ChargerUnit, active_car_id, async_set_active_car, async_set_guest, candidate_cars, car_label, guest_car_id, may_be_a_guest
from .const import (
    CAR_GUEST,
    CAR_NONE,
    CHARGING_METHOD_WEEKLY,
    CONF_ACTIVE_CAR,
    CONF_ACTIVE_CAR_METHOD,
    CONF_CHARGER_NUMBER,
    CONF_GUEST,
    DEFAULT_CHARGING_METHOD,
    DOMAIN,
    MIGRATED_CHARGING_METHOD,
    PRIMARY_SELECT_SETTINGS,
    SELECT_SETTINGS,
    SIGNAL_CHARGER_LINKS,
)
from .coordinator import CJPCoordinator
from .entity import CJPUpdatingEntity

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    if isinstance(entry.runtime_data, ChargerUnit):
        async_add_entities([CJPActiveCarSelect(entry)])
        return
    coordinator: CJPCoordinator = entry.runtime_data
    async_add_entities(CJPSelect(coordinator, key, info) for key, info in SELECT_SETTINGS.items())


class CJPActiveCarSelect(SelectEntity):
    """The car plugged in on a charger (charger_unit.py). A charger with one car always has that car."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "charger_active_car"

    def __init__(self, entry) -> None:
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_active_car"
        self.entity_id = f"select.cjp_charger_{entry.data.get(CONF_CHARGER_NUMBER)}_active_car"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_CHARGER_LINKS, self._update))

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()

    def _cars(self) -> dict[str, str]:
        """Option -> entry id of the cars on the charger, the names kept apart."""
        cars: dict[str, str] = {}
        for car in candidate_cars(self.hass, self.entry.entry_id):
            label = name = car_label(car)
            number = 1
            while label in cars or label in (CAR_NONE, CAR_GUEST):
                number += 1
                label = f"{name} ({number})"
            cars[label] = car.entry_id
        return cars

    @property
    def options(self) -> list[str]:
        cars = list(self._cars())
        # on a further charger of a car it may not be the car that is plugged in, also when no other car can use that one
        only = candidate_cars(self.hass, self.entry.entry_id)
        sure = len(only) == 1 and not may_be_a_guest(only[0], self.entry.entry_id) and self.current_option != CAR_NONE
        options = cars if sure else [*cars, CAR_NONE]
        # a guest's car is charged as the car chosen last, with its manual switches
        if not sure and (self.entry.data.get(CONF_GUEST) or guest_car_id(self.hass, self.entry) is not None):
            options.append(CAR_GUEST)
        return options

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """How the car was chosen (manual, plug_sensor, only_candidate, ...): None when nothing was chosen by anyone."""
        active = active_car_id(self.hass, self.entry.entry_id)
        chosen = self.entry.data.get(CONF_ACTIVE_CAR)
        return {"method": self.entry.data.get(CONF_ACTIVE_CAR_METHOD) if active is not None and active == chosen else None}

    @property
    def current_option(self) -> str:
        if self.entry.data.get(CONF_GUEST) and active_car_id(self.hass, self.entry.entry_id) is not None:
            return CAR_GUEST
        active = active_car_id(self.hass, self.entry.entry_id)
        return next((label for label, entry_id in self._cars().items() if entry_id == active), CAR_NONE)

    async def async_select_option(self, option: str) -> None:
        if option == CAR_GUEST:
            if not async_set_guest(self.hass, self.entry):
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="guest_not_possible")
            return
        async_set_active_car(self.hass, self.entry, self._cars().get(option))


class CJPSelect(CJPUpdatingEntity, SelectEntity, RestoreEntity):
    """A select setting stored in the coordinator."""

    def __init__(self, coordinator: CJPCoordinator, key: str, info: dict[str, Any]) -> None:
        super().__init__(coordinator, "select", key)
        self._attr_options = list(info["options"])
        self._default = info["default"]
        if key not in PRIMARY_SELECT_SETTINGS:
            self._attr_entity_category = EntityCategory.CONFIG

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._key == "charging_method":
            self.coordinator.async_initial_charging_method(await self._async_restored_charging_method())
            return
        value = None
        if (last := await self.async_get_restored_state()) is not None and last.state in self.options:
            value = last.state
        elif (legacy := self.legacy_state()) is not None and legacy.state in self.options:
            value = legacy.state
        self.coordinator.async_set_setting(self._key, self._default if value is None else value, source="initial")

    async def _async_restored_charging_method(self) -> str:
        """The charging method at start, from (in this order): the fill_up switch of the version before the methods that was on
        at the update (the migration), a backup (its method, else its fill_up switch of an older version), the
        select's own last state, the PyScript helper input_boolean fill_up, else the default."""
        coordinator = self.coordinator
        entry = coordinator.entry
        if (migrated := entry.data.get(MIGRATED_CHARGING_METHOD)) in self.options:
            return migrated  # (the entry drops it when the setup is done: async_setup_entry)
        if backup := coordinator.restore_settings:
            if backup.get("select.charging_method") in self.options:
                return backup["select.charging_method"]
            if "switch.fill_up" in backup:
                return CHARGING_METHOD_WEEKLY if backup["switch.fill_up"] == "on" else DEFAULT_CHARGING_METHOD
        if (last := await self.async_get_restored_state()) is not None and last.state in self.options:
            return last.state
        if (legacy_prefix := coordinator.legacy_prefix) and (helper := self.hass.states.get(f"input_boolean.{legacy_prefix}_fill_up")) is not None and helper.state == "on":
            return CHARGING_METHOD_WEEKLY
        return DEFAULT_CHARGING_METHOD

    @property
    def current_option(self) -> str | None:
        return self.coordinator.settings.get(self._key, self._default)

    async def async_select_option(self, option: str) -> None:
        self.coordinator.async_set_setting(self._key, option)
        self.async_write_ha_state()
