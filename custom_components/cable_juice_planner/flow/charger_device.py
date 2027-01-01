"""Suggest the charger's sensors from the charger's device, which the user picks (nothing is saved here: the page shows what was
found, and only what the user sends is saved).

A wrong sensor is worse than an empty field, so anything in doubt is left empty:

- A device is offered only when its status is recognised as a charger's: by the keys the integration registers (CHARGERS: the
  key as a whole part of the unique id, between "-", "_", "." or its ends, wherever it stands, and where there is one the translation
  key; the user can change neither), or, for any other integration, by a
  sensor whose list of possible states has a charging state, a cable-out state and a third one Cable Juice Planner knows
  (const/base.py). A name is never used. A device of an unknown integration with a battery level is a car, a phone or a home
  battery, so it is left out.
- A field needs exactly one match, disabled ones counted, of the right domain, device class and unit. The energy meters of an
  unknown integration are never suggested: a session meter and a lifetime meter look the same.
- A sensor that Cable Juice Planner uses for the house is never a charger's: its consumption, its phases, its solar power and its
  home battery, those of the entries and those of the flow that asks (the first setup has no entry yet, but the solar and battery
  sensors of the Energy dashboard are in it). Neither is anything of an integration that reads the utility meter
  (flow/grid_meter.py). An Easee Equalizer has no status, so it is not offered. The limit: another sensor of the house on a device
  with a charger's status is not known as the house's before it is chosen in Cable Juice Planner.
- A disabled or hidden entity is not suggested but named, so the user can enable it.
- The kWh meter is the Riemann sum integral helper of the suggested power sensor, when there is exactly one (none of a power
  sensor that is not suggested), else the lifetime meter of the integrations known to read the charger locally (kwh_from_lifetime).
  Else it is left to the user.

The keys are read from the source of each integration: tests/test_charger_device_suggestion.py checks those of Home Assistant
against the installed version. The custom integrations (Easee, go-e, OCPP and Zaptec) are not installed there, so their ids are
written out in the tests. Not here: KEBA (its entities have no device), and myenergi and Monta (their states and keys are not
known here).
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from ..const import (
    CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS, CHARGER_NOT_READY_STATUS, CHARGER_PLUGGED_UNKNOWN_STATUS, CHARGER_READY_STATUS,
    DOMAIN, FLOW_STEPS,
)
from ..utils.energy import ENERGY_UNITS
from ..utils.power import POWER_UNITS
from .grid_meter import GRID_METERS, PHASE_SENSOR_KEYS, _device_name

_LOGGER = logging.getLogger(__name__)

STATUS, POWER, KWH, LIFETIME, ENABLED, CABLE = FLOW_STEPS["charger"]
HOUSE_KEYS = ("power_consumption_entity_id", *PHASE_SENSOR_KEYS, "production_entity_id", "powerwall_watt_flow_entity_id")
RIEMANN = "integration"  # the platform of the Riemann sum integral helper
# the domain of a field's entity, and for a sensor its device class and units
_KINDS: dict[str, tuple[str, str | None, tuple[str, ...]]] = {
    STATUS: ("sensor", None, ()),
    POWER: ("sensor", "power", POWER_UNITS),
    LIFETIME: ("sensor", "energy", ENERGY_UNITS),
    ENABLED: ("switch", None, ()),
    CABLE: ("binary_sensor", "plug", ()),
}


@dataclass(frozen=True)
class Key:
    """An entity of an integration: the key in the unique id, and the translation key it must have too (None: not compared)."""

    unique_id: str
    translation_key: str | None = None

    def matches(self, entry: er.RegistryEntry) -> bool:
        if self.translation_key is not None and entry.translation_key != self.translation_key:
            return False
        return re.search(rf"(^|[-_.]){re.escape(self.unique_id)}($|[-_.])", str(entry.unique_id), re.IGNORECASE) is not None


@dataclass(frozen=True)
class Charger:
    """A charger integration. keys: per field, read from its source, so nothing else is tried for it."""

    label: str
    keys: dict[str, Key] = field(default_factory=dict)
    kwh_from_lifetime: bool = False


CHARGERS: dict[str, Charger] = {
    # the kWh meter is too slow for a plan (docs/getting-started.md), so only a Riemann helper is suggested for it
    "easee": Charger("Easee", {
        STATUS: Key("status", "easee_status"), POWER: Key("power", "power"), LIFETIME: Key("lifetime_energy", "lifetime_energy"),
        ENABLED: Key("is_enabled", "is_enabled"),
    }),
    "ohme": Charger("Ohme", {STATUS: Key("status", "status"), POWER: Key("power")}),  # no energy sensor
    # two power sensors (charging_power and current_power): which one is the charger's can't be told
    "openevse": Charger("OpenEVSE", {
        STATUS: Key("status", "status"), LIFETIME: Key("usage_total", "usage_total"), CABLE: Key("vehicle", "vehicle"),
    }, kwh_from_lifetime=True),
    "peblar": Charger("Peblar", {
        STATUS: Key("cp_state", "cp_state"), POWER: Key("power_total"), LIFETIME: Key("energy_total", "energy_total"),
    }, kwh_from_lifetime=True),
    "tesla_wall_connector": Charger("Tesla Wall Connector", {
        STATUS: Key("status", "status"), POWER: Key("total_power_w", "total_power_w"), LIFETIME: Key("energy_kWh", "energy_kwh"),
        CABLE: Key("vehicle_connected", "vehicle_connected"),
    }, kwh_from_lifetime=True),
    # its energy sensors start over with every session
    "wallbox": Charger("Wallbox", {
        STATUS: Key("status_description", "status_description"), POWER: Key("charging_power", "charging_power"),
    }),
    # nrg is a list: 7-10 are the power of the phases and the neutral, 11 is the total
    "goecharger_api2": Charger("go-eCharger APIv2", {
        STATUS: Key("car_value", "car_value"), POWER: Key("nrg_11", "nrg_11"), LIFETIME: Key("eto", "eto"),
    }),
    "goecharger_mqtt": Charger("go-eCharger MQTT", {
        STATUS: Key("car", "car"), POWER: Key("nrg-11", "nrg_11"), LIFETIME: Key("eto", "eto"),
    }),
    # no translation keys; the measurands are there when the charger reports them. Several connectors: a device each
    "ocpp": Charger("OCPP", {
        STATUS: Key("status_connector"), POWER: Key("power_active_import"), LIFETIME: Key("energy_active_import_register"),
    }),
    "zaptec": Charger("Zaptec", {
        STATUS: Key("charger_operation_mode", "charger_operation_mode"), POWER: Key("total_charge_power", "total_charge_power"),
        LIFETIME: Key("signed_meter_value_kwh", "signed_meter_value"),
    }),
}


@dataclass(frozen=True)
class ChargerSuggestion:
    """What was found on a device. disabled: the entities that match but are disabled or hidden."""

    device: str
    status: str  # the entity id of its status sensor, also a disabled one
    found: dict[str, str]
    disabled: tuple[str, ...] = ()


def charger_device_choices(
    hass: HomeAssistant, skip: Iterable[str] = (), options: Mapping[str, Any] | None = None,
) -> dict[str, ChargerSuggestion]:
    """The devices that are a charger, by device id. skip: devices that are not offered (the chargers of other entries). options: what
    the flow has until now, with the house's sensors. It never raises: the flow then goes on without the page."""
    try:
        return _find(hass, set(skip), _house_sensors(hass, options or {}))
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not look for the chargers' devices: %s", err)
        return {}


def _find(hass: HomeAssistant, skip: set[str], house: set[str]) -> dict[str, ChargerSuggestion]:
    devices = dr.async_get(hass)
    of_device: dict[tuple[str, str], list[er.RegistryEntry]] = {}
    riemann: list[er.RegistryEntry] = []
    for entry in er.async_get(hass).entities.values():
        if entry.platform == RIEMANN:
            riemann.append(entry)
        elif entry.device_id and entry.device_id not in skip and entry.platform != DOMAIN and entry.platform not in GRID_METERS:
            of_device.setdefault((entry.device_id, entry.platform), []).append(entry)
    found: dict[str, list[ChargerSuggestion]] = {}
    for (device_id, platform), entities in of_device.items():
        charger = CHARGERS.get(platform)
        matches = _matches(charger, entities)
        device = devices.async_get(device_id)
        if STATUS not in matches or device is None or device.disabled_by is not None:
            continue
        usable = {key: entry.entity_id for key, entry in matches.items() if _enabled(entry) and entry.entity_id not in house}
        disabled = [entry.entity_id for entry in matches.values() if not _enabled(entry)]
        helpers = [entry for entry in riemann if _integrates(hass, entry, usable[POWER])] if POWER in usable else []
        if len(helpers) == 1 and not _enabled(helpers[0]):
            disabled.append(helpers[0].entity_id)
        elif len(helpers) == 1 and helpers[0].entity_id not in house:
            usable[KWH] = helpers[0].entity_id
        elif not helpers and charger is not None and charger.kwh_from_lifetime and LIFETIME in usable:
            usable[KWH] = usable[LIFETIME]
        label = charger.label if charger else platform
        found.setdefault(device_id, []).append(ChargerSuggestion(_device_name(device, label), matches[STATUS].entity_id, usable, tuple(sorted(disabled))))
    # two integrations that both read one device as a charger: which one to use can't be told
    return {device_id: suggestions[0] for device_id, suggestions in found.items() if len(suggestions) == 1}


def _matches(charger: Charger | None, entities: list[er.RegistryEntry]) -> dict[str, er.RegistryEntry]:
    """The one entity of each field, disabled ones too; a field with none or several is left out."""
    matches: dict[str, er.RegistryEntry] = {}
    if charger is not None:
        for option, key in charger.keys.items():
            fits = [entry for entry in entities if key.matches(entry) and _is_kind(entry, option)]
            if len(fits) == 1:
                matches[option] = fits[0]
        return matches
    if any(entry.domain == "sensor" and _device_class(entry) == "battery" for entry in entities):
        return matches
    for option, fits in (
        (STATUS, [entry for entry in entities if _is_kind(entry, STATUS) and _has_charger_states(entry)]),
        (POWER, [entry for entry in entities if _is_kind(entry, POWER)]),
        (CABLE, [entry for entry in entities if _is_kind(entry, CABLE)]),
    ):
        if len(fits) == 1:
            matches[option] = fits[0]
    return matches


def _device_class(entry: er.RegistryEntry) -> str | None:
    return entry.device_class or entry.original_device_class


def _is_kind(entry: er.RegistryEntry, option: str) -> bool:
    domain, device_class, units = _KINDS[option]
    if entry.domain != domain or (device_class is not None and _device_class(entry) != device_class):
        return False
    # the unit of an entity that was never enabled is not known
    return not units or entry.unit_of_measurement in units or (entry.unit_of_measurement is None and entry.disabled_by is not None)


def _has_charger_states(entry: er.RegistryEntry) -> bool:
    """A sensor whose possible states are a charger's: charging, without a cable, and at least one more that is known."""
    states = [str(state) for state in (entry.capabilities or {}).get("options") or []]
    charging = {state for state in states if state in CHARGER_CHARGING_STATUS}
    unplugged = {state for state in states if state in CHARGER_NOT_READY_STATUS}
    others = {state for state in states if state in CHARGER_READY_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS}
    return bool(charging and unplugged and (others or len(charging | unplugged) >= 3))


def _enabled(entry: er.RegistryEntry) -> bool:
    return entry.disabled_by is None and entry.hidden_by is None


def _integrates(hass: HomeAssistant, entry: er.RegistryEntry, power: str) -> bool:
    """Whether the helper is the Riemann sum of this power sensor (its source is stored as an entity id or a registry id)."""
    helper = hass.config_entries.async_get_entry(entry.config_entry_id or "")
    source = helper.options.get("source") if helper is not None else None
    return bool(source) and er.async_resolve_entity_id(er.async_get(hass), source) == power


def _house_sensors(hass: HomeAssistant, options: Mapping[str, Any]) -> set[str]:
    """The sensors that measure the house for Cable Juice Planner, in the entries and in the flow that asks."""
    sources = [options, *(entry.options for entry in hass.config_entries.async_entries(DOMAIN))]
    return {source[key] for source in sources for key in HOUSE_KEYS if source.get(key)}
