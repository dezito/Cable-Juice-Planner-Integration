"""The options flow."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector

from ..charger_unit import async_assign_charger, async_set_charger, shared_values, car_label, cars_of, charger_entries, charger_key
from ..management.backup import BACKUP_DIR, async_export, async_import, backup_dir, list_backups
from ..const import CHARGER_LIMIT_KEYS, CHARGER_SHARED_KEYS, SITE_ONLY_SHARED_KEYS, CONF_CHARGER_ENTITIES, CONF_CHARGER_LIMITS, CONF_CIRCUITS, CONF_ENTITY_PREFIX, FLOW_STEPS, SITE_DEFAULTS, OPTIONS_MENU, default_options, object_prefix, normalize_language, upgrade_options
from ..prices import providers_from_options
from .schema import BACKUP_EXPORT, SELECTORS, build_schema, normalize_input, site_options, site_schema
from .pages import CJPFlowPages


class CJPOptionsFlow(CJPFlowPages, OptionsFlow):
    """Change the Cable Juice Planner configuration (the entry is reloaded when saved)."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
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
        self._providers = providers_from_options(self._options)
        self._set_baseline()
        self._detections = {}
        chargers = ["choose_charger"] if self._selectable_chargers() else []
        return self.async_show_menu(step_id="init", menu_options=[*(f"menu_{group}" for group in OPTIONS_MENU), *chargers, "backup"])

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

    async def _async_menu(self, group: str) -> ConfigFlowResult:
        self._queue = list(OPTIONS_MENU[group])
        return await self._async_next()

    async def async_step_menu_general(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("general")

    async def async_step_menu_charger(self, user_input=None) -> ConfigFlowResult:
        return await self._async_menu("charger")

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

    async def _async_finish(self) -> ConfigFlowResult:
        self._save_circuit()
        self._apply_price_scale()
        if self._chosen_charger:
            # also for a car that has no charger any more, which its sensors alone would not link again
            async_assign_charger(self.hass, self.config_entry, self._chosen_charger)
        return self.async_create_entry(data=upgrade_options(self._options))


class CJPChargerOptionsFlow(CJPFlowPages, OptionsFlow):
    """Change a charger's sensors. The charger owns them: they are kept in its entry data (never in its options, which
    other code reads as a car's) and copied into the options of the cars it is the default charger of."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
        self._queue: list[str] = []
        self._providers: list[str] = []
        self._baseline = ("", "", "")
        self._detections = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_charger_unit()

    async def async_step_charger_unit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        keys = FLOW_STEPS["charger"]
        values = dict(self.config_entry.data.get(CONF_CHARGER_ENTITIES) or {})
        limits = dict(self.config_entry.data.get(CONF_CHARGER_LIMITS) or {})
        errors: dict[str, str] = {}
        # the cars' settings of this charger: shown where they all agree (a list also where they don't, left empty)
        common = shared_values(self.hass, self.config_entry.entry_id)
        has_cars = bool(cars_of(self.hass, self.config_entry.entry_id))
        shown = [
            key for key in CHARGER_SHARED_KEYS
            if has_cars and (key in common or key == "site_phase_order") and (key not in SITE_ONLY_SHARED_KEYS or self._site_exists())
        ]
        if user_input is not None:
            values = normalize_input(keys, user_input)
            # only what the user changed reaches the cars
            shared = {key: user_input[key] for key in shown if user_input.get(key) is not None and user_input[key] != common.get(key)}
            # an empty field is no limit, never a default
            limits = {key: float(user_input[field]) for key, field in CHARGER_LIMIT_KEYS.items() if user_input.get(field) is not None}
            key = charger_key(values)
            if any(
                entry.entry_id != self.config_entry.entry_id and charger_key(entry.data.get(CONF_CHARGER_ENTITIES) or {}) == key
                for entry in charger_entries(self.hass)
            ):
                errors["base"] = "charger_exists"
            else:
                async_set_charger(self.hass, self.config_entry, values, limits, shared)
                return self.async_create_entry(data={})
        cars = ", ".join(car_label(car) for car in cars_of(self.hass, self.config_entry.entry_id))
        schema = build_schema(keys, values).extend(
            {
                vol.Optional(field, description={"suggested_value": limits.get(key)}): SELECTORS[key]
                for key, field in CHARGER_LIMIT_KEYS.items()
            }
        )
        schema = schema.extend(
            {
                (vol.Optional(key, description={"suggested_value": common.get(key)}) if key == "site_phase_order" else vol.Optional(key, default=bool(common[key]))):
                SELECTORS[key]
                for key in shown
            }
        )
        return self.async_show_form(step_id="charger_unit", data_schema=schema, errors=errors, description_placeholders={"cars": cars or "–"})


class CJPSiteOptionsFlow(OptionsFlow):
    """Change the shared grid connection."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_site()

    async def async_step_site(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            # the circuits are chosen on the cars' pages, keep them
            circuits = self.config_entry.options.get(CONF_CIRCUITS)
            return self.async_create_entry(data={**site_options(user_input), **({CONF_CIRCUITS: circuits} if circuits else {})})
        return self.async_show_form(step_id="site", data_schema=site_schema({**SITE_DEFAULTS, **self.config_entry.options}))
