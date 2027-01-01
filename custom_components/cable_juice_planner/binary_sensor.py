"""Cable Juice Planner binary sensors: whether something needs attention, and whether a public charging session waits for its cost."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import MATCH_ALL, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity

from .const import DOMAIN, PROBLEM_KEY, SIGNAL_SITE_UPDATE, SITE_ISLANDED_KEY
from .coordinator import CJPCoordinator
from .entity import CJPUpdatingEntity, requirement_met
from .sensor import site_device_info
from .site import CJPSite

# the entities read the coordinator's data and change only the integration's own settings
PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    if isinstance(entry.runtime_data, CJPSite):  # the grid connection (site entry): island operation
        async_add_entities([CJPSiteIslanded(entry.runtime_data)])
        return
    coordinator: CJPCoordinator = entry.runtime_data
    async_add_entities([CJPProblem(coordinator, "binary_sensor", PROBLEM_KEY)])
    key = "public_charging_session_done"
    if requirement_met(coordinator, "public_charging"):
        async_add_entities([CJPPublicChargingSessionDone(coordinator, "binary_sensor", key)])
        return
    # no car location: no public charging, no unavailable entity left behind
    ent_reg = er.async_get(hass)
    if entity_id := ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{entry.entry_id}_{key}"):
        ent_reg.async_remove(entity_id)


class CJPSiteIslanded(BinarySensorEntity):
    """On while the grid is gone and an island limit is set (site.islanded()): the cars' live limit is the island limit then.
    Off otherwise, also without a grid-available sensor: there is no island operation then."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = SITE_ISLANDED_KEY

    def __init__(self, site: CJPSite) -> None:
        self.site = site
        self._attr_unique_id = f"{site.entry.entry_id}_{SITE_ISLANDED_KEY}"
        self.entity_id = f"binary_sensor.cjp_{SITE_ISLANDED_KEY}"
        self._attr_device_info = site_device_info(site)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """A new entity_id from the registry is applied in place (Home Assistant 2026.11+), not by removing and
        adding the entity again: nothing set up in async_added_to_hass is keyed on self.entity_id."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SITE_UPDATE, self._update))

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        return self.site.islanded()

    @property
    def extra_state_attributes(self) -> dict[str, float | bool]:
        return {"island_limit": self.site.offgrid_limit, "island_binds": self.site.island_binds()}


class CJPProblem(CJPUpdatingEntity, BinarySensorEntity, RestoreEntity):
    """On while something needs the user's attention (coordinator/problems.py). Unknown until every check has run once."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # the list changes with every problem: only the state belongs in the recorder
    _unrecorded_attributes = frozenset({MATCH_ALL})

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Applied in place (Home Assistant 2026.11+): adding it again would restore the problems of the last restart."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        # before the base listens, so the first state written has the problems from before the restart
        if (last := await self.async_get_last_extra_data()) is not None:
            self.coordinator.restore_problems(last.as_dict())
        await super().async_added_to_hass()

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """The problems with their start, so a restart gives neither a new alarm nor a new "since"."""
        return RestoredExtraData(self.coordinator.problems_kept())

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.problems.state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {**self.coordinator.problem_attributes, **self.help_attributes()}


class CJPPublicChargingSessionDone(CJPUpdatingEntity, BinarySensorEntity):
    """On when a public charging session ended and its cost must be entered."""

    _unrecorded_attributes = frozenset({MATCH_ALL})

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.data.get(self._key)
        return None if value is None else value == "on"
