"""The charger pages of the config flow and the options flow: the charger, its device and the load balancing."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from ..charger_unit import cars_of, charger_entries, charger_key, current_charger_id, shared_values, with_charger_limits
from ..const import CAR_BALANCING_KEYS, CHARGER_BALANCING_SHARED_KEYS, CHARGER_KEEP, CHARGER_SPEC_SHARED_KEYS, CONF_DEFAULT_CHARGER, CONF_CHARGERS, CONF_CHARGER_ENTITIES, CONF_CHOSEN_CHARGER, CONF_OTHER_CHARGERS, CIRCUIT_ENTITY_KEYS, CONF_CIRCUIT, CONF_CIRCUITS, CONF_ENTITY_PREFIX, DOMAIN, FLOW_STEPS, is_car_entry, object_prefix
from ..site import charger_devices, circuit_of, update_circuits
from ..management.dependency_checks import NOTHING
from .charger_device import ChargerSuggestion, charger_device_choices
from .schema import build_schema, normalize_input

CONF_CHARGER_DEVICE = "charger_device"  # a field of the page that picks the charger's device, not an option


class ChargerPages:
    """The choice of a charger, its sensors and limits, and the circuit it shares."""

    # chargers on the car's circuit from the load balancing page, saved in the site entry on finish
    _circuit: list[str] | None = None

    def _selectable_chargers(self) -> list[ConfigEntry]:
        """The chargers a car can be given: those with a complete set of sensors."""
        return [entry for entry in charger_entries(self.hass) if charger_key(entry.data.get(CONF_CHARGER_ENTITIES) or {})]  # type: ignore[attr-defined]

    def _changed_car(self):
        """The car being changed (None for a new car)."""
        entry_id = self._this_entry_id()
        return self.hass.config_entries.async_get_entry(entry_id) if entry_id else None  # type: ignore[attr-defined]

    async def async_step_choose_charger(self, user_input=None) -> ConfigFlowResult:
        """Choose one of the chargers (its sensors are copied to the car). A new one is added as an entry of its own.

        The car is linked from its sensors when it is set up (charger_unit.async_link_car), not here."""
        chargers = {entry.entry_id: entry for entry in self._selectable_chargers()}
        # an existing car without a charger link can keep what it has: Submit must never move it to someone else's charger
        car = self._changed_car()
        default = car.data.get(CONF_DEFAULT_CHARGER) if car is not None else None
        current = current_charger_id(car) if car is not None else None  # whose sensors the car has now
        extra = [] if self._new_entry or default in chargers else [CHARGER_KEEP]
        # further chargers are chosen for a car that exists, when there is more than one to choose
        several = not self._new_entry and len(chargers) > 1
        # a charger removed while the page was open: the page again, with what there is now
        if user_input is not None and (user_input.get(CONF_CHOSEN_CHARGER) in chargers or user_input.get(CONF_CHOSEN_CHARGER) in extra):
            choice = user_input[CONF_CHOSEN_CHARGER]
            self._charger_links = None
            self._car_only = False
            self._took_charger_values = False
            if chosen := chargers.get(choice):
                self._queue = [step for step in self._queue if step not in ("charger_device", "charger")]
                picked = user_input.get(CONF_OTHER_CHARGERS) or []
                others = [entry_id for entry_id in chargers if entry_id in picked and entry_id != chosen.entry_id]
                # a car with several chargers is moved between them once it is set up again, with what it charged
                # booked (charger_unit.async_move_car): its sensors are never changed under it here
                linked = (car.data.get(CONF_CHARGERS) or []) if car is not None else []
                stays = current == chosen.entry_id or ((bool(others) or len(linked) > 1) and current is not None)
                if car is not None:
                    self._charger_links = (chosen.entry_id, others, current if stays else chosen.entry_id)
                if stays:
                    # nothing is copied over what the car has
                    self._car_only = True
                else:
                    self._took_charger_values = True
                    self._options.update({field: chosen.data[CONF_CHARGER_ENTITIES].get(field) or "" for field in CIRCUIT_ENTITY_KEYS})
                    self._options = with_charger_limits(self._options, chosen)
                    common = shared_values(self.hass, chosen.entry_id)  # type: ignore[attr-defined]
                    self._options.update(common)
                    # the charger's settings are only left off the car's pages when its cars give them all: else
                    # (no cars, or they disagree) the full pages show what the car gets, never a silent default
                    needed = [*CHARGER_SPEC_SHARED_KEYS, *(CHARGER_BALANCING_SHARED_KEYS if self._site_exists() else ())]
                    self._car_only = all(key in common for key in needed) and bool(cars_of(self.hass, chosen.entry_id))  # type: ignore[attr-defined]
            return await self._async_next()
        options = [selector.SelectOptionDict(value=entry_id, label=entry.title) for entry_id, entry in chargers.items()]
        options.extend(selector.SelectOptionDict(value=value, label=value) for value in extra)
        # a new car has no preselection: two cars share a charger only when the user says so
        preselected = None if self._new_entry else default if default in chargers else CHARGER_KEEP
        fields: dict = {
            (vol.Required(CONF_CHOSEN_CHARGER) if preselected is None else vol.Required(CONF_CHOSEN_CHARGER, default=preselected)): selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.LIST, translation_key="choose_charger")
            )
        }
        if several:
            linked = (car.data.get(CONF_CHARGERS) or []) if car is not None else []
            # a suggestion, not a default: an emptied list must stay empty
            suggested = [entry_id for entry_id in chargers if entry_id in linked and entry_id != default]
            fields[vol.Optional(CONF_OTHER_CHARGERS, description={"suggested_value": suggested})] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[selector.SelectOptionDict(value=entry_id, label=entry.title) for entry_id, entry in chargers.items()],
                    multiple=True, mode=selector.SelectSelectorMode.LIST,
                )
            )
        return self.async_show_form(step_id="choose_charger", data_schema=vol.Schema(fields), description_placeholders=self._placeholders())  # type: ignore[attr-defined]

    # the page the sensors of the charger's device are filled in on: charger (the car's own), new_charger or charger_unit
    _charger_page: str = "charger"

    def _charger_devices(self) -> dict[str, ChargerSuggestion]:
        """The devices to choose from, without those of the other chargers (a car chooses such a charger itself)."""
        others = [
            entity_id for entry in charger_entries(self.hass) if entry.entry_id != self._this_entry_id()  # type: ignore[attr-defined]
            for entity_id in (entry.data.get(CONF_CHARGER_ENTITIES) or {}).values()
        ]
        return charger_device_choices(self.hass, charger_devices(self.hass, others), self._options)  # type: ignore[attr-defined]

    def _charger_values(self) -> dict[str, Any]:
        """The saved charger sensors that the page is filled with before the suggestions."""
        return self._options

    async def async_step_charger_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick the charger's device, and the next page is filled in from it (flow/charger_device.py). Without a choice the next
        page is as it always was."""
        devices = self._charger_devices()
        if user_input is None and devices:
            return self._show_charger_devices(devices)
        suggestion = devices.get((user_input or {}).get(CONF_CHARGER_DEVICE) or "")
        if suggestion is None:
            # (a device that is gone since the page was shown is no choice either)
            return await (self._async_next() if self._charger_page == "charger" else getattr(self, f"async_step_{self._charger_page}")())
        self._queue = [step for step in self._queue if step != "charger"]
        return self._show_charger_suggestion(suggestion)

    def _show_charger_devices(self, devices: dict[str, ChargerSuggestion]) -> ConfigFlowResult:
        names = [suggestion.device for suggestion in devices.values()]
        options = [
            # two chargers with the same name are told apart by their status sensor
            selector.SelectOptionDict(value=device, label=name if names.count(name) == 1 else f"{name}: {suggestion.status}")
            for (device, suggestion), name in zip(devices.items(), names)
        ]
        schema = vol.Schema({
            # no preselection: sent empty, the flow goes on as without the page
            vol.Optional(CONF_CHARGER_DEVICE): selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.DROPDOWN)
            )
        })
        return self.async_show_form(step_id="charger_device", data_schema=schema)  # type: ignore[attr-defined]

    def _show_charger_suggestion(self, suggestion: ChargerSuggestion) -> ConfigFlowResult:
        """The charger's page with what was found filled in. Saved sensors that are replaced, and those that stay, are named."""
        keys = FLOW_STEPS["charger"]
        saved = {key: self._charger_values().get(key) or "" for key in keys}
        found = dict(suggestion.found)
        status = er.async_get(self.hass).async_get(saved["status_entity_id"])  # type: ignore[attr-defined]
        if status is not None and status.platform == "template":
            # a helper that translates the charger's states (docs/chargers.md): the sensor of the device would undo it
            found.pop("status_entity_id", None)
        replaced = [f"`{saved[key]}` → `{entity_id}`" for key, entity_id in found.items() if saved[key] not in ("", entity_id)]
        kept = [f"`{saved[key]}`" for key in keys if saved[key] and key not in found]
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="charger_suggested",
            data_schema=build_schema(keys, {**saved, **found}),
            description_placeholders={
                "device": suggestion.device,
                "replaced": ", ".join(replaced) or NOTHING,
                "kept": ", ".join(kept) or NOTHING,
                "disabled": ", ".join(f"`{entity_id}`" for entity_id in suggestion.disabled) or NOTHING,
            },
        )

    async def async_step_charger_suggested(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """What the user sends is handled by the page it was filled in for."""
        return await getattr(self, f"async_step_{self._charger_page}")(user_input)

    async def async_step_charger(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("charger", user_input)

    async def async_step_charger_specs(self, user_input=None) -> ConfigFlowResult:
        return await self._async_page("charger_specs", user_input)

    async def async_step_load_balancing(self, user_input=None) -> ConfigFlowResult:
        """Priority, phase order and the chargers sharing the car's circuit (only the priority for a linked charger,
        whose own pages have the rest)."""
        keys = list(CAR_BALANCING_KEYS) if self._car_only else FLOW_STEPS["load_balancing"]
        own = self._own_charger_devices()
        site = self._site_entry()
        current = self._circuit if self._circuit is not None else circuit_of(site.options.get(CONF_CIRCUITS) if site else [], own)
        errors: dict[str, str] = {}
        values_for_form = dict(self._options)
        if user_input is not None:
            values = normalize_input(keys, user_input)
            selected = [device for device in user_input.get(CONF_CIRCUIT) or [] if device]
            if self._car_only:
                self._options.update(values)
                return await self._async_next()
            if selected and not own:
                errors[CONF_CIRCUIT] = "circuit_no_charger_device"
            elif selected and not own & set(selected):
                errors[CONF_CIRCUIT] = "circuit_own_charger_missing"
            if not errors:
                self._options.update(values)
                self._circuit = selected
                return await self._async_next()
            values_for_form.update(values)
            current = selected
        schema = build_schema(keys, values_for_form)
        if not self._car_only:
            schema = schema.extend({vol.Optional(CONF_CIRCUIT, description={"suggested_value": current}): self._circuit_selector()})
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="load_balancing",
            data_schema=schema,
            errors=errors,
            description_placeholders={**self._placeholders(), "circuit": self._circuit_text(current, own)},
        )

    def _own_charger_devices(self) -> set[str]:
        return charger_devices(self.hass, [self._options.get(key) for key in CIRCUIT_ENTITY_KEYS])  # type: ignore[attr-defined]

    def _circuit_selector(self) -> selector.DeviceSelector:
        """Devices of the integrations the car's charger entities come from (all without)."""
        ent_reg = er.async_get(self.hass)  # type: ignore[attr-defined]
        integrations = []
        for key in CIRCUIT_ENTITY_KEYS:
            entity_id = self._options.get(key)
            entry = ent_reg.async_get(entity_id) if entity_id else None
            if entry is not None and entry.device_id and entry.platform not in integrations:
                integrations.append(entry.platform)
        config: dict[str, Any] = {"multiple": True}
        if integrations:
            config["filter"] = [{"integration": integration} for integration in integrations]
        return selector.DeviceSelector(selector.DeviceSelectorConfig(**config))

    def _circuit_text(self, devices: list[str], own: set[str]) -> str:
        """Each charger of the circuit and the cars using it (shown in the page description)."""
        if not devices:
            return "–"
        users: dict[str, list[str]] = {device: [] for device in devices}
        this_entry = self._this_entry_id()
        for device in own:
            if device in users:
                users[device].append(object_prefix(self._placeholders().get("prefix")))
        for entry in self.hass.config_entries.async_entries(DOMAIN):  # type: ignore[attr-defined]
            if not is_car_entry(entry) or entry.entry_id == this_entry:
                continue
            for device in charger_devices(self.hass, [entry.options.get(key) for key in CIRCUIT_ENTITY_KEYS]):  # type: ignore[attr-defined]
                if device in users:
                    users[device].append(object_prefix(entry.data.get(CONF_ENTITY_PREFIX)))
        dev_reg = dr.async_get(self.hass)  # type: ignore[attr-defined]
        lines = []
        for device, prefixes in users.items():
            info = dev_reg.async_get(device)
            name = (info.name_by_user or info.name) if info is not None else device
            lines.append(f"- {name}: {', '.join(prefixes) or '–'}")
        return "\n".join(lines)

    def _save_circuit(self) -> None:
        """The circuit is kept once in the site entry, so a change from one car applies to all of it."""
        site = self._site_entry()
        if self._circuit is None or site is None:
            return
        old = site.options.get(CONF_CIRCUITS) or []
        circuits = update_circuits(old, self._own_charger_devices(), self._circuit)
        if circuits != old:
            self.hass.config_entries.async_update_entry(site, options={**site.options, CONF_CIRCUITS: circuits})  # type: ignore[attr-defined]
