"""Charging loss per charging power, measured continuously (engine part).

A segment runs from one change of the car's battery level to a later one (e.g. 55 % ->
60 %), so the battery side is exact: the level changes by whole percents. The energy
from the charger is the kWh meter, interpolated to the times of those changes. A
segment is only used while charging power stays above the minimum and phases stay the
same, and only once both the meter and the battery level have reported after it.

Older charging (beyond the recorder's raw history) comes from the hourly long-term
statistics: runs of hours with charging power throughout. Variable charging power is
expected when solar surplus controls the charger. These measurements count half.

The model, fitted over all segments:

    lost kWh = P0 * hours + c(phases) * kWh from the charger

P0: what the car uses while it charges (electronics, battery management), the same for
1 and 3 phases. c: the loss of the car's charger. The share lost at a power P is
P0 / P + c, so a low power (solar on 1 phase) loses the most. kWh per % uses the
configured battery size; a wrong size only moves the loss, the plan stays consistent.
"""
from __future__ import annotations

from .loss import LOSS_SEGMENT_VERSION, Loss
from .model import fit_model, _outlier_segments
from .segments import (
    LOSS_GROUP_SIZE,
    as_series,
    find_segments,
    find_statistics_power_segments,
    find_statistics_segments,
    merge_segments,
    resample_steps,
    _commanded_amps,
)

__all__ = [
    "LOSS_GROUP_SIZE",
    "LOSS_SEGMENT_VERSION",
    "Loss",
    "as_series",
    "find_segments",
    "find_statistics_power_segments",
    "find_statistics_segments",
    "fit_model",
    "merge_segments",
    "resample_steps",
    "_commanded_amps",
    "_outlier_segments",
]
