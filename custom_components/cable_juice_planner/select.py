"""Cable Juice Planner select settings (replace input_select.<prefix>_forecast_type)."""
from __future__ import annotations

import re
from typing import Any
import unicodedata

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .charger_unit import ChargerUnit, active_car_id, async_set_active_car, async_set_guest, candidate_cars, car_label, charger_guest_here, chargers_of, guest_car_id, likeliest_charger_id, may_be_a_guest
from .const import (
    CAR_GUEST,
    CAR_NONE,
    CHARGING_METHOD_WEEKLY,
    CONF_ACTIVE_CAR,
    CONF_ACTIVE_CAR_METHOD,
    CONF_CHARGER_NUMBER,
    CONF_GUEST,
    DEFAULT_CHARGING_METHOD,
    DOMAIN,
    MIGRATED_CHARGING_METHOD,
    PRIMARY_SELECT_SETTINGS,
    SELECT_SETTINGS,
    SIGNAL_CHARGER_LINKS,
    SIGNAL_CHARGER_QUESTION,
)
from .coordinator import CJPCoordinator
from .engine.planner.hour_rules import HOUR_CHOICES
from .entity import CJPUpdatingEntity

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    if isinstance(entry.runtime_data, ChargerUnit):
        async_add_entities([CJPActiveCarSelect(entry)])
        return
    coordinator: CJPCoordinator = entry.runtime_data
    async_add_entities(CJPSelect(coordinator, key, info) for key, info in SELECT_SETTINGS.items())
    # the charger of the car is always there, but available only while the car has several chargers to choose between: the
    # entity is kept (not removed with its registry entry) so that a name or an area the user gave it is not lost when a
    # charger is added or taken away
    async_add_entities([CJPCarChargerSelect(entry, coordinator)])
    async_add_entities([CJPChosenHourSelect(coordinator, "select", "chosen_hour"), CJPChosenHourActionSelect(coordinator, "select", "chosen_hour_action")])


# after z, in the order of the Danish alphabet ("{" is the character after "z")
_AFTER_Z = str.maketrans({"æ": "{a", "ø": "{b", "å": "{c"})


def _by_name(label: str) -> list[str | int]:
    """Sort key: alphabetical whatever the case, æ, ø and å last and other accents as the plain letter, with numbers by their
    value (Charger 2 before Charger 10)."""
    text = unicodedata.normalize("NFC", label).casefold().translate(_AFTER_Z)
    text = "".join(char for char in unicodedata.normalize("NFD", text) if not unicodedata.combining(char))
    return [int(part) if index % 2 else part for index, part in enumerate(re.split(r"(\d+)", text))]


class CJPCarChargerSelect(SelectEntity):
    """The charger a car is plugged in on, and a way to say it (the car's dashboard, the status card of the overview). It is
    available only for a car with several chargers (with one there is nothing to choose): else it is unavailable, and the
    status card leaves its row out.

    The state is the charger that has this car as its plugged-in car and "none" while no charger has (a car alone on its
    default charger is always on it, like on the charger's own select). Choosing a charger is the same as choosing the car on the charger's
    own select (`async_set_active_car`: the car leaves another charger, a guest there is handed over). "none" is only offered
    as the state, it cannot be chosen: a car that is not plugged in anywhere is not told to be, on a charger, by the car.

    The chargers are offered by name, with the likeliest one first (`likeliest_charger_id`). The actions that step through the
    options (`select.select_next` and the like) go by name only: an order that follows the choice would step back and forth
    between two chargers, and a guess would become the user's choice."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "car_charger"

    def __init__(self, entry, coordinator: CJPCoordinator) -> None:
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_car_charger"
        self.entity_id = f"select.{coordinator.object_prefix}_charger"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_CHARGER_LINKS, self._update))
        # a plug-in changes which charger is the likeliest, not the links
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_CHARGER_QUESTION, self._update))

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()

    def _chargers(self) -> dict[str, str]:
        """Option -> entry id of the chargers the car can use, the names kept apart (in the order of the chargers' numbers, so
        that equal names keep the number they got whatever order they are offered in)."""
        chargers: dict[str, str] = {}
        for charger in chargers_of(self.hass, self.entry):
            if charger.disabled_by:
                continue  # nothing watches a disabled charger: the car cannot be put on it
            label = name = charger.title
            number = 1
            while label in chargers or label == CAR_NONE:
                number += 1
                label = f"{name} ({number})"
            chargers[label] = charger.entry_id
        return chargers

    @property
    def available(self) -> bool:
        return len(self._chargers()) > 1

    @property
    def options(self) -> list[str]:
        chargers, current = self._chargers(), self.current_option
        labels = sorted(chargers, key=_by_name)
        first = likeliest_charger_id(self.hass, self.entry, [chargers[label] for label in labels], chargers.get(current))
        labels.sort(key=lambda label: chargers[label] != first)  # stable: the others stay by name
        return [*labels, CAR_NONE] if current == CAR_NONE else labels

    @property
    def current_option(self) -> str:
        found = [
            (label, charger) for label, charger_id in self._chargers().items()
            if (charger := self.hass.config_entries.async_get_entry(charger_id)) is not None
            # a guest's car is plugged in there: this car only stands in for it, it is not the car on the charger
            and active_car_id(self.hass, charger_id) == self.entry.entry_id and not charger_guest_here(charger, self.entry)
        ]
        # the charger the car was put on (or found on) before the one it is still on until it has been moved there
        chosen = [label for label, charger in found if charger.data.get(CONF_ACTIVE_CAR) == self.entry.entry_id]
        return (chosen or [label for label, _charger in found] or [CAR_NONE])[0]

    async def async_select_option(self, option: str) -> None:
        charger = self.hass.config_entries.async_get_entry(self._chargers().get(option, ""))
        if charger is not None:  # "none" (nothing known) is the state, not a choice
            async_set_active_car(self.hass, charger, self.entry.entry_id)

    def _steps(self) -> list[str]:
        """The options in the fixed order that the actions step through."""
        labels = sorted(self._chargers(), key=_by_name)
        return [*labels, CAR_NONE] if self.current_option == CAR_NONE else labels

    async def _async_step(self, offset: int, cycle: bool) -> None:
        steps = self._steps()
        index = steps.index(self.current_option) + offset
        await self.async_select_option(steps[index % len(steps) if cycle else min(max(index, 0), len(steps) - 1)])

    async def async_first(self) -> None:  # type: ignore[misc]
        await self.async_select_option(self._steps()[0])

    async def async_last(self) -> None:  # type: ignore[misc]
        await self.async_select_option(self._steps()[-1])

    async def async_next(self, cycle: bool) -> None:  # type: ignore[misc]
        await self._async_step(1, cycle)

    async def async_previous(self, cycle: bool) -> None:  # type: ignore[misc]
        await self._async_step(-1, cycle)


class CJPActiveCarSelect(SelectEntity):
    """The car plugged in on a charger (charger_unit.py). A charger with one car always has that car."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "charger_active_car"

    def __init__(self, entry) -> None:
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_active_car"
        self.entity_id = f"select.cjp_charger_{entry.data.get(CONF_CHARGER_NUMBER)}_active_car"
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

    def _cars(self) -> dict[str, str]:
        """Option -> entry id of the cars on the charger, the names kept apart."""
        cars: dict[str, str] = {}
        for car in candidate_cars(self.hass, self.entry.entry_id):
            label = name = car_label(car)
            number = 1
            while label in cars or label in (CAR_NONE, CAR_GUEST):
                number += 1
                label = f"{name} ({number})"
            cars[label] = car.entry_id
        return cars

    @property
    def options(self) -> list[str]:
        cars = list(self._cars())
        # on a further charger of a car it may not be the car that is plugged in, also when no other car can use that one
        only = candidate_cars(self.hass, self.entry.entry_id)
        sure = len(only) == 1 and not may_be_a_guest(only[0], self.entry.entry_id) and self.current_option != CAR_NONE
        options = cars if sure else [*cars, CAR_NONE]
        # a guest's car is charged as the car chosen last, with its manual switches
        if not sure and (self.entry.data.get(CONF_GUEST) or guest_car_id(self.hass, self.entry) is not None):
            options.append(CAR_GUEST)
        return options

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """How the car was chosen (manual, plug_sensor, only_candidate, excluded, ...): None when nothing was chosen by anyone."""
        active = active_car_id(self.hass, self.entry.entry_id)
        chosen = self.entry.data.get(CONF_ACTIVE_CAR)
        return {"method": self.entry.data.get(CONF_ACTIVE_CAR_METHOD) if active is not None and active == chosen else None}

    @property
    def current_option(self) -> str:
        if self.entry.data.get(CONF_GUEST) and active_car_id(self.hass, self.entry.entry_id) is not None:
            return CAR_GUEST
        active = active_car_id(self.hass, self.entry.entry_id)
        return next((label for label, entry_id in self._cars().items() if entry_id == active), CAR_NONE)

    async def async_select_option(self, option: str) -> None:
        if option == CAR_GUEST:
            if not async_set_guest(self.hass, self.entry):
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="guest_not_possible")
            return
        async_set_active_car(self.hass, self.entry, self._cars().get(option))


class CJPChosenHourSelect(CJPUpdatingEntity, SelectEntity):
    """The hour the button apply_chosen_hour is about: the hours of the plan for the next two days. A form field, kept in memory only:
    nothing is planned from it. Its attribute ``choices`` has the hours that are chosen."""

    _unrecorded_attributes = frozenset({"choices", "description", "help"})

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    @callback
    def _handle_update(self, key: Any) -> None:
        if key == "current_charging_rule":  # after every plan: the hours have moved on
            self.async_write_ha_state()
        else:
            super()._handle_update(key)

    @property
    def options(self) -> list[str]:
        return list(self.coordinator.hour_options())

    @property
    def current_option(self) -> str | None:
        hour = self.coordinator.chosen_hour()
        return next((label for label, option in self.coordinator.hour_options().items() if option == hour), None)

    async def async_select_option(self, option: str) -> None:
        self.coordinator.chosen_hour_start = self.coordinator.hour_options().get(option)
        self.async_write_ha_state()


class CJPChosenHourActionSelect(CJPUpdatingEntity, SelectEntity):
    """What the button apply_chosen_hour does with the hour (a form field like the hour)."""

    _attr_options = list(HOUR_CHOICES)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    @property
    def current_option(self) -> str:
        return self.coordinator.chosen_hour_action

    async def async_select_option(self, option: str) -> None:
        self.coordinator.chosen_hour_action = option
        self.async_write_ha_state()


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
