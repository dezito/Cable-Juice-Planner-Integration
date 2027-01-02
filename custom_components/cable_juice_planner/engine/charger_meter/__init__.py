"""Which kWh meter the charging history counts from: the charger's kWh meter setting.

The entity the history is counted from is recorded (with the entity registry id of that entity, ``registry_id``, when Home Assistant
knows it) and compared with the configured entity at every start, at the start of every job and on every booking:

- the same entity id: nothing changes; the registry id is kept up to date when it is known;
- another entity id with the same registry id, known on both sides: a rename of the same sensor. The record takes the new entity id
  and nothing else changes: the count goes on;
- any other entity id (a new charger, a replaced meter, another registry id, or a registry id that is not known): a changed
  meter. Counting starts again from its first reading (``since`` is the time of that reading, ``baseline`` its value). Until that
  reading is there the change is pending: nothing is booked and no session is completed.

The entries closed before the change count from the baseline, never from their old end meter, and no value of the old meter is
subtracted from the new one. A missing or malformed record means: the configured meter is recorded, nothing changes (existing users,
backups, the PyScript import). The same entity id with another registry id is no change.

The meter is read in its unit and given in kWh, by every reader (``charger_meter_kwh``). The unit it was read in is recorded too
(``charger_meter_unit``, runtime state):

- another unit and a value that fits it (10000 Wh, 10.1 kWh): the count goes on;
- no unit any more: it is still read in the unit it had, unless the value says that it is kWh now;
- another unit and a value that goes on as it was (a unit that was wrong or missing and is corrected): the count starts again from
  the reading, as for a changed meter;
- another unit while there is only the last value from the history, or 0: the value's unit is not known, so there is no reading
  until the meter gives one;
- a unit that is no energy: no reading. After more than a day of it the count starts again.

No record of the unit: the history was counted before the unit was read, so its meter values are the raw numbers (unless they fit the
reading in kWh: the record was lost). For a meter that
is not in kWh the count starts again from the last of them in kWh; an open session and a loss measurement go on, their start is
converted. The entries that are closed are never changed.

A comparison that fails changes nothing (``_meter_change``): there is no reading in that job, and the next one compares again.
"""
from __future__ import annotations

from .source import METER_STEP, ChargerMeterSource

__all__ = [
    "METER_STEP",
    "ChargerMeterSource",
]
