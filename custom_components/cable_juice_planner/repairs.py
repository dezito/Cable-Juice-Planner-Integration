"""Repair flows: replace an installed blueprint with the version bundled with Cable Juice Planner, set the grid voltage
that is still the old default to the new one, and restore a car from before it was upgraded by Cable Juice Planner 2.0."""
from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .management.blueprint_install import async_update_blueprint
from .management.downgrade import DOWNGRADE_ISSUE, async_restore_before_upgrade
from .management.voltage_issue import VOLTAGE_ISSUE, async_fix_voltage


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


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None) -> RepairsFlow:
    if data and data.get("kind") == VOLTAGE_ISSUE:
        return VoltageFixFlow(data["entry_id"])
    if data and data.get("kind") == DOWNGRADE_ISSUE:
        return DowngradeRestoreFlow(data["entry_id"], data["file"])
    return BlueprintUpdateFlow(data["file"])
