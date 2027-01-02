"""Links cars to chargers, keeps the values the cars of a charger share, and moves a car from one charger to another."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from ..site import charger_devices, update_circuits
from ..upgrade_notice import async_note_linked_car
from ..const import (
    CHARGER_KEY_FIELDS,
    CHARGER_LIMIT_KEYS,
    CHARGER_SHARED_KEYS,
    CIRCUIT_ENTITY_KEYS,
    CONF_ACTIVE_CAR,
    CONF_CIRCUITS,
    CONF_CHARGER_ENTITIES,
    CONF_CHARGER_LIMITS,
    CONF_CHARGER_NUMBER,
    CONF_CHARGER_SETTINGS,
    CONF_CHARGER_UNIT,
    CONF_CHARGERS,
    CONF_CURRENT_CHARGER,
    CONF_DEFAULT_CHARGER,
    CONF_NEEDS_CHARGER,
    CONF_NO_CAR,
    CONF_SITE,
    DOMAIN,
    MANUFACTURER,
    SIGNAL_CHARGER_LINKS,
    SITE_TITLE,
    TITLE,
    default_options,
    is_car_entry,
)
from .common import car_entries, cars_of, charger_entries, charger_key, chargers_of, current_charger_id, _surely_unplugged

_LOGGER = logging.getLogger(__name__)

_LOCK_KEY = "charger_link_lock"
_MOVING_KEY = "moving_cars"


def _with_links(data, chargers: list[str], default: str | None, current: str | None) -> dict[str, Any]:
    """A car's data with these charger links; the current one is only stored when it is not the default one."""
    result = {key: value for key, value in data.items() if key != CONF_CURRENT_CHARGER}
    result.update({CONF_CHARGERS: chargers, CONF_DEFAULT_CHARGER: default})
    if current and current != default:
        result[CONF_CURRENT_CHARGER] = current
    return result


@callback
def _update_car(hass: HomeAssistant, car: ConfigEntry, data: dict[str, Any]) -> None:
    """Write the links of a car without reloading it: the engine does not read them."""
    if data == dict(car.data):
        return
    coordinator = getattr(car, "runtime_data", None)
    if coordinator is not None and car.update_listeners:
        coordinator.ignore_next_update = True
    hass.config_entries.async_update_entry(car, data=data)


def with_charger_limits(options, charger: ConfigEntry | None) -> dict[str, Any]:
    """A car's options with the copy of this charger's limits (none for no charger)."""
    limits = (charger.data.get(CONF_CHARGER_LIMITS) or {}) if charger is not None else {}
    result = {key: value for key, value in options.items() if key not in CHARGER_LIMIT_KEYS.values()}
    return {**result, **{CHARGER_LIMIT_KEYS[key]: value for key, value in limits.items() if key in CHARGER_LIMIT_KEYS}}


@callback
def shared_values(hass: HomeAssistant, charger_id: str) -> dict[str, Any]:
    """The charger settings that all cars using it agree on (CHARGER_SHARED_KEYS).

    The cars keep these in their own options (the engine and BattMind read them there), so there is nothing to store on
    the charger: a setting the cars disagree on has no value, and none is picked for them.
    """
    cars = [car for car in car_entries(hass) if current_charger_id(car) == charger_id]
    if not cars:
        # no car on it: what the last one had, so a car that is moved to it gets the charger's settings
        charger = hass.config_entries.async_get_entry(charger_id)
        return dict((charger.data.get(CONF_CHARGER_SETTINGS) or {}) if charger is not None else {})
    result = {}
    defaults = default_options()
    for key in CHARGER_SHARED_KEYS:
        values = {car.options.get(key, defaults.get(key)) for car in cars}
        if len(values) == 1:
            result[key] = values.pop()
    return result


@callback
def _keep_settings(hass: HomeAssistant, charger: ConfigEntry, values: dict[str, Any]) -> None:
    """Keep these settings of the charger (CHARGER_SHARED_KEYS) on it: with no car on it nothing else holds them."""
    stored = charger.data.get(CONF_CHARGER_SETTINGS) or {}
    settings = {**stored, **{key: value for key, value in values.items() if key in CHARGER_SHARED_KEYS}}
    if settings != stored:
        hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_SETTINGS: settings})


@callback
def _copy_limits(hass: HomeAssistant, car: ConfigEntry, charger: ConfigEntry | None) -> None:
    """Write the charger's limits to the car; only a change writes, and the car then reloads with it."""
    options = with_charger_limits(car.options, charger)
    if options != dict(car.options):
        hass.config_entries.async_update_entry(car, options=options)


def _charger_title(hass: HomeAssistant, entities: dict[str, str], number: int) -> str:
    """The name of the charger's device, else its number."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    name = None
    for field in CHARGER_KEY_FIELDS:
        entity = ent_reg.async_get(entities.get(field) or "")
        device = dev_reg.async_get(entity.device_id) if entity and entity.device_id else None
        if device and (name := device.name_by_user or device.name):
            break
    title = f"{TITLE} – {name or f'Charger {number}'}"
    if any(entry.title == title for entry in charger_entries(hass)):
        title = f"{title} ({number})"
    return title


@callback
def new_charger_data(hass: HomeAssistant, entities: dict[str, str]) -> dict[str, Any]:
    """The title and data of a new charger entry (made from a car, or added by the user)."""
    number = max((entry.data.get(CONF_CHARGER_NUMBER, 0) for entry in charger_entries(hass)), default=0) + 1
    return {
        "title": _charger_title(hass, entities, number),
        "data": {CONF_CHARGER_UNIT: True, CONF_CHARGER_NUMBER: number, CONF_CHARGER_ENTITIES: entities},
    }


async def _async_create_charger(hass: HomeAssistant, entities: dict[str, str]) -> str | None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_IMPORT}, data=new_charger_data(hass, entities))
    if result["type"] is not FlowResultType.CREATE_ENTRY:
        _LOGGER.warning("Could not create a charger entry: %s", result.get("reason"))
        return None
    return result["result"].entry_id


async def async_link_car(hass: HomeAssistant, car_id: str) -> None:
    """Give a car that waits for one its charger, and follow a changed charger selection.

    Serialized, so cars that start at the same time and use the same charger get one entry.
    A car is only given a charger while it is marked: a charger the user removes does not come back.
    """
    lock = hass.data.setdefault(DOMAIN, {}).setdefault(_LOCK_KEY, asyncio.Lock())
    async with lock:
        car = hass.config_entries.async_get_entry(car_id)
        if car is None or not is_car_entry(car):
            return
        # a charger entry that was deleted while this setup ran an older version (1.x, which does not tidy the links of 2.0): the
        # same as when it is removed here, the car has no charger and none is made for it
        known = {entry.entry_id for entry in charger_entries(hass)}
        stale = {
            entry_id
            for entry_id in (*(car.data.get(CONF_CHARGERS) or []), car.data.get(CONF_DEFAULT_CHARGER), car.data.get(CONF_CURRENT_CHARGER))
            if entry_id and entry_id not in known
        }
        for entry_id in sorted(stale):
            async_unlink_charger(hass, entry_id)
        if stale:
            car = hass.config_entries.async_get_entry(car_id)
            if car is None:
                return
        key = charger_key(car.options)
        if key is None:
            # no complete charger sensors: a marked car stays marked until it has them
            return
        linked = [entry.entry_id for entry in chargers_of(hass, car)]
        default, current = car.data.get(CONF_DEFAULT_CHARGER), current_charger_id(car)
        # also a charger the car is still to be moved from (async_move_car): its sensors are not new ones
        old = hass.config_entries.async_get_entry(current) if current and (current in linked or CONF_CURRENT_CHARGER in car.data) else None
        if not car.data.get(CONF_NEEDS_CHARGER):
            if old is None or charger_key(old.data.get(CONF_CHARGER_ENTITIES) or {}) == key:
                if old is not None and key is not None and [entry.entry_id for entry in cars_of(hass, old.entry_id)] == [car.entry_id]:
                    # alone on it: an optional sensor chosen on the car's page is the charger's as well
                    entities = {field: car.options.get(field) or "" for field in CIRCUIT_ENTITY_KEYS}
                    if entities != old.data.get(CONF_CHARGER_ENTITIES):
                        hass.config_entries.async_update_entry(old, data={**old.data, CONF_CHARGER_ENTITIES: entities})
                # e.g. restored options that hold the limits of another charger
                _copy_limits(hass, car, old)
                return
        entities = {field: car.options.get(field) or "" for field in CIRCUIT_ENTITY_KEYS}
        charger_id = next(
            (entry.entry_id for entry in charger_entries(hass) if charger_key(entry.data.get(CONF_CHARGER_ENTITIES) or {}) == key), None
        )
        if charger_id is None and old is not None and [entry.entry_id for entry in cars_of(hass, old.entry_id)] == [car.entry_id]:
            # only this car uses it: the charger follows the car's new sensors
            hass.config_entries.async_update_entry(old, data={**old.data, CONF_CHARGER_ENTITIES: entities})
            charger_id = old.entry_id
        if charger_id is None:
            charger_id = await _async_create_charger(hass, entities)
        car = hass.config_entries.async_get_entry(car_id)
        if charger_id is None or car is None:
            return
        if charger_id in linked and not car.data.get(CONF_NEEDS_CHARGER):
            # the sensors of another of its own chargers: the car is on that one, nothing is taken from it
            data = _with_links(car.data, linked, default if default in linked else charger_id, charger_id)
        else:
            # new for the car: it takes the place of the one it had
            chargers = [entry_id for entry_id in linked if entry_id != current]
            if charger_id not in chargers:
                chargers.insert(0, charger_id)
            data = _with_links(car.data, chargers, default if default != current and default in chargers else charger_id, charger_id)
        data.pop(CONF_NEEDS_CHARGER, None)
        _update_car(hass, car, data)
        _copy_limits(hass, car, hass.config_entries.async_get_entry(charger_id))
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    if (charger := hass.config_entries.async_get_entry(charger_id)) is not None:
        await async_note_linked_car(hass, car_id, charger.title)  # a car of an upgraded setup: the notice names its charger


@callback
def async_set_charger(
    hass: HomeAssistant, charger: ConfigEntry, values: dict[str, str], limits: dict[str, float], shared: dict[str, Any] | None = None
) -> None:
    """The user changed the charger's sensors or limits: store them, then copy them to the cars it is the default charger of.

    One way only (charger -> car), and the charger first: a car reloaded by its new options then finds its
    charger already matching, so nothing is written back. Only the sensors the user changed are copied: a car may
    have an optional sensor the charger's own copy does not know, which setting a limit must not take away.
    """
    old = charger.data.get(CONF_CHARGER_ENTITIES) or {}
    entities = {field: values.get(field) or "" for field in CIRCUIT_ENTITY_KEYS}
    changed = {field: value for field, value in entities.items() if value != (old.get(field) or "")}
    data = {**charger.data, CONF_CHARGER_ENTITIES: entities}
    if limits or CONF_CHARGER_LIMITS in data:
        data[CONF_CHARGER_LIMITS] = limits
    if changed:
        _move_circuit(hass, charger.entry_id, old, entities)
    hass.config_entries.async_update_entry(charger, data=data)
    if shared:
        _keep_settings(hass, hass.config_entries.async_get_entry(charger.entry_id), shared)
    for car in car_entries(hass):
        if current_charger_id(car) != charger.entry_id:
            continue
        options = with_charger_limits({**car.options, **changed, **(shared or {})}, charger)
        if options != dict(car.options):
            hass.config_entries.async_update_entry(car, options=options)
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


@callback
def _move_circuit(hass: HomeAssistant, charger_id: str, old: dict[str, str], new: dict[str, str]) -> None:
    """A charger on a shared circuit that is replaced by another device keeps its place in the circuit.

    The circuits are lists of device ids in the grid connection. Only the clear case is changed: a device of the
    circuit that no car reads any more, replaced by devices that are in no circuit. Everything else leaves the circuits
    as the user chose them on the load balancing page: a wrong sensor must not break up another circuit.
    """
    site = next((entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get(CONF_SITE)), None)
    if site is None:
        return
    old_devices = charger_devices(hass, old.values())
    new_devices = charger_devices(hass, new.values())
    # a device that another car still reads stays where it is
    used_elsewhere = set()
    for car in car_entries(hass):
        if current_charger_id(car) != charger_id:
            used_elsewhere |= charger_devices(hass, [car.options.get(field) for field in CIRCUIT_ENTITY_KEYS])
    circuits = site.options.get(CONF_CIRCUITS) or []
    group = next((group for group in circuits if old_devices & set(group)), None)
    if group is None:
        return
    gone = (old_devices & set(group)) - new_devices - used_elsewhere
    added = new_devices - old_devices
    if not gone:
        return
    if not added or any(added & set(other) for other in circuits):
        _LOGGER.warning("The charger's new sensors do not fit its shared circuit: check the chargers on the load balancing page")
        return
    # by the rules of the load balancing page (update_circuits)
    moved = update_circuits(circuits, set(group), [*(device for device in group if device not in gone), *sorted(added)])
    if moved != circuits:
        hass.config_entries.async_update_entry(site, options={**site.options, CONF_CIRCUITS: moved})


@callback
def async_set_car_chargers(
    hass: HomeAssistant, car: ConfigEntry, default: str, others: list[str], current: str, *, after_the_flow: bool = False
) -> None:
    """The user chose the car's chargers: the default one, the further ones it can use and the one whose sensors it has.

    The options flow calls it before Home Assistant saves the options the flow returns. The signal starts the move of a car
    (async_place_cars), which writes the new charger's sensors to the car's options: one that is done before that save
    would have them written over by the flow's older options, so with after_the_flow the signal goes out after it.
    """
    data = _with_links(car.data, [default, *others], default, current)
    data.pop(CONF_NEEDS_CHARGER, None)
    _update_car(hass, car, data)
    if after_the_flow:
        hass.loop.call_soon(async_dispatcher_send, hass, SIGNAL_CHARGER_LINKS)
    else:
        async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


@callback
def async_unlink_charger(hass: HomeAssistant, charger_id: str) -> None:
    """A removed charger leaves no link behind."""
    for car in car_entries(hass):
        linked = car.data.get(CONF_CHARGERS) or []
        default, current = car.data.get(CONF_DEFAULT_CHARGER), current_charger_id(car)
        if charger_id not in linked and current != charger_id:
            continue
        chargers = [entry_id for entry_id in linked if entry_id != charger_id]
        if default == charger_id:
            default = current if current != charger_id else (chargers[0] if chargers else None)
        if not chargers:
            # without any charger the car keeps its sensors, as before, but not the charger's limits
            _update_car(hass, car, _with_links(car.data, chargers, None, None))
            _copy_limits(hass, car, None)
            continue
        # a car on the removed one keeps it as current until it has been moved (async_place_cars)
        _update_car(hass, car, _with_links(car.data, chargers, default, current))
    async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)


@callback
def _wanted_charger(hass: HomeAssistant, car: ConfigEntry) -> str | None:
    """Where the car belongs now: the charger it is chosen on, else its default one once its current one is left."""
    linked = car.data.get(CONF_CHARGERS) or []
    for charger_id in linked:
        charger = hass.config_entries.async_get_entry(charger_id)
        if charger is not None and charger.data.get(CONF_ACTIVE_CAR) == car.entry_id:
            return charger_id
    default, current = car.data.get(CONF_DEFAULT_CHARGER), current_charger_id(car)
    here = hass.config_entries.async_get_entry(current or "")
    said_none = here is not None and here.data.get(CONF_NO_CAR) is True
    if current != default and (current not in linked or said_none or _surely_unplugged(hass, current)):
        return default
    return current


@callback
def async_place_cars(hass: HomeAssistant) -> None:
    """Move each started car to the charger it belongs on."""
    moving: set[str] = hass.data.setdefault(DOMAIN, {}).setdefault(_MOVING_KEY, set())
    for car in car_entries(hass):
        coordinator = getattr(car, "runtime_data", None)
        if car.disabled_by or car.entry_id in moving or not getattr(coordinator, "started", False):
            continue
        target = _wanted_charger(hass, car)
        if target and target != current_charger_id(car):
            moving.add(car.entry_id)
            # not a background task of the car entry: the move itself reloads the car (its charger settings change), which would end it
            hass.async_create_task(async_move_car(hass, car.entry_id, target), name="cjp_move_car")


async def async_move_car(hass: HomeAssistant, car_id: str, charger_id: str) -> None:
    """Move a car to another of its chargers.

    What it charged on the former one is booked first, as for a car that loses a shared charger. Then it gets the new
    one's sensors, limits and settings and is set up again with them; that start processes what is plugged in there.
    """
    moving: set[str] = hass.data.setdefault(DOMAIN, {}).setdefault(_MOVING_KEY, set())
    try:
        car = hass.config_entries.async_get_entry(car_id)
        charger = hass.config_entries.async_get_entry(charger_id)
        coordinator = getattr(car, "runtime_data", None)
        if charger is None or not getattr(coordinator, "started", False) or current_charger_id(car) == charger_id:
            return
        entities = charger.data.get(CONF_CHARGER_ENTITIES) or {}
        if not charger_key(entities):
            _LOGGER.warning("%s is not moved to %s: the charger's sensors are not complete", car.title, charger.title)
            return
        coordinator.leaving_charger = True
        moved = False
        try:
            await coordinator.async_run_job("recalculate", include_forecast=True)
            car = hass.config_entries.async_get_entry(car_id)
            moved = car is not None and coordinator.engine.charger_was_away
        except RuntimeError:
            if not coordinator.unloaded:
                raise
            _LOGGER.debug("The move of %s was cut short by its reload: its next start places it", car_id)
            return
        finally:
            if not moved:  # also when the job failed after booking: its next run takes the charger back
                coordinator.leaving_charger = False
        if not moved:
            _LOGGER.error("%s is not moved to %s: what it charged on its former charger could not be closed", coordinator.entry.title, charger.title)
            return
        former = hass.config_entries.async_get_entry(current_charger_id(car) or "")
        if former is not None:
            defaults = default_options()
            _keep_settings(hass, former, {key: car.options.get(key, defaults.get(key)) for key in CHARGER_SHARED_KEYS})
        sensors = {field: entities.get(field) or "" for field in CIRCUIT_ENTITY_KEYS}
        # what the new charger has not been given is the default, never the former charger's
        fallback = {key: value for key, value in default_options().items() if key in CHARGER_SHARED_KEYS}
        options = with_charger_limits({**car.options, **sensors, **fallback, **shared_values(hass, charger_id)}, charger)
        data = _with_links(car.data, car.data.get(CONF_CHARGERS) or [], car.data.get(CONF_DEFAULT_CHARGER), charger_id)
        _LOGGER.info("%s is moved to %s", car.title, charger.title)
        # one write: the update listener sets the car up again with the new charger
        hass.config_entries.async_update_entry(car, data=data, options=options)
        async_dispatcher_send(hass, SIGNAL_CHARGER_LINKS)
    finally:
        moving.discard(car_id)


@callback
def async_refresh_devices(hass: HomeAssistant) -> None:
    """The charger devices are connected via the grid connection, when there is one."""
    dev_reg = dr.async_get(hass)
    site = next((entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get(CONF_SITE)), None)
    site_device_id = None
    if site is not None:
        # made here when the grid connection is not set up yet: a charger must not point at a missing device
        site_device_id = dev_reg.async_get_or_create(
            config_entry_id=site.entry_id,
            identifiers={(DOMAIN, site.entry_id)},
            name=SITE_TITLE,
            manufacturer=MANUFACTURER,
            model=SITE_TITLE,
            entry_type=dr.DeviceEntryType.SERVICE,
        ).id
    for charger in charger_entries(hass):
        # by config entry: a charger entry has one device (async_get_device is deprecated in new releases)
        for device in dr.async_entries_for_config_entry(dev_reg, charger.entry_id):
            if device.via_device_id != site_device_id:
                dev_reg.async_update_device(device.id, via_device_id=site_device_id)
