"""AI control tools (the second Home Assistant LLM API of Cable Juice Planner): a trip can be created or cleared from a conversation.

Two calls for every change. Without `confirmation` the tool changes nothing and returns a preview (what changes, from what to what,
what it replaces, the planning notes, how it is undone) and a single-use code valid for 5 minutes, bound to exactly these values,
this tool, this car and the conversation agent and user. The second call with the code applies exactly the previewed values, and
only when the trip is still what the preview showed. The change is stored at once by the coordinator (async_store_trip_fields), and
then the plan is calculated again (async_trip_flow: the trip job, then the same recalculation as after a settings change). The
answer comes after that (or after 10 seconds, when the plan is still being calculated: the change is then saved and the plan goes on),
and says what was read back from the settings.

Home Assistant cannot prove that a person said yes: the prompt asks for a yes in a new message, and the code only guarantees
that there was a preview. Nothing else is changed: not the charger, not the car, not another setting.

This module is the only write path of the integration's AI tools. The read-only API (llm_tools/) does not import it.
"""
from .api import async_register_control_api, async_unregister_control_api_if_unused
from .apply import _entry_name, _moment, _plan_state, _written_answer
from .preview import UNDER_WAY_TEXT, _state

__all__ = [
    "UNDER_WAY_TEXT",
    "async_register_control_api",
    "async_unregister_control_api_if_unused",
    "_entry_name",
    "_moment",
    "_plan_state",
    "_state",
    "_written_answer",
]
