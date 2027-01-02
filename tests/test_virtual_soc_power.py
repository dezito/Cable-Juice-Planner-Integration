"""The charging curve of a car without its integration (virtual EV)."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner.engine.soc_power import (
    add_pending_virtual_sample,
    add_virtual_sample,
    build_virtual_soc_power_model,
    planning_power_average,
    virtual_done_fits,
    virtual_samples_from_done,
    virtual_slowest_known_kw,
)

from .test_departure_readiness import VIRTUAL, Car, _at, _charge, _rows, _snap, _workday
from .engine_helpers import DAY, _quarters

COMMANDED = 3.68  # 16 A at 230 V on 1 phase
DAY_SECONDS = 86400


def _session(start: float, levels: list[tuple[float, float]], phases: int = 1, commanded: float = COMMANDED) -> list[dict]:
    """One finished charge: one cron (5 minutes) per (level, kW), back to back. Its highest power counts for the car's
    own top when it was measured from 80 % or lower."""
    done = start + 300 * len(levels) + 600
    peak = max(kw for _, kw in levels) if min(level for level, _ in levels) <= 80 else 0.0
    return [
        {"time": start + 300 * (index + 1), "hours": 1 / 12, "kw": kw, "commanded_kw": commanded, "soc": level, "phases": phases,
         "charge": done, "peak": peak}
        for index, (level, kw) in enumerate(levels)
    ]


def _sessions(levels: list[tuple[float, float]], count: int = 3, start: float = 1_760_000_000.0, **kwargs) -> list[dict]:
    return [sample for day in range(count) for sample in _session(start + day * DAY_SECONDS, levels, **kwargs)]


def _caps(model: dict) -> dict[int, float | None]:
    return {row["soc_start"]: row["cap_kw"] for row in model["bands"]}


def _model(caps: dict[int, float], phases: int = 1) -> dict:
    """Limits as the planner reads them, whatever learned them."""
    return {"status": "ready", "bands": [
        {"phases": phases, "soc_start": band, "soc_end": band + 10, "cap_kw": kw} for band, kw in caps.items()
    ]}


# the car's own top 3.14 kW (of 3.68 asked), 2.4 kW from 70 %, 0.6 kW from 90 %
TAPER = [(61, 3.14), (63, 3.14), (71, 2.4), (73, 2.4), (91, 0.6), (93, 0.6)]


def test_every_limit_is_ten_percent_under_what_was_measured() -> None:
    """User decision: a small margin on the power. A level without enough charges has the car's own top, or the limit of a
    lower level: a higher level is never faster."""
    model = build_virtual_soc_power_model(_sessions(TAPER))
    assert model["status"] == "ready"
    assert _caps(model) == {**dict.fromkeys(range(0, 70, 10), 2.83), 70: 2.16, 80: 2.16, 90: 0.54}
    rows = {row["soc_start"]: row for row in model["bands"]}
    assert [band for band, row in rows.items() if row.get("source") == "carried"] == [0, 10, 20, 30, 40, 50, 80]
    assert (rows[90]["sessions"], rows[90]["sample_sessions"], rows[90]["observed_kw"], model["best_sessions"]) == (3, 3, 0.6, 3)
    assert (rows[80]["sessions"], rows[80]["sample_sessions"], rows[80]["observed_kw"]) == (0, 0, None)


def test_only_the_newest_five_charges_in_a_level_count() -> None:
    """One bad day does not stay for good: the two oldest, slowest, are the sixth and seventh."""
    samples = [
        sample for day, kw in enumerate([0.3, 0.3, 0.8, 0.9, 0.8, 0.8, 0.8])
        for sample in _session(1_760_000_000.0 + day * DAY_SECONDS, [(91, kw), (93, kw)])
    ]
    model = build_virtual_soc_power_model(samples)
    row = model["bands"][-1]
    assert (row["cap_kw"], row["sessions"], row["sample_sessions"]) == (0.72, 5, 7)


def test_a_level_limit_needs_three_charges_and_the_lowest_of_them_counts() -> None:
    samples = [
        *_session(1_760_000_000.0, [(91, 1.2), (93, 0.8)]),
        *_session(1_760_086_400.0, [(91, 1.4), (93, 1.0)]),
    ]
    assert build_virtual_soc_power_model(samples)["status"] == "learning"
    samples += _session(1_760_172_800.0, [(91, 1.6), (93, 1.2)])
    assert _caps(build_virtual_soc_power_model(samples)) == {90: 0.9}


def test_charges_that_only_top_up_tell_nothing_about_the_cars_top() -> None:
    """Three charges from 90 % never show what the car draws lower down: those levels keep the asked power."""
    model = build_virtual_soc_power_model(_sessions([(91, 0.8), (93, 0.8)]))
    assert _caps(model) == {90: 0.72}


def test_the_cars_top_is_what_three_charges_reached() -> None:
    weak = _session(1_760_300_000.0, [(61, 2.0), (63, 2.0)])
    assert _caps(build_virtual_soc_power_model([*_sessions(TAPER), *weak]))[0] == 2.83
    assert _caps(build_virtual_soc_power_model([*_sessions(TAPER, count=2), *weak]))[0] == 1.8


def test_the_margin_also_counts_for_a_car_that_takes_nearly_what_is_asked() -> None:
    """The plan promises 10 % under what was measured: also for a car that takes 98 % of what CJP asks for."""
    model = build_virtual_soc_power_model(_sessions([(71, 3.6), (73, 3.6), (91, 3.5), (93, 3.5)]))
    assert (_caps(model)[0], _caps(model)[70], _caps(model)[90]) == (3.24, 3.24, 3.15)


def test_a_top_measured_at_another_charge_current_is_not_used() -> None:
    old = _sessions([(61, 2.2), (63, 2.2)], commanded=2.3)  # 10 A: the car took what was asked
    new = _sessions(TAPER, start=1_761_000_000.0)
    assert _caps(build_virtual_soc_power_model([*old, *new]))[0] == 2.83
    lowered = _sessions(TAPER, count=1, start=1_762_000_000.0, commanded=2.3)
    assert 0 not in _caps(build_virtual_soc_power_model([*new, *lowered]))  # no top from one charge at this current


@pytest.mark.parametrize(("samples", "status"), [
    (_sessions([(91, 0.8)]), "no_data"),  # 5 minutes in a level
    ([{**sample, "kw": 0.2} for sample in _sessions([(91, 0.8), (93, 0.8)])], "no_data"),  # the trickle at the very end
    ([{**sample, "soc": "unknown"} for sample in _sessions(TAPER)], "no_data"),
    ([{**sample, "commanded_kw": float("nan")} for sample in _sessions(TAPER)], "no_data"),
    ([{key: value for key, value in sample.items() if key != "charge"} for sample in _sessions(TAPER)], "no_data"),
])
def test_no_limit_from_too_little_or_broken_data(samples: list[dict], status: str) -> None:
    model = build_virtual_soc_power_model(samples)
    assert model["status"] == status
    assert all(row["cap_kw"] is None for row in model["bands"])


def test_one_long_charge_counts_once() -> None:
    assert build_virtual_soc_power_model(_sessions([(91, 0.8)] * 12, count=1))["best_sessions"] == 1


def test_two_dones_in_one_night_are_one_charge() -> None:
    """A car that tops up reports done again: that is no new evidence."""
    night = [
        sample for hour in range(3)
        for sample in _session(1_760_000_000.0 + hour * 2 * 3600, [(91 + hour * 2, 0.8), (92 + hour * 2, 0.8)])
    ]
    model = build_virtual_soc_power_model(night)
    assert (model["status"], model["best_sessions"]) == ("learning", 1)


def test_a_two_phase_charger_reads_the_limits_it_measured() -> None:
    model = {"bands": [{"phases": 1, "soc_start": 90, "soc_end": 100, "cap_kw": 0.8}]}
    assert planning_power_average(model, 2, 91.0, 99.0, 7.36) == pytest.approx(0.8)


def test_samples_are_pruned_and_broken_ones_dropped() -> None:
    old, new = _session(1_700_000_000.0, [(50, 3.0)])[0], _session(1_760_000_000.0, [(50, 3.0)])[0]
    assert add_virtual_sample([old, {"time": "x"}], new, new["time"]) == [new]


def test_the_interval_power_is_weighted_by_the_time_in_each_level() -> None:
    """One hour from 50 %: 10 points at 3.68 kW take a quarter of the points' time, the rest goes at 0.45 kW. The lowest
    limit crossed would plan the whole hour at 0.45 kW."""
    model = {"bands": [{"phases": 1, "soc_start": band, "soc_end": band + 10, "cap_kw": 0.45} for band in (60, 70, 80, 90)]}
    average = planning_power_average(model, 1, 50.0, 90.0, COMMANDED)
    delivered = 10 + 30 * 0.45 / COMMANDED
    assert average == pytest.approx(COMMANDED * delivered / 40)
    assert planning_power_average(model, 1, 20.0, 40.0, COMMANDED) == pytest.approx(COMMANDED)
    assert planning_power_average(model, 1, 65.0, 99.0, COMMANDED) == pytest.approx(0.45)
    assert planning_power_average(model, 1, 100.0, 100.0, COMMANDED) == pytest.approx(0.45)
    assert planning_power_average(model, 3, 65.0, 99.0, COMMANDED) == pytest.approx(COMMANDED)  # other phases


# ---------------------------------------------------------------------- #
# the engine measures it
# ---------------------------------------------------------------------- #


def _measure(
    car: Car, now: datetime.datetime, *, level: float = 92.0, base: float = 50.0, amps: tuple = (16, 0, 0), power: list | None = None,
    status: list | None = None, action: str = "charge", full_minutes: float | None = 10.0, power_now: object = 800.0,
    released: float | None = None, meter: str = "100.0",
) -> list[dict]:
    snap = _snap(now, settings={"battery_level": level}, status="charging", port="on", power=power_now, states={"sensor.charger_kwh": meter})
    snap.buffers = {
        "sensor.charger_status": _rows(now, *(status or [(120, "charging")])),
        "sensor.charger_power": _rows(now, *(power or [(120, "800.0")])),
    }

    def job() -> None:
        engine = car.engine
        engine.charger_action = action
        engine.virtual_charge_anchor = {"meter": 100.0, "level": level, "base": base}
        engine.set_charger_charging_amps(*amps)
        if engine.full_current_since is not None and full_minutes is not None:
            engine.full_current_since = engine.now() - datetime.timedelta(minutes=full_minutes)
        if released is not None:
            engine._charger_test_released_at = engine.now() - datetime.timedelta(minutes=released)
        engine.record_virtual_charge_power()

    result = car.engine.run_job(snap, job)
    assert result.error is None, result.error
    return car.engine.charging_loss_db["virtual_soc_power_pending"]


def _virtual_car(**options) -> Car:
    car = Car(_at(5, 0), options={**VIRTUAL, "charging_phases": 1.0, **options}, settings={"battery_level": 92.0})
    car.engine.full_current_since = None
    return car


def test_the_engine_measures_the_power_of_the_last_cron_interval() -> None:
    [sample] = _measure(_virtual_car(), _at(5, 10))
    assert (sample["meter"], sample["phases"], sample["kw"], sample["commanded_kw"]) == (100.0, 1, 0.8, 3.68)
    assert "soc" not in sample  # the level is only known when the charger is done
    assert sample["hours"] == pytest.approx(5 / 60, abs=1e-4)


@pytest.mark.parametrize("kwargs", [
    {"meter": "unavailable"},  # nothing to count back with
    {"amps": (10, 0, 0)},  # solar or load balancing asked for less: not the car's limit
    {"amps": (0, 0, 0)},
    {"action": "stop"},
    {"full_minutes": 1.0},  # full current only for a part of the interval
    {"full_minutes": 5.0},  # full current from the start of the interval: the car was still ramping up
    {"status": [(120, "awaiting_start"), (6, "charging")]},  # charging only just before the interval
    {"released": 3.0},  # the charger test held the charger during the interval
    {"power": [(120, "800.0"), (2, "0.0")]},  # it stopped during the interval
    {"power": [(120, "800.0"), (0, "unavailable")], "power_now": "unavailable"},  # no reading now: the old ones don't count
    {"status": [(120, "awaiting_start"), (2, "charging")]},  # it started during the interval
])
def test_no_measurement_when_it_would_not_be_the_cars_own_power(kwargs: dict) -> None:
    assert _measure(_virtual_car(), _at(5, 10), **kwargs) == []


@pytest.mark.parametrize("kwargs", [{"base": 0.0}, {"level": 100.0}])
def test_the_counted_level_does_not_decide_what_is_measured(kwargs: dict) -> None:
    """Counted from 0 %, or standing at its ceiling while the car still charges: the level comes from the end."""
    assert len(_measure(_virtual_car(), _at(5, 10), **kwargs)) == 1


def test_full_current_is_remembered_from_when_it_was_asked_for() -> None:
    car = _virtual_car()

    def amps(now: datetime.datetime, *phases: int):
        car.run(now, car.engine.set_charger_charging_amps, *phases)
        return car.engine.full_current_since

    first = amps(_at(5, 0), 16, 0, 0)
    assert first is not None
    assert amps(_at(5, 5), 16, 0, 0) == first
    assert amps(_at(5, 10), 10, 0, 0) is None
    assert amps(_at(5, 15), 16, 0, 0) > first


def test_real_crons_measure_while_the_charger_charges_at_full_current() -> None:
    """Nothing set by hand: the cron's own current (manual charging asks for the most) is what lets it measure."""
    settings = {"battery_level": 92.0, "allow_manual_charging_now": True}
    car = _virtual_car()

    def cron(minute: int) -> None:
        now = _at(5, minute)
        snap = _snap(now, settings=settings, status="charging", port="on", power=800.0)
        snap.buffers = {"sensor.charger_status": _rows(now, (120, "charging")), "sensor.charger_power": _rows(now, (120, "800.0"))}
        car.engine.virtual_charge_anchor = {"meter": 0.0, "level": 92.0, "base": 50.0}
        result = car.engine.run_job(snap, car.engine.cron)
        assert result.error is None, result.error

    cron(0)  # asks for full current: the interval before was not measured
    assert car.engine.current_charging_amps == [16, 0, 0]
    cron(5)  # the car ramped up in this interval
    assert car.engine.charging_loss_db["virtual_soc_power_pending"] == []
    cron(10)
    [sample] = car.engine.charging_loss_db["virtual_soc_power_pending"]
    assert sample["kw"] == 0.8


def test_the_cron_measures_before_it_counts_the_level_on() -> None:
    car = _virtual_car()
    order = []
    car.engine.record_virtual_charge_power = lambda: order.append("measure")
    car.engine.charge_trigger = lambda *args, **kwargs: order.append("trigger")
    car.run(_at(5, 10), car.engine.cron)
    assert order == ["measure", "trigger"]


@pytest.mark.parametrize(("action", "level"), [
    ("charge", 100.0),  # the charger said done at 12:59:39, after hour_end ended CJP's session and before the next cron
    ("stop", 85.0),  # CJP had stopped the charging: a done after that is not the car being full
])
def test_a_charger_that_is_done_between_two_sessions_sets_the_level(action: str, level: float) -> None:
    car = _virtual_car()
    result = _finish(car, _at(12, 59), action=action, level=85.0, session=False)
    assert result.settings.get("battery_level", 85.0) == level


@pytest.mark.parametrize(("ends", "end_kw", "fits"), [
    ([], 3.1, True),  # nothing learned about the end yet: any real charging
    ([], 0.04, False),  # nothing was drawn
    ([0.59, 0.62], 0.0, False),
    ([0.59, 0.62, 0.36], 0.55, True),
    ([0.59, 0.62, 0.36], 0.37, True),
    ([0.59, 0.62, 0.36], 3.1, False),  # stopped at full power: not how this car ends
    ([0.59, 0.62, 0.36], 0.2, False),
    ([3.1, 3.0, 3.1], 3.0, True),  # a car that stops without slowing down
    ([0.5, 0.6, 3.1, 0.55, 0.5], 0.45, True),  # one wrong end among them changes little
])
def test_a_done_fits_how_the_car_ends(ends: list, end_kw: float, fits: bool) -> None:
    assert virtual_done_fits(ends, end_kw) is fits


def _waiting(rows: list[tuple[float, float]], end: float = 1_760_100_000.0) -> list[dict]:
    """Five minutes per (meter at its end, kW), the last one ending five minutes before <end>."""
    return [
        {"time": end - 300 * (len(rows) - index), "hours": 1 / 12, "kw": kw, "commanded_kw": COMMANDED, "phases": 1, "meter": meter}
        for index, (meter, kw) in enumerate(rows)
    ]


def test_each_measurement_gets_the_level_the_car_had_counted_back_from_the_end() -> None:
    """0.1 kWh from the charger per percent. Done at 100 % with the meter at 104: the interval that ended at 103 and drew
    0.2 kWh had its middle 1.1 kWh before the end."""
    waiting = _waiting([(103.0, 2.4), (103.8, 0.6)])
    samples = virtual_samples_from_done(waiting, 104.0, 100.0, 0.1, 1_760_100_000.0)
    assert [sample["soc"] for sample in samples] == pytest.approx([89.0, 97.75], abs=0.06)
    assert all("meter" not in sample for sample in samples)
    # one charge, whose measurements reach 11 points back: too short to show the car's top
    assert {(sample["charge"], sample["peak"]) for sample in samples} == {(1_760_100_000.0, 0.0)}
    assert [sample["soc"] for sample in virtual_samples_from_done(waiting, 104.0, 80.0, 0.1, 1_760_100_000.0)] == pytest.approx([69.0, 77.75], abs=0.06)


@pytest.mark.parametrize(("waiting", "end_meter"), [
    (_waiting([(100.0, 2.4), (100.0, 2.4), (100.0, 2.4)]), 100.0),  # a meter that did not move while the car drew
    (_waiting([(103.0, 2.4)]), 102.0),  # a meter that went back
    (_waiting([(103.0, 2.4)], end=1_760_100_000.0 - 80 * 3600), 104.0),  # waited too long: maybe another plug-in
    ([{"time": "x"}], 104.0),
])
def test_nothing_is_learned_when_the_energy_to_the_end_is_not_known(waiting: list, end_meter: float) -> None:
    assert virtual_samples_from_done(waiting, end_meter, 100.0, 0.1, 1_760_100_000.0) == []


def test_a_level_below_zero_is_dropped() -> None:
    samples = virtual_samples_from_done(_waiting([(90.0, 2.4), (103.0, 2.4)]), 104.0, 100.0, 0.1, 1_760_100_000.0)
    assert [sample["soc"] for sample in samples] == [89.0]


def test_the_top_power_is_read_from_the_whole_plug_in() -> None:
    """Full power from before a long pause gets no level, but it is still what the car can draw."""
    done = 1_760_100_000.0
    old = _waiting([(100.0, 3.1)], end=done - 20 * 3600)
    new = _waiting([(103.0, 0.6)], end=done)
    [sample] = virtual_samples_from_done([*old, *new], 104.0, 100.0, 0.1, done)
    assert (sample["kw"], sample["peak"]) == (0.6, 3.1)


def test_a_meter_that_starts_over_drops_the_measurements_before() -> None:
    first, second = _waiting([(5.0, 2.4), (0.2, 2.4)])
    assert add_pending_virtual_sample([first], second, second["time"]) == [second]


def _finish(
    car: Car, now: datetime.datetime, *, meter: str = "100.0", action: str | None = "charge", level: float = 70.0,
    status: list | None = None, power: str = "500.0", session: bool = True, drawn: list | None = None,
):
    """The charger goes from charging to completed; by default after 30 minutes of charging that ended at 0.5 kW."""
    snap = _snap(now, settings={"battery_level": level}, status="completed", port="on", states={"sensor.charger_kwh": meter})
    snap.states["sensor.charger_power"] = power
    snap.buffers = {
        "sensor.charger_status": _rows(now, *(status or [(30, "charging"), (0, "completed")])),
        "sensor.charger_power": _rows(now, *(drawn or [(30, power)])),
    }

    def job() -> None:
        car.engine.charger_action = action
        if not session:
            car.engine.current_charging_session["start"] = None
        car.engine.charger_status_changed("completed", "charging")

    result = car.engine.run_job(snap, job)
    assert result.error is None, result.error
    return result


@pytest.mark.parametrize(("kwargs", "ends", "done"), [
    ({}, [], True),
    # done 4 s after the start: it has hardly drawn anything
    ({"status": [(120, "awaiting_start"), (0.07, "charging"), (0, "completed")], "drawn": [(120, "0.0"), (0.07, "500.0")]}, [], False),
    ({"power": "0.0"}, [], False),
    # the car stopped drawing 7 minutes before the charger said done (or the job ran late): still how it ended
    ({"power": "0.0", "drawn": [(40, "500.0"), (7, "0.0")]}, [0.6, 0.6, 0.4], True),
    # it paused near full and drew for 2 minutes again just before the done
    ({"status": [(30, "charging"), (8, "awaiting_start"), (2, "charging"), (0, "completed")],
      "drawn": [(40, "500.0"), (8, "0.0"), (2, "450.0")]}, [0.6, 0.6, 0.4], True),
    ({"power": "0.0", "drawn": [(120, "500.0"), (45, "0.0")]}, [], False),  # nothing for 45 minutes: unknown how it ended
    # paused (or unplugged) after drawing, back a few seconds before a done: what it drew before says nothing
    ({"status": [(40, "charging"), (10, "disconnected"), (0.07, "charging"), (0, "completed")],
      "drawn": [(40, "500.0"), (10, "0.0"), (0.07, "500.0")]}, [], False),
    ({"power": "3100.0"}, [0.6, 0.6, 0.4], False),  # this car ends slowly
    ({"power": "500.0"}, [0.6, 0.6, 0.4], True),
    ({"power": "unavailable"}, [0.6, 0.6, 0.4], True),  # can't be judged: the level is set as before
])
def test_only_a_done_that_fits_sets_the_level_to_full(kwargs: dict, ends: list, done: bool) -> None:
    car = _virtual_car()
    car.engine.charging_loss_db["virtual_charge_end_kw"] = list(ends)
    result = _finish(car, _at(5, 20), level=70.0, **kwargs)
    assert (result.settings.get("battery_level") == 100.0) is done


@pytest.mark.parametrize("kwargs", [
    {"power": "500.0", "drawn": [(120, "0.0"), (0.07, "500.0")]},
    {"power": "3100.0"},
    {"power": "unavailable"},
])
def test_a_done_that_does_not_fit_teaches_nothing(kwargs: dict) -> None:
    car = _virtual_car()
    _measure(car, _at(5, 10))
    car.engine.charging_loss_db["virtual_charge_end_kw"] = [0.6, 0.6, 0.4]
    _finish(car, _at(5, 20), meter="100.1", **kwargs)
    assert car.engine.charging_loss_db["virtual_soc_power_charges"] == []
    assert len(car.engine.charging_loss_db["virtual_soc_power_pending"]) == 1  # a real done may still come


@pytest.mark.parametrize("cron_interval", [15, 20, 30])
def test_a_long_planning_interval_does_not_reject_a_real_done(cron_interval: int) -> None:
    """The charger said done two minutes after the car stopped drawing: five minutes of drawing is enough at any interval."""
    car = _virtual_car(cron_interval=cron_interval)
    result = _finish(car, _at(5, 20), power="0.0", drawn=[(120, "500.0"), (2, "0.0")])
    assert result.settings.get("battery_level") == 100.0


def test_a_measurement_covers_no_more_than_the_planner_waits() -> None:
    """The planner runs at least every 15 minutes, whatever interval is set: samples must not overlap."""
    [sample] = _measure(_virtual_car(cron_interval=30), _at(5, 40), full_minutes=30.0)
    assert sample["hours"] == pytest.approx(0.25)


def test_one_odd_end_does_not_silence_the_slow_notice() -> None:
    settings = {"battery_level": 30.0}
    car = Car(_at(5, 0), options={**VIRTUAL, "charging_phases": 1.0, "battery_size": 10.0}, settings=settings)

    def setup(engine) -> None:
        engine.current_charging_amps = [16, 0, 0]
        engine.charging_loss_db["virtual_charge_end_kw"] = [0.6, 0.62, 0.58, 0.2]
        engine.soc_power_model = build_virtual_soc_power_model(_sessions(TAPER))

    kwargs = {"status": "charging", "power": 300.0, "settings": settings, "departure": _at(6, 0), "level": 30.0, "setup": setup}
    assert len(_charge(car, _at(5, 0), **kwargs) + _charge(car, _at(5, 10), **kwargs)) == 1


def test_the_newest_five_ends_are_remembered() -> None:
    car = _virtual_car()
    for minute, power in enumerate(["500.0", "600.0", "3100.0", "550.0", "450.0", "400.0"]):
        _finish(car, _at(5 + minute, 20), power=power)
    assert car.engine.charging_loss_db["virtual_charge_end_kw"] == [0.6, 3.1, 0.55, 0.45, 0.4]


def test_a_finished_charge_is_learned_at_the_levels_the_car_had() -> None:
    """The user's case: the level was entered too low, so at 70 % counted the car was nearly full. The curve must not say
    that it slows down at 70 %."""
    car = _virtual_car(battery_size=10.0)
    for minute, meter in ((10, "100.0"), (15, "100.07")):
        _measure(car, _at(5, minute), level=70.0, meter=meter)
    per_percent = car.run(_at(5, 16), car.engine.percentage_to_kwh, 1.0, True, settings={"battery_level": 70.0}).value
    result = _finish(car, _at(5, 20), meter="100.14", power="800.0")
    samples = car.engine.charging_loss_db["virtual_soc_power_charges"]
    assert car.engine.charging_loss_db["virtual_soc_power_pending"] == []
    assert [sample["soc"] for sample in samples] == [
        round(100 - (100.14 - meter + 0.8 / 24) / per_percent, 1) for meter in (100.0, 100.07)
    ]
    assert all(sample["soc"] > 97.0 for sample in samples)
    assert {row["soc_start"] for row in car.engine.soc_power_model["bands"]} == {90}
    assert result.states["soc_charging_power_model"] == "learning"


def test_a_done_after_cjp_stopped_teaches_nothing() -> None:
    car = _virtual_car()
    _measure(car, _at(5, 10))
    _finish(car, _at(5, 20), meter="100.1", action="stop", power="800.0")
    assert car.engine.charging_loss_db["virtual_soc_power_charges"] == []


@pytest.mark.parametrize("unplug", ["charger_unplugged", "track_charger_plugged"])
def test_an_unplug_before_the_car_is_done_drops_the_measurements(unplug: str) -> None:
    car = _virtual_car()
    _measure(car, _at(5, 10))
    if unplug == "track_charger_plugged":  # an unplug seen only after unavailable or a restart
        car.engine.charger_plugged = True
    car.run(_at(5, 20), getattr(car.engine, unplug), "disconnected", settings={"battery_level": 92.0}, status="disconnected")
    assert car.engine.charging_loss_db["virtual_soc_power_pending"] == []


def test_measurements_waiting_for_the_end_survive_a_restart() -> None:
    waiting = _waiting([(103.0, 2.4)])
    database = {"segments": [], "virtual_soc_power_pending": waiting, "segment_version": 2}
    car = Car(_at(5, 0), options=VIRTUAL, databases={"charging_loss": database}, settings={"battery_level": 40.0})
    assert car.engine.charging_loss_db["virtual_soc_power_pending"] == waiting
    assert car.engine.soc_power_model["status"] == "no_data"  # not part of the curve yet


def test_measurements_from_before_a_long_gap_are_not_labelled() -> None:
    """An unplug nobody saw (the charger unavailable, Home Assistant down): the meter since then says nothing about how
    far the car was from full, as it may have driven and charged elsewhere."""
    done = 1_760_100_000.0
    old = _waiting([(100.0, 2.4)], end=done - 20 * 3600)
    new = _waiting([(103.0, 2.4)], end=done)
    assert [sample["soc"] for sample in virtual_samples_from_done([*old, *new], 104.0, 100.0, 0.1, done)] == [pytest.approx(89.0)]
    assert virtual_samples_from_done(old, 104.0, 100.0, 0.1, done) == []  # also when the done itself is that much later


def test_a_meter_that_started_over_between_two_measurements_drops_them() -> None:
    """A daily meter: it is back at 0 at midnight and may pass the old value again before the next measurement."""
    car = _virtual_car()
    _measure(car, _at(5, 10), meter="5.0")
    for minute, meter in ((40, "8.0"), (45, "0.1")):  # no measurements: CJP does not ask for full current
        _measure(car, _at(5, minute), meter=meter, amps=(10, 0, 0))
    assert car.engine.charging_loss_db["virtual_soc_power_pending"] == []


def test_a_done_under_the_charger_test_keeps_the_measurements() -> None:
    car = _virtual_car()
    _measure(car, _at(5, 10))

    def job() -> None:
        car.engine.charger_action = "charge"
        car.engine.charger_hold_active = lambda: True
        car.engine.complete_virtual_charge_power()

    car.run(_at(5, 20), job, settings={"battery_level": 92.0}, states={"sensor.charger_kwh": "100.1"})
    assert len(car.engine.charging_loss_db["virtual_soc_power_pending"]) == 1


def test_the_reset_of_an_unplugged_cars_level_drops_the_measurements() -> None:
    car = _virtual_car()
    _measure(car, _at(5, 10))
    car.run(_at(5, 20), car.engine.ready_to_charge, settings={"battery_level": 92.0}, status="disconnected")
    assert car.engine.charging_loss_db["virtual_soc_power_pending"] == []


def _learned(engine) -> None:
    engine.soc_power_model = _model({50: 3.0, 60: 0.8, 70: 0.8, 80: 0.8, 90: 0.8})


@pytest.mark.parametrize("learning", [False, True])
@pytest.mark.parametrize(("curve", "power", "sent"), [
    (None, 100.0, 0),  # nothing learned: a low power may come from a wrongly entered level
    ([(61, 3.14), (63, 3.14), (71, 2.4), (73, 2.4)], 100.0, 0),  # the end of the curve is not learned yet
    (TAPER, 800.0, 0),  # the car draws this somewhere between here and full: the entered level may be too low
    (TAPER, 100.0, 1),  # less than the car ever draws while charging
])
def test_a_slow_notice_for_a_virtual_ev_only_below_everything_on_its_curve(
    learning: bool, curve: list | None, power: float, sent: int,
) -> None:
    """User decision: the entered level may be wrong, so the learned curve is used for this, not shown as a notice."""
    settings = {"battery_level": 30.0, "learn_soc_charge_power": learning}
    car = Car(_at(5, 0), options={**VIRTUAL, "charging_phases": 1.0, "battery_size": 10.0}, settings=settings)

    def setup(engine) -> None:
        engine.current_charging_amps = [16, 0, 0]
        engine.soc_power_model = build_virtual_soc_power_model(_sessions(curve) if curve else [])

    kwargs = {"status": "charging", "power": power, "settings": settings, "departure": _at(6, 0), "level": 30.0, "setup": setup}
    notices = _charge(car, _at(5, 0), **kwargs) + _charge(car, _at(5, 10), **kwargs)
    assert len(notices) == sent


@pytest.mark.parametrize(("ends", "power", "sent"), [
    ([0.59, 0.39, 0.33], 340.0, 0),  # the last minutes of this car: under the 90-100 % average, but how it ends
    ([0.59, 0.39, 0.33], 150.0, 1),
    ([], 340.0, 1),  # no end seen yet: only the curve to go by
])
def test_the_cars_usual_end_is_no_slow_charging(ends: list, power: float, sent: int) -> None:
    settings = {"battery_level": 30.0}
    car = Car(_at(5, 0), options={**VIRTUAL, "charging_phases": 1.0, "battery_size": 10.0}, settings=settings)

    def setup(engine) -> None:
        engine.current_charging_amps = [16, 0, 0]
        engine.charging_loss_db["virtual_charge_end_kw"] = list(ends)
        engine.soc_power_model = build_virtual_soc_power_model(_sessions(TAPER))

    kwargs = {"status": "charging", "power": power, "settings": settings, "departure": _at(6, 0), "level": 30.0, "setup": setup}
    assert len(_charge(car, _at(5, 0), **kwargs) + _charge(car, _at(5, 10), **kwargs)) == sent


def test_the_end_of_the_curve_is_known_when_its_own_charges_are_measured() -> None:
    """Also when a lower level is slower and carries up to 90-100 %, and for the phases charged on now."""
    samples = _sessions([(81, 0.5), (83, 0.5), (91, 0.8), (93, 0.8)])
    model = build_virtual_soc_power_model(samples)
    assert next(row for row in model["bands"] if row["soc_start"] == 90)["source"] == "carried"
    assert virtual_slowest_known_kw(model, 1) == 0.45
    assert virtual_slowest_known_kw(model, 3) is None


def test_the_plan_counts_on_the_learned_curve() -> None:
    car = _virtual_car()
    timestamp = _at(12, 0)

    def capacity(enabled: bool, level: float) -> float:
        def job() -> float:
            _learned(car.engine)
            car.engine.price_period_end = lambda _timestamp: timestamp + datetime.timedelta(hours=1)
            return car.engine.period_charge_capacity(timestamp, level)[1]

        return car.run(timestamp, job, settings={"battery_level": level, "learn_soc_charge_power": enabled}).value

    assert capacity(False, 80.0) == pytest.approx(COMMANDED)
    assert capacity(True, 80.0) == pytest.approx(0.8)
    assert 0.8 < capacity(True, 20.0) < COMMANDED + 1e-9


@pytest.mark.parametrize(("curve", "max_level", "learning", "hours"), [
    ({80: 0.8, 90: 0.8}, 90.0, False, 1),  # from 90 to 100 % of 10 kWh: under an hour at full power
    ({80: 0.8, 90: 0.8}, 90.0, True, 2),  # two at the learned 0.8 kW
    # 1.5 kW from 80 % and 0.5 kW from 90 %: 0.6 h and 1.9 h, so three. The first hour's power for all would give two
    ({80: 1.5, 90: 0.5}, 80.0, True, 3),
])
def test_the_part_of_a_trip_above_the_max_level_gets_the_hours_the_curve_needs(curve: dict, max_level: float, learning: bool, hours: int) -> None:
    now = _at(1, 0)
    settings = {
        "battery_level": max_level, "learn_soc_charge_power": learning, "max_recommended_charge_limit_battery_level": max_level,
        "trip_date_time": _at(14, 0), "trip_homecoming_date_time": _at(20, 0), "trip_charge_procent": 100.0,
    }
    options = {**VIRTUAL, "charging_phases": 1.0, "battery_size": 10.0}
    car = Car(now, options=options, settings=settings, status="awaiting_start", port="on")
    car.engine.soc_power_model = _model(curve)
    car.run(now, car.engine.charge_if_needed, True)
    planned = [hour for hour in car.engine.charge_hours.values() if isinstance(hour, dict) and hour.get("trip") and hour.get("kWh", 0.0) > 0.0]
    assert len(planned) == hours
    if learning:
        needed = car.run(now, car.engine.percentage_to_kwh, 100.0 - max_level, True, settings=settings).value
        assert sum(hour["kWh"] for hour in planned) >= needed - 0.05


def _trip_above_max(*, virtual: bool, learning: bool, quarters: bool = False, extra: dict | None = None) -> tuple[Car, dict, float]:
    """20 % above the max level of 10 kWh for a trip at 14:00 (charging done 2 hours before), planned at 01:00 with cheap
    night hours. Returns the car, the booked kWh per price interval and the kWh needed."""
    now = _at(1, 0)
    settings = {
        "learn_soc_charge_power": learning, "max_recommended_charge_limit_battery_level": 80.0,
        "trip_date_time": _at(14, 0), "trip_homecoming_date_time": _at(20, 0), "trip_charge_procent": 100.0, **(extra or {}),
    }
    if virtual:
        settings["battery_level"] = 80.0
    options = {**(VIRTUAL if virtual else {}), "charging_phases": 1.0, "battery_size": 10.0}
    car = Car(now, options=options, settings=settings, status="awaiting_start", port="on", level=80)
    car.engine.soc_power_model = _model({80: 0.8, 90: 0.8})
    snap = _snap(now, settings=settings, status="awaiting_start", port="on", level=80)
    if quarters:
        prices = snap.price_data["attributes"]["sensor.price"]
        for key in ("raw_today", "raw_tomorrow"):
            prices[key] = _quarters(prices[key])
        assert car.engine.run_job(snap, car.engine.update_grid_prices).error is None
        quarter_prices = car.run(now, car.engine.get_grid_prices, settings=settings).value
        assert _at(9, 15) in quarter_prices, sorted(quarter_prices)[:8]
    result = car.engine.run_job(snap, car.engine.charge_if_needed, True)
    assert result.error is None, result.error
    booked = {
        stamp: hour["kWh"] for stamp, hour in car.engine.charge_hours.items()
        if isinstance(stamp, datetime.datetime) and hour.get("trip") and hour.get("kWh", 0.0) > 0.0
    }
    needed = car.run(now, car.engine.percentage_to_kwh, 20.0, True, settings=settings).value
    return car, booked, needed


@pytest.mark.parametrize("virtual", [False, True])
def test_the_hours_above_the_max_level_are_the_last_before_departure(virtual: bool) -> None:
    """With and without a car integration: the part above the max level is charged right before the departure, so the
    battery does not stand full for long. 2.1 kWh at 0.8 kW is three hours, 09:00-12:00, not the cheap night."""
    _, booked, needed = _trip_above_max(virtual=virtual, learning=True)
    assert sorted(stamp.hour for stamp in booked) == [9, 10, 11], booked
    assert sum(booked.values()) == pytest.approx(needed, abs=0.05)


@pytest.mark.parametrize("virtual", [False, True])
def test_on_15_minute_prices_the_last_quarters_before_departure_are_booked(virtual: bool) -> None:
    """Not one quarter in each of many hours: the quarters that follow each other up to 12:00."""
    _, booked, needed = _trip_above_max(virtual=virtual, learning=True, quarters=True)
    stamps = sorted(booked)
    assert sum(booked.values()) == pytest.approx(needed, abs=0.05)
    assert stamps == [stamps[0] + datetime.timedelta(minutes=15 * index) for index in range(len(stamps))], booked
    assert stamps[-1] == _at(11, 45)


@pytest.mark.parametrize("quarters", [False, True])
def test_with_the_learning_off_the_hour_before_departure_holds_it(quarters: bool) -> None:
    """At full power the 2.1 kWh are in the last hour, on hourly and on 15 minute prices."""
    _, booked, needed = _trip_above_max(virtual=False, learning=False, quarters=quarters)
    assert sum(booked.values()) == pytest.approx(needed, abs=0.05)
    assert {stamp.hour for stamp in booked} == {11}, booked


def _offered_to_the_selection(car: Car, now: datetime.datetime) -> list:
    offered: list = []
    choose = car.engine.slots_for_the_charging_curve

    def spy(candidates, *args, **kwargs):
        offered.append(list(candidates))
        return choose(candidates, *args, **kwargs)

    car.engine.slots_for_the_charging_curve = spy
    car.run(now, car.engine.charge_if_needed, True)
    car.engine.slots_for_the_charging_curve = choose
    return offered


def test_a_trip_after_the_same_days_work_offers_every_period_once() -> None:
    """The hours from the homecoming to the trip came both from the homecoming and from the hours after the last charging
    hour: a period chosen twice counted its energy twice and its cost twice in the trip's total."""
    now = _at(6, 30)
    settings = {
        **_workday(datetime.time(7, 0)), "workday_homecoming_thursday": datetime.time(16, 0),
        "battery_level": 80.0, "learn_soc_charge_power": True, "max_recommended_charge_limit_battery_level": 80.0,
        "trip_date_time": _at(18, 0), "trip_homecoming_date_time": _at(22, 0), "trip_charge_procent": 100.0,
    }
    car = Car(now, options={**VIRTUAL, "charging_phases": 1.0, "battery_size": 10.0}, settings=settings, status="awaiting_start", port="on", level=80)
    car.engine.soc_power_model = _model({80: 0.8, 90: 0.8})
    offered = _offered_to_the_selection(car, now)
    assert offered
    for candidates in offered:
        assert len(candidates) == len(set(candidates)), candidates


def test_the_hours_right_before_a_trip_are_offered_also_when_it_is_planned_days_ahead() -> None:
    """Planned two days before, the walk back counted 48 hours, most of them dropped for the work day, and never came to
    the hours between the last charging hour and the departure."""
    now = _at(5, 0, DAY - datetime.timedelta(days=1))
    friday = DAY + datetime.timedelta(days=1)
    settings = {
        **_workday(datetime.time(7, 0)), "workday_homecoming_thursday": datetime.time(16, 0),
        "battery_level": 90.0, "learn_soc_charge_power": True, "max_recommended_charge_limit_battery_level": 90.0,
        "trip_date_time": _at(8, 0, friday), "trip_homecoming_date_time": _at(20, 0, friday), "trip_charge_procent": 100.0,
    }
    car = Car(now, options={**VIRTUAL, "charging_phases": 1.0, "battery_size": 75.0}, settings=settings, status="awaiting_start", port="on", level=90)
    car.engine.soc_power_model = _model({90: 0.5})
    offered = _offered_to_the_selection(car, now)
    assert offered
    for hour in (6, 7):
        assert _at(hour, 0, friday) in offered[0], (hour, sorted(offered[0])[-4:])
    assert min(offered[0]) >= _at(16, 0), min(offered[0])


def test_a_period_with_no_capacity_is_not_chosen() -> None:
    """Load balancing gives nothing in it: there is nothing to book."""
    car = _virtual_car(battery_size=10.0)
    now = _at(12, 0)

    def job() -> list:
        car.engine.soc_power_model = _model({90: 0.8})
        car.engine.price_period_end = lambda timestamp: timestamp + datetime.timedelta(hours=1)
        full = car.engine.hour_kwh_capacity
        car.engine.hour_kwh_capacity = lambda timestamp: 0.0 if timestamp.hour == 13 else full(timestamp)
        try:
            return car.engine.slots_for_the_charging_curve([_at(13, 0), _at(12, 0), _at(14, 0), _at(15, 0)], {}, 90.0, 100.0)
        finally:
            car.engine.hour_kwh_capacity = full

    slots = car.run(now, job, settings={"battery_level": 90.0, "learn_soc_charge_power": True}).value
    assert [slot.hour for slot in slots] == [12, 14]


@pytest.mark.parametrize(("booked", "chosen"), [
    ({}, [13, 12]),  # 0.8 kWh and the 20 minutes left of the current hour
    ({13: 0.8}, [13, 12, 14]),  # the first choice is full already
])
def test_hours_are_taken_until_what_they_have_left_reaches_the_level(booked: dict, chosen: list) -> None:
    """From 90 to 100 % of 10 kWh at 0.8 kW, at 12:40: an hour that is partly over or already booked gives less."""
    car = _virtual_car(battery_size=10.0)
    now = _at(12, 40)

    def job() -> list:
        car.engine.soc_power_model = _model({80: 0.8, 90: 0.8})
        car.engine.price_period_end = lambda timestamp: timestamp + datetime.timedelta(hours=1)
        charge_hours = {_at(hour, 0): {"kWh": kwh} for hour, kwh in booked.items()}
        return car.engine.slots_for_the_charging_curve([_at(13, 0), _at(12, 0), _at(14, 0), _at(15, 0)], charge_hours, 90.0, 100.0)

    slots = car.run(now, job, settings={"battery_level": 90.0, "learn_soc_charge_power": True}).value
    assert [slot.hour for slot in slots] == chosen


@pytest.mark.parametrize("virtual", [True, False])
def test_a_long_charge_above_the_max_level_does_not_reach_back_before_the_work_day(virtual: bool) -> None:
    """10 % of 75 kWh at 0.5 kW takes 16 hours, back from a trip on Friday morning: not the hours the car is at work on
    Thursday, nor those before it, whose energy the drive would use."""
    now = _at(1, 0)
    friday = DAY + datetime.timedelta(days=1)
    settings = {
        **_workday(datetime.time(7, 0)), "workday_homecoming_thursday": datetime.time(16, 0),
        "battery_level": 90.0, "learn_soc_charge_power": True, "max_recommended_charge_limit_battery_level": 90.0,
        "trip_date_time": _at(8, 0, friday), "trip_homecoming_date_time": _at(20, 0, friday), "trip_charge_procent": 100.0,
    }
    options = {**(VIRTUAL if virtual else {}), "charging_phases": 1.0, "battery_size": 75.0}
    car = Car(now, options=options, settings=settings, status="awaiting_start", port="on", level=90)
    car.engine.soc_power_model = {"bands": [{"phases": 1, "soc_start": 90, "soc_end": 100, "cap_kw": 0.5}]}
    offered: list = []
    choose = car.engine.slots_for_the_charging_curve

    def spy(candidates, *args, **kwargs):
        offered.extend(candidates)
        return choose(candidates, *args, **kwargs)

    car.engine.slots_for_the_charging_curve = spy
    car.run(now, car.engine.charge_if_needed, True)
    # the part above the max level (the rest of the trip is planned as before, also before the work day)
    assert offered
    assert min(offered) >= _at(16, 0), min(offered)


def test_the_learned_curve_is_saved_loaded_and_published() -> None:
    samples = _sessions(TAPER)
    database = {"segments": [], "virtual_soc_power_charges": samples, "segment_version": 2}
    car = Car(_at(5, 0), options=VIRTUAL, databases={"charging_loss": database}, settings={"battery_level": 40.0})
    result = car.run(_at(5, 5), car.engine.publish_soc_power_model)
    assert result.states["soc_charging_power_model"] == "ready"
    published = {row["soc_start"]: row["cap_kw"] for row in result.attributes["soc_charging_power_model"]["bands"]}
    assert (published[0], published[70], published[90]) == (2.83, 2.16, 0.54)


def test_the_curve_of_a_virtual_ev_can_be_reset() -> None:
    database = {
        "segments": [], "virtual_soc_power_charges": _sessions(TAPER), "virtual_soc_power_pending": _waiting([(103.0, 2.4)]),
        "virtual_charge_end_kw": [0.6], "segment_version": 2,
    }
    car = Car(_at(5, 0), options=VIRTUAL, databases={"charging_loss": database}, settings={"battery_level": 40.0})
    assert car.engine.soc_power_model["status"] == "ready"
    result = car.run(_at(5, 5), car.engine.reset_virtual_charging_curve)
    assert car.engine.soc_power_model["status"] == "no_data"
    assert [car.engine.charging_loss_db[key] for key in ("virtual_soc_power_charges", "virtual_soc_power_pending", "virtual_charge_end_kw")] == [[], [], []]
    assert result.states["soc_charging_power_model"] == "no_data"
    assert "charging_loss" in result.db_saves


def test_a_car_with_its_integration_never_reads_the_virtual_measurements() -> None:
    database = {"segments": [], "virtual_soc_power_charges": _sessions(TAPER), "segment_version": 2}
    car = Car(_at(5, 0), databases={"charging_loss": database}, level=40)
    assert car.engine.soc_power_model["status"] == "no_data"
    car.run(_at(5, 10), car.engine.record_virtual_charge_power)
    car.run(_at(5, 15), car.engine.complete_virtual_charge_power)
    assert car.engine.charging_loss_db.get("virtual_soc_power_pending") == []
    assert len(car.engine.charging_loss_db["virtual_soc_power_charges"]) == len(database["virtual_soc_power_charges"])
