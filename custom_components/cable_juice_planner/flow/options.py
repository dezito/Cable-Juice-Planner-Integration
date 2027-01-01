"""The options flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult, OptionsFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector

from ..charger_unit import async_set_car_chargers, current_charger_id, async_set_charger, shared_values, car_label, cars_of, charger_entries, charger_key
from ..management.backup import BACKUP_DIR, async_export, async_import, backup_dir, list_backups
from ..management.company_car import async_export_company_car, last_month, months_to_choose, notify_company_car
from ..management.history_transfer import HISTORY_DIR, async_export_history, async_import_history, history_dir, list_history_files, notify_export, HISTORY_DOCS_URL
from ..const import CHARGER_BALANCING_SHARED_KEYS, CHARGER_LIMIT_KEYS, CHARGER_SHARED_KEYS, CHARGER_SPEC_SHARED_KEYS, CIRCUIT_ENTITY_KEYS, CONF_CHARGER_ENTITIES, CONF_CHARGER_LIMITS, CONF_CIRCUIT, CONF_CIRCUITS, DOMAIN, SWITCH_KEEP, SWITCH_OFF, SWITCH_ON, CONF_ENTITY_PREFIX, FLOW_STEPS, SITE_DEFAULTS, OPTIONS_MENU, default_options, build_config, is_company_car, object_prefix, normalize_language, upgrade_options
from ..prices import providers_from_options
from ..site import circuit_of
from ..utils.battmind import battmind_site
from .grid_meter import PHASE_SENSOR_KEYS, async_suggest_phase_sensors
from .schema import BACKUP_EXPORT, BOOLEAN, SELECTORS, _selector, build_schema, normalize_input, site_options, site_schema
from .pages import CJPFlowPages


class CJPOptionsFlow(CJPFlowPages, OptionsFlow):
    """Change the Cable Juice Planner configuration (the entry is reloaded when saved)."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
        self._started_with: dict[str, Any] = {}
        self._queue: list[str] = []
        self._providers: list[str] = []
        self._baseline = ("", "", "")
        self._detections = {}

    def _placeholders(self) -> dict[str, str]:
        return {"prefix": self.config_entry.data.get(CONF_ENTITY_PREFIX, "")}

    def _this_entry_id(self) -> str | None:
        return self.config_entry.entry_id

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._options = {**default_options(), **self.config_entry.options}
        self._options["language"] = normalize_language(self._options.get("language"))
        self._started_with = dict(self._options)
        self._providers = providers_from_options(self._options)
        self._set_baseline()
        self._detections = {}
        self._car_only = False
        self._took_charger_values = False
        self._charger_links = None
        self._charger_at_start = current_charger_id(self.config_entry)
        return self.async_show_menu(step_id="init", menu_options=[*(f"menu_{group}" for group in OPTIONS_MENU), "backup", "history", *(["company_car"] if is_company_car(build_config(self._options)) else [])])

    async def async_step_backup(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Export the data now, or replace it with a backup (the entry is reloaded)."""
        if user_input is not None:
            choice = user_input.get("backup", BACKUP_EXPORT)
            if choice == BACKUP_EXPORT:
                name = await async_export(self.hass, self.config_entry)
                return self.async_abort(reason="backup_exported", description_placeholders={"file": f"{BACKUP_DIR}/{name}"})
            try:
                await async_import(self.hass, self.config_entry, choice, bool(user_input.get("restore_configuration")))
            except HomeAssistantError as err:
                return self.async_abort(reason="backup_failed", description_placeholders={"error": str(err)})
            return self.async_abort(reason="backup_imported", description_placeholders={"file": f"{BACKUP_DIR}/{choice}"})

        backups = await self.hass.async_add_executor_job(list_backups, backup_dir(self.hass))
        options = [selector.SelectOptionDict(value=name, label=label) for name, label in backups.items()]
        schema = vol.Schema(
            {
                vol.Required("backup", default=BACKUP_EXPORT): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[selector.SelectOptionDict(value=BACKUP_EXPORT, label=BACKUP_EXPORT), *options],
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="backup_action",
                    )
                ),
                vol.Required("restore_configuration", default=False): selector.BooleanSelector(),
            }
        )
        prefix = object_prefix(self.config_entry.data.get(CONF_ENTITY_PREFIX))
        return self.async_show_form(step_id="backup", data_schema=schema, description_placeholders={"prefix": prefix, "folder": BACKUP_DIR})

    async def async_step_history(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The charging history as CSV: export it now, or check a file before it is imported."""
        if user_input is not None:
            choice = user_input.get("history", BACKUP_EXPORT)
            try:
                coordinator = self._loaded_coordinator()
                if choice == BACKUP_EXPORT:
                    name, rows = await async_export_history(self.hass, coordinator)
                    notify_export(self.hass, coordinator, name, rows, link=True)  # (a person is in this dialog)
                    return self.async_abort(reason="history_exported", description_placeholders={"file": f"{HISTORY_DIR}/{name}", "rows": str(rows)})
                result = await async_import_history(self.hass, coordinator, choice)
            except HomeAssistantError as err:
                return self.async_abort(reason="history_failed", description_placeholders={"error": str(err)})
            if not result["can_be_added"]:
                return self.async_abort(reason="history_result", description_placeholders={"result": result["text"]})
            self._history_file, self._history_hash, self._history_check = choice, result["file_hash"], result["text"]
            return await self.async_step_history_confirm()

        files = await self.hass.async_add_executor_job(list_history_files, history_dir(self.hass))
        schema = vol.Schema(
            {
                vol.Required("history", default=BACKUP_EXPORT): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[BACKUP_EXPORT, *files], mode=selector.SelectSelectorMode.LIST, translation_key="backup_action",
                    )
                ),
            }
        )
        return self.async_show_form(step_id="history", data_schema=schema, description_placeholders={"folder": HISTORY_DIR, "docs": HISTORY_DOCS_URL})

    async def async_step_history_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """What the import will do. Nothing is changed before this is submitted, and only the file that was checked and shown is
        imported: when it was changed meanwhile it is checked, and asked about, again."""
        if user_input is None:
            return self.async_show_form(step_id="history_confirm", data_schema=vol.Schema({}), description_placeholders={"result": self._history_check})
        try:
            coordinator = self._loaded_coordinator()
            try:
                result = await async_import_history(self.hass, coordinator, self._history_file, dry_run=False, file_hash=self._history_hash)
            except HomeAssistantError as err:
                if err.translation_key != "history_file_changed":
                    raise
                result = await async_import_history(self.hass, coordinator, self._history_file)
                result["text"] = f"{coordinator.t('ui.history_csv.changed')}\n\n{result['text']}"
                if result["can_be_added"]:
                    self._history_hash, self._history_check = result["file_hash"], result["text"]
                    return await self.async_step_history_confirm()
        except HomeAssistantError as err:
            return self.async_abort(reason="history_failed", description_placeholders={"error": str(err)})
        return self.async_abort(reason="history_result", description_placeholders={"result": result["text"]})

    async def async_step_company_car(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The company car report of a month; a month that is over can be given the rate it was reimbursed with."""
        if user_input is not None:
            try:
                coordinator = self._loaded_coordinator()
                result = await async_export_company_car(self.hass, coordinator, user_input["month"], user_input.get("rate"))
            except HomeAssistantError as err:
                return self.async_abort(reason="history_failed", description_placeholders={"error": str(err)})
            notify_company_car(self.hass, coordinator, result, link=True)  # (a person is in this dialog)
            return self.async_abort(reason="history_exported", description_placeholders={"file": result["file"], "rows": str(result["rows"])})
        schema = vol.Schema(
            {
                vol.Required("month", default=last_month()): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=months_to_choose(), mode=selector.SelectSelectorMode.DROPDOWN)
                ),
                vol.Optional("rate"): _selector("company_car_rate", self.hass.config.currency),
            }
        )
        return self.async_show_form(step_id="company_car", data_schema=schema, description_placeholders={"folder": HISTORY_DIR})

    def _loaded_coordinator(self):
        if self.config_entry.state is not ConfigEntryState.LOADED:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="history_not_ready", translation_placeholders={"title": self.config_entry.title}
            )
        return self.config_entry.runtime_data

    async def _async_menu(self, group: str) -> ConfigFlowResult:
        self._queue = list(OPTIONS_MENU[group])
        return await self._async_next()

    async def async_step_menu_general(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("general")

    async def async_step_menu_charger(self, user_input=None) -> ConfigFlowResult:
        """With chargers to choose from, the car picks one instead of its sensors."""
        self._queue = ["choose_charger", "charger_device", *OPTIONS_MENU["charger"]]
        return await self._async_next()

    async def async_step_menu_ev(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("ev")

    async def async_step_menu_home(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("home")

    async def async_step_menu_prices(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("prices")

    async def async_step_menu_solar(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("solar")

    async def async_step_menu_notifications(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("notifications")

    async def async_step_menu_advanced(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("advanced")

    def _keep_the_live_charger(self) -> None:
        """The car was moved to another charger while the dialog was open: what it holds of the former one is not saved."""
        live = current_charger_id(self.config_entry)
        if live == self._charger_at_start:
            return
        keys = (*CIRCUIT_ENTITY_KEYS, *CHARGER_SHARED_KEYS, *CHARGER_LIMIT_KEYS.values())
        options = {key: value for key, value in self._options.items() if key not in keys}
        self._options = {**options, **{key: value for key, value in self.config_entry.options.items() if key in keys}}
        if self._charger_links:
            default, others, _ = self._charger_links
            self._charger_links = (default, others, live)

    def _keep_the_live_values(self) -> None:
        """The charger's values the user did not change are not saved from the copy the dialog started with.

        The copy is older than what the entry has when the dialog is saved: the car may have been moved to another charger
        or had its charger's settings written in the meantime. Saving the copy would put the former charger's sensors back
        on a car whose links say it is on another, and the set-up after it would link the car to that charger instead.

        Not when another charger was chosen on the page: its values are then the ones to save. A limit the entry no longer
        has (the charger's pages removed it) is not saved from the copy either.
        """
        if self._took_charger_values:
            return
        live = self.config_entry.options
        limits = CHARGER_LIMIT_KEYS.values()
        for key in (*CIRCUIT_ENTITY_KEYS, *CHARGER_SHARED_KEYS, *limits):
            if self._options.get(key) != self._started_with.get(key):
                continue  # the user's own
            if key in live:
                self._options[key] = live[key]
            elif key in limits:
                self._options.pop(key, None)

    async def _async_finish(self) -> ConfigFlowResult:
        self._keep_the_live_charger()
        self._keep_the_live_values()
        self._save_circuit()
        self._apply_price_scale()
        if self._charger_links:
            # also for a car that has no charger any more, which its sensors alone would not link again
            async_set_car_chargers(self.hass, self.config_entry, *self._charger_links, after_the_flow=True)
        return self.async_create_entry(data=upgrade_options(self._options))


class CJPChargerOptionsFlow(CJPFlowPages, OptionsFlow):
    """A charger's own pages: sensors, specifications and load balancing.

    The charger keeps its sensors and limits in its entry data (never in its options, which other code reads as a
    car's) and they are copied to the cars it is the default charger of. The other settings live in those cars'
    options: a page shows what they agree on and changes only what the user changes, for all of them.
    """

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
        self._queue: list[str] = []
        self._providers: list[str] = []
        self._baseline = ("", "", "")
        self._detections = {}

    def _this_entry_id(self) -> str | None:
        return self.config_entry.entry_id

    def _entities(self) -> dict[str, str]:
        return dict(self.config_entry.data.get(CONF_CHARGER_ENTITIES) or {})

    def _limits(self) -> dict[str, float]:
        return dict(self.config_entry.data.get(CONF_CHARGER_LIMITS) or {})

    def _cars(self) -> str:
        return ", ".join(car_label(car) for car in cars_of(self.hass, self.config_entry.entry_id)) or "–"

    def _finish(self, entities: dict[str, str], limits: dict[str, float], shared: dict[str, Any]) -> ConfigFlowResult:
        async_set_charger(self.hass, self.config_entry, entities, limits, shared)
        return self.async_create_entry(data={})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_init_charger()

    async def async_step_init_charger(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The menu, with a step id of its own for its own texts (init is the car's menu)."""
        pages = ["charger_unit", "charger_unit_specs"]
        if self._charger_devices():
            pages.insert(1, "charger_unit_device")
        if self._site_exists():
            pages.append("charger_unit_load_balancing")
        return self.async_show_menu(step_id="init_charger", menu_options=pages)

    def _charger_values(self) -> dict[str, Any]:
        return self._entities()

    async def async_step_charger_unit_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Fill the charger's sensors in from its device."""
        self._charger_page = "charger_unit"
        return await self.async_step_charger_device()

    async def async_step_charger_unit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        keys = FLOW_STEPS["charger"]
        values = self._entities()
        errors: dict[str, str] = {}
        if user_input is not None:
            values = normalize_input(keys, user_input)
            key = charger_key(values)
            if any(
                entry.entry_id != self.config_entry.entry_id and charger_key(entry.data.get(CONF_CHARGER_ENTITIES) or {}) == key
                for entry in charger_entries(self.hass)
            ):
                errors["base"] = "charger_exists"
            else:
                return self._finish(values, self._limits(), {})
        return self.async_show_form(
            step_id="charger_unit", data_schema=build_schema(keys, values), errors=errors, description_placeholders={"cars": self._cars()}
        )

    def _shared_fields(self, keys) -> tuple[dict, dict[str, Any]]:
        """Fields for settings the cars keep: what they agree on is shown, else empty (a switch: "as each car has it")."""
        common = shared_values(self.hass, self.config_entry.entry_id)
        fields: dict = {}
        shown: dict[str, Any] = {}
        if not cars_of(self.hass, self.config_entry.entry_id):
            return fields, shown
        for key in keys:
            if SELECTORS[key] is BOOLEAN:
                if key in common:
                    shown[key] = bool(common[key])
                    fields[vol.Optional(key, default=shown[key])] = BOOLEAN
                else:
                    shown[key] = SWITCH_KEEP
                    fields[vol.Optional(key, default=SWITCH_KEEP)] = selector.SelectSelector(
                        selector.SelectSelectorConfig(options=[SWITCH_KEEP, SWITCH_ON, SWITCH_OFF], translation_key="charger_switch")
                    )
            else:
                shown[key] = common.get(key)
                fields[vol.Optional(key, description={"suggested_value": common.get(key)})] = SELECTORS[key]
        return fields, shown

    def _changed(self, shown: dict[str, Any], user_input: dict[str, Any]) -> dict[str, Any]:
        """Only what the user changed from what was shown, as option values."""
        changed = {}
        for key, before in shown.items():
            value = user_input.get(key)
            if value is None or value in (before, SWITCH_KEEP):
                continue
            if SELECTORS[key] is BOOLEAN:
                value = value is True or value == SWITCH_ON
            changed.update(normalize_input([key], {key: value}))
        return changed

    async def async_step_charger_unit_specs(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        fields, shown = self._shared_fields(CHARGER_SPEC_SHARED_KEYS)
        if user_input is not None:
            # an empty limit field is no limit, never a default
            limits = {key: float(user_input[field]) for key, field in CHARGER_LIMIT_KEYS.items() if user_input.get(field) is not None}
            return self._finish(self._entities(), limits, self._changed(shown, user_input))
        limits = self._limits()
        fields.update(
            {vol.Optional(field, description={"suggested_value": limits.get(key)}): SELECTORS[key] for key, field in CHARGER_LIMIT_KEYS.items()}
        )
        return self.async_show_form(step_id="charger_unit_specs", data_schema=vol.Schema(fields), description_placeholders={"cars": self._cars()})

    async def async_step_charger_unit_load_balancing(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Phase order, the phase meter and the chargers sharing this charger's circuit."""
        self._options = self._entities()
        own = self._own_charger_devices()
        site = self._site_entry()
        current = circuit_of(site.options.get(CONF_CIRCUITS) if site else [], own)
        fields, shown = self._shared_fields(CHARGER_BALANCING_SHARED_KEYS)
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = [device for device in user_input.get(CONF_CIRCUIT) or [] if device]
            if selected and not own:
                errors[CONF_CIRCUIT] = "circuit_no_charger_device"
            elif selected and not own & set(selected):
                errors[CONF_CIRCUIT] = "circuit_own_charger_missing"
            else:
                self._circuit = selected
                self._save_circuit()
                return self._finish(self._entities(), self._limits(), self._changed(shown, user_input))
            current = selected
        fields[vol.Optional(CONF_CIRCUIT, description={"suggested_value": current})] = self._circuit_selector()
        return self.async_show_form(
            step_id="charger_unit_load_balancing",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={"cars": self._cars(), "circuit": self._circuit_text(current, set())},
        )

class CJPSiteOptionsFlow(OptionsFlow):
    """Change the shared grid connection."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if battmind_site(self.hass) is not None:
            return await self.async_step_site_battmind()
        return await self.async_step_site()

    def _save(self, options: dict[str, Any]) -> ConfigFlowResult:
        # the circuits are chosen on the cars' pages, keep them
        circuits = self.config_entry.options.get(CONF_CIRCUITS)
        return self.async_create_entry(data={**options, **({CONF_CIRCUITS: circuits} if circuits else {})})

    async def async_step_site(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._save(site_options(user_input))
        values = {**SITE_DEFAULTS, **self.config_entry.options}
        # Saved phase sensors are never mixed with a suggestion. None saved can be the user's choice (cleared), so the page only
        # names the sensors found, and the fields stay empty until the user picks them
        suggestion = None if any(values[key] for key in PHASE_SENSOR_KEYS) else await async_suggest_phase_sensors(self.hass)
        if suggestion is not None:
            return self.async_show_form(
                step_id="site_suggested", data_schema=site_schema(values), description_placeholders=suggestion.placeholders
            )
        return self.async_show_form(step_id="site", data_schema=site_schema(values))

    async def async_step_site_suggested(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The site's page that also names the phase sensors found (flow/grid_meter.py)."""
        return await self.async_step_site(user_input)

    async def async_step_site_battmind(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """BattMind protects the main fuse: its fuses, margin, voltage and phase sensors are used, the page has the rest
        (the site's own keep their values)."""
        if user_input is not None:
            return self._save(site_options(user_input, {**SITE_DEFAULTS, **self.config_entry.options}))
        values = {**SITE_DEFAULTS, **self.config_entry.options}
        return self.async_show_form(step_id="site_battmind", data_schema=site_schema(values, battmind=True))
