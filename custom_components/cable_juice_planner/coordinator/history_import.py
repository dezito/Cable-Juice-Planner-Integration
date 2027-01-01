"""The import of charges into the charging history (management/history_transfer.py), stored before anything of it is told.

Home Assistant's Store logs a file it can't write and goes on as if it was saved, so the imported charges are read back. When they are
not there the import is taken back: the engine, the file and the sensors are as they were, and the caller is told.

The unload of the entry closes the history first (async_close_history()). It waits HISTORY_UNLOAD_SECONDS for an export or import that is
going on, and then stops it, so a job that hangs in the worker thread never holds a reload. What that does to an import:
- before its charges are being saved (reading, waiting for the thread, the job itself): nothing is saved, not even when the thread
  finishes later;
- while they are being saved: it is waited for without a limit, as the new start reads the same file, and the import is told as what it became;
- while it is taken back: the file from before is already back, and the engine's copy ends with the unload.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from ..const import DOMAIN
from ..engine import JobResult, Snapshot
from ..engine.history.imported import DB_KEY
from ..management.history_transfer import history_lock

_LOGGER = logging.getLogger(__name__)

HISTORY_UNLOAD_SECONDS = 30.0  # an import takes a few seconds; only a job that hangs, or a very long plan before it, takes longer
JOB = "import_history_rows"


def _error(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders)


class CoordinatorHistoryImport:
    """Adds the rows of a checked file and stores them, or changes nothing."""

    def _init_history_import(self) -> None:
        self.history_closed = False  # no export or import of the history is started or saved any more
        self.history_tasks: set[asyncio.Task] = set()  # the exports and imports going on (management/history_transfer.py)
        self._history_saving = asyncio.Lock()  # held while an import writes the databases
        self._import_before: dict | None = None  # the imported charges from before an import that is not stored yet

    async def async_close_history(self) -> None:
        """The unload or the removal of the entry: when this returns no import writes a database, now or later."""
        lock = history_lock(self.hass, self.entry.entry_id)
        try:
            async with asyncio.timeout(HISTORY_UNLOAD_SECONDS):
                await lock.acquire()
        except TimeoutError:
            self.history_closed = True
            async with self._history_saving:
                pass
            for task in self.history_tasks:
                task.cancel()
            _LOGGER.warning("%s is unloaded although an export or import of its history did not end", self.object_prefix)
        else:
            self.history_closed = True
            lock.release()

    def _unsaved_databases(self) -> dict[str, Any]:
        """(In the worker thread, at the unload.) What is still to be saved, without an import or a repair (wh_repair.py) that was not stored:
        its job also has what could not be saved before it."""
        if self._import_before is not None:
            self.engine.store_imported_history(self._import_before)
        self.engine.drop_wh_repair()
        return self.engine.unsaved_databases()

    async def async_import_history_rows(self, rows: list) -> dict[str, Any]:
        """Add the rows: what import_history_rows() of the engine says about them. Raises when it failed or could not be stored."""
        async with self._job_lock:  # no other job sees charges that may be taken back
            self._refuse_when_closing()
            snapshot = await self._async_snapshot()
            before = self._import_before = self.engine.imported_history()
            result = await self._async_in_worker(snapshot, self.engine.import_history_rows, rows, False)
            if self.history_closed:
                raise _error("history_reloading", title=self.title)  # the databases belong to the new start, or are deleted
            if result.error is not None or not result.value["added"] or result.value["problems"]:
                self._import_before = None
                await self._async_publish(result, JOB)  # nothing was added; the job can have booked something else (engine.run_job)
                if result.error is not None:
                    raise result.error
                return result.value
            async with self._history_saving:
                try:
                    # (no "analysis": it could not be made ready to be saved)
                    stored = "analysis" in result.db_saves and await self.storage.async_save_checked("analysis", result.db_saves.pop("analysis"), DB_KEY)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("The imported charges of %s could not be saved", self.object_prefix)
                    stored = False
                if stored:
                    self._import_before = None
                    try:
                        await self._async_publish(result, JOB)
                    except Exception:  # noqa: BLE001 - they are added, whatever became of showing them
                        _LOGGER.exception("The imported charges of %s are saved, but could not be shown", self.object_prefix)
                    return result.value
            await self._async_take_import_back(before, snapshot, result)
            raise _error("history_not_stored")

    async def _async_take_import_back(self, before: dict, snapshot: Snapshot, result: JobResult) -> None:
        _LOGGER.error("The import of charges into %s was taken back: they could not be saved", self.object_prefix)
        undone = await self._async_in_worker(snapshot, self.engine.restore_imported_history, before)
        if self.history_closed:
            return  # the file from before is back already
        self._import_before = None
        async with self._history_saving:
            # published in one: what else the job did, with the table, the months and the databases as they are without the charges
            for kept, new in ((result.states, undone.states), (result.attributes, undone.attributes), (result.db_saves, undone.db_saves)):
                kept.update(new)
            await self._async_publish(result, JOB)
