"""Charging history, battery expenses, drive efficiency and public charging (engine part).

Port of the corresponding ev.py functions. The PyScript version handled the charging
history in a queue worker task; here the calls run inline in the worker thread, which
serialises them the same way.
"""
from __future__ import annotations

from .combine import HistoryCombine
from .company_car import CompanyCar
from .cost import HistoryCost
from .deviations import HistoryDeviations
from .efficiency import HistoryEfficiency
from .guest_move import HistoryGuestMove
from .imported import ImportedHistory
from .load import HistoryLoad
from .recalculate import HistoryRecalculate
from .session import HistorySession
from .this_charge import HistoryThisCharge
from .unbooked import HistoryUnbooked
from .wh_repair import HistoryWhRepair


class ChargingHistory(HistoryLoad, HistoryRecalculate, HistoryCombine, HistoryCost, HistoryEfficiency, HistorySession, HistoryUnbooked, HistoryGuestMove, HistoryDeviations, ImportedHistory, HistoryThisCharge, HistoryWhRepair, CompanyCar):
    """Charging sessions, the charging history markdown and drive efficiency."""
