"""Cable Juice Planner number settings (replace the input_number helpers)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .charger_unit import ChargerUnit, async_set_notify_buttons, notify_buttons
from .const import CONF_CHARGER_NUMBER, DOMAIN, MAX_NOTIFY_BUTTONS, MIN_NOTIFY_BUTTONS, NUMBER_SETTINGS, SIGNAL_CHARGER_LINKS
from .coordinator import CJPCoordinator
from .engine.economy import economy_keep_days
from .entity import CJPUpdatingEntity, requirement_met
from .utils.helpers import float_or_none, get_dict_value_with_path

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0

# values the user changes while using the car (trip, virtual battery), the rest are configuration
PRIMARY_NUMBERS = ("battery_level", "trip_charge_procent", "trip_range_needed", "public_charging_session_cost")
# number entities that no longer exist: removed from the registry at start so no unavailable entity is left behind
# (what_if_target_battery_level: the What-if target is what_if_max_recommended_battery_level)
RETIRED_NUMBERS = ("what_if_target_battery_level",)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    if isinstance(entry.runtime_data, ChargerUnit):
        async_add_entities([CJPNotifyButtonsNumber(entry)])
        return
    coordinator: CJPCoordinator = entry.runtime_data
    # no unavailable entity left behind: the battery level (a car integration without the simulation),
    # the public charging cost (no car location), the home battery level to charge the car after (no home battery)
    ent_reg = er.async_get(hass)
    for key in ("battery_level", "public_charging_session_cost", "ev_charge_after_powerwall_battery_level"):
        if not requirement_met(coordinator, NUMBER_SETTINGS[key]["requires"]):
            if entity_id := ent_reg.async_get_entity_id("number", DOMAIN, f"{entry.entry_id}_{key}"):
                ent_reg.async_remove(entity_id)
    for key in RETIRED_NUMBERS:
        if entity_id := ent_reg.async_get_entity_id("number", DOMAIN, f"{entry.entry_id}_{key}"):
            ent_reg.async_remove(entity_id)
    async_add_entities(
        CJPNumber(coordinator, key, info) for key, info in NUMBER_SETTINGS.items() if requirement_met(coordinator, info.get("requires"))
    )


class CJPNotifyButtonsNumber(NumberEntity):
    """How many buttons the question "which car is plugged in?" has on the phone (charger_unit.py). The Android companion app
    shows three actions at most: more are cut off there, and may show in other apps."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "charger_notify_buttons"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = MIN_NOTIFY_BUTTONS
    _attr_native_max_value = MAX_NOTIFY_BUTTONS
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX

    def __init__(self, entry) -> None:
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_notify_buttons"
        self.entity_id = f"number.cjp_charger_{entry.data.get(CONF_CHARGER_NUMBER)}_notify_buttons"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_CHARGER_LINKS, self._update))

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> float:
        return notify_buttons(self.entry)

    async def async_set_native_value(self, value: float) -> None:
        async_set_notify_buttons(self.hass, self.entry, int(value))


class CJPNumber(CJPUpdatingEntity, NumberEntity, RestoreEntity):
    """A numeric setting stored in the coordinator."""

    def __init__(self, coordinator: CJPCoordinator, key: str, info: dict[str, Any]) -> None:
        super().__init__(coordinator, "number", key)
        # {distance} / {distance_kwh} in the entity name (translations/<language>.json)
        self._attr_translation_placeholders = {"distance": coordinator.distance_unit, "distance_kwh": f"{coordinator.distance_unit}/kWh"}
        self._attr_native_min_value = info["min"]
        self._max = info["max"]
        self._attr_native_step = info["step"]
        self._attr_mode = NumberMode.BOX if info["mode"] == "box" else NumberMode.SLIDER
        if info.get("unit"):
            # {valuta} / {valuta_kwh}: the currency of Home Assistant, {distance}: its length unit
            self._attr_native_unit_of_measurement = info["unit"].format(
                valuta=coordinator.t("ui.common.valuta"),
                valuta_kwh=coordinator.t("ui.common.valuta_kwh"),
                distance=coordinator.distance_unit,
            )
        if key not in PRIMARY_NUMBERS:
            self._attr_entity_category = EntityCategory.CONFIG
        default = info["default"]
        if info.get("config"):
            default = get_dict_value_with_path(coordinator.config, info["config"], default)
        self._default = float_or_none(self.initial_setting(default))
        if self._default is None:
            self._default = float(info["default"])

    @property
    def native_max_value(self) -> float:
        if self._key == "what_if_days":
            # as far back as the history is kept (the months of history of the setup plus a month), see engine/economy.py
            return float(max(self._max, economy_keep_days(self.coordinator.config)))
        # trip_range_needed follows the estimated total range (set_estimated_range)
        return self.coordinator.setting_limits.get(self._key, {}).get("max", self._max)

    def _valid(self, value) -> float | None:
        value = float_or_none(value)
        if value is None:
            return None
        return min(max(value, self.native_min_value), max(self.native_max_value, self._max))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        value = None
        if (last := await self.async_get_restored_state()) is not None:
            value = self._valid(last.state)
        if value is None and (legacy := self.legacy_state()) is not None:
            value = self._valid(legacy.state)
        if value is None:
            value = self._default
        self.coordinator.async_set_setting(self._key, value, source="initial")

    @property
    def native_value(self) -> float | None:
        return self.coordinator.settings.get(self._key, self._default)

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.async_set_setting(self._key, float(value))
        self.async_write_ha_state()
