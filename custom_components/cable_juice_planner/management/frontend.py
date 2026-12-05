"""The dashboard cards that ship with the integration: served from the integration and loaded on every page.

The cards are not a Lovelace resource and never a separate HACS card: the integration serves the file and adds its URL
to the frontend's extra JavaScript, once for the whole Home Assistant instance (every car is one config entry).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Any

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from ..const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CARDS_FILE = Path(__file__).resolve().parent.parent / "frontend" / "cjp-cards.js"
CARDS_PATH = "/cable_juice_planner_frontend/cjp-cards.js"
_STATE_KEY = f"{DOMAIN}_cards"


def _state(hass: HomeAssistant) -> dict[str, Any]:
    """The shared state: the entries that want the cards, the loaded URL, whether the static path exists, a lock."""
    if _STATE_KEY not in hass.data:
        hass.data[_STATE_KEY] = {"entries": set(), "url": None, "static": False, "lock": asyncio.Lock()}
    return hass.data[_STATE_KEY]


def _content_hash(path: Path) -> str:
    """A short hash of the file: a new release gets a new URL and is not taken from the browser cache."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


async def async_load_cards(hass: HomeAssistant, entry_id: str) -> None:
    """Serve the cards and load them on every page. Each entry joins; the URL is added once."""
    state = _state(hass)
    state["entries"].add(entry_id)
    async with state["lock"]:
        if state["url"] is not None:
            return
        http = getattr(hass, "http", None)
        if http is None:
            return
        try:
            digest = await hass.async_add_executor_job(_content_hash, CARDS_FILE)
        except OSError:
            _LOGGER.warning("Could not read the dashboard cards at %s; the dashboard shows no cards until it is back", CARDS_FILE, exc_info=True)
            return
        if not state["static"]:
            # a static path cannot be removed again: it stays registered across reloads
            try:
                await http.async_register_static_paths([StaticPathConfig(CARDS_PATH, str(CARDS_FILE), True)])
            except Exception:  # the cards are optional: the entry must set up without them
                _LOGGER.warning("Could not serve the dashboard cards at %s; the dashboard shows no cards until the next start", CARDS_FILE, exc_info=True)
                return
            state["static"] = True
        state["url"] = f"{CARDS_PATH}?v={digest}"
        frontend.add_extra_js_url(hass, state["url"])


async def async_unload_cards(hass: HomeAssistant, entry_id: str) -> None:
    """Leave the cards; the URL goes when the last entry unloads."""
    state = hass.data.get(_STATE_KEY)
    if state is None:
        return
    state["entries"].discard(entry_id)
    async with state["lock"]:
        if state["entries"] or state["url"] is None:
            return
        frontend.remove_extra_js_url(hass, state["url"])
        state["url"] = None
