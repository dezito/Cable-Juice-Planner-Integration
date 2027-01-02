"""Health checks of the units and the scale of the configured sensors and prices."""
from __future__ import annotations

import logging
import math
from collections.abc import Callable
from typing import Any

from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from ...const import DOMAIN, ENTITY_UNAVAILABLE_STATES
from ...utils.energy import ENERGY_UNITS, energy_factor_to_kwh
from ...utils.power import POWER_UNITS, power_unit_known
from ..blueprint_install import ISSUE_PREFIX as BLUEPRINT_UPDATE_PREFIX
from ..value_checks import (
    KW_LOOKING_MAX,
    POWER_SCALE_DAYS,
    VALUE_RECHECK,
    async_recorded_numbers,
    battery_fraction_verdict,
    could_be_fraction,
    could_be_kw,
    number_text,
    power_scale_verdict,
)
from .common import ISSUE_BATTERY_FRACTION, ISSUE_POWER_UNIT, ISSUE_PRICE_SCALE, ISSUE_UNITS, _lines

_LOGGER = logging.getLogger(__name__)

# the units the code reads. Power: every reader uses utils/power.py (mW, W, kW, MW, GW; a unit with an h such as kWh is read
# as the unit without it, as in BattMind). The charger power too, except while the installed charger blueprint is older than
# the bundled one (its update repair is open): that blueprint reads only W and kW, any other unit as W. Energy: every
# reader converts the kWh meters to kWh (utils/energy.py), so every energy unit passes; one in another unit is not read.
# Battery levels: %.
OLD_BLUEPRINT_POWER_UNITS = ("W", "kW")
CHARGER_BLUEPRINT_UPDATE_ISSUE = f"{BLUEPRINT_UPDATE_PREFIX}charger_control"
BATTERY_UNITS = ("%",)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _shown_highest(value: float) -> float:
    """The highest value rounded UP to the digits number_text shows (3 significant digits, whole numbers from 1000), so the
    "≤" in a repair text is never below the real highest value. The rounding is done here: number_text rounds to nearest."""
    if not value > 0:
        return 0.0
    if value >= 1000:
        return float(math.ceil(round(value, 9)))
    scale = 10 ** (2 - math.floor(math.log10(value)))
    return math.ceil(round(value * scale, 9)) / scale


def _has_unit(unit: str) -> bool:
    """A power sensor with any unit is no value to judge by its size: its unit is judged (entity_units), not this."""
    return bool(unit)


def _has_other_battery_unit(unit: str) -> bool:
    """A battery level in % (or without a unit) is judged by its values; in any other unit it is entity_units' business."""
    return unit not in ("", "%")


def _power_unit_ok(unit: str) -> bool:
    return bool(unit) and power_unit_known(unit)


def _energy_unit_ok(unit: str) -> bool:
    """The units every reader of the kWh meters converts (utils/energy.py)."""
    return energy_factor_to_kwh(unit) is not None


def _battery_unit_ok(unit: str) -> bool:
    return unit in BATTERY_UNITS


class UnitChecks:
    """The units of the sensors, and the values that look like another scale."""

    def _stored_scale_flagged(self, stored: Any) -> dict[str, dict[str, float]]:
        """The flagged sensors of the two value repairs with their highest value. Only sensors that are still configured for the
        repair are kept (a removed one is no longer flagged); a repair whose stored list is readable stays known, even when none
        is left. A configured sensor whose highest value can't be read makes the list of its repair unknown: that repair is left
        out (not restored as known and empty) and stays as it is until the sensors are judged."""
        result: dict[str, dict[str, float]] = {}
        if not isinstance(stored, dict):
            return result
        for issue, entity_ids in ((ISSUE_POWER_UNIT, self._power_ids), (ISSUE_BATTERY_FRACTION, self._battery_ids)):
            entries = stored.get(issue)
            if not isinstance(entries, dict):
                continue
            kept: dict[str, float] = {}
            readable = True
            for entity_id, value in entries.items():
                if entity_id not in entity_ids:
                    continue
                highest = _finite_number(value)
                if highest is None:
                    readable = False
                    break
                kept[str(entity_id)] = highest
            if readable:
                result[issue] = kept
        return result

    def _charger_power_unit_ok(self, unit: str) -> bool:
        """The power units, but only W and kW while the update repair of the charger blueprint is open (also when it is
        ignored): the installed older blueprint reads any other unit as W."""
        if ir.async_get(self.hass).async_get_issue(DOMAIN, CHARGER_BLUEPRINT_UPDATE_ISSUE) is not None:
            return unit in OLD_BLUEPRINT_POWER_UNITS
        return _power_unit_ok(unit)

    def _check_units(self) -> None:
        """Sensors whose unit the code can't read. A sensor that is unavailable or unknown keeps its last judgement. The repair
        goes only when every sensor has been judged and all are fine, so a sensor unavailable since the start keeps it."""
        verdicts: dict[str, tuple[str, bool]] = {}
        for entity_id, accepted in self._unit_scope:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ENTITY_UNAVAILABLE_STATES:
                if entity_id in self._unit_verdicts:
                    verdicts[entity_id] = self._unit_verdicts[entity_id]
                continue
            unit = str(state.attributes.get("unit_of_measurement") or "")
            if not unit and accepted == _energy_unit_ok:
                # a kWh meter that lost its unit: it can be in kWh now, and nothing else shows it. It is listed as "Wh?"
                if (lost := self._lost_unit(entity_id)) is None:
                    if entity_id in self._unit_verdicts:
                        verdicts[entity_id] = self._unit_verdicts[entity_id]
                    continue
                verdicts[entity_id] = (f"{lost}?", not lost)
                continue
            verdicts[entity_id] = (unit, not unit or accepted(unit))
        self._unit_verdicts = verdicts
        wrong = [f"{entity_id} ({unit})" for entity_id, (unit, ok) in verdicts.items() if not ok]
        if wrong:
            self._set_issue(
                ISSUE_UNITS,
                True,
                {
                    "entities": _lines(wrong),
                    "power_units": ", ".join(POWER_UNITS),
                    "energy_units": ", ".join(ENERGY_UNITS),
                },
            )
        elif all(entity_id in verdicts for entity_id, _ in self._unit_scope):
            self._set_issue(ISSUE_UNITS, False, {})

    def _check_price_scale(self) -> None:
        """Price sensors in a subunit (øre, ct), per MWh or per Wh: the prices are 100 or 1000 times too
        large, or 1000 times too small (per Wh). Judged by the price provider (no provider yet: not judged, the repair stays).
        Without a wrong one and with all judged it goes; a price entity that is not judged yet keeps it."""
        if self._price_problems is None:
            return
        judged = self._price_problems()
        if judged is None:
            return
        problems, complete = judged
        if problems:
            self._set_issue(ISSUE_PRICE_SCALE, True, {"entities": _lines([f"{entity_id} ({unit})" for entity_id, unit in problems])})
        elif complete:
            self._set_issue(ISSUE_PRICE_SCALE, False, {})

    async def _async_check_power_scale(self) -> None:
        """Power sensors without a unit whose values look like kW (read as W they are 1000 times too small)."""
        judged = await self._async_judge_scale(self._power_ids, _has_unit, could_be_kw, power_scale_verdict)
        if not self._stopped:
            self._set_scale_issue(
                ISSUE_POWER_UNIT,
                self._power_ids,
                {"max": number_text(KW_LOOKING_MAX, self._language()), "days": str(POWER_SCALE_DAYS)},
                judged,
            )

    async def _async_check_battery_scale(self) -> None:
        """Battery levels in % whose values all lie in 0..1: a share, read as a percentage it is 100 times too small."""
        judged = await self._async_judge_scale(self._battery_ids, _has_other_battery_unit, could_be_fraction, battery_fraction_verdict)
        if not self._stopped:
            self._set_scale_issue(ISSUE_BATTERY_FRACTION, self._battery_ids, {"days": str(POWER_SCALE_DAYS)}, judged)

    def _language(self) -> str | None:
        return self.hass.config.language

    async def _async_judge_scale(
        self,
        entity_ids: list[str],
        has_own_unit: Callable[[str], bool],
        could_be: Callable[[Any], bool | None],
        verdict_of: Callable[[list[float]], bool | None],
    ) -> set[str]:
        """Judges each sensor: by its unit (has_own_unit: False), by its state now (could_be: False), or by its history (True
        when it could be the wrong scale, then verdict_of decides). The history of all such sensors is read in one call, and a
        sensor's history at most once per VALUE_RECHECK (also when the read failed). A state that is unavailable or unknown, or
        a verdict that can't be told, keeps the sensor's previous verdict. Returns the sensors that got a verdict (True or
        False) in this check: the ones whose verdict is held from an earlier check, or was not read now, are not among them."""
        now = dt_util.utcnow()
        judged: set[str] = set()
        current: dict[str, float] = {}
        to_read: list[str] = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ENTITY_UNAVAILABLE_STATES:
                continue
            if has_own_unit(str(state.attributes.get("unit_of_measurement") or "")):
                self._scale_verdicts[entity_id] = False
                judged.add(entity_id)
                continue
            fits = could_be(state.state)
            if fits is None:
                continue
            if not fits:
                self._scale_verdicts[entity_id] = False
                judged.add(entity_id)
                continue
            current[entity_id] = float(state.state)
            read = self._scale_read.get(entity_id)
            if read is None or now - read >= VALUE_RECHECK:
                to_read.append(entity_id)
        if not to_read:
            return judged
        try:
            numbers = await async_recorded_numbers(self.hass, to_read, POWER_SCALE_DAYS)
        except Exception as err:  # noqa: BLE001 - a failed read keeps the verdicts and is not retried every hour
            if self._recorder_failed:
                _LOGGER.debug("Reading the history for the value checks of %s failed again: %s", self.label, err)
            else:
                _LOGGER.warning("Reading the history for the value checks of %s failed (retried in %s): %s", self.label, VALUE_RECHECK, err)
            self._recorder_failed = True
            for entity_id in to_read:
                self._scale_read[entity_id] = now
            return judged
        if numbers is None or self._stopped:
            return judged  # no recorder: unclear, the verdicts stay
        self._recorder_failed = False
        for entity_id in to_read:
            values = [*numbers.get(entity_id, []), current[entity_id]]
            self._scale_read[entity_id] = now
            verdict = verdict_of(values)
            if verdict is not None:
                self._scale_verdicts[entity_id] = verdict
                self._scale_max[entity_id] = max(abs(value) for value in values)
                judged.add(entity_id)
        return judged

    def _set_scale_issue(self, issue: str, entity_ids: list[str], placeholders: dict[str, str], judged: set[str]) -> None:
        """The repair of a value check. The flagged sensors (True) are shown with their highest value; the list of them is
        known once it was read intact from the store, when this check gave every sensor of the repair a verdict (judged), or
        when there is no store and no repair yet (nothing could have been forgotten: the list starts empty). A known list is
        kept in the store and goes when nothing is flagged. An unknown list keeps its flags in memory only: the repair goes
        when every sensor is judged False, and stays otherwise. A removed sensor is not in entity_ids any more and is dropped
        without making the list unknown."""
        flagged = {entity_id: self._scale_max[entity_id] for entity_id in entity_ids if self._scale_verdicts.get(entity_id) is True}
        # no repair yet: nothing could have been forgotten, so the list starts empty (known)
        newly_known = issue not in self._data["scale_flagged"] and (set(entity_ids) <= judged or not self._issue_raised(issue))
        known = issue in self._data["scale_flagged"] or newly_known
        if flagged:
            found = [f"{entity_id} (≤ {number_text(_shown_highest(value), self._language())})" for entity_id, value in flagged.items()]
            self._set_issue(issue, True, {"entities": _lines(found), **placeholders})
        elif known or all(self._scale_verdicts.get(entity_id) is False for entity_id in entity_ids):
            self._set_issue(issue, False, {})
        else:
            return  # unknown list (store lost, or a sensor not judged in one check): the repair stays as it is
        if known and self._data["scale_flagged"].get(issue) != flagged:
            self._data["scale_flagged"][issue] = flagged
            self._save()
