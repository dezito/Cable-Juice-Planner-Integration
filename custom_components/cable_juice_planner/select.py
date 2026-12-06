"""Cable Juice Planner select settings (replace input_select.<prefix>_forecast_type)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import CHARGING_METHOD_WEEKLY, DEFAULT_CHARGING_METHOD, MIGRATED_CHARGING_METHOD, PRIMARY_SELECT_SETTINGS, SELECT_SETTINGS
from .coordinator import CJPCoordinator
from .entity import CJPUpdatingEntity

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: CJPCoordinator = entry.runtime_data
    async_add_entities(CJPSelect(coordinator, key, info) for key, info in SELECT_SETTINGS.items())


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
