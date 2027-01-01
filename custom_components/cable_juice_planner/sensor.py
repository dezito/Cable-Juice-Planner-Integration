"""Cable Juice Planner output sensors (incl. the action sensors for the user's automations)."""
from __future__ import annotations

import datetime
from functools import partial
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import MATCH_ALL, PERCENTAGE, EntityCategory, UnitOfElectricCurrent, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .charger_unit import ChargerUnit, active_car_id, candidate_cars, car_entries, car_label, cars_of, sharing_cars, charger_action_state, charger_link_attributes, charger_entries, charger_source, chargers_of, current_charger_id, published_charger_state, charger_guest_here
from .const import (
    CHARGER_ACTION_STATES,
    CHARGER_PHASE_SENSORS,
    CHARGER_TEST_STATUSES,
    CONF_CHARGER_ENTITIES,
    CONF_CHARGER_NUMBER,
    CONF_DEFAULT_CHARGER,
    DOMAIN,
    MANUFACTURER,
    SENSOR_DEFS,
    SIGNAL_CHARGER_LINKS,
    SIGNAL_CHARGER_QUESTION,
    SIGNAL_SITE_UPDATE,
    SIGNAL_UPDATE,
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
REMOVED_WITHOUT = {"solar": REMOVED_WITHOUT_SOLAR, "company_car": ("company_car_report",)}


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    if isinstance(entry.runtime_data, CJPSite):
        async_add_entities(CJPSiteSensor(entry.runtime_data, key) for key in (*SITE_SENSORS, *SITE_GRID_SENSORS, *SITE_INFO_SENSORS))
        async_add_entities([CJPSiteChargersSensor(entry)])
        return
    if isinstance(entry.runtime_data, ChargerUnit):
        async_add_entities([CJPChargerCarsSensor(entry), CJPChargerActionSensor(entry)])
        return
    coordinator: CJPCoordinator = entry.runtime_data
    async_add_entities([CJPCarChargersSensor(entry, coordinator)])
    # no solar panels, or no rate for a company car, in the setup: no unavailable entity left behind
    for key in (key for requires, keys in REMOVED_WITHOUT.items() if not requirement_met(coordinator, requires) for key in keys):
        ent_reg = er.async_get(hass)
        if entity_id := ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}"):
            ent_reg.async_remove(entity_id)
    async_add_entities([CJPChargerTestSensor(coordinator)])
    async_add_entities(
        _sensor_class(key)(coordinator, key, *definition)
        for key, definition in SENSOR_DEFS.items()
        if requirement_met(coordinator, definition[3])
    )


def _sensor_class(key: str) -> type[CJPSensor]:
    if key == "charger_action":
        return CJPActionSensor
    if key in CHARGER_PHASE_SENSORS:
        return CJPChargerFacingSensor
    return CJPUnrecordedSensor if key in UNRECORDED else CJPSensor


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
        if key in ("kwh_charged_by_solar", "this_charge"):
            self._attr_suggested_display_precision = 2

    def _published_value(self):
        return self.coordinator.data.get(self._key)

    @property
    def native_value(self):
        value = self._published_value()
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
    decision = f"{action}, {enabled}, mode {attributes.get('mode')}, {amps('')} A, circuit {amps('circuit_')} A"
    if "charging_limit" in attributes:  # the charge limit is a car's, a charger's sensor has none
        decision += f", limit {attributes['charging_limit']} %"
    # a shared charger another car is on: the car that gets it makes its automation run once for the whole decision
    if attributes.get("car_active") is False:
        decision += ", car not on the charger"
    # a forced stop changes the decision, so the automation sends stop again
    if attributes.get("stop_request"):
        decision += f", stop request {attributes['stop_request']}"
    return decision


class CJPChargerFacingSensor(CJPSensor):
    """What the charger automation reads: on a charger several cars use, the active car's (charger_unit.py)."""

    _followed: str | None = None  # the entry id of the car whose updates are followed, besides the own
    _unfollow = None

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_CHARGER_LINKS, self._follow))
        self.async_on_remove(self._stop_following)
        self._follow()

    @callback
    def _stop_following(self) -> None:
        if self._unfollow is not None:
            self._unfollow()
        self._unfollow = self._followed = None

    @callback
    def _follow(self) -> None:
        """The cars or the choice on the charger changed: follow the car that decides now."""
        own = self.coordinator.entry.entry_id
        source, held = charger_source(self.hass, self.coordinator.entry)
        followed = source if source != own else None
        changed = followed != self._followed
        if changed:
            self._stop_following()
            self._followed = followed
            if followed is not None:
                self._unfollow = async_dispatcher_connect(self.hass, SIGNAL_UPDATE.format(entry_id=followed), self._source_update)
        link = charger_link_attributes(self.hass, self.coordinator.entry) if self._key == "charger_action" else None
        if changed or held or followed is not None or self._shown_held or link != self._shown_link:
            self.async_write_ha_state()
        self._shown_held = held
        self._shown_link = link

    _shown_held = False
    _shown_link: dict | None = None

    @callback
    def _source_update(self, key: Any) -> None:
        if key == self._key:
            self.async_write_ha_state()

    def _published_value(self):
        return published_charger_state(self.hass, self.coordinator, self._key)[0]


class CJPActionSensor(CJPChargerFacingSensor):
    """charger_action: the heartbeat attribute changes every calculation, keep it out of the recorder."""

    _unrecorded_attributes = frozenset({"updated", "description", "help"})

    @property
    def extra_state_attributes(self):
        published = published_charger_state(self.hass, self.coordinator, self._key)[1]
        attributes = {**published, **self.help_attributes()}
        if published:
            attributes["decision"] = charger_decision(self.native_value, attributes)
        # which charger the car is on (not in the decision: the automation runs on a decision only)
        attributes.update(charger_link_attributes(self.hass, self.coordinator.entry))
        return attributes or None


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


class CJPLinkSensor(SensorEntity):
    """Names of what an entry is connected to (charger_unit.py): car - charger - grid connection."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry, key: str, entity_id: str) -> None:
        self.entry = entry
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self.entity_id = entity_id
        # the device of the entry already exists (car entities, the site sensors, the charger setup)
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

    def _names(self) -> list[str]:
        raise NotImplementedError

    @property
    def native_value(self) -> str | None:
        value = ", ".join(self._names())
        if len(value) > MAX_STATE_LENGTH:
            return value[: MAX_STATE_LENGTH - 1] + "…"
        return value or None


class CJPChargerCarsSensor(CJPLinkSensor):
    """The cars linked to a charger."""

    def __init__(self, entry) -> None:
        super().__init__(entry, "charger_cars", f"sensor.cjp_charger_{entry.data.get(CONF_CHARGER_NUMBER)}_cars")

    def _names(self) -> list[str]:
        return [car_label(car) for car in cars_of(self.hass, self.entry.entry_id)]

    @property
    def extra_state_attributes(self):
        return {
            "cars": [
                {"name": car_label(car), "default_charger": car.data.get(CONF_DEFAULT_CHARGER) == self.entry.entry_id}
                for car in cars_of(self.hass, self.entry.entry_id)
            ],
            "charger_entities": [entity_id for entity_id in self.entry.data.get(CONF_CHARGER_ENTITIES, {}).values() if entity_id],
        }


class CJPChargerActionSensor(SensorEntity):
    """What the automation of one physical charger reads: the decision of the car on it, else a stop (charger_unit.py)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "charger_unit_action"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(CHARGER_ACTION_STATES)
    _unrecorded_attributes = frozenset({"updated"})

    def __init__(self, entry) -> None:
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_charger_unit_action"
        self.entity_id = f"sensor.cjp_charger_{entry.data.get(CONF_CHARGER_NUMBER)}_charger_action"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
        self._unsubs: list = []
        self._last: dict[str, Any] | None = None
        self._kept: tuple[str, str, dict[str, Any]] | None = None  # the car's decision shown last

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_CHARGER_LINKS, self._follow))
        self.async_on_remove(self._stop_following)
        self._follow()

    @callback
    def _stop_following(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []

    @callback
    def _follow(self) -> None:
        """The cars or the choice changed: follow the decisions of the cars on this charger now."""
        self._stop_following()
        # every car: with no car on this charger its circuit values are those of a car on another charger of the circuit, which
        # need not be one that can use this charger
        self._unsubs = [
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE.format(entry_id=car.entry_id), partial(self._car_update, car.entry_id))
            for car in car_entries(self.hass)
        ]
        self._refresh()

    @callback
    def _car_update(self, car_id: str, key: Any) -> None:
        if key != "charger_action":
            return
        # a car that cannot use this charger only matters while no car is on it (the circuit values of a charger without one)
        if any(car.entry_id == car_id for car in cars_of(self.hass, self.entry.entry_id)) or not sharing_cars(self.hass, self.entry.entry_id):
            self._refresh()

    @callback
    def _refresh(self) -> None:
        value, attributes = charger_action_state(self.hass, self.entry.entry_id, self._last, self._kept)
        if attributes:  # for a stop while the car on it is not ready
            self._last = attributes
        # only a car's own decision has "updated": the stop in place of one does not
        car_id = active_car_id(self.hass, self.entry.entry_id)
        self._kept = (car_id, value, attributes) if car_id and "updated" in attributes else None
        self._attr_native_value = value if value in CHARGER_ACTION_STATES else None
        if attributes:
            # car_active false: an automation of this sensor never commands a car, whatever it has steps for
            attributes = {**attributes, "decision": charger_decision(value, attributes), "car_active": False}
        # which car is on the charger (not in the decision, which the automation of a charger runs on)
        car = self.hass.config_entries.async_get_entry(car_id) if car_id else None
        self._attr_extra_state_attributes = {**attributes, "car": car_label(car) if car is not None else None}
        self.async_write_ha_state()


class CJPCarChargersSensor(CJPLinkSensor):
    """The chargers of a car."""

    def __init__(self, entry, coordinator: CJPCoordinator) -> None:
        super().__init__(entry, "car_chargers", f"sensor.{coordinator.object_prefix}_chargers")

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # a charger that asks which car is plugged in (choose_car_on) changes nothing of the links
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_CHARGER_QUESTION, self._update))

    def _names(self) -> list[str]:
        return [charger.title for charger in chargers_of(self.hass, self.entry)]

    @property
    def extra_state_attributes(self):
        default, current = self.entry.data.get(CONF_DEFAULT_CHARGER), current_charger_id(self.entry)
        chargers = chargers_of(self.hass, self.entry)
        titles = {charger.entry_id: charger.title for charger in chargers}
        # a guest's car is plugged in on these: this car (the one chosen last there) charges it with its manual switches only
        guest_on = [charger.title for charger in chargers if charger_guest_here(charger, self.entry)]
        # the chargers that wait for the user to choose the car (the question of the phone), when this car is not on another one:
        # the select to choose it in
        registry = er.async_get(self.hass)
        choose = [
            {"charger": charger.title, "select": registry.async_get_entity_id("select", DOMAIN, f"{charger.entry_id}_active_car")}
            for charger in chargers
            if isinstance(getattr(charger, "runtime_data", None), ChargerUnit) and charger.runtime_data.asks_about(self.entry.entry_id)
            and any(car.entry_id == self.entry.entry_id for car in candidate_cars(self.hass, charger.entry_id))
        ]
        # the chargers that look for the car before they ask (the wait for the cars to report, the trial charge)
        finding = [
            charger.title for charger in chargers
            if isinstance(getattr(charger, "runtime_data", None), ChargerUnit) and charger.runtime_data.finds_car(self.entry.entry_id)
            and any(car.entry_id == self.entry.entry_id for car in candidate_cars(self.hass, charger.entry_id))
        ]
        return {
            "default_charger": titles.get(default), "current_charger": titles.get(current), "guest_on": guest_on,
            "choose_car_on": choose, "finding_car_on": finding,
        }


class CJPSiteChargersSensor(CJPLinkSensor):
    """The chargers behind the grid connection."""

    def __init__(self, entry) -> None:
        super().__init__(entry, "site_chargers", "sensor.cjp_site_chargers")

    def _names(self) -> list[str]:
        return [charger.title for charger in charger_entries(self.hass)]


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
