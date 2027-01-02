"""What the action sensors of a car and of a charger show: the decision of the car that is on the charger, else a stop."""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from ..site import charger_devices, circuit_of
from ..const import (
    CHARGER_FACING_ATTRIBUTES,
    CIRCUIT_ENTITY_KEYS,
    CONF_CIRCUITS,
    CONF_CHARGER_ENTITIES,
    CONF_CHARGER_LIMITS,
    CONF_CHARGER_NUMBER,
    CONF_SITE,
    DOMAIN,
)
from .common import active_car_id, candidate_cars, car_entries, current_charger_id, sharing_cars, _several_chargers
from .guest import charger_guest
from .links import shared_values


@callback
def duplicated_charger_sensor(hass: HomeAssistant, car: ConfigEntry) -> str:
    """The action sensor of the car's charger, when a car with several chargers can use it too: it has an automation of
    its own then, which another one of this car's sensor would repeat. "" when not, or for such a car itself.
    """
    charger_id = current_charger_id(car)
    charger = hass.config_entries.async_get_entry(charger_id) if charger_id else None
    if charger is None or _several_chargers(car) or not any(_several_chargers(other) for other in candidate_cars(hass, charger_id)):
        return ""
    return f"sensor.cjp_charger_{charger.data.get(CONF_CHARGER_NUMBER)}_charger_action"


def charger_history_mixed(hass: HomeAssistant, car: ConfigEntry) -> bool:
    """Which charger and which car a past hour of the recorder belongs to cannot be told for this car."""
    return _several_chargers(car) or charger_is_shared(hass, car)


@callback
def charger_source(hass: HomeAssistant, car: ConfigEntry) -> tuple[str, bool]:
    """Whose decision about the charger this car publishes, and whether the charger is held stopped.

    A car alone on its charger (or without one) publishes its own. On a charger several cars use, all publish the active
    car's, so that their automations never work against each other. With no active car they all publish the same stop,
    based on one of them.
    """
    charger_id = current_charger_id(car)
    cars = sharing_cars(hass, charger_id) if charger_id else []
    ids = [other.entry_id for other in cars]
    if car.entry_id not in ids or len(candidate_cars(hass, charger_id)) < 2:
        return car.entry_id, False
    # a car chosen here that is still to be moved here has its decision for another charger: stop until then
    if (active := active_car_id(hass, charger_id)) in ids:
        return active, False
    loaded = [other.entry_id for other in cars if getattr(other, "runtime_data", None) is not None]
    return (loaded or ids)[0], True


@callback
def charger_link_attributes(hass: HomeAssistant, car: ConfigEntry) -> dict[str, Any]:
    """The charger the car is on now, and the charger's status and power entities: attributes of the car's action sensor, so the
    car's automation (or anything else) need not name them, and they follow the car to another charger. Not part of the
    decision: a move runs the automation through the car becoming active, not through these."""
    charger = hass.config_entries.async_get_entry(current_charger_id(car) or "")
    if charger is None:
        return {}
    entities = charger.data.get(CONF_CHARGER_ENTITIES) or {}
    return {
        "charger": charger.title,
        "charger_number": charger.data.get(CONF_CHARGER_NUMBER),
        "charger_status_entity": entities.get("status_entity_id") or None,
        "charger_power_entity": entities.get("charger_power_entity_id") or None,
    }


def charger_is_shared(hass: HomeAssistant, car: ConfigEntry) -> bool:
    """Other cars use this car's charger too: what the charger shows is not always this car's."""
    charger_id = current_charger_id(car)
    ids = [other.entry_id for other in candidate_cars(hass, charger_id)] if charger_id else []
    return len(ids) > 1 and car.entry_id in ids


@callback
def charger_away(hass: HomeAssistant, car: ConfigEntry) -> bool:
    """Another car is on this car's charger, or which one is cannot be told."""
    source, held = charger_source(hass, car)
    return held or source != car.entry_id


def published_charger_state(hass: HomeAssistant, coordinator, key: str) -> tuple[Any, dict[str, Any]]:
    """The state and attributes of a charger-facing sensor of a car (CHARGER_FACING_SENSORS).

    Nothing (None) while the car that decides is not ready: a state the automation does not act on.
    """
    own = dict(coordinator.attributes.get(key) or {})
    source_id, held = charger_source(hass, coordinator.entry)
    if source_id == coordinator.entry.entry_id:
        source = coordinator
    else:
        entry = hass.config_entries.async_get_entry(source_id)
        source = getattr(entry, "runtime_data", None)
    # on a shared charger the blueprint sends the car's own commands only to the car that is on it
    shared = key == "charger_action" and charger_is_shared(hass, coordinator.entry)
    if source is coordinator and not held:
        guest = key == "charger_action" and charger_guest(hass, coordinator.entry)
        if (shared or guest) and own:
            # the blueprint sends the car's own commands (limit, wake-up) only when the car is on the charger: not for a guest
            own["car_active"] = not guest
            if guest:
                own.pop("charging_limit", None)
        return coordinator.data.get(key), own
    value = source.data.get(key) if source is not None else None
    attributes: dict[str, Any] = {}
    if key == "charger_action":
        theirs = source.attributes.get(key) or {} if source is not None else {}
        attributes = {name: item for name, item in own.items() if name not in CHARGER_FACING_ATTRIBUTES}
        attributes.update({name: theirs[name] for name in CHARGER_FACING_ATTRIBUTES if name in theirs})
        if shared and theirs:  # not before there is a decision: an attribute of its own would look like one
            attributes["car_active"] = False
    if held and value is not None:
        # no car is chosen: stop, never the error mode (it charges at max), whatever that car's own plan says
        if key == "charger_action":
            value = "stop"
            charger = hass.config_entries.async_get_entry(current_charger_id(coordinator.entry) or "")
            unit = getattr(charger, "runtime_data", None)
            attributes.update(
                charger_enabled=True, mode="normal", stop_request=unit.stop_requests if unit is not None else 0, site_limited=False,
                phase_1_amps=0, phase_2_amps=0, phase_3_amps=0,
            )
            if unit is not None and (trial := unit.trial_amps()) is not None:
                value = "charge"  # the trial charge (charger_unit/): the lowest current, and none of the car's own commands
                attributes.update(car_active=False, **{f"phase_{phase}_amps": amps for phase, amps in trial.items()})
        else:
            value = 0
            charger = hass.config_entries.async_get_entry(current_charger_id(coordinator.entry) or "")
            unit = getattr(charger, "runtime_data", None)
            if unit is not None and (trial := unit.trial_amps()) is not None:
                # the amps of the trial charge: not 0 next to a "charge" (the voltage is the nominal one: only an indication)
                value = trial.get(int(key[len("charger_phase_")]), 0) if key.startswith("charger_phase_") else sum(trial.values()) * 230
    return value, attributes


def charger_action_state(
    hass: HomeAssistant, charger_id: str, last: dict[str, Any] | None, kept: tuple[str, str, dict[str, Any]] | None = None
) -> tuple[str | None, dict[str, Any]]:
    """What the charger's own action sensor shows: the decision of the car on it, else a stop.

    last: the attributes it showed for a car's decision before. None as state: nothing to say yet (Home Assistant is
    starting, a car alone on the charger has not started, as its own sensor, or the cars that can use it have not started;
    a charger no car can use shows a stop). kept: the
    car, state and attributes of the decision it showed last, None when it showed something else since.
    """
    cars = sharing_cars(hass, charger_id)
    candidates = candidate_cars(hass, charger_id)
    # without a car on it, the cars that can use it give the stop its circuit values
    known = cars or candidates
    ready = {car.entry_id: car.runtime_data for car in known if getattr(getattr(car, "runtime_data", None), "started", False)}
    active = active_car_id(hass, charger_id)
    source = ready.get(active) if any(car.entry_id == active for car in cars) else None
    if source is not None:
        value = source.data.get("charger_action")
        theirs = source.attributes.get("charger_action") or {}
        if value is None or not theirs:
            return None, {}
        return value, {name: theirs[name] for name in CHARGER_FACING_ATTRIBUTES if name in theirs}
    # the car on it is only starting again (e.g. a changed option): its decision stays, with its "updated", so the
    # automation does nothing and the fail-safe still counts from it
    if kept is not None and kept[0] == active and any(car.entry_id == active for car in cars):
        return kept[1], kept[2]
    # one car with one charger, still starting: nothing, as its own sensor
    if len(candidates) == 1 and len(cars) == 1 and not _several_chargers(cars[0]):
        return None, {}
    # the circuit's values are the same for every car of the charger: without them a circuit would be set to 0 A
    fresh = next((item.attributes["charger_action"] for item in ready.values() if item.attributes.get("charger_action")), None)
    # a car on it that is not chosen or not ready: what it showed last, rather than nothing
    base = (last or fresh) if active is not None and cars else (fresh or last)
    if base is None and candidates:
        return None, {}  # a car can use it but has not started: nothing yet (a stop now could end a charge at a restart)
    base = base or {}  # no car can use it: a stop, so its automation stays idle and the fail-safe does not charge it
    charger = hass.config_entries.async_get_entry(charger_id)
    unit = getattr(charger, "runtime_data", None)
    # no "updated": the blueprint must not read an old calculation as a planner that is gone and charge in fail-safe
    attributes = {name: base[name] for name in CHARGER_FACING_ATTRIBUTES if name in base and name != "updated"}
    attributes.update(
        charger_enabled=True, mode="normal", stop_request=unit.stop_requests if unit is not None else 0, site_limited=False,
        phase_1_amps=0, phase_2_amps=0, phase_3_amps=0,
    )
    if not cars:
        circuit = _empty_charger_circuit(hass, charger_id, list(ready.values()))
        if circuit is None:
            return None, {}  # a car of the circuit has not started: its charge must not be cut to 0 A by a start
        attributes.update(circuit)
    if unit is not None and (trial := unit.trial_amps()) is not None:
        attributes.update(car_active=False, **{f"phase_{phase}_amps": amps for phase, amps in trial.items()})
        return "charge", attributes  # the trial charge (charger_unit/)
    return "stop", attributes


# a car entry in one of these states is not about to start: it must not hold the circuit's values back for ever
CAR_CANNOT_START = (ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY, ConfigEntryState.MIGRATION_ERROR, ConfigEntryState.FAILED_UNLOAD)


def _empty_charger_circuit(hass: HomeAssistant, charger_id: str, ready: list) -> dict[str, int] | None:
    """The circuit limit of a charger no car is on: the values of a car elsewhere are of another charger.

    In a shared circuit it is the circuit's sum, from a car on one of its chargers, else 0 (none of them charges). A
    charger of its own is left open at its maximum, or closed when its cars had it closed on stop. None: a car of the shared
    circuit has not started (not published yet), so the circuit's sum is not known (not 0 A: a charge on it would be cut).
    """
    charger = hass.config_entries.async_get_entry(charger_id)
    site = next((entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.data.get(CONF_SITE)), None)
    group = set(
        circuit_of(site.options.get(CONF_CIRCUITS), charger_devices(hass, (charger.data.get(CONF_CHARGER_ENTITIES) or {}).values()))
    ) if site is not None and charger is not None else set()
    keys = [f"circuit_phase_{phase}_amps" for phase in (1, 2, 3)]
    if group:
        waiting = False
        for car in car_entries(hass):
            if car.disabled_by or car.state in CAR_CANNOT_START or not group & charger_devices(hass, [car.options.get(field) for field in CIRCUIT_ENTITY_KEYS]):
                continue
            coordinator = getattr(car, "runtime_data", None)
            theirs = (coordinator.attributes.get("charger_action") or {}) if getattr(coordinator, "started", False) else {}
            if all(key in theirs for key in keys):
                return {key: theirs[key] for key in keys}
            waiting = True
        return None if waiting else dict.fromkeys(keys, 0)
    if shared_values(hass, charger_id).get("close_circuit_on_stop") is True:
        return dict.fromkeys(keys, 0) if ready else {}
    limit = (charger.data.get(CONF_CHARGER_LIMITS) or {}).get("charging_max_amp") if charger is not None else None
    if not limit and not ready:
        return {}
    amps = int(float(limit or max(item.config["charger"]["charging_max_amp"] for item in ready)))
    return dict.fromkeys(keys, amps)


@callback
def plug_ins_for_debug(hass: HomeAssistant, car: ConfigEntry) -> list[dict[str, Any]]:
    """The last plug-ins on the car's charger for the debug export: the car itself is "this_car", every other one only a
    number ("car_1", ...), so no car id leaves the export. Empty when the charger is not loaded."""
    charger = hass.config_entries.async_get_entry(current_charger_id(car) or "")
    unit = getattr(charger, "runtime_data", None)
    if unit is None:
        return []
    names: dict[str, str] = {car.entry_id: "this_car"}
    result = []
    for item in unit.log.export():
        shown = dict(item)
        if (other := item.get("car")) is not None:
            shown["car"] = names.setdefault(other, f"car_{len(names)}")
        result.append(shown)
    return result
