"""Read-only AI lookup tools for Home Assistant's conversation agents (the LLM API of homeassistant.helpers.llm).

The tools answer from what the integration has already calculated and published: the car's `lookup` (engine/planner/lookup.py,
one attribute made at the end of each planning job), the charger's published state and the economy figures (coordinator.data
and coordinator.attributes, written on the event loop). They never call a service, never change a setting or the charger, and
never start a calculation. Nothing is sent out by the integration; a conversation agent sends the answers to its own provider
when the user ticks this API for it.

The API is registered as the first step of a car's setup and stays registered over unload, reload and a failed setup; it is
removed when the last car entry is removed. While no car is loaded the tools answer with the reason "not_loaded".
"""
from .api import API_NAME, _REGISTERED_KEY, async_register_llm_api, async_unregister_llm_api_if_unused
from .data import _clean_reason, _failed, _freshness, _lookup_of, _select
from .tools import _costs, _kwh_per_charge, _plan, _result, _status

__all__ = [
    "API_NAME",
    "_REGISTERED_KEY",
    "async_register_llm_api",
    "async_unregister_llm_api_if_unused",
    "_clean_reason",
    "_costs",
    "_failed",
    "_freshness",
    "_kwh_per_charge",
    "_lookup_of",
    "_plan",
    "_result",
    "_select",
    "_status",
]
