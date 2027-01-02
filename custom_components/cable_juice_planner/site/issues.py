"""The site's repairs: information only, they never hold the load balancing up."""
from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir

from ..const import DOMAIN, ENTITY_UNAVAILABLE_STATES
from ..management.value_checks import number_text
from ..utils.battmind import battmind_site_entry
from .common import FORECAST_DAYS, _unreadable_phase_unit

# the repair for phase sensors in an energy unit (Wh, kWh ...) or a reactive power (var, kvar ...): an energy is no current,
# a reactive power only part of it, neither can be read (the key and the issue id keep their name: existing repairs)
ISSUE_PHASE_UNITS = "site_phase_units"
# the repair for a main fuse that the house and the cars exceed for hours (the house forecast's hourly means, fuse_over_lines).
# A warning only: the overload check protects the fuse, the repair points at its setting or at the phase sensors
ISSUE_FUSE_EXCEEDED = "site_fuse_exceeded"
# the phase sensors show clearly less than the sensor of the total grid power (_check_grid_power)
ISSUE_GRID_POWER = "site_phases_below_grid_power"
FUSE_OVER_FACTOR = 1.25  # an hourly mean above this times the raw main fuse counts as over it
FUSE_OVER_HOURS = 3  # this many such hours in the forecast's days raise the repair
FUSE_MIN_HOURS = 24  # hours of data per phase before a positive answer (the repair goes)


# information, not a fault: BattMind protects the main fuse, and the site uses its fuses, margin, voltage and phase sensors
ISSUE_USES_BATTMIND = "site_uses_battmind"


def phase_units_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_PHASE_UNITS}"


def battmind_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_USES_BATTMIND}"


def fuse_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_FUSE_EXCEEDED}"


def grid_power_issue_id(entry_id: str) -> str:
    return f"{entry_id}_{ISSUE_GRID_POWER}"


def _decimal_mark(text: str, language: str | None) -> str:
    """A number's text with a decimal comma unless the language is English (the same rule as value_checks.number_text)."""
    return text if (language or "en").lower().startswith("en") else text.replace(".", ",")


def _amps(value: float, language: str | None) -> str:
    """A limit or a fuse in amps with up to two decimals, so 31.25 stays 31.25 (number_text keeps three significant digits)."""
    return _decimal_mark(f"{value:.2f}".rstrip("0").rstrip("."), language)


def _highest_mean(value: float, language: str | None) -> str:
    """The highest hourly mean with one decimal, rounded up: the shown maximum is never below the real one, so it can't look equal
    to a limit it is above (20.01 shows 20.1, not 20.0)."""
    return _decimal_mark(str(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_CEILING)), language)


def fuse_over_lines(phases: list[dict[float, float]], fuses: list[float], language: str | None = None) -> tuple[str, ...] | None:
    """The repair's lines for the grid phases whose hourly mean current was above their raw main fuse times FUSE_OVER_FACTOR for
    FUSE_OVER_HOURS hours or more. Empty: none is, and every phase has FUSE_MIN_HOURS hours of data (a positive answer). None:
    can't tell (a phase with no fuse, 0, is not judged, nor is one with too few hours; nothing over is then not a fix).

    phases: per grid phase the hourly mean current in amps (hour timestamp -> amps), the house and the cars both. A line reads
    "- L1: 25 A → 32.0 A (3 h > 31.25 A)": the main fuse, the highest hourly mean, and the hours above the limit (the fuse times
    FUSE_OVER_FACTOR) with that limit. language: the decimal mark of the numbers."""
    lines: list[str] = []
    complete = True
    for index, (series, fuse) in enumerate(zip(phases, fuses)):
        if fuse <= 0:
            complete = False
            continue
        means = list(series.values())
        if len(means) < FUSE_MIN_HOURS:
            complete = False
        limit = fuse * FUSE_OVER_FACTOR
        above = sum(1 for mean in means if mean > limit)
        if above >= FUSE_OVER_HOURS:
            lines.append(
                f"- L{index + 1}: {_amps(fuse, language)} A → {_highest_mean(max(means), language)} A "
                f"({above} h > {_amps(limit, language)} A)"
            )
    if lines:
        return tuple(lines)
    return () if complete else None


class SiteIssues:
    """Raises and removes the site's repairs: the phase sensors' units, the grid power, the main fuse and BattMind's main fuse."""

    @callback
    def _check_grid_power(self) -> None:
        """The phase sensors against the sensor of the total grid power (engine/energy/grid_power_watch.py). Information only."""
        entity_id = self.config.get("grid_power_entity_id") or ""
        if not entity_id or not self.has_phase_sensors or (measured := self._measured()) is None:
            return
        state = self.hass.states.get(entity_id)
        if state is None or not self._fresh(state) or (total := self._signed_watt(entity_id)) is None:
            return
        if not self._grid_power.sample(total, sum(measured) * self._voltage()):
            return
        issue_id = grid_power_issue_id(self.entry.entry_id)
        if not self._grid_power.verdict:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        existing = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        if existing is not None and existing.active:
            return  # it shows already, with the numbers it was raised for
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_GRID_POWER,
            translation_placeholders={
                "entity": entity_id,
                "entities": ", ".join(self.phase_entities),
                "total": str(round(self._grid_power.total)),
                "phases": str(round(self._grid_power.phases)),
            },
        )

    def _clear_old_grid_power_issue(self) -> None:
        """At the start: the repair goes when it is about other sensors than the ones that are set now."""
        issue_id = grid_power_issue_id(self.entry.entry_id)
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        entity_id = self.config.get("grid_power_entity_id") or ""
        if issue is None or (entity_id and self.has_phase_sensors and not issue.active):
            return  # (from before a restart: its sensors are not known, and it is not shown until it is raised again)
        about = issue.translation_placeholders or {}
        if not self.has_phase_sensors or (about.get("entity"), about.get("entities")) != (entity_id, ", ".join(self.phase_entities)):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    @callback
    def _check_phase_units(self) -> None:
        """The repair for phase sensors in an energy unit or a reactive power (_unreadable_phase_unit). Raised for every such
        sensor; removed only when every phase sensor has a state that is not unavailable and none is in such a unit (an
        unavailable sensor keeps its verdict and the unit it was judged in)."""
        before = dict(self._phase_units_wrong or ())
        wrong: list[tuple[str, str]] = []
        judged = True
        for entity_id in self.phase_entities:
            state = self.hass.states.get(entity_id) if entity_id else None
            if state is None or state.state in ENTITY_UNAVAILABLE_STATES:
                if entity_id in before:
                    wrong.append((entity_id, before[entity_id]))
                judged = False
                continue
            unit = state.attributes.get("unit_of_measurement")
            if _unreadable_phase_unit(unit):
                wrong.append((entity_id, unit))
        if wrong or judged:
            self._set_phase_units_issue(tuple(wrong))

    @callback
    def _set_phase_units_issue(self, wrong: tuple[tuple[str, str], ...]) -> None:
        """wrong: (entity id, unit) of each phase sensor in an energy unit or a reactive power; empty removes the repair."""
        if wrong == self._phase_units_wrong:
            return  # unchanged: a phase sensor reports every few seconds
        self._phase_units_wrong = wrong
        issue_id = phase_units_issue_id(self.entry.entry_id)
        if not wrong:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_PHASE_UNITS,
            translation_placeholders={"entities": "\n".join(f"- {entity_id} ({unit})" for entity_id, unit in wrong)},
        )

    @callback
    def set_battmind_issue(self) -> None:
        """The repair that says the site uses BattMind's main fuse (information: its fuses, margin, voltage and phase sensors
        are set there); removed when it does not. A change of BattMind's main fuse reloads the site, which calls this."""
        issue_id = battmind_issue_id(self.entry.entry_id)
        battmind = battmind_site_entry(self.hass)
        if self.battmind is None or battmind is None:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_USES_BATTMIND,
            translation_placeholders={"battmind": battmind.title},
        )

    def _check_fuse(self, phases: list[dict[float, float]]) -> None:
        """Judges the main fuse repair on the hourly means of the phases (see fuse_over_lines). Not judged: nothing changes."""
        fuses = [float(self.config.get(f"fuse_l{i}") or 0.0) for i in (1, 2, 3)]
        verdict = fuse_over_lines(phases, fuses, self.hass.config.language)
        if verdict is not None:
            self._set_fuse_issue(verdict)

    @callback
    def _set_fuse_issue(self, lines: tuple[str, ...]) -> None:
        """lines: the phases over their fuse (the repair names them); empty removes the repair. Only a change touches the registry."""
        if lines == self._fuse_verdict:
            return
        self._fuse_verdict = lines
        issue_id = fuse_issue_id(self.entry.entry_id)
        if not lines:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_FUSE_EXCEEDED,
            translation_placeholders={
                "phases": "\n".join(lines),
                "factor": number_text(FUSE_OVER_FACTOR, self.hass.config.language),
                "hours": str(FUSE_OVER_HOURS),
                "days": str(FORECAST_DAYS),
            },
        )
