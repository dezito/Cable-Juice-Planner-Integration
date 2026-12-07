"""Cable Juice Planner setting switches (replace the input_boolean helpers)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .charger_unit import ChargerUnit, async_set_find_car_auto, find_car_auto
from .const import CHARGER_TEST_RUN_SWITCH, CONF_CHARGER_NUMBER, DOMAIN, SIGNAL_CHARGER_LINKS, SWITCH_SETTINGS
from .coordinator import CJPCoordinator
from .entity import CJPUpdatingEntity, requirement_met

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0

# shown with the charging modes on the dashboard, the rest are configuration
PRIMARY_SWITCHES = ("allow_manual_charging_now", "allow_manual_charging_solar", "solar_charging", "workplan_charging", "offday_driving", "cheap_grid_charging")
# the equipment whose switches are removed from the registry when it is no longer configured (never because a sensor is
# unavailable: the requirement is judged from the setup alone)
REMOVED_WHEN_NOT_CONFIGURED = ("powerwall_level", "solar")


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    if isinstance(entry.runtime_data, ChargerUnit):
        async_add_entities([CJPFindCarSwitch(entry)])
        return
    coordinator: CJPCoordinator = entry.runtime_data
    # no home battery or no solar panels in the setup: no unavailable entity left behind
    ent_reg = er.async_get(hass)
    for key, info in SWITCH_SETTINGS.items():
        if info.get("requires") in REMOVED_WHEN_NOT_CONFIGURED and not requirement_met(coordinator, info["requires"]):
            if entity_id := ent_reg.async_get_entity_id("switch", DOMAIN, f"{entry.entry_id}_{key}"):
                ent_reg.async_remove(entity_id)
    async_add_entities(
        CJPSwitch(coordinator, key, info) for key, info in SWITCH_SETTINGS.items() if requirement_met(coordinator, info.get("requires"))
    )
    async_add_entities([CJPChargerTestSwitch(coordinator, "switch", CHARGER_TEST_RUN_SWITCH)])


class CJPFindCarSwitch(SwitchEntity):
    """A charger's "Find the car automatically" (charger_unit.py). Off: the car plugged in is never chosen from what the cars
    report (nor from a trial charge or the log of earlier plug-ins), and the question is asked at once."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "charger_find_car"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry) -> None:
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_find_car"
        self.entity_id = f"switch.cjp_charger_{entry.data.get(CONF_CHARGER_NUMBER)}_find_car"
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

    @property
    def is_on(self) -> bool:
        return find_car_auto(self.entry)

    async def async_turn_on(self, **kwargs: Any) -> None:
        async_set_find_car_auto(self.hass, self.entry, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        async_set_find_car_auto(self.hass, self.entry, False)


class CJPSwitch(CJPUpdatingEntity, SwitchEntity, RestoreEntity):
    """A setting stored in the coordinator."""

    def __init__(self, coordinator: CJPCoordinator, key: str, info: dict[str, Any]) -> None:
        super().__init__(coordinator, "switch", key)
        self._default = bool(self.initial_setting(info["default"]))
        if key not in PRIMARY_SWITCHES:
            self._attr_entity_category = EntityCategory.CONFIG

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        value = self._default
        if (last := await self.async_get_restored_state()) is not None and last.state in ("on", "off"):
            value = last.state == STATE_ON
        elif (legacy := self.legacy_state()) is not None and legacy.state in ("on", "off"):
            value = legacy.state == STATE_ON
        self.coordinator.async_set_setting(self._key, value, source="initial")

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.settings.get(self._key, self._default))

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.async_set_setting(self._key, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.async_set_setting(self._key, False)
        self.async_write_ha_state()


class CJPChargerTestSwitch(CJPUpdatingEntity, SwitchEntity):
    """On while the test of the user's charger automation runs. Turn it on to run it, off to stop it.

    The test publishes one charging current after the other (also the maximum, and a stop) and reads the charger's power. A
    stop puts the plan's own action and amps back. The result is on the charger_test sensor. A configuration entity, so a
    voice assistant does not get it by default."""

    _attr_entity_category = EntityCategory.CONFIG

    @callback
    def _handle_update(self, key: Any) -> None:
        if key == "charger_test":
            self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        return self.coordinator.charger_test_state["status"] == "running"

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.async_run_charger_test()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.async_stop_charger_test()
