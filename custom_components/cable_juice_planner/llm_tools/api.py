"""The read-only LLM API: its prompt, and its registration with Home Assistant."""
from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import llm

from ..const import DOMAIN, is_car_entry
from .tools import _tools

_LOGGER = logging.getLogger(__name__)

API_NAME = "Cable Juice Planner"
# the registration is kept in hass.data[DOMAIN] under this key (the unregister callback)
_REGISTERED_KEY = "llm_api_unregister"

API_PROMPT = (
    "You answer questions about Cable Juice Planner, which plans when an electric car is charged. "
    "Use only the Cable Juice Planner tools. These lookup tools change nothing. They only read what the integration has already calculated; "
    "say so if asked to. Another API, which may make changes, is separate and ticked separately; never use it for a question. Answer in the user's language. Times are local time; a time with "
    "repeated_hour true is in the hour the clocks go back, where the same wall time occurs twice. "
    "Never invent a number. When a value is null, or a tool says it is unavailable, not confirmed recently, not known to be "
    "current, not loaded or not calculated yet, say so and give the reason the tool gives. If plan.stale is not false, say that "
    "the plan may be out of date, and do not present the connection, the charging limit or the departures as current. Present "
    "an action as happening now only when action_now is given. "
    "Battery: battery.measured_percent is the car's own reading, as_of says when it was read; battery.plan_percent is the level "
    "the plan uses. plan_source simulated means CJP's estimate while the car charges, entered_or_counted means a level typed in "
    "or counted up from the charger's meter for a car without its integration. If measured_percent is null, say the level now "
    "is not available. "
    "Charging now: requested_watts is what CJP asks the charger for; charger_power.measured_watts is the charger's own reading. "
    "Departures: not_expected_ready means the plan found the car would not reach the needed level in time (missing_percent, "
    "or need_above_full_battery); no_shortfall_found means the plan found none, an estimate and never a guarantee; unknown means "
    "the tool cannot tell, say why. "
    "Periods: each has battery_added_percent (the percentage points the period adds, not the level) and expected_battery_percent "
    "(the expected level at its end). The plan assumes the car is connected; connected says whether it is. "
    "Prices of planned periods: price_source published is a published price, forecast is a price forecast, estimate is a "
    "stand-in taken from the price history, and null is unknown. Say which one a price is. Energy and cost of a planned period "
    "are estimates. Costs of recorded months are the recorded figures; the saving against daily charging is an estimate. Name "
    "the period a cost covers, and say why a cost is null. "
    "Name a currency only when the answer's currency field is set; otherwise do not name one. "
    "If the charger reason is this_car_not_on_charger or guest_car_on_charger, do not say what another car or a guest does. "
    "If the user has several cars, use the name parameter; if the name is unknown, the tool lists the valid names."
)


class CableJuicePlannerLLMAPI(llm.API):
    """The Cable Juice Planner LLM API: the tools above, for the conversation agents the user ticks."""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=_tools(),
        )


@callback
def async_register_llm_api(hass: HomeAssistant) -> None:
    """Register the API once for Home Assistant. Logged, never raised: a failure must not stop the car's setup."""
    store = hass.data.setdefault(DOMAIN, {})
    if store.get(_REGISTERED_KEY) is not None:
        return
    try:
        store[_REGISTERED_KEY] = llm.async_register_api(
            hass, CableJuicePlannerLLMAPI(hass=hass, id=DOMAIN, name=API_NAME)
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not register the Cable Juice Planner AI tools")


@callback
def async_unregister_llm_api_if_unused(hass: HomeAssistant, removed_entry_id: str) -> None:
    """Remove the API with the last car entry: called when a car entry is removed (the removed entry is not counted)."""
    if any(is_car_entry(entry) and entry.entry_id != removed_entry_id for entry in hass.config_entries.async_entries(DOMAIN)):
        return
    unregister = hass.data.get(DOMAIN, {}).pop(_REGISTERED_KEY, None)
    if unregister is None:
        return
    try:
        unregister()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not remove the Cable Juice Planner AI tools")
