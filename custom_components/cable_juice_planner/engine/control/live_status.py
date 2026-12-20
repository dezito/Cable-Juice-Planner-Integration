"""One live notification for the charging (``notify_live_status``): an iPhone Live Activity or an Android Live Update.

While the car is plugged in and not done, the notification shows the charging rule, the battery level and the target, and the
next departure of the plan (date and time as the user set it, the one the departure notices use; left out when the plan has none
or is off). It is sent once at the start and updated in place (the same tag) when the kind of rule changes, the target changes,
the departure changes or the level has moved 5 points; never for a change of power or of a number in the rule text. It is removed (``clear_notification``) when the
charging is done or the cable is unplugged, and when the option is turned off. "Done" is the charger saying completed, or the
level at the target (the max recommended level) with nothing charging and no plan day that charges above it (a trip may);
a level over the target while it still charges keeps it on, and the bar then ends at the level. After "done" no new one
starts before the next plug-in (``track_charger_plugged`` sees an unplug between two plans). A plug status that is not known changes nothing (a flapping status would use up the phone's start budget).

It is not sent through ``my_notify``: only to the Companion App services (``notify.mobile_app_*``, coordinator.py), never to
a service that would show "clear_notification" as text. The only state kept over a restart is whether one is on the phone, so a
restart (or turning the option off, which reloads) can still remove it.
"""
from __future__ import annotations

import datetime
import logging
import math
import re

from ...const import CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS

_LOGGER = logging.getLogger(__name__)

# the level moved this many points since the last one sent
LIVE_LEVEL_STEP = 5.0
# the plan looks this far ahead for the departure to show (the plan itself is shorter)
_DEPARTURE_LOOKAHEAD_DAYS = 14
# the Companion App's tag: letters, digits, hyphens and underscores, 64 characters at most
LIVE_TAG_MAX = 64
_NUMBERS = re.compile(r"-?\d+(?:[.,:]\d+)*")
_TAG_CHARS = re.compile(r"[^A-Za-z0-9_-]")


def live_tag(name: str) -> str:
    """The tag of the car's notification (the same one starts, updates and clears it)."""
    return _TAG_CHARS.sub("_", f"cjp_{name}_charge")[:LIVE_TAG_MAX]


def rule_kind(text: str) -> str:
    """The charging rule without its numbers (the amps, the minutes, the prices): a change of a number is no new rule."""
    return _NUMBERS.sub("#", text or "").strip()


def _finite(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


class ControlLiveStatus:
    """The live notification of the charging (state in memory; ``live_status_runtime()`` keeps what a restart needs)."""

    def live_status_enabled(self) -> bool:
        return self.config.get("notification", {}).get("notify_live_status", True) is not False

    def notify_live_status(self) -> None:
        """After every plan: start, update or remove the notification (see the module text)."""
        if self.is_shadow or self._out is None:
            return
        if not self.live_status_enabled():
            self._live_clear()
            return
        plugged = self.charger_plugged
        if plugged is None:
            return
        if plugged is False:
            self._live_clear()
            self._live_set(done=False)  # the next plug-in may start one again
            return
        if not self.is_ev_home() or self.charger_guest():
            # another car on the charger (or a guest's, chosen on the charger): the own car's level and plan say nothing about it
            # (like the departure notices)
            self._live_clear()
            return
        level = _finite(self.battery_level(unknown=None))
        if level is not None and not self.is_ev_configured() and (level <= 0.0 or self._virtual_level_not_entered(level)):
            level = None  # a car without its integration: no level was entered, 0 % is no real level
        target = _finite(self.get_max_recommended_charge_limit_battery_level())
        status = self.get_state(self.config["charger"]["entity_ids"]["status_entity_id"], error_state="unavailable")
        charging = status in CHARGER_CHARGING_STATUS
        if status in CHARGER_COMPLETED_STATUS or (
            level is not None and target is not None and level >= target and not charging and not self._live_plan_above_target()
        ):
            self._live_clear()
            self._live_set(done=True)
            return
        over_target = level is not None and target is not None and level > target
        if over_target:
            target = level  # it still charges (or a trip needs more): the bar ends at the level, never over 100 %
        if self.live_done:
            return
        text = self.last_charging_rule_text or ""
        kind = rule_kind(text)
        departure = self._live_next_departure()
        changed = (
            not self.live_active
            or kind != self.live_kind
            or target != self.live_target
            or departure != self.live_departure
            or (level is not None and (self.live_level is None or abs(level - self.live_level) >= LIVE_LEVEL_STEP))
        )
        if not changed or not text:
            return
        data = {"tag": live_tag(self.name), "live_update": True}
        message = text
        if level is not None and target is not None:
            data.update(progress=int(round(level)), progress_max=int(round(target)), critical_text=f"{level:.0f} %")
            if over_target:  # the bar ends at the level, but that level is not the target: the text must not call it one
                message = f"{text}\n{self.t('ui.live_status.level', level=f'{level:.0f}')}"
            else:
                message = f"{text}\n{self.t('ui.live_status.levels', level=f'{level:.0f}', target=f'{target:.0f}')}"
        elif level is not None:
            data["critical_text"] = f"{level:.0f} %"
            message = f"{text}\n{self.t('ui.live_status.level', level=f'{level:.0f}')}"
        if departure is not None:
            message += "\n" + self.t("ui.live_status.departure", date=departure.strftime("%d/%m"), time=departure.strftime("%H:%M"))
        self._out.live_updates.append({"message": message, "title": self.t("ui.live_status.title", title=self.title), "data": data})
        self.live_kind, self.live_target, self.live_level, self.live_departure = kind, target, level, departure
        self._live_set(active=True)

    def _live_next_departure(self) -> datetime.datetime | None:
        """The next departure in the plan as the user set it (work or trip), the one the departure notices use; None when the plan has none."""
        if self.plan_disabled():  # Always charge and Do not charge: there is no plan to leave by
            return None
        now = self.now()
        plan = getattr(self, "charging_plan", None) or {}
        days = [plan[day] for day in sorted(key for key in plan if isinstance(key, int)) if isinstance(plan[day], dict)]
        found = self._departures(now, days, now + datetime.timedelta(days=_DEPARTURE_LOOKAHEAD_DAYS))
        return found[0][2] if found else None

    def _live_plan_above_target(self) -> bool:
        """A plan day with a trip that charges above the max recommended level (readiness._plan_cap): not done at the target."""
        plan = getattr(self, "charging_plan", None) or {}
        return any(isinstance(day, dict) and day.get("trip") and day.get("trip_battery_level_above_max", 0.0) > 0.0 for day in plan.values())

    def _live_clear(self) -> None:
        """Remove the notification when one is on the phone."""
        if not self.live_active:
            return
        self._out.live_updates.append({"message": "clear_notification", "data": {"tag": live_tag(self.name)}})
        self.live_kind = self.live_target = self.live_level = self.live_departure = None
        self._live_set(active=False)

    def _live_set(self, active: bool | None = None, done: bool | None = None) -> None:
        changed = False
        if active is not None and active != self.live_active:
            self.live_active, changed = active, True
        if done is not None and done != self.live_done:
            self.live_done, changed = done, True
        if changed:
            self.mark_dirty("runtime")

    def live_status_runtime(self) -> dict:
        return {"active": self.live_active, "done": self.live_done}

    def live_status_restore(self, saved) -> None:
        """Read what live_status_runtime() saved; the level and the rule are not known then, so the first plan sends again."""
        if isinstance(saved, dict):
            self.live_active = saved.get("active") is True
            self.live_done = saved.get("done") is True
