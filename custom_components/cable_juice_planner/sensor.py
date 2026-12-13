"""Cable Juice Planner output sensors (incl. the action sensors for the user's automations)."""
from __future__ import annotations

import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import MATCH_ALL, PERCENTAGE, UnitOfElectricCurrent, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import (
    CHARGER_ACTION_STATES,
    CHARGER_TEST_STATUSES,
    DOMAIN,
    MANUFACTURER,
    SENSOR_DEFS,
    SIGNAL_SITE_UPDATE,
    SITE_ALLOCATED_KEY,
    SITE_GRID_SENSORS,
    SITE_BATTERIES_ALLOCATED_KEY,
    SITE_INFO_SENSORS,
    SITE_LOAD_KEY,
    SITE_MEMBERS_KEY,
    SITE_SENSORS,
    SITE_STATUS_KEY,
    SITE_STATUSES,
    SITE_TITLE,
)
from .coordinator import CJPCoordinator
from .entity import CJPUpdatingEntity, requirement_met
from .site import CJPSite

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0

MAX_STATE_LENGTH = 255
# markdown / plan attributes are large; keep them out of the recorder database
UNRECORDED = ("analysis", "charging_loss_model", "soc_charging_power_model", "economy", "what_if", "what_if_settings", "what_if_solar", "what_if_no_solar", "current_charging_rule", "overview", "charging_history", "emoji_description", "drive_efficiency", "km_per_kwh", "kwh_cost_price")
# removed from the registry when no solar panels are configured. The counter kwh_charged_by_solar is kept on purpose
# (user decision): removing it could lose what it has counted
REMOVED_WITHOUT_SOLAR = ("solar_over_production_current_hour", "solar_charged_percentage")


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    if isinstance(entry.runtime_data, CJPSite):
        async_add_entities(CJPSiteSensor(entry.runtime_data, key) for key in (*SITE_SENSORS, *SITE_GRID_SENSORS, *SITE_INFO_SENSORS))
        return
    coordinator: CJPCoordinator = entry.runtime_data
    # no solar panels in the setup: no unavailable entity left behind
    if not requirement_met(coordinator, "solar"):
        ent_reg = er.async_get(hass)
        for key in REMOVED_WITHOUT_SOLAR:
            if entity_id := ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}"):
                ent_reg.async_remove(entity_id)
    async_add_entities([CJPChargerTestSensor(coordinator)])
    async_add_entities(
        (CJPUnrecordedSensor if key in UNRECORDED else CJPActionSensor if key == "charger_action" else CJPSensor)(coordinator, key, *definition)
        for key, definition in SENSOR_DEFS.items()
        if requirement_met(coordinator, definition[3])
    )


class CJPSensor(CJPUpdatingEntity, SensorEntity):
    """State and attributes published by the worker."""

    def __init__(self, coordinator: CJPCoordinator, key: str, unit, device_class, state_class, _requires) -> None:
        super().__init__(coordinator, "sensor", key)
        # {distance} / {distance_kwh} in the entity name (translations/<language>.json)
        self._attr_translation_placeholders = {"distance": coordinator.distance_unit, "distance_kwh": f"{coordinator.distance_unit}/kWh"}
        if unit:
            # {valuta} / {valuta_kwh}: the currency of Home Assistant, {distance}: its length unit
            self._attr_native_unit_of_measurement = unit.format(
                valuta=coordinator.t("ui.common.valuta"),
                valuta_kwh=coordinator.t("ui.common.valuta_kwh"),
                distance=coordinator.distance_unit,
            )
        if device_class:
            self._attr_device_class = SensorDeviceClass(device_class)
        if state_class:
            self._attr_state_class = SensorStateClass(state_class)
        if key == "charger_action":
            self._attr_options = list(CHARGER_ACTION_STATES)
        if key == "kwh_charged_by_solar":
            self._attr_suggested_display_precision = 2

    @property
    def native_value(self):
        value = self.coordinator.data.get(self._key)
        if self._key == "charger_action" and value not in CHARGER_ACTION_STATES:
            return None
        if self.device_class == SensorDeviceClass.TIMESTAMP:
            # the engine works in naive local time
            if not isinstance(value, datetime.datetime):
                return None
            return value if value.tzinfo else value.replace(tzinfo=dt_util.get_default_time_zone())
        if isinstance(value, str) and len(value) > MAX_STATE_LENGTH:
            return value[: MAX_STATE_LENGTH - 1] + "…"
        if self.state_class and isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                return None
        return value


def charger_decision(action: Any, attributes: dict) -> str:
    """Everything the charger control blueprint acts on, in one attribute of the charger action.

    The blueprint triggers on this alone, so a calculation that changes the action, the amps
    of all phases and the circuit at once gives one automation run (one trace), not one per
    attribute. Readable, as it is shown in the trace.
    """

    def amps(prefix: str) -> str:
        return "/".join(str(attributes.get(f"{prefix}phase_{i}_amps", 0)) for i in (1, 2, 3))

    enabled = "enabled" if attributes.get("charger_enabled", True) else "disabled"
    decision = (
        f"{action}, {enabled}, mode {attributes.get('mode')}, {amps('')} A, "
        f"circuit {amps('circuit_')} A, limit {attributes.get('charging_limit')} %"
    )
    # a forced stop changes the decision, so the automation sends stop again
    if attributes.get("stop_request"):
        decision += f", stop request {attributes['stop_request']}"
    return decision


class CJPActionSensor(CJPSensor):
    """charger_action: the heartbeat attribute changes every calculation, keep it out of the recorder."""

    _unrecorded_attributes = frozenset({"updated", "description", "help"})

    @property
    def extra_state_attributes(self):
        attributes = super().extra_state_attributes
        if attributes and self.coordinator.attributes.get(self._key):
            attributes["decision"] = charger_decision(self.native_value, attributes)
        return attributes


class CJPChargerTestSensor(CJPUpdatingEntity, SensorEntity, RestoreEntity):
    """The test of the user's charger automation: its status, and the result of every step as markdown in the attributes.

    The result of the last finished test is kept over a restart. A test that was running is not (it did not finish),
    unless it had changed the car's charge limit: then it is kept as stopped, with the note to check the limit."""

    _unrecorded_attributes = frozenset({MATCH_ALL})
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(CHARGER_TEST_STATUSES)

    def __init__(self, coordinator: CJPCoordinator) -> None:
        super().__init__(coordinator, "sensor", "charger_test")

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None and last.state in ("done", "stopped", "failed", "running"):
            self.coordinator.async_restore_charger_test({**last.attributes, "status": last.state})

    @property
    def native_value(self):
        return self.coordinator.charger_test_state["status"]

    @property
    def extra_state_attributes(self):
        state = self.coordinator.charger_test_state
        return {
            "markdown": state["markdown"], "steps": state["steps"], "reason": state["reason"], "finished": state["finished"],
            "automation": state["automation"], "amps_control": state["amps_control"], "car_phases": state["car_phases"],
            "limit_put_back": state.get("limit_put_back"), "plan": state.get("plan", []), "current": state.get("current"),
        }


class CJPUnrecordedSensor(CJPSensor):
    _unrecorded_attributes = frozenset({MATCH_ALL})


def site_device_info(site: CJPSite) -> DeviceInfo:
    """The device of the site entry (the grid connection), shared by its sensors and its binary sensor."""
    return DeviceInfo(
        identifiers={(DOMAIN, site.entry.entry_id)}, name=SITE_TITLE, manufacturer=MANUFACTURER, model=SITE_TITLE, entry_type=DeviceEntryType.SERVICE,
    )


class CJPSiteSensor(SensorEntity):
    """Current left per phase for more charging / house current per phase (site entry)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_suggested_display_precision = 1
    _unrecorded_attributes = frozenset({"cars"})

    def __init__(self, site: CJPSite, key: str) -> None:
        self.site = site
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{site.entry.entry_id}_{key}"
        self.entity_id = f"sensor.cjp_{key}"
        self._attr_device_info = site_device_info(site)
        if key in SITE_INFO_SENSORS:
            self._phase = 0
            # the class attributes are the current per phase: the status, the load, the count and the power are not
            self._attr_device_class = None
            self._attr_native_unit_of_measurement = None
            self._attr_state_class = None
            self._attr_suggested_display_precision = None
            if key == SITE_STATUS_KEY:
                self._attr_device_class = SensorDeviceClass.ENUM
                self._attr_options = list(SITE_STATUSES)
            elif key == SITE_LOAD_KEY:
                self._attr_native_unit_of_measurement = PERCENTAGE
                self._attr_state_class = SensorStateClass.MEASUREMENT
                self._attr_suggested_display_precision = 1
            elif key in (SITE_ALLOCATED_KEY, SITE_BATTERIES_ALLOCATED_KEY):
                self._attr_device_class = SensorDeviceClass.POWER
                self._attr_native_unit_of_measurement = UnitOfPower.WATT
                self._attr_state_class = SensorStateClass.MEASUREMENT
            elif key == SITE_MEMBERS_KEY:
                self._attr_state_class = SensorStateClass.MEASUREMENT
        else:
            self._phase = int(key[-1]) - 1

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SITE_UPDATE, self._update))

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        # the load needs the phase sensors: unavailable without a fresh measurement, never 0 and never the fuse. The six current
        # sensors keep what they always showed
        if self._key in SITE_GRID_SENSORS:
            return self.site.grid_now() is not None
        if self._key == SITE_BATTERIES_ALLOCATED_KEY:
            return self.site.batteries_allocated_watt() is not None
        return self._key != SITE_LOAD_KEY or self.site.load() is not None

    @property
    def native_value(self) -> float | int | str | None:
        if self._key == SITE_STATUS_KEY:
            return self.site.status()
        if self._key == SITE_LOAD_KEY:
            return self.site.load()
        if self._key == SITE_MEMBERS_KEY:
            return len(self.site.members)
        if self._key == SITE_ALLOCATED_KEY:
            return self.site.allocated_watt()
        if self._key == SITE_BATTERIES_ALLOCATED_KEY:
            return self.site.batteries_allocated_watt()
        if self._key in SITE_GRID_SENSORS:
            grid = self.site.grid_now()
            return None if grid is None else round(grid[self._phase], 1)
        if self._key.startswith("site_house"):
            return round(self.site.house_now[self._phase], 1)
        fuse = self.site.fuse()
        used = sum(request[self._phase] for request in self.site.requests.values())
        return round(max(fuse[self._phase] - self.site.house_now[self._phase] - used, 0.0), 1)

    @property
    def extra_state_attributes(self):
        if self._key == SITE_STATUS_KEY:
            return {"fuse": self.site.raw_fuses(), "margin": float(self.site.config.get("margin") or 0.0), "uses_battmind": self.site.battmind is not None}
        if self._key == SITE_MEMBERS_KEY:
            return {"cars": [self.site.members[entry_id].prefix for entry_id in self.site.order()]}
        if self._key != "site_available_l1":
            return None
        cars = []
        for position, entry_id in enumerate(self.site.order(), start=1):
            coordinator = self.site.members[entry_id]
            cars.append({
                "position": position,
                "prefix": coordinator.prefix,
                "priority": coordinator.site_priority,
                "urgent": self.site.urgent.get(entry_id, False),
                "phase_order": coordinator.site_phase_order,
                "in_phase_meter": coordinator.site_in_phase_meter,
                "request": [round(a, 1) for a in self.site.requests.get(entry_id, [0.0, 0.0, 0.0])],
                "available": [round(a, 1) for a in self.site.available_now.get(entry_id, [0.0, 0.0, 0.0])],
                "reserved_hours": len(self.site.reservations.get(entry_id, {})),
                "circuit": [self.site.members[other].prefix for other in self.site.circuit_members(entry_id)],
            })
        return {"cars": cars, "fuse": self.site.fuse(), "phase_sensors": self.site.has_phase_sensors, "islanded": self.site.islanded()}
