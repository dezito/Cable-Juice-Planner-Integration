"""Does the site's phase current sensors include a car's charger? Judged from the charger's own steps (no Home Assistant here).

The option charger_in_phase_meter says the phase current sensors of the grid connection measure the charger. Load balancing
relies on it: with the option on, the charger's current is taken off the phase sensors to get the house's current. If the
charger is in fact not in the phase sensors, that subtraction takes current away that was never there: the house looks
smaller than it is and the cars may be given more than the main fuse allows. With the option off while the sensors do
measure the charger, the charger's current counts twice (too cautious, but still wrong).

The watch looks at the charger's own steps. When the charger's power clearly rises or falls by a step, the phase currents
(all three, summed; the charger's current is spread over its phases whatever their number, so the sum is the same for 1 and
3 phases) should rise or fall by the same current: STEP_W / voltage. Each clean step gives one verdict:
- "seen": the sum of the phase changes is 70 % to 130 % of the expected change (either sign: a sensor whose import is
  negative shows the same current with the other sign);
- "not_seen": the sum is within 20 % of zero, and no change of the same size happened in the window LAG_S before or after
  the step (a cloud charger reports its power minutes late, and a slow phase sensor reports the change minutes late);
- None: anything else. No conclusion.

Signs: phase readings are used with their sign, so a current that goes from export (-3.5 A) to import (+3.5 A) is a change
of 7 A. A sensor that never shows a negative value is treated as unsigned: it shows |current|, so an export that turns into
an import can read as 0 A both before and after. While solar or a home battery is active (more than ACTIVE_MASKER_W in the
window, or its power is not known), an unsigned sensor gives no NOT_SEEN when a phase reads near 0 A or when an export turned
into an import on some of the phases would explain the step. At night without them there is no export, and the step counts.

A verdict is given when the last NEEDED_STEPS clean steps agree. Older steps do not hold a verdict back, so a repair clears
once the new steps agree (after the user moved the clamps, say).

Nothing here changes a setting or the load balancing. The site reads the verdict and raises or removes a repair.
"""
from __future__ import annotations

import datetime
import itertools
from collections import deque
from dataclasses import dataclass
from typing import Any

# a charger power change of at least this many W is a step (the charger's own steps, not its ramp)
STEP_W = 1000.0
# the expected change of the phase currents must be at least this many A, else the step is too small to tell
MIN_EXPECTED_A = 3.0
# the phase readings just before the step must not have moved more than this during PRE_S
PRE_S = 60.0
# the readings after the step count from this long after it (the charger ramps, the sensors lag)
SETTLE_S = 15.0
# the lag window: a cloud charger reports minutes late, a slow phase sensor reports minutes late. The step is judged LAG_S after
# it, and a phase change of the step's size in the window LAG_S before or after it makes the step unclear
LAG_S = 300.0
EVAL_AFTER_S = LAG_S
RESEMBLE_SHARE = 0.5  # a phase change this share of the expected change (in the lag window) is a change that may be the step
RETAIN_S = 2 * LAG_S + 60.0
# a phase may move this much by itself (A, or this share of the expected change) and still count as steady
PHASE_TOLERANCE_A = 1.0
PHASE_TOLERANCE_SHARE = 0.2
# an unsigned phase sensor reading below this (A) can hide a step through zero (see the module docstring)
NEAR_ZERO_A = 1.0
# solar or a home battery above this (W, either direction) may export: only then can an unsigned sensor hide a step
ACTIVE_MASKER_W = 100.0
# the charger's power must stay within this much (W, or this share of the step) after the step
POWER_TOLERANCE_W = 200.0
POWER_TOLERANCE_SHARE = 0.1
# another charger on the same meter that moved this much (W) in the window makes the step unclear
OTHER_CHARGER_TOLERANCE_W = 300.0
# solar and the home battery: a change of more than this (W, or this share of the step) makes the step unclear
MASKER_TOLERANCE_W = 300.0
MASKER_TOLERANCE_SHARE = 0.25
# the phase currents' change over the expected change: this range is "seen", and |ratio| up to NOT_SEEN_RATIO "not seen"
SEEN_RATIO = (0.7, 1.3)
NOT_SEEN_RATIO = 0.2
# verdict: the last NEEDED_STEPS clean steps agree; WINDOW_STEPS clean steps are kept as evidence
NEEDED_STEPS = 3
WINDOW_STEPS = 10
# the samples of a phase sensor that reports every second or so, for RETAIN_S (about 11 minutes)
MAX_SAMPLES = 2000
MAX_PENDING = 20

PHASES = "phases"

SEEN = "seen"
NOT_SEEN = "not_seen"


@dataclass(frozen=True)
class Step:
    """A charger power step that is judged LAG_S after it happened."""

    entity: str
    at: datetime.datetime
    before: float  # W, the charger's reading just before the step
    after: float  # W, the reading that made the step


@dataclass(frozen=True)
class Evidence:
    """One clean step: the verdict, the change in W and the ratio of the phase change to the expected change."""

    verdict: str
    watt: float
    ratio: float


class PhaseMeterWatch:
    """Samples of the charger powers, the other loads and the phase currents, and the verdict per charger power sensor."""

    def __init__(self) -> None:
        self._series: dict[str, deque[tuple[datetime.datetime, Any]]] = {}
        self._roles: dict[str, str] = {}  # entity id -> "charger" or "masker" (solar, home battery); PHASES for the phases
        self._pending: list[Step] = []
        self._results: dict[str, deque[Evidence]] = {}
        self.signed = False  # a phase sensor has shown a negative current (its readings keep their sign)
        # the last step made per charger (time, direction): a ramp up (or down) is one step per LAG_S, a change of direction is a step
        self._last_step: dict[str, tuple[datetime.datetime, int]] = {}

    # ------------------------------------------------------------------ samples

    def _append(self, key: str, at: datetime.datetime, value: Any) -> None:
        series = self._series.setdefault(key, deque(maxlen=MAX_SAMPLES))
        series.append((at, value))
        # keep the last sample older than the retention: a reading that rests longer than RETAIN_S is still the value before a change
        cutoff = at - datetime.timedelta(seconds=RETAIN_S)
        while len(series) > 1 and series[1][0] <= cutoff:
            series.popleft()

    def sample_power(self, entity: str, at: datetime.datetime, watt: float, role: str = "charger") -> bool:
        """A reading of a charger power sensor (role "charger") or of a masker (solar or home battery). True when it made a new
        step of a charger that is waiting to be judged (the caller schedules the judgement)."""
        created = False
        series = self._series.get(entity)
        if role == "charger" and series and len(self._pending) < MAX_PENDING:
            before = float(series[-1][1])
            direction = 1 if watt > before else -1
            last = self._last_step.get(entity)
            ramping = last is not None and last[1] == direction and at - last[0] < datetime.timedelta(seconds=LAG_S)
            if abs(watt - before) >= STEP_W and not ramping:
                self._last_step[entity] = (at, direction)
                self._pending.append(Step(entity, at, before, watt))
                created = True
        self._roles[entity] = role
        self._append(entity, at, float(watt))
        return created

    def sample_phases(self, at: datetime.datetime, amps: tuple[float, float, float]) -> None:
        """The three phase currents (A), with their sign when the sensor has one, when all three have a reading."""
        values = tuple(float(value) for value in amps)
        if any(value < 0 for value in values):
            self.signed = True
        self._roles[PHASES] = PHASES
        self._append(PHASES, at, values)

    def forget_phases(self) -> None:
        """Drop the phase readings (one that cannot be read): a window with a gap is no basis for a judgement."""
        self._series.pop(PHASES, None)

    def next_delay(self, now: datetime.datetime) -> float:
        """Seconds until the earliest pending step is due (at least one), for one timer."""
        if not self._pending:
            return float(EVAL_AFTER_S + 1)
        earliest = min(step.at for step in self._pending)
        return max(1.0, (earliest + datetime.timedelta(seconds=EVAL_AFTER_S) - now).total_seconds() + 1)

    def due(self, now: datetime.datetime) -> list[Step]:
        """The steps whose judgement time has come (they are no longer pending)."""
        limit = datetime.timedelta(seconds=EVAL_AFTER_S)
        ready = [step for step in self._pending if step.at + limit <= now]
        self._pending = [step for step in self._pending if step.at + limit > now]
        return ready

    @property
    def pending(self) -> int:
        return len(self._pending)

    # ------------------------------------------------------------------ judgement

    def _in(self, key: str, start: datetime.datetime, end: datetime.datetime) -> list[Any]:
        return [value for at, value in self._series.get(key, ()) if start <= at <= end]

    def _with_before(self, key: str, start: datetime.datetime, end: datetime.datetime) -> list[Any]:
        """The readings from start to end, and the last reading before start (the value the window starts from)."""
        before = [value for at, value in self._series.get(key, ()) if at < start]
        return ([before[-1]] if before else []) + self._in(key, start, end)

    def _last_before(self, key: str, at: datetime.datetime) -> Any | None:
        value = None
        for stamp, item in self._series.get(key, ()):
            if stamp <= at:
                value = item
        return value

    @staticmethod
    def _spread(values: list[tuple[float, ...]] | list[float]) -> float:
        """The largest change within the values, per phase for phase tuples."""
        if not values:
            return 0.0
        if isinstance(values[0], tuple):
            return max(max(column) - min(column) for column in zip(*values))
        return max(values) - min(values)

    @staticmethod
    def _sum_spread(readings: list[tuple[float, ...]]) -> float:
        """The largest change of the three-phase sum within the readings."""
        if not readings:
            return 0.0
        sums = [sum(reading) for reading in readings]
        return max(sums) - min(sums)

    def _may_export(self, maskers_now: tuple[float, ...], start: datetime.datetime, end: datetime.datetime) -> bool:
        """Solar or a home battery was active in the window (or its power is not known): the house may have exported."""
        if not maskers_now:
            return True
        readings = [value for key, role in self._roles.items() if role == "masker" for value in self._with_before(key, start, end)]
        return any(abs(value) > ACTIVE_MASKER_W for value in (*maskers_now, *readings))

    @staticmethod
    def _flip_explains(before: tuple[float, ...], after: tuple[float, ...], expected: float) -> bool:
        """An unsigned sensor shows |current|: an export of X A turned into an import of X A reads the same before and after. True
        when such a turn on one or more of the phases, with the readings of the others as they are, is about the expected step."""
        sign = 1.0 if expected > 0 else -1.0
        for turned in itertools.product((False, True), repeat=len(before)):
            if not any(turned):
                continue
            change = sum(sign * (old + new) if turn else new - old for turn, old, new in zip(turned, before, after))
            if SEEN_RATIO[0] <= change / expected <= SEEN_RATIO[1]:
                return True
        return False

    def judge(
        self,
        step: Step,
        now: datetime.datetime,
        voltage: float,
        phases_now: tuple[float, float, float] | None,
        phases_reported: tuple[datetime.datetime | None, ...],
        power_now: float | None,
        power_reported: datetime.datetime | None,
        maskers_readable: bool = True,
        maskers_configured: bool = False,
        maskers_reported: tuple[datetime.datetime | None, ...] = (),
        maskers_now: tuple[float, ...] = (),
    ) -> str | None:
        """The verdict of one step (SEEN, NOT_SEEN or None), recorded when it is clean. The readings now are the states at
        `now`; a reading that has not been reported since the step counts as no reading."""
        if phases_now is None or power_now is None or voltage <= 0 or not maskers_readable:
            return None
        delta = power_now - step.before
        expected = delta / voltage
        if abs(delta) < STEP_W or abs(expected) < MIN_EXPECTED_A:
            return None
        settled = step.at + datetime.timedelta(seconds=SETTLE_S)
        if power_reported is None or power_reported < settled or any(stamp is None or stamp < settled for stamp in phases_reported):
            return None
        phase_tolerance = max(PHASE_TOLERANCE_A, PHASE_TOLERANCE_SHARE * abs(expected))
        lag_start = step.at - datetime.timedelta(seconds=LAG_S)
        before_window = self._in(PHASES, step.at - datetime.timedelta(seconds=PRE_S), step.at)
        before = self._last_before(PHASES, step.at)
        if before is None or self._spread(before_window + [before]) > phase_tolerance:
            return None
        # a change of the step's size before the step (the phases moved, the report came late): no conclusion either way
        lag_before = self._with_before(PHASES, lag_start, step.at) + [before]
        if self._sum_spread(lag_before) >= RESEMBLE_SHARE * abs(expected):
            return None
        after_window = self._in(PHASES, settled, now) + [phases_now]
        if self._spread(after_window) > phase_tolerance:
            return None
        power_window = self._in(step.entity, settled, now) + [power_now]
        if self._spread(power_window) > max(POWER_TOLERANCE_W, POWER_TOLERANCE_SHARE * abs(delta)):
            return None
        for key, role in self._roles.items():
            if key in (step.entity, PHASES) or role not in ("charger", "masker"):
                continue
            if role == "charger":
                tolerance = OTHER_CHARGER_TOLERANCE_W
            else:
                tolerance = max(MASKER_TOLERANCE_W, MASKER_TOLERANCE_SHARE * abs(delta))
            if self._spread(self._with_before(key, lag_start, now)) > tolerance:
                return None
        change = sum(now_value - before_value for now_value, before_value in zip(phases_now, before))
        ratio = change / expected
        if SEEN_RATIO[0] <= ratio <= SEEN_RATIO[1] or -SEEN_RATIO[1] <= ratio <= -SEEN_RATIO[0]:
            verdict: str | None = SEEN
        elif abs(ratio) <= NOT_SEEN_RATIO:
            # not seen only when nothing of the step's size moved in the lag window after it either (a late report, a late sensor)
            # a solar or home battery sensor that has not reported since the step may show its value from before: no conclusion
            if any(stamp is None or stamp < settled for stamp in maskers_reported):
                return None
            # the phases must be known from before the lag window too (a reading that starts inside it is no evidence)
            if self._last_before(PHASES, lag_start) is None:
                return None
            window = [*self._with_before(PHASES, lag_start, now), phases_now, before]
            if self._sum_spread(window) >= RESEMBLE_SHARE * abs(expected):
                return None
            if not self.signed and maskers_configured and self._may_export(maskers_now, lag_start, now):
                if any(min(reading) < NEAR_ZERO_A for reading in window):
                    return None  # an unsigned reading near 0 A may be an export turned into an import: no conclusion
                if self._flip_explains(before, phases_now, expected):
                    return None
            verdict = NOT_SEEN
        else:
            verdict = None
        if verdict is not None:
            self._results.setdefault(step.entity, deque(maxlen=WINDOW_STEPS)).append(Evidence(verdict, abs(delta), ratio))
        return verdict

    def evidence(self, entity: str) -> list[Evidence]:
        return list(self._results.get(entity, ()))

    def verdict(self, entity: str) -> str | None:
        """SEEN or NOT_SEEN when the last NEEDED_STEPS clean steps agree; else None (no conclusion)."""
        latest = list(self._results.get(entity, ()))[-NEEDED_STEPS:]
        if len(latest) < NEEDED_STEPS:
            return None
        kinds = {item.verdict for item in latest}
        return kinds.pop() if len(kinds) == 1 else None
