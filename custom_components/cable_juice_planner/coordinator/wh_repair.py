"""The repair of old charges counted in Wh (engine/history/wh_repair.py), stored before anything of it is told.

Like an import of charges (history_import.py): under the job lock, and what Home Assistant could not store is taken back, so the
charges, what is calculated from them and the files are as they were. The economy is written back first and read again; when that fails
too, the user is told that the files do not belong together and which backup to import.

An unload in the middle: nothing is saved any more when it did not wait for the job, and while the databases are being saved it waits.
The unload takes the repair back and saves the databases its job was given to save, from before it (history_import.py _unsaved_databases), so the files are as they were and the repair is offered again. Only Home Assistant stopping between the two files leaves
the economy corrected and the charges not: then they are offered again, and what is right already in the economy is not changed twice.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import callback

from ..engine import JobResult, Snapshot
from ..management.wh_history import async_note_wh_history
from ..utils.codec import encode
from .history_import import _error

_LOGGER = logging.getLogger(__name__)

JOB = "repair_wh_history"
# the charges last: while they are as they were, the repair is offered again, and what is right already is not changed twice
DATABASES = ("economy", "charging_history")


class CoordinatorWhRepair:
    """Offers the repair, and corrects and stores the charges, or changes nothing."""

    @callback
    def wh_history_noted(self, found: dict[str, Any] | None) -> None:
        """What a job said about the old charges (JobResult.wh_history). None: it did not judge them."""
        if found is not None:
            async_note_wh_history(self.hass, self.entry, found)

    async def async_repair_wh_history(self, fingerprint: str, digest: str, backup: str) -> dict[str, Any]:
        """Correct the charges the user saw: what repair_wh_history() of the engine says. digest: of the databases in the backup, backup:
        its file, for the user. Raises when it failed or could not be stored."""
        async with self._job_lock:
            self._refuse_when_closing()
            snapshot = await self._async_snapshot()
            result = await self._async_in_worker(snapshot, self.engine.repair_wh_history, fingerprint, digest)
            if self.history_closed:
                raise _error("history_reloading", title=self.title)
            if result.error is not None or not result.value["repaired"]:
                await self._async_publish(result, JOB)
                if result.error is not None:
                    raise result.error
                return result.value
            before = result.value.pop("before")
            async with self._history_saving:
                economy_stored = False
                try:
                    stored = all(name in result.db_saves for name in DATABASES)
                    for name in DATABASES:
                        stored = stored and await self.storage.async_save_checked(name, result.db_saves[name])
                        economy_stored = economy_stored or stored
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("The corrected charges of %s could not be saved", self.object_prefix)
                    stored = False
                put_back = stored or not economy_stored or await self._async_put_economy_back(before)
                if stored:
                    self.engine.settle_wh_history()
                    for name in DATABASES:
                        del result.db_saves[name]
                    try:
                        await self._async_publish(result, JOB)
                    except Exception:  # noqa: BLE001 - they are corrected, whatever became of showing them
                        _LOGGER.exception("The corrected charges of %s are saved, but could not be shown", self.object_prefix)
                    self.wh_history_noted({"count": 0})
                    return result.value
            await self._async_take_repair_back(before, snapshot, result)
            if not put_back:
                async with self._history_saving:
                    put_back = await self._async_put_economy_back(before)  # (the disk can be all right again)
            if not put_back:
                self.engine.save_again("economy")
                raise _error("wh_repair_half_stored", file=backup)
            raise _error("wh_repair_not_stored")

    async def _async_put_economy_back(self, before: dict) -> bool:
        """The economy from before, when it was saved and the charges were not. False: the file still has the corrected one."""
        try:
            if await self.storage.async_save_checked("economy", await self.hass.async_add_executor_job(encode, before["economy_db"])):
                return True
        except Exception:  # noqa: BLE001
            _LOGGER.exception("The economy of %s could not be read back", self.object_prefix)
        _LOGGER.error("The economy of %s is stored as corrected, but its charges are not", self.object_prefix)
        return False

    async def _async_take_repair_back(self, before: dict, snapshot: Snapshot, result: JobResult) -> None:
        _LOGGER.error("The repair of the old charges of %s was taken back: they could not be saved", self.object_prefix)
        undone = await self._async_in_worker(snapshot, self.engine.restore_wh_history, before)
        async with self._history_saving:
            for kept, new in ((result.states, undone.states), (result.attributes, undone.attributes), (result.db_saves, undone.db_saves)):
                kept.update(new)
            await self._async_publish(result, JOB)
