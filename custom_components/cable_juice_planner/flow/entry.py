"""The config flow (first setup, restore of a backup, import of legacy data)."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from ..management.backup import BACKUP_DIR, async_load_backup, backup_dir, backup_options, list_backups
from ..charger_unit import charger_entries, charger_key, new_charger_data, with_charger_limits
from ..const import AI_SETUP_URL, CIRCUIT_ENTITY_KEYS, FLOW_STEPS, CONF_CHARGER_ENTITIES, CONF_CHARGER_UNIT, CONF_ENTITY_PREFIX, CONF_NEEDS_CHARGER, CONF_SITE, is_car_entry, is_charger_entry,SITE_DEFAULTS, SITE_TITLE, DEFAULT_ENTITY_PREFIX, DOMAIN, SENSOR_DEFS, dashboard_icon, default_options, CONF_CAR_NAME, instance_title, normalize_prefix, object_prefix, normalize_language
from ..management.storage import find_legacy_sources, load_legacy_config
from ..prices import providers_from_options
from ..utils.battmind import battmind_site
from .energy_prefs import async_energy_suggestions
from .grid_meter import async_suggest_phase_sensors
from .pages import CJPFlowPages
from .options import CJPChargerOptionsFlow, CJPOptionsFlow, CJPSiteOptionsFlow
from .schema import build_schema, CHARGER_PREFIX_RE, CONFIG_FLOW_STEPS,normalize_input, validate_step, IMPORT_NONE, PREFIX_RE, RESERVED_PREFIXES, SELECTORS, options_from_legacy, site_options, site_schema

# the Energy dashboard's suggestions (flow/energy_prefs.py) and the option each one fills
ENERGY_OPTION_KEYS = {
    "solar_power": "production_entity_id",
    "battery_power": "powerwall_watt_flow_entity_id",
    "battery_capacity": "powerwall_battery_size",
}


class CJPConfigFlow(CJPFlowPages, ConfigFlow, domain=DOMAIN):
    """Handle the Cable Juice Planner config flow."""

    VERSION = 2
    MINOR_VERSION = 9
    _new_entry = True

    def __init__(self) -> None:
        self._prefix = DEFAULT_ENTITY_PREFIX
        self._car_name = ""
        self._options: dict[str, Any] = default_options()
        self._initial_settings: dict[str, Any] = {}
        self._legacy_sources: dict[str, list[str]] = {}
        self._legacy_prefix: str | None = None
        self._backups: dict[str, str] = {}
        self._restore_backup: str | None = None
        self._queue: list[str] = []
        self._providers: list[str] = ["energidataservice"]
        self._baseline = ("", "", "")
        self._detections = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        if config_entry.data.get(CONF_SITE):
            return CJPSiteOptionsFlow()
        if is_charger_entry(config_entry):
            return CJPChargerOptionsFlow()
        return CJPOptionsFlow()

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """A charger entry, made by charger_unit.py (never started by the user)."""
        if not (import_data.get("data") or {}).get(CONF_CHARGER_UNIT):
            return self.async_abort(reason="unknown")
        return self.async_create_entry(title=import_data["title"], data=import_data["data"])

    def _placeholders(self) -> dict[str, str]:
        return {"prefix": self._prefix}

    def _foreign_entities(self, prefix: str) -> list[str]:
        """Entity ids this prefix would create that already belong to something else (e.g. PyScript)."""
        ent_reg = er.async_get(self.hass)
        found = []
        for key in SENSOR_DEFS:
            entity_id = f"sensor.{object_prefix(prefix)}_{key}"
            entry = ent_reg.async_get(entity_id)
            if (entry is not None and entry.platform != DOMAIN) or (entry is None and self.hass.states.get(entity_id)):
                found.append(entity_id)
        return found

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A car, another charger (once there is one: the first car makes it) or the shared grid connection (once)."""
        options = ["instance"]
        if charger_entries(self.hass):
            options.append("new_charger")
        if not self._site_exists():
            options.append("site")
        if options == ["instance"]:
            return await self.async_step_instance()
        return self.async_show_menu(step_id="user", menu_options=options)

    async def async_step_new_charger(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A charger of its own, from its sensors, which can be filled in from its device first. Cars then choose it."""
        if user_input is None and self._charger_page != "new_charger" and self._charger_devices():
            self._charger_page = "new_charger"
            return await self.async_step_charger_device()
        keys = FLOW_STEPS["charger"]
        values: dict[str, Any] = {}
        errors: dict[str, str] = {}
        if user_input is not None:
            values = normalize_input(keys, user_input)
            key = charger_key(values)
            if any(charger_key(entry.data.get(CONF_CHARGER_ENTITIES) or {}) == key for entry in charger_entries(self.hass)):
                errors["base"] = "charger_exists"
            else:
                data = new_charger_data(self.hass, {field: values.get(field) or "" for field in CIRCUIT_ENTITY_KEYS})
                return self.async_create_entry(title=data["title"], data=data["data"])
        return self.async_show_form(step_id="new_charger", data_schema=build_schema(keys, values), errors=errors)

    async def async_step_site(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._site_exists():
            return self.async_abort(reason="site_exists")
        if battmind_site(self.hass) is not None:
            return await self.async_step_site_battmind()
        if user_input is not None:
            return self.async_create_entry(title=SITE_TITLE, data={CONF_SITE: True}, options=site_options(user_input))
        if (suggestion := await async_suggest_phase_sensors(self.hass)) is not None:
            return self.async_show_form(
                step_id="site_suggested",
                data_schema=site_schema({**SITE_DEFAULTS, **suggestion.sensors}),
                description_placeholders=suggestion.placeholders,
            )
        return self.async_show_form(step_id="site", data_schema=site_schema(dict(SITE_DEFAULTS)))

    async def async_step_site_suggested(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The site's page with the phase sensors filled in from the meter at the grid connection (flow/grid_meter.py): only
        what the user sends is saved."""
        return await self.async_step_site(user_input)

    async def async_step_site_battmind(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """BattMind protects the main fuse: its fuses, margin, voltage and phase sensors are used, the page has the rest. The
        site's own are BattMind's of now (never defaults nobody saw): they are used when BattMind no longer protects it."""
        if self._site_exists():
            return self.async_abort(reason="site_exists")
        if user_input is not None:
            battmind = battmind_site(self.hass)
            if battmind is None:  # BattMind stopped protecting meanwhile: the full page
                return await self.async_step_site()
            return self.async_create_entry(title=SITE_TITLE, data={CONF_SITE: True}, options=site_options(user_input, battmind))
        return self.async_show_form(step_id="site_battmind", data_schema=site_schema(dict(SITE_DEFAULTS), battmind=True))

    async def async_step_instance(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            prefix = normalize_prefix(user_input.get(CONF_ENTITY_PREFIX))
            used = {normalize_prefix(entry.data.get(CONF_ENTITY_PREFIX)) for entry in self._async_current_entries() if is_car_entry(entry)}
            icon = normalize_input(["dashboard_icon"], user_input)
            if errors := validate_step("instance", icon):
                pass
            elif not PREFIX_RE.match(prefix) or prefix in RESERVED_PREFIXES or CHARGER_PREFIX_RE.match(prefix):
                errors[CONF_ENTITY_PREFIX] = "invalid_prefix"
            elif prefix in used:
                errors[CONF_ENTITY_PREFIX] = "prefix_in_use"
            elif self._foreign_entities(prefix):
                errors[CONF_ENTITY_PREFIX] = "prefix_entities_exist"
            else:
                self._prefix = prefix
                self._car_name = (user_input.get(CONF_CAR_NAME) or "").strip()
                self._options["language"] = user_input.get("language", self._options["language"])
                self._options["dashboard_icon"] = icon["dashboard_icon"]
                # pre-filled from the Energy dashboard where the field is still empty or at its default: a restored backup or
                # an import replaces the options below, so their values win. The form only shows the value, the user decides.
                # skip_used=False: the cars of one house share its solar and battery sensors, so every car gets the suggestion.
                defaults = default_options()
                suggestions = await async_energy_suggestions(self.hass, DOMAIN, ENERGY_OPTION_KEYS, skip_used=False)
                if "battery_power" not in suggestions:
                    # the size fields are hidden without the battery's power sensor: a value nobody sees is not filled in
                    suggestions.pop("battery_capacity", None)
                for key, value in suggestions.items():
                    option_key = ENERGY_OPTION_KEYS[key]
                    if not self._options.get(option_key) or self._options[option_key] == defaults.get(option_key):
                        self._options[option_key] = value
                self._queue = list(CONFIG_FLOW_STEPS)
                self._backups = await self.hass.async_add_executor_job(list_backups, backup_dir(self.hass))
                if self._backups:
                    return await self.async_step_restore_backup()
                return await self._async_legacy_or_next()

        schema = vol.Schema(
            {
                vol.Optional(CONF_CAR_NAME, description={"suggested_value": self._car_name or None}): selector.TextSelector(),
                vol.Optional(CONF_ENTITY_PREFIX, description={"suggested_value": self._prefix or None}): selector.TextSelector(),
                vol.Required("language", default=normalize_language(self.hass.config.language)): SELECTORS["language"],
                vol.Optional("dashboard_icon", description={"suggested_value": dashboard_icon(None)}): SELECTORS["dashboard_icon"],
            }
        )
        return self.async_show_form(step_id="instance", data_schema=schema, errors=errors, description_placeholders={"ai_setup_url": AI_SETUP_URL})

    async def _async_legacy_or_next(self) -> ConfigFlowResult:
        self._legacy_sources = await self.hass.async_add_executor_job(find_legacy_sources, self.hass.config.config_dir)
        if self._legacy_sources:
            return await self.async_step_import_legacy()
        return await self._async_next()

    async def async_step_restore_backup(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask which exported or deleted instance (if any) should be restored."""
        if user_input is not None:
            name = user_input.get("backup", IMPORT_NONE)
            if name not in self._backups:
                return await self._async_legacy_or_next()
            backup = await async_load_backup(self.hass, name)
            self._restore_backup = name
            self._car_name = self._car_name or (backup.get(CONF_CAR_NAME) or "").strip()
            language, icon = self._options["language"], self._options["dashboard_icon"]
            self._options = {**default_options(), **backup_options(backup), "language": language, "dashboard_icon": icon}
            self._providers = providers_from_options(self._options)
            self._set_baseline()
            return await self._async_next()

        options = [selector.SelectOptionDict(value=name, label=label) for name, label in self._backups.items()]
        schema = vol.Schema(
            {
                vol.Required("backup", default=next(iter(self._backups))): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[*options, selector.SelectOptionDict(value=IMPORT_NONE, label=IMPORT_NONE)],
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="restore_backup",
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="restore_backup", data_schema=schema, description_placeholders={"prefix": object_prefix(self._prefix), "folder": BACKUP_DIR}
        )

    async def async_step_import_legacy(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask which PyScript installation (if any) should be imported."""
        if user_input is not None:
            source = user_input.get("import_source", IMPORT_NONE)
            if source in self._legacy_sources:
                self._legacy_prefix = source
                language, icon = self._options["language"], self._options["dashboard_icon"]
                legacy = await self.hass.async_add_executor_job(load_legacy_config, self.hass.config.config_dir, source)
                if legacy:
                    self._options, self._initial_settings = options_from_legacy(legacy)
                    self._options["language"] = language
                    self._options["dashboard_icon"] = icon
                    self._providers = providers_from_options(self._options)
                    self._set_baseline()
            return await self._async_next()

        sources = list(self._legacy_sources)
        default = self._prefix if self._prefix in sources else sources[0]
        schema = vol.Schema(
            {
                vol.Required("import_source", default=default): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=[*sources, IMPORT_NONE], mode=selector.SelectSelectorMode.LIST, translation_key="import_source")
                )
            }
        )
        files = "\n".join(f"- **{source}**: {', '.join(names)}" for source, names in self._legacy_sources.items())
        return self.async_show_form(step_id="import_legacy", data_schema=schema, description_placeholders={"prefix": object_prefix(self._prefix), "files": files})

    async def _async_finish(self) -> ConfigFlowResult:
        title = instance_title(self._prefix, self._car_name)
        self._save_circuit()
        self._apply_price_scale()
        # the car has the limits of the charger its sensors belong to from its first setup (not an old copy of a backup)
        key = charger_key(self._options)
        charger = next((entry for entry in charger_entries(self.hass) if key and charger_key(entry.data.get(CONF_CHARGER_ENTITIES) or {}) == key), None)
        self._options = with_charger_limits(self._options, charger)
        return self.async_create_entry(
            title=title,
            data={
                CONF_ENTITY_PREFIX: self._prefix,
                CONF_CAR_NAME: self._car_name,
                "legacy_prefix": self._legacy_prefix,
                "initial_settings": self._initial_settings,
                "restore_backup": self._restore_backup,
                CONF_NEEDS_CHARGER: True,
            },
            options=self._options,
        )
