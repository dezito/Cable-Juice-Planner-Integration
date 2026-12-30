"""The combined charging history: an entry keeps the unpriced marker only when a part has it, and the averages in the header are
over the kWh with a known price (a dash when there are none)."""
from __future__ import annotations

from .test_unbooked_charging import LAST_KEY, _at, _engine, _entry


def _combined(engine) -> str:
    engine.is_day = lambda when: True  # no sun in this test setup
    engine.charging_history_combine_and_set()
    return engine.sensor_attrs["charging_history"]["history"]


def test_an_entry_without_the_unpriced_key_stays_without_it_when_combined(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None)
    _combined(engine)
    assert "kWh_unpriced" not in engine.charging_history_db[LAST_KEY]


def test_the_header_average_is_over_the_kwh_with_a_price(monkeypatch) -> None:
    """10 priced kWh cost 30 and 5 kWh have no price: 3.00 per kWh (30 / 10), not 2.00 (30 / 15)."""
    priced = _entry(kWh=10.0, cost=30.0, unit=3.0, kWh_from_grid=10.0, ended="03:30")
    unpriced = _entry(kWh=5.0, cost=0.0, unit=0.0, kWh_from_grid=5.0, ended="05:30", kWh_unpriced=5.0)
    engine = _engine(monkeypatch, burst=None, entries={LAST_KEY: priced, _at(5, 0): unpriced})
    history = _combined(engine)
    assert "(3.00)" in history and "(2.00)" not in history


def test_a_session_with_no_priced_kwh_shows_a_dash_for_its_average(monkeypatch) -> None:
    engine = _engine(monkeypatch, burst=None, entries={LAST_KEY: _entry(kWh=8.0, cost=0.0, unit=0.0, kWh_from_grid=8.0, kWh_unpriced=8.0)})
    history = _combined(engine)
    assert "(–)" in history and "(0.00)" not in history
