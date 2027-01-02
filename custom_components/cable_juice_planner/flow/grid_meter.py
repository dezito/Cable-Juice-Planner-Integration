"""Suggest the phase sensors (L1, L2, L3) of the shared grid connection from the meter at the grid connection (nothing is
saved here).

The phase sensors protect the main fuse, the supply fuse of the house: a sensor that measures only part of the house hides
the load, and when that fuse blows the house has no power until an electrician comes. So a missing suggestion is fine and a
wrong one is not. A set is suggested only when all of this holds, and anything else gives none:

- The integration is in GRID_METERS: it reads the utility meter itself (its P1 or HAN port), never a clamp, a sub-meter, a
  plug, a charger or an inverter. The table is a list of what is allowed, so every other integration (Cable Juice Planner
  and BattMind too) is left out without being named. HomeWizard also sells kWh meters for a single circuit and
  plugs: only its P1 meter (the model id) is one.
- L1, L2 and L3 are recognised from the entity registry by what the integration registers and the user can't change (the
  end of the unique id, the translation key and the original device class), never by a name, on one device and one meter.
- All three are enabled, not hidden, and show a number now, in the same unit, a current (A, mA) or a power.
- No phase sensor of the meter shows exactly 0 now: in a grid without neutral some meters measure two conductors only and may
  report a constant 0 for the third, and load balancing would then give the cars the whole fuse on that phase.
- The house has exactly one such meter. A second one is a doubt, also when it is disabled or unavailable.
- Nothing speaks against it: a name, an entity id or the title of the config entry says a single load (a heat pump, a charger
  ...), the Energy dashboard takes the grid consumption from something else than this meter's config entry, the Tibber account has
  another home too, or BattMind's main fuse has another sensor on one of the phases.

The current is preferred to the power (a power counts at a power factor of 1). A one-phase meter has no L2 and L3, so it
gives no suggestion.

GRID_METERS was read from the source of Home Assistant 2026.12 (homeassistant/components/<integration>/sensor.py), and
tests/test_grid_meter_suggestion.py checks it against the installed version. Left out on purpose:
- DSMR Reader: its entities have no device, so the set can't be shown to be one meter's.
- The readers of German optical meters (edl21, energieleser, IOmeter, WattWächter, inexogy): a house there often has a second
  utility meter for the heat pump, and they can't tell which one they read.
- YouLess: its phase values should come from the P1 port only, but the source of Home Assistant does not show it.
- Clamp meters and meters that can sit on any circuit (Shelly, Iskra, IAMMETER, Fronius, SMA, SolarEdge, Enphase, Victron).
- MQTT, ZHA, ESPHome and custom integrations: the entity registry does not say what they measure.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from ..utils.battmind import BATTMIND_SENSORS, battmind_site_entry
from ..utils.energy_dashboard import KNOWN_TYPES, energy_dashboard_sources
from ..utils.power import POWER_UNITS

_LOGGER = logging.getLogger(__name__)

PHASE_SENSOR_KEYS = ("phase_l1_entity_id", "phase_l2_entity_id", "phase_l3_entity_id")
CURRENT, POWER = "current", "power"  # the original device class of the sensors, in the order they are preferred
_UNITS = {CURRENT: ("A", "mA"), POWER: POWER_UNITS}


@dataclass(frozen=True)
class GridMeter:
    """An integration that reads the utility meter. sensors: per kind the end of the unique id and the translation key, with
    {n} for the phase. Only what the house takes from the grid: an integration's sensors for export are not listed."""

    label: str  # the integration's own name, shown next to the device's
    sensors: dict[str, tuple[str, str]]
    model_id: str | None = None  # only devices of this model


GRID_METERS: dict[str, GridMeter] = {
    "bitvis": GridMeter("Bitvis Power Hub", {
        CURRENT: ("_phase_current_l{n}", "phase_current"),
        POWER: ("_power_active_l{n}_delivered_to_client", "power_active_phase_import"),
    }),
    "dsmr": GridMeter("DSMR Smart Meter", {
        CURRENT: ("_instantaneous_current_l{n}", "instantaneous_current_l{n}"),
        POWER: ("_instantaneous_active_power_l{n}_positive", "instantaneous_active_power_l{n}_positive"),
    }),
    "earn_e_p1": GridMeter("EARN-E P1 Meter", {CURRENT: ("_current_l{n}", "current_phase")}),
    "homewizard": GridMeter("HomeWizard", {
        CURRENT: ("_active_current_l{n}_a", "active_current_phase_a"),
        POWER: ("_active_power_l{n}_w", "active_power_phase_w"),
    }, model_id="HWE-P1"),
    "p1_monitor": GridMeter("P1 Monitor", {
        CURRENT: ("_phases_current_phase_l{n}", "current_phase_l{n}"),
        POWER: ("_phases_power_consumed_phase_l{n}", "power_consumed_phase_l{n}"),
    }),
    "tibber": GridMeter("Tibber", {CURRENT: ("_rt_currentL{n}", "current_l{n}")}),
}


def _plain(text: str | None) -> str:
    """A text as an entity id writes it (without accents, in Latin letters), without its separators."""
    return slugify(text, separator="") if text else ""


# names of a meter that is not the whole house's, in the supported languages. They only ever take a suggestion away; the
# integrations' own default names must hold none of them (tested in every supported language)
_WRITTEN_OUT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "å": "aa"})  # as many type them in an entity id
_OTHER_LOAD_WORDS = tuple(_plain(spelling) for word in (
    # a heat pump
    "heatpump", "varmepumpe", "värmepump", "wärmepumpe", "warmtepomp", "pompeàchaleur", "bombadecalor", "pompadicalore",
    "pompaciepła", "lämpöpump", "тепловийнасос", "тепловогонасоса",
    # a charger
    "charger", "wallbox", "lader", "ladeboks", "ladestation", "ladegerät", "laddare", "laddbox", "laadpaal", "laadpunt",
    "chargeur", "borne", "cargador", "caricator", "colonnina", "ładowark", "latur", "latausasema", "заряд",
    # an inverter, solar or a home battery
    "inverter", "invertteri", "vekselretter", "omformer", "wechselrichter", "växelriktar", "omvormer", "onduleur", "inversor",
    "falownik", "інвертор", "solar", "solcelle", "aurinko", "batter", "batería", "akku", "accu", "akumulator", "акумулятор",
    # a sub-meter or a part of the house
    "submeter", "subcontador", "bimåler", "undermåler", "undermätare", "zwischenzähler", "unterzähler", "tussenmeter",
    "alamittari", "sottocontatore", "souscompteur", "podlicznik", "підлічильник", "garage", "garaż", "garaje", "autotalli",
    "гараж", "anneks", "annex",
) for spelling in {word, word.translate(_WRITTEN_OUT)})


@dataclass(frozen=True)
class PhaseSuggestion:
    """A set for the phase sensors. device: the name of the meter, to show."""

    sensors: dict[str, str]  # PHASE_SENSOR_KEYS -> entity id
    device: str

    @property
    def placeholders(self) -> dict[str, str]:
        """For the text of the page (site_suggested)."""
        return {"device": self.device, **{f"l{n}": self.sensors[key] for n, key in enumerate(PHASE_SENSOR_KEYS, start=1)}}


async def async_suggest_phase_sensors(hass: HomeAssistant) -> PhaseSuggestion | None:
    """The phase sensors of the house's one meter at the grid connection, or None in any doubt. It never raises: the page then
    opens without a suggestion."""
    try:
        return await _async_find(hass)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not look for the phase sensors of the main meter: %s", err)
        return None


async def _async_find(hass: HomeAssistant) -> PhaseSuggestion | None:
    dev_reg = dr.async_get(hass)
    entities = list(er.async_get(hass).entities.values())
    # every sensor that looks like a phase of a grid meter, also one that can't be used: they tell how many meters there are
    found: dict[str, dict[str, list[tuple[int, str, er.RegistryEntry]]]] = {}
    for entry in entities:
        meter = GRID_METERS.get(entry.platform)
        if meter is None or entry.domain != "sensor" or not entry.device_id:
            continue
        if (hit := _phase_of(meter, entry)) is None:
            continue
        device = dev_reg.async_get(entry.device_id)
        if device is None or (meter.model_id is not None and device.model_id != meter.model_id):
            continue
        kind, phase, prefix = hit
        found.setdefault(entry.device_id, {}).setdefault(kind, []).append((phase, prefix, entry))
    if len(found) != 1:
        return None  # no meter, or two of them: which one is the house's can't be told
    [(device_id, kinds)] = found.items()
    device = dev_reg.async_get(device_id)
    if device is None or device.disabled_by is not None:
        return None
    # the doubts count every phase sensor of the meter, whatever its kind and state
    of_meter = [entry for rows in kinds.values() for _phase, _prefix, entry in rows]
    source = hass.config_entries.async_get_entry(of_meter[0].config_entry_id or "")
    if source is None or any(entry.config_entry_id != source.entry_id for entry in of_meter):
        return None
    names = [device.name, device.name_by_user, source.title, *(text for entry in of_meter for text in (entry.name, entry.entity_id))]
    if any(word in _plain(name) for name in names for word in _OTHER_LOAD_WORDS):
        return None
    if any(_number_now(hass, entry) == 0 for entry in of_meter):
        return None
    for kind in (CURRENT, POWER):
        phases = sorted(kinds.get(kind, []), key=lambda item: item[0])
        if [phase for phase, _prefix, _entry in phases] != [1, 2, 3] or len({prefix for _phase, prefix, _entry in phases}) != 1:
            continue  # a phase is missing or there twice, or they are not of one meter
        entries = [entry for _phase, _prefix, entry in phases]
        units = [_unit_now(hass, entry, kind) for entry in entries]
        if units[0] is None or len(set(units)) != 1:
            continue
        if entries[0].platform == "tibber" and _other_tibber_home(entities, phases[0][1]):
            return None
        sensors = {key: entry.entity_id for key, entry in zip(PHASE_SENSOR_KEYS, entries)}
        if _battmind_has_others(hass, sensors) or await _async_dashboard_has_another_meter(hass, source.entry_id):
            return None
        return PhaseSuggestion(sensors, _device_name(device, GRID_METERS[entries[0].platform].label))
    return None


def _phase_of(meter: GridMeter, entry: er.RegistryEntry) -> tuple[str, int, str] | None:
    """(kind, phase, the unique id without its end) of a phase sensor, or None."""
    unique_id = str(entry.unique_id)
    for kind, (ending, translation_key) in meter.sensors.items():
        for n in (1, 2, 3):
            end = ending.format(n=n)
            if unique_id.endswith(end) and entry.translation_key == translation_key.format(n=n):
                return kind, n, unique_id[: -len(end)]
    return None


def _unit_now(hass: HomeAssistant, entry: er.RegistryEntry, kind: str) -> str | None:
    """The unit of a sensor that can be used now, else None: enabled, not hidden, of the kind (also when the user chose another
    device class for it), with a finite number in a unit load balancing reads as that kind."""
    if entry.disabled_by is not None or entry.hidden_by is not None:
        return None
    if entry.original_device_class != kind or (entry.device_class or kind) != kind:
        return None
    if _number_now(hass, entry) is None:
        return None
    unit = hass.states.get(entry.entity_id).attributes.get("unit_of_measurement")
    return unit if unit in _UNITS[kind] else None


def _number_now(hass: HomeAssistant, entry: er.RegistryEntry) -> float | None:
    """What the sensor shows now, None unless it is a finite number (no state, unavailable, unknown, a text)."""
    try:
        value = float(hass.states.get(entry.entity_id).state)
    except (AttributeError, ValueError):
        return None
    return value if math.isfinite(value) else None


async def _async_dashboard_has_another_meter(hass: HomeAssistant, entry_id: str) -> bool:
    """Whether the Energy dashboard takes the grid consumption from anything but this config entry: the meter found may then be a
    sub-meter. What can't be traced to the entry is a doubt too: a template or a helper (its own config entry, or none), an
    entity that is gone, a statistic that is no entity. Without grid consumption the other meters of the house count (the export,
    the whole-home meter). False without a dashboard or without any of them in it. One that can't be read raises: no
    suggestion."""
    if "energy" not in hass.config.components:
        return True  # it failed or has not started yet: what the user set up in it is not known
    from homeassistant.components.energy.data import async_get_manager  # noqa: PLC0415

    ent_reg = er.async_get(hass)
    sources = energy_dashboard_sources((await async_get_manager(hass)).data)
    if any(source["type"] not in KNOWN_TYPES for source in sources):
        return True  # a type this does not know can be the grid meter
    grids = [source for source in sources if source["type"] == "grid"]
    statistics = [statistic_id for source in grids for statistic_id in _grid_consumption(source)]
    if not statistics:
        statistics = [statistic_id for source in sources if source["type"] in ("grid", "home") for statistic_id in _other_house_meters(source)]
    entities = [ent_reg.async_get(statistic_id) for statistic_id in statistics]
    return any(entity is None or entity.config_entry_id != entry_id for entity in entities)


def _grid_consumption(source: Mapping[str, Any]) -> list[str]:
    """The statistics of the energy a grid source takes from the grid (in the older format one per tariff, in flow_from); of its
    power only when it has none, because the power is often a template made from the meter's two directions."""
    energy = [source.get("stat_energy_from"), *(flow["stat_energy_from"] for flow in source.get("flow_from") or [])]
    if found := [statistic_id for statistic_id in energy if statistic_id]:
        return found
    power = source.get("power_config") or source
    return [power[key] for key in ("stat_rate", "stat_rate_inverted", "stat_rate_from") if power.get(key)]


def _other_house_meters(source: Mapping[str, Any]) -> list[str]:
    """The statistics of what a grid source sends to the grid, or of the whole-home meter (the type home)."""
    power = source.get("power_config") or source
    found = [
        source.get("stat_energy_to"), *(flow["stat_energy_to"] for flow in source.get("flow_to") or []),
        power.get("stat_rate_to"), source.get("stat_rate") if source["type"] == "home" else None,
    ]
    return [statistic_id for statistic_id in found if statistic_id]


def _other_tibber_home(entities: Iterable[er.RegistryEntry], home_id: str) -> bool:
    """Whether the Tibber account has another home too (its price sensor, whose unique id is the home's id): the one with the
    meter may be the other home."""
    return any(
        entry.platform == "tibber" and entry.translation_key == "electricity_price" and entry.unique_id != home_id
        for entry in entities
    )


def _battmind_has_others(hass: HomeAssistant, sensors: Mapping[str, str]) -> bool:
    """Whether BattMind's main fuse (also while it does not protect the main fuse) has another sensor on one of the phases, or
    these in another order: the user chose them for the same fuse."""
    entry = battmind_site_entry(hass)
    return entry is not None and any(entry.options.get(key) not in (None, "", sensors[key]) for key in BATTMIND_SENSORS)


def _device_name(device: dr.DeviceEntry, label: str) -> str:
    """The device's name and the integration it comes from, without what the page's Markdown would read as formatting."""
    name = "".join(char for char in (device.name_by_user or device.name or "") if char not in "*_`[]<>\\\r\n").strip()
    if not name or name.casefold() in label.casefold():
        return label
    return name if label.casefold() in name.casefold() else f"{name} ({label})"
