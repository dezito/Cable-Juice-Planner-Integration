"""Which cars and chargers belong together: the lookups the other parts of this package use."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from ..const import (
    CHARGER_CHARGING_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGER_KEY_FIELDS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_PLUGGED_UNKNOWN_STATUS,
    CHARGER_READY_STATUS,
    CONF_ACTIVE_CAR,
    CONF_ACTIVE_CAR_AUTO,
    CONF_ACTIVE_CAR_METHOD,
    CONF_CAR_NAME,
    CONF_CHOSEN_AT,
    CONF_CHARGER_NUMBER,
    CONF_CHARGER_SETTINGS,
    CONF_CHARGERS,
    CONF_CURRENT_CHARGER,
    CONF_DEFAULT_CHARGER,
    CONF_FIND_CAR_AUTO,
    CONF_GUEST,
    CONF_GUEST_MOVED,
    CONF_LAST_CAR,
    CONF_NO_CAR,
    DOMAIN,
    is_car_entry,
    is_charger_entry,
)

SHARED_CHARGER_ISSUE = "shared_charger"
PLUGGED_STATUS = CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS


def car_automation_issue_id(car_id: str) -> str:
    return f"car_automation_commands_charger_{car_id}"


def old_blueprint_issue_id(car_id: str) -> str:
    return f"old_blueprint_in_use_{car_id}"


def shared_issue_id(charger_id: str) -> str:
    return f"{SHARED_CHARGER_ISSUE}_{charger_id}"


def reload_key(entry: ConfigEntry) -> tuple:
    """What the charger's entities are made from: the chosen car and the kept settings change without a reload."""
    kept = (CONF_ACTIVE_CAR, CONF_ACTIVE_CAR_AUTO, CONF_ACTIVE_CAR_METHOD, CONF_CHOSEN_AT, CONF_FIND_CAR_AUTO, CONF_GUEST, CONF_GUEST_MOVED, CONF_LAST_CAR, CONF_CHARGER_SETTINGS, CONF_NO_CAR)
    return entry.title, {key: value for key, value in entry.data.items() if key not in kept}, dict(entry.options)


@callback
def current_charger_id(car: ConfigEntry) -> str | None:
    """The charger whose sensors and limits the car has now: its default one, unless it has been moved to another.

    It can be one the car may no longer use, until the car has been moved from it (async_move_car).
    """
    return car.data.get(CONF_CURRENT_CHARGER) or car.data.get(CONF_DEFAULT_CHARGER)


@callback
def sharing_cars(hass: HomeAssistant, charger_id: str) -> list[ConfigEntry]:
    """The cars that use this charger now: it is their current one and they are not disabled."""
    return [car for car in car_entries(hass) if current_charger_id(car) == charger_id and not car.disabled_by]


@callback
def candidate_cars(hass: HomeAssistant, charger_id: str) -> list[ConfigEntry]:
    """The cars that can be on this charger: those that can use it and those on it now, but not disabled ones."""
    return [
        car for car in car_entries(hass)
        if not car.disabled_by and (charger_id in (car.data.get(CONF_CHARGERS) or []) or current_charger_id(car) == charger_id)
    ]


def _several_chargers(car: ConfigEntry) -> bool:
    return len(car.data.get(CONF_CHARGERS) or []) > 1


def may_be_a_guest(car: ConfigEntry, charger_id: str) -> bool:
    """What is plugged in on this charger may not be the car, also when no other car can use it: a further charger of
    the car. On its default charger the car is taken to be what is plugged in, as on a car's only charger.
    """
    return _several_chargers(car) and car.data.get(CONF_DEFAULT_CHARGER) != charger_id


@callback
def active_car_id(hass: HomeAssistant, charger_id: str) -> str | None:
    """The car on this charger: its only one, else the one the user chose. None when it cannot be told."""
    cars = candidate_cars(hass, charger_id)
    charger = hass.config_entries.async_get_entry(charger_id)
    said_none = charger is not None and charger.data.get(CONF_NO_CAR) is True
    if len(cars) == 1 and current_charger_id(cars[0]) == charger_id and not (said_none and may_be_a_guest(cars[0], charger_id)):
        return cars[0].entry_id
    chosen = charger.data.get(CONF_ACTIVE_CAR) if charger is not None else None
    return chosen if any(car.entry_id == chosen for car in cars) else None


def charger_key(values) -> tuple[str, ...] | None:
    """What identifies a physical charger. None when one of the sensors is not set: empty fields never match."""
    key = tuple(values.get(field) or "" for field in CHARGER_KEY_FIELDS)
    return key if all(key) else None


@callback
def car_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    return [entry for entry in hass.config_entries.async_entries(DOMAIN) if is_car_entry(entry)]


@callback
def charger_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    entries = [entry for entry in hass.config_entries.async_entries(DOMAIN) if is_charger_entry(entry)]
    return sorted(entries, key=lambda entry: entry.data.get(CONF_CHARGER_NUMBER, 0))


def car_label(entry: ConfigEntry) -> str:
    return entry.data.get(CONF_CAR_NAME) or entry.title


@callback
def cars_of(hass: HomeAssistant, charger_id: str) -> list[ConfigEntry]:
    return [entry for entry in car_entries(hass) if charger_id in (entry.data.get(CONF_CHARGERS) or [])]


@callback
def chargers_of(hass: HomeAssistant, car: ConfigEntry) -> list[ConfigEntry]:
    linked = car.data.get(CONF_CHARGERS) or []
    return [entry for entry in charger_entries(hass) if entry.entry_id in linked]


# ---------------------------------------------------------------------- #
# A car with several chargers: it has the sensors of one of them at a time
# ---------------------------------------------------------------------- #


@callback
def _surely_unplugged(hass: HomeAssistant, charger_id: str) -> bool:
    charger = hass.config_entries.async_get_entry(charger_id)
    unit = getattr(charger, "runtime_data", None)
    return unit is not None and unit._current_status() in CHARGER_NOT_READY_STATUS
