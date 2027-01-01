"""Repair flows: replace an installed blueprint with the version bundled with Cable Juice Planner, set the grid voltage
that is still the old default to the new one, restore a car from before it was upgraded by Cable Juice Planner 2.0, and correct old
charges that were counted in Wh."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .management.blueprint_install import async_update_blueprint
from .management.downgrade import DOWNGRADE_ISSUE, async_restore_before_upgrade
from .management.voltage_issue import VOLTAGE_ISSUE, async_fix_voltage
from .management.wh_history import WH_HISTORY_ISSUE, async_preview, async_repair


class BlueprintUpdateFlow(ConfirmRepairFlow):
    def __init__(self, name: str) -> None:
        self._name = name

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        if user_input is not None:
            await async_update_blueprint(self.hass, self._name)
        return await super().async_step_confirm(user_input)


class VoltageFixFlow(ConfirmRepairFlow):
    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        if user_input is not None:
            async_fix_voltage(self.hass, self._entry_id)
        return await super().async_step_confirm(user_input)


class DowngradeRestoreFlow(ConfirmRepairFlow):
    def __init__(self, entry_id: str, name: str) -> None:
        self._entry_id = entry_id
        self._name = name

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        if user_input is not None:
            from .flow.entry import CJPConfigFlow  # noqa: PLC0415 - (the version this one knows)

            try:
                await async_restore_before_upgrade(self.hass, self._entry_id, self._name, CJPConfigFlow.MINOR_VERSION)
            except HomeAssistantError as err:
                return self.async_abort(reason="restore_failed", description_placeholders={"error": str(err)})
        return await super().async_step_confirm(user_input)


class WhHistoryRepairFlow(RepairsFlow):
    """Shows every charge that would be corrected, and corrects exactly those when they are confirmed."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id
        self._fingerprint = ""

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        return await self._async_show("confirm")

    async def async_step_confirm(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        if user_input is None:
            return await self._async_show("confirm")
        try:
            result = await async_repair(self.hass, self._entry_id, self._fingerprint)
        except HomeAssistantError as err:
            half = err.translation_key == "wh_repair_half_stored"  # (the files are not as they were: not "nothing was changed")
            return self.async_abort(reason="half_stored" if half else "repair_failed", description_placeholders={"error": str(err)})
        if result is None:
            return await self._async_show("changed")
        return self.async_create_entry(data={})

    async def async_step_changed(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """The charges are not the ones that were shown: nothing was changed, and the new list is confirmed."""
        return await self.async_step_confirm(user_input)

    async def _async_show(self, step_id: str) -> RepairsFlowResult:
        try:
            preview, text = await async_preview(self.hass, self._entry_id)
        except HomeAssistantError as err:
            return self.async_abort(reason="repair_failed", description_placeholders={"error": str(err)})
        if preview is None:
            return self.async_abort(reason="nothing_to_repair")
        self._fingerprint = preview["fingerprint"]
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        return self.async_show_form(
            step_id=step_id, data_schema=vol.Schema({}), description_placeholders={"name": entry.title if entry else "", "preview": text}
        )


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None) -> RepairsFlow:
    if data and data.get("kind") == VOLTAGE_ISSUE:
        return VoltageFixFlow(data["entry_id"])
    if data and data.get("kind") == DOWNGRADE_ISSUE:
        return DowngradeRestoreFlow(data["entry_id"], data["file"])
    if data and data.get("kind") == WH_HISTORY_ISSUE:
        return WhHistoryRepairFlow(data["entry_id"])
    return BlueprintUpdateFlow(data["file"])
