"""The state of the AI control tools (llm_control.py), in memory only: the codes of the previews, the times of the applied changes
(the rate limit) and the log of the last changes that the read-only status tool shows.

This module must not import Home Assistant's llm helpers: llm_tools.py (the read-only API) imports the change log from here, and
the write path stays out of it. Nothing here is written to disk: a restart forgets the codes and the rate, as it should.
"""
from __future__ import annotations

import asyncio
import collections
import datetime
import secrets
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN

CODE_SECONDS = 300  # a preview's code is valid this long (UTC)
MAX_APPLIED_PER_HOUR = 10  # applied changes per car entry and hour (UTC)
CHANGE_LOG_LENGTH = 20  # the last changes shown by the status tool
STATE_KEY = "llm_control_state"


@dataclass
class _Entry:
    """Per car entry: the applied change times, the change log and the lock of the applies."""

    applied: list[datetime.datetime] = field(default_factory=list)
    changes: collections.deque = field(default_factory=lambda: collections.deque(maxlen=CHANGE_LOG_LENGTH))
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ControlState:
    """The codes, the rate limit and the change log of all car entries."""

    def __init__(self) -> None:
        self.codes: dict[str, dict[str, Any]] = {}
        self._entries: dict[str, _Entry] = {}

    def entry(self, entry_id: str) -> _Entry:
        return self._entries.setdefault(entry_id, _Entry())

    def purge(self, now: datetime.datetime) -> None:
        """Forget the codes whose time is over."""
        for code in [code for code, record in self.codes.items() if now > record["expires"]]:
            del self.codes[code]

    def issue(self, record: dict[str, Any], now: datetime.datetime) -> str:
        """A new single-use code for one preview, bound to the record (values, target, agent, user) and valid CODE_SECONDS."""
        self.purge(now)
        code = secrets.token_urlsafe(6)
        while code in self.codes:
            code = secrets.token_urlsafe(6)
        self.codes[code] = {**record, "expires": now + datetime.timedelta(seconds=CODE_SECONDS)}
        return code

    def take(self, code: str) -> dict[str, Any] | None:
        """The record of a code, which is used up whatever happens next (a code is single-use, also when refused)."""
        return self.codes.pop(code, None)

    def rate_allowed(self, entry_id: str, now: datetime.datetime) -> bool:
        applied = self.entry(entry_id).applied
        applied[:] = [when for when in applied if now - when < datetime.timedelta(hours=1)]
        return len(applied) < MAX_APPLIED_PER_HOUR

    def note_applied(self, entry_id: str, now: datetime.datetime, change: dict[str, Any]) -> None:
        """One applied change: counted for the rate limit and written to the log in local time (no person's name, no entity id)."""
        entry = self.entry(entry_id)
        entry.applied.append(now)
        local = now.astimezone(dt_util.get_default_time_zone())
        entry.changes.append({"time": local.isoformat(timespec="minutes"), **change})

    def recent_changes(self, entry_id: str) -> list[dict[str, Any]]:
        return list(self.entry(entry_id).changes) if entry_id in self._entries else []

    def forget_entry(self, entry_id: str) -> None:
        """A car entry was removed: its log, its rate and its codes go with it."""
        self._entries.pop(entry_id, None)
        for code in [code for code, record in self.codes.items() if record.get("binding", {}).get("entry_id") == entry_id]:
            del self.codes[code]


def get_state(hass: HomeAssistant) -> ControlState:
    """The one state of Home Assistant (created on first use)."""
    store = hass.data.setdefault(DOMAIN, {})
    return store.setdefault(STATE_KEY, ControlState())


def recent_changes(hass: HomeAssistant, entry_id: str) -> list[dict[str, Any]]:
    """The last changes made for a car by the AI control tools (for the read-only status tool)."""
    store = hass.data.get(DOMAIN, {})
    state = store.get(STATE_KEY)
    return state.recent_changes(entry_id) if isinstance(state, ControlState) else []
