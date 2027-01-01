"""The user's hours in the live control: the rule of the hour now, the charging a blocked hour still allows (the sun alone), and the
hours the user chose (the action ``choose_hours`` and the dashboard).

The rule is the plan's own (``HourRules``, engine/planner/hour_rules.py). In an hour that is quiet or left out nothing may come from
the grid, so the solar charging does not use the surplus of the normal rule: that one adds the allowed grid power, what was not used
earlier in the hour and the home battery, takes the closest step and waits at the lowest step when the sun is gone. Here the car gets
the highest step the measured surplus covers in full, and nothing when a reading is missing or old. The sun is what is left after the
house and the charging of the home battery; the home battery itself is not used, as its power cannot be promised to cover the car.
"""
from __future__ import annotations

import datetime
import logging

from ...const import CHARGING_METHOD_OFF
from ..planner.hour_rules import AUTOMATIC, BLOCKED, CHARGE, HOUR, HOUR_CHOICES, MAX_HOURS, dump_choices, hour_start, load_choices
from .curtailment import step_amps

_LOGGER = logging.getLogger(__name__)

# the sun is measured over this long (or the calculation interval when that is longer)
SUN_WINDOW_MINUTES = 5.0


class ControlHourChoices:
    """The chosen hours and the quiet hours, now."""

    def live_hour_rule(self, charge_hour=None) -> str | None:
        """The rule now: CHARGE, SKIP, QUIET or None. A quiet hour the plan took for a departure (quiet_needed) is not quiet."""
        rules = self.hour_rules()
        if not rules.active:
            return None
        data = self.charge_hours.get(charge_hour) if charge_hour else None
        return rules.at(rules.now, needed=isinstance(data, dict) and data.get("quiet_needed") is True)

    def grid_blocked_now(self) -> bool:
        return self.hour_rules().active and self.live_hour_rule(self.current_hour_in_charge_hours()) in BLOCKED

    @staticmethod
    def booked_for_the_choice_only(hour_data: dict) -> bool:
        """The plan has the hour only because the user chose it: in the other pass of the repeated autumn hour it is not charged."""
        return hour_data.get("chosen_hour") is True and not any(
            value is True for key, value in hour_data.items() if key not in ("chosen_hour", "solar", "powerwall")
        )

    def sun_alone_amps(self) -> list:
        """The highest solar step the measured sun covers without the grid, 0 A when it covers none or is not known."""
        none = [0, 0, 0]
        if not self.solar_charging_enabled() or getattr(self._snap, "charger_amps_steps", None) is False:
            return none  # (a charger that only starts and stops would charge at full power)
        now = self.now()
        reading = self._curtailment_reading(now - datetime.timedelta(minutes=max(float(self.config["cron_interval"]), SUN_WINDOW_MINUTES)), now)
        if reading is None:
            return none
        watt = min(reading["draw"] - reading["deficit"], float(self.config["solar"]["inverter_discharging_power_limit"]))
        steps = self.charging_power_dict()
        covered = [step for step in steps if 0.0 < step <= watt]
        return step_amps(steps[max(covered)]) if covered else none

    # ------------------------------------------------------------------ #
    # the chosen hours
    # ------------------------------------------------------------------ #

    def restore_hour_choices(self, saved) -> None:
        self.hour_choices = load_choices(saved, self.hour_rules().now)
        self._job_cache.pop("hour_rules", None)

    def _set_hour_choices(self, choices: dict) -> None:
        if choices != self.hour_choices:
            self.hour_choices = choices
            self.mark_dirty("runtime")
        self._job_cache.pop("hour_rules", None)
        self.publish_hour_choices()  # at once: a test of the charger's automation holds the plan back

    def forget_old_hour_choices(self) -> None:
        """A choice ends with its hour."""
        if self.hour_choices:
            now = self.hour_rules().now
            self._set_hour_choices({hour: choice for hour, choice in self.hour_choices.items() if hour + HOUR > now})

    def choose_hours(self, start: datetime.datetime | None, hours: int, choice: str) -> str | None:
        """Job of the action: `choice` for `hours` hours from `start` (aware, or naive local time; None with "automatic": every choice
        is taken away). Returns why it was refused (nothing is changed then), None when it is done. The plan is made after it."""
        if choice not in HOUR_CHOICES or not 1 <= int(hours) <= MAX_HOURS or (start is None and choice != AUTOMATIC):
            return "hours_not_valid"
        if start is None:
            self._set_hour_choices({})
            return None
        rules = self.hour_rules()
        moment = start if start.tzinfo is not None else start.replace(tzinfo=rules.tz)
        if start.tzinfo is None and moment.astimezone(datetime.UTC).astimezone(rules.tz).replace(tzinfo=None, fold=0) != start.replace(fold=0):
            return "hours_not_in_plan"  # skipped when the clocks go forward
        first = hour_start(moment, rules.tz)
        chosen = [first + index * HOUR for index in range(int(hours))]
        if choice == AUTOMATIC:
            self._set_hour_choices({hour: value for hour, value in self.hour_choices.items() if hour not in chosen})
            return None
        self.note_known_hours(self.get_grid_prices())
        if any(hour not in self.known_hours for hour in chosen):
            return "hours_not_in_plan"
        if choice == CHARGE and self.charging_is_off():
            return "hours_charging_off"
        self._set_hour_choices({**self.hour_choices, **dict.fromkeys(chosen, choice)})
        return None

    def charging_is_off(self) -> bool:
        """The user chose Do not charge (not a guest on the charger, whose charge has the same method while it is there)."""
        return self.setting("charging_method") == CHARGING_METHOD_OFF

    def hour_choices_state(self) -> dict[str, str]:
        return dump_choices(self.hour_choices)

    def chosen_hours_shown(self) -> list[dict]:
        return [
            {**row, "start": row["start"].isoformat(), "end": row["end"].isoformat(), "text": self.hour_row_text(row)} for row in self.hour_rows()
        ]

    def publish_hour_choices(self) -> None:
        """The chosen hours on the entity they are chosen with."""
        shown = self.chosen_hours_shown()
        if self.own_attr("chosen_hour", "choices", error_state=None) != shown:
            self.set_attr("chosen_hour", "choices", shown)
