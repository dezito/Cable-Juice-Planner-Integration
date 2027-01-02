"""Pure, deterministic EV charging replay for the What-if view (Scenario A).

Nothing here touches Home Assistant, the live engine state, a charger or a car. Every
time is UTC epoch seconds and every price is the grid buy price (incl. fees) per kWh of
the whole UTC hour that starts at the key (sub-hour prices must be averaged first).

Two policies are replayed over identical demand, connection windows, physical limits and
starting SOC; the SOC is carried continuously from window to window:

- "smart": charge to the target before unplugging, in the cheapest hours of each
  connection window that are enough to reach it (CJP's daily charging to the maximum
  recommended SOC). The hours are chosen by simulating the real charging physics, so a
  learned SOC taper is respected;
- "asap": charge from plug-in until the same target is reached (the reference).

Scenario A adds a third calculation, CJP's own recorded charging, which is not replayed (see `recorded`).

This is a hindsight replay: the modelled "smart" knows every price of the window. It is not a forecast and not
what CJP would have planned at the time (the settings and forecasts of the past are not stored).

Rules that keep the comparison honest:

- Energy that does not fit becomes unmet target kWh. It is never priced at an average and
  never clipped away silently. If the two policies do not deliver the same (unmet target
  or unmet driving demand differ), no difference is published: "not comparable".
- An hour without a finite price makes its window unsupported. The replay stops there
  (status "partial") instead of filling the price. Nothing after the break is compared,
  because the SOC would no longer be the same for both policies.
- Driving is a withdrawal from the SOC. A drive that needs more than the battery holds
  is reported as unmet driving demand (the SOC stops at 0).
- Public charging is not an event: a drive is the battery level at departure minus the level
  at the next plug-in, so it is already net of any public charge in between (see inputs.py).
- A model that returns a non-finite or negative loss/power is unavailable, not "ok", and a
  failed energy balance makes the replay unavailable.
- Not modelled, and stated in `notes`: house/site limits, solar, standby drain while
  parked, and a departure buffer.
"""
from __future__ import annotations

from .models import (
    RECORDED_NOTES,
    REPLAY_MODEL_VERSION,
    Event,
    LossFactor,
    PolicyResult,
    PowerCap,
    Recorded,
    ReplayInput,
    ReplayResult,
    WhatIfCancelled,
    Window,
    _ModelError,
    drop_removed_codes,
)
from .plan import PlanResult, replay_plan
from .run import (
    COMPARE_TOLERANCE_KWH,
    CONSERVATION_TOLERANCE_KWH,
    GAP_TOLERANCE,
    merge_results,
    replay,
    replay_segments,
    _conservation,
    _difference,
    _enough_priced,
    _in_gap,
    _replay_recorded,
    _run,
    _slots,
    _validate,
    _with_estimated_prices,
)
from .settings import CjpSettings, SettingsResult, replay_settings, settings_target

__all__ = [
    "COMPARE_TOLERANCE_KWH",
    "CONSERVATION_TOLERANCE_KWH",
    "GAP_TOLERANCE",
    "RECORDED_NOTES",
    "REPLAY_MODEL_VERSION",
    "CjpSettings",
    "Event",
    "LossFactor",
    "PlanResult",
    "PolicyResult",
    "PowerCap",
    "Recorded",
    "ReplayInput",
    "ReplayResult",
    "SettingsResult",
    "WhatIfCancelled",
    "Window",
    "_ModelError",
    "drop_removed_codes",
    "merge_results",
    "replay",
    "replay_plan",
    "replay_segments",
    "replay_settings",
    "settings_target",
    "_conservation",
    "_difference",
    "_enough_priced",
    "_in_gap",
    "_replay_recorded",
    "_run",
    "_slots",
    "_validate",
    "_with_estimated_prices",
]
