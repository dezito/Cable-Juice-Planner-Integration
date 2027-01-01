"""Do the phase sensors show all the power the house takes from the grid? (the repair site_phases_below_grid_power, site.py)

Pure. The current of a phase times its voltage is never below the real power on it, and the phases together never below the
total (import and export on different phases only make the total smaller). So phase sensors that show clearly less than the sensor
of the total power miss something: a wrong scale, a phase that is not measured, the same phase twice. Load balancing then believes that
there is more room under the main fuse than there is.

The other way round says nothing: reactive power, and a phase that exports while another imports, make the phases show more.
Nor does export: phase sensors that only show import are right to show 0 then.

The sensors report at different times, so means of BLOCK_SAMPLES are compared, and only blocks with enough power."""
from __future__ import annotations

BLOCK_SAMPLES = 20  # 10 minutes of samples every 30 s (STALE_CHECK_SECONDS, site.py)
BLOCKS = 3  # blocks in a row that must say the same
MIN_WATT = 1000.0  # a block with less import than this is not judged
SHARE = 1.2  # the total may be this much above the phases (the real voltage, the tolerance of two meters) ...
SLACK_WATT = 300.0  # ... and this much more


class GridPowerWatch:
    """verdict: True the phases show too little, False they show enough, None not known yet."""

    def __init__(self) -> None:
        self._samples: list[tuple[float, float]] = []
        self._said: list[bool] = []
        self.verdict: bool | None = None
        self.total = self.phases = 0.0  # the means (W) of the last judged block

    def sample(self, total: float, phases: float) -> bool:
        """total: the power at the main meter (W, positive is import); phases: the phase currents times the voltage (W). True when a block was
        judged and the verdict is known."""
        self._samples.append((total, phases))
        if len(self._samples) < BLOCK_SAMPLES:
            return False
        mean, shown = (sum(values) / BLOCK_SAMPLES for values in zip(*self._samples))
        self._samples.clear()
        if mean < MIN_WATT:
            return False
        self.total, self.phases = mean, shown
        self._said = [*self._said, mean > shown * SHARE + SLACK_WATT][-BLOCKS:]
        if len(self._said) == BLOCKS and len(set(self._said)) == 1:
            self.verdict = self._said[0]
        return self.verdict is not None
