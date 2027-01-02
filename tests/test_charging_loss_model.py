"""Charging loss per power: segments between changes of the battery level, the model, the sensor."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.loss import (
    LOSS_GROUP_SIZE,
    _outlier_segments,
    find_segments,
    find_statistics_segments,
    fit_model,
    merge_segments,
    resample_steps,
)

from .engine_helpers import DAY, OPTIONS, TEXTS, snapshot

BATTERY = 75.0
P0, C1, C3 = 0.2, 0.07, 0.06  # the "true" car the sessions are simulated with


def _session(start: float, kw: float, phases: int, hours: float, soc: float = 20.0, poll: float = 40.0):
    """A charging session of the simulated car: battery level polled with a delay, meter every minute."""
    share = P0 / kw + (C3 if phases == 3 else C1)
    battery_kw = kw * (1 - share)
    soc_rows, meter_rows, power_rows = [(start - 600, soc)], [], []
    level, t, kwh = soc, start, 1000.0
    next_soc = int(level) + 1
    while t <= start + hours * 3600:
        meter_rows.append((t, round(kwh, 2)))
        level_now = soc + battery_kw * (t - start) / 3600 / BATTERY * 100
        while level_now >= next_soc:
            crossed = start + (next_soc - soc) / 100 * BATTERY / battery_kw * 3600
            soc_rows.append((crossed + poll, float(next_soc)))
            next_soc += 1
        t += 60
        kwh += kw / 60
    end = t
    power_rows = [(s, kw * 1000, kw * 990, kw * 1010) for s in range(int(start - start % 300), int(end), 300)]
    # after the session: both report once more
    soc_rows.append((end + 900, float(next_soc - 1)))
    meter_rows.append((end + 900, round(kwh, 2)))
    return sorted(set(soc_rows)), meter_rows, power_rows


def _segments(kw: float, phases: int, hours: float, start: float = 1_760_000_000.0):
    soc, meter, power = _session(start, kw, phases, hours)
    return find_segments(soc, meter, power, [], BATTERY, 3)


def test_segments_match_the_simulated_loss() -> None:
    segments = _segments(11.04, 3, 3)
    assert segments
    expected = P0 / 11.04 + C3
    for segment in segments:
        assert segment["phases"] == 3
        assert segment["soc_delta"] >= 3
        assert segment["loss"] == pytest.approx(expected, abs=0.01)
        assert segment["kw"] == pytest.approx(11.04, rel=0.01)

def test_raw_segments_include_confirmed_phases_and_power_stability() -> None:
    start = 1_760_000_000.0
    soc, meter, power = _session(start, 11.04, 3, 3)
    phases = [[(start - 600, 16.0)] for _ in range(3)]

    segments = find_segments(soc, meter, power, phases, BATTERY, 3)

    assert segments
    assert all(segment["phase_observed"] for segment in segments)
    assert all(segment["power_max_w"] - segment["power_min_w"] <= segment["kw"] * 100 for segment in segments)


def _phase_segments(commanded: list[list[tuple[float, float]]], kw: float = 11.04, voltage: float | None = 230.0):
    start = 1_760_000_000.0
    soc, meter, power = _session(start, kw, 3 if kw > 3.8 else 1, 3)
    segments = find_segments(soc, meter, power, commanded, BATTERY, 3, voltage=voltage)
    assert segments
    return start, segments


def _observed(commanded_amps: float, kw: float = 11.04, phases_commanded: int = 3, voltage: float | None = 230.0) -> list[bool]:
    start = 1_760_000_000.0 - 600
    commanded = [[(start, commanded_amps if i < phases_commanded else 0.0)] for i in range(3)]
    return [segment["phase_observed"] for segment in _phase_segments(commanded, kw, voltage)[1]]


def test_phases_are_observed_when_the_measured_power_fits_the_commanded_current() -> None:
    assert all(_observed(16.0))  # 3 x 16 A x 230 V = 11.04 kW


def test_a_taper_below_the_commanded_power_is_still_observed() -> None:
    """The car takes less than commanded (a taper): that is what the model learns, so it must not be thrown away."""
    assert all(_observed(16.0, kw=6.0))


def test_power_above_what_the_commanded_phases_can_give_is_not_observed() -> None:
    """Commanded 6 A on 3 phases (4.1 kW) while 11 kW were measured: the car charged by itself or on more than commanded."""
    assert not any(_observed(6.0))


def test_the_margin_is_15_percent_above_the_commanded_power() -> None:
    # 11.04 kW measured: 3 x 14.2 A x 230 V x 1.15 = 11.27 kW is enough, 3 x 13.5 A x 230 V x 1.15 = 10.71 kW is not
    assert all(_observed(14.2))
    assert not any(_observed(13.5))


def test_one_commanded_phase_cannot_explain_a_three_phase_power_and_the_segment_gets_the_inferred_phases() -> None:
    start, segments = _phase_segments([[(1_760_000_000.0 - 600, 16.0 if i == 0 else 0.0)] for i in range(3)])
    assert all(not segment["phase_observed"] for segment in segments)
    assert all(segment["phases"] == 3 for segment in segments)  # 11 kW is more than 1 phase can give: inferred, not commanded
    assert start


def test_the_commanded_current_is_averaged_over_the_window_by_time_not_by_its_highest_value() -> None:
    from custom_components.cable_juice_planner.engine.loss import _commanded_amps  # noqa: PLC0415

    series = [[(0.0, 6.0), (100.0, 16.0)] for _ in range(3)]
    assert _commanded_amps(series, 0.0, 200.0) == pytest.approx(11.0)
    assert _commanded_amps(series, 100.0, 200.0) == pytest.approx(16.0)  # the value in force at the start counts
    assert _commanded_amps(series, 0.0, 100.0) == pytest.approx(6.0)
    assert _commanded_amps([], 0.0, 100.0) is None
    assert _commanded_amps([[(0.0, 6.0)], []], 0.0, 100.0) is None
    assert _commanded_amps(series, 50.0, 50.0) is None  # no window
    assert _commanded_amps([[(50.0, 6.0)]] * 3, 0.0, 100.0) is None  # nothing commanded yet at the start


def test_a_current_that_changes_inside_a_segment_is_weighted_by_time() -> None:
    """6 A, then 16 A part way through the same segment: the time-weighted mean decides, not the highest value."""
    start = 1_760_000_000.0
    soc, meter, power = _session(start, 11.04, 3, 3)
    segment = max(find_segments(soc, meter, power, [], BATTERY, 3), key=lambda s: s["end"] - s["start"])

    def observed(fraction_at_6_amps: float) -> bool:
        change = segment["start"] + fraction_at_6_amps * (segment["end"] - segment["start"])
        commanded = [[(segment["start"] - 600, 6.0), (change, 16.0)] for _ in range(3)]
        found = [s for s in find_segments(soc, meter, power, commanded, BATTERY, 3, voltage=230.0) if s["start"] == segment["start"]]
        assert len(found) == 1
        return found[0]["phase_observed"]

    assert observed(0.1)  # a mean of 15 A: 3 x 15 A x 230 V x 1.15 = 11.9 kW covers the measured 11 kW
    assert not observed(0.4)  # a mean of 12 A: 9.5 kW does not (the highest value, 16 A, would have passed it)


def test_without_a_voltage_the_commanded_phases_are_trusted_as_before() -> None:
    assert all(_observed(6.0, voltage=None))


def test_the_engine_gives_the_grid_voltage_to_the_segments() -> None:
    """End to end: the stored power segments of a session whose power the commanded current cannot explain are dropped."""

    def stored(commanded_amps: float) -> list:
        engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
        snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)))
        assert engine.run_job(snap, engine.startup, {}).error is None
        start = snap.now.timestamp() - 86400
        soc, meter, power = _session(start, 11.04, 3, 3)
        phases = [[(start - 600, commanded_amps)] for _ in range(3)]
        result = engine.run_job(snap, engine.charging_loss_update, {"soc": soc, "meter": meter, "power": power, "phases": phases})
        assert result.error is None, result.error
        return engine.charging_loss_db["soc_power_segments"]

    assert stored(16.0)  # fits: kept for the charging power model
    assert stored(6.0) == []  # 11 kW cannot be 3 x 6 A: the phases are not observed


def test_variable_power_is_still_a_segment() -> None:
    soc, meter, power = _session(1_760_000_000.0, 11.04, 3, 2)
    # Solar surplus can vary the power substantially during one charging session.
    middle = power[len(power) // 2][0]
    power = [(s, m / 2, lo / 2, hi / 2) if s >= middle else (s, m, lo, hi) for s, m, lo, hi in power]
    segments = find_segments(soc, meter, power, [], BATTERY, 3)
    assert any(segment["start"] < middle < segment["end"] for segment in segments)


def test_isolated_low_power_outlier_does_not_break_a_segment() -> None:
    soc, meter, power = _session(1_760_000_000.0, 11.04, 3, 2)
    middle = power[len(power) // 2][0]
    power = [(start, 900.0, 500.0, 1300.0) if start == middle else (start, mean, low, high) for start, mean, low, high in power]
    assert any(segment["start"] < middle < segment["end"] for segment in find_segments(soc, meter, power, [], BATTERY, 3))


def test_sustained_low_power_breaks_a_segment() -> None:
    soc, meter, power = _session(1_760_000_000.0, 11.04, 3, 2)
    middle = power[len(power) // 2][0]
    power = [
        (start, 900.0, 500.0, 1300.0) if middle <= start < middle + 600 else (start, mean, low, high)
        for start, mean, low, high in power
    ]
    assert not any(segment["start"] < middle < segment["end"] for segment in find_segments(soc, meter, power, [], BATTERY, 3))


def test_no_segment_before_both_have_reported_after_it() -> None:
    soc, meter, power = _session(1_760_000_000.0, 11.04, 3, 2)
    last_change = soc[-2][0]
    # the meter has not reported since: the last segment must wait
    meter = [row for row in meter if row[0] < last_change - 120]
    assert all(segment["end"] < meter[-1][0] for segment in find_segments(soc, meter, power, [], BATTERY, 3))


def test_model_finds_the_fixed_share_and_the_chargers_loss() -> None:
    start = 1_760_000_000.0
    segments = []
    for offset, (kw, phases, hours) in enumerate([(11.04, 3, 3), (4.14, 3, 4), (1.38, 1, 9), (2.3, 1, 6)]):
        segments += _segments(kw, phases, hours, start + offset * 86400)
    model = fit_model(segments, 0.05)
    assert model["status"] == "model"
    assert model["p0"] == pytest.approx(P0, abs=0.05)
    assert model["c"][3] == pytest.approx(C3, abs=0.015)
    assert model["c"][1] == pytest.approx(C1, abs=0.02)


def test_noisy_real_measurements_refit_when_a_loss_reaches_zero() -> None:
    """A constrained fit must refit P0, not clip negative phase losses afterwards."""
    battery_kwh_per_percent = 0.69
    measurements = [
        (1.4, 1, 0.705, "< 2,5 kW"),
        (3.2, 1, 0.743, "2,5-4 kW"),
        (5.5, 3, 0.758, "4-7 kW"),
        (11.5, 3, 0.683, "> 7 kW"),
    ]
    segments = []
    for index, (kw, phases, kwh_per_percent, group) in enumerate(measurements):
        soc_delta = 10.0
        kwh = kwh_per_percent * soc_delta
        kwh_battery = battery_kwh_per_percent * soc_delta
        segments.append({
            "start": 1_760_000_000.0 + index * 86400,
            "end": 1_760_000_000.0 + index * 86400 + kwh / kw * 3600,
            "hours": kwh / kw, "kwh": kwh, "kwh_battery": kwh_battery,
            "soc_delta": soc_delta, "kw": kw, "phases": phases,
            "loss": 1 - kwh_battery / kwh, "source": "history", "group": group,
        })

    model = fit_model(segments, 0.05)

    def squared_error(p0, c1, c3):
        return sum(
            (segment["kwh"] - segment["kwh_battery"] - p0 * segment["hours"]
             - segment["kwh"] * (c3 if segment["phases"] == 3 else c1)) ** 2
            for segment in segments
        )

    assert model["p0"] >= 0 and model["c"][1] >= 0 and model["c"][3] >= 0
    assert squared_error(model["p0"], model["c"][1], model["c"][3]) < squared_error(0.36, 0.0, 0.0)
    assert model["p0"] < 0.36


@pytest.mark.parametrize(("outlier_index", "share_deviation"), [
    (0, -0.35), (0, 0.35), (3, -0.35), (3, 0.35),
    (6, -0.35), (6, 0.35), (9, -0.35), (9, 0.35),
])
def test_isolated_high_or_low_loss_outlier_is_ignored(outlier_index: int, share_deviation: float) -> None:
    segments = []
    for kw, phases in ((1.38, 1), (2.3, 1), (4.14, 3), (11.04, 3)):
        for _ in range(3):
            hours = 2.0
            kwh = kw * hours
            share = P0 / kw + (C3 if phases == 3 else C1)
            kwh_battery = kwh * (1 - share)
            segments.append({
                "start": 1_760_000_000.0 + len(segments) * 86400,
                "end": 1_760_000_000.0 + len(segments) * 86400 + hours * 3600,
                "hours": hours, "kwh": kwh, "kwh_battery": kwh_battery,
                "soc_delta": kwh_battery / BATTERY * 100, "kw": kw, "phases": phases,
                "loss": share, "source": "history",
                "group": "< 2,5 kW" if kw < 2.5 else "2,5-4 kW" if kw < 4 else "4-7 kW" if kw < 7 else "> 7 kW",
            })

    outlier = segments[outlier_index]
    outlier["kwh_battery"] = outlier["kwh"] * (1 - outlier["loss"] - share_deviation)
    outlier["loss"] = 1 - outlier["kwh_battery"] / outlier["kwh"]

    accepted, rejected = _outlier_segments(segments)
    model = fit_model(segments, 0.05)

    assert rejected == [outlier]
    assert len(accepted) == len(segments) - 1
    assert model["p0"] == pytest.approx(P0, abs=0.05)
    assert model["c"][1] == pytest.approx(C1, abs=0.02)
    assert model["c"][3] == pytest.approx(C3, abs=0.02)


def test_model_fallbacks() -> None:
    assert fit_model([], 0.05) == {"status": "no_data", "p0": 0.0, "c": {1: 0.05, 3: 0.05}}
    one = fit_model(_segments(11.04, 3, 3), 0.05)
    assert one["status"] == "one_group"
    assert one["c"][1] == one["c"][3] == pytest.approx(P0 / 11.04 + C3, abs=0.01)


def test_merge_skips_the_same_charging_and_keeps_the_newest_per_group() -> None:
    first = _segments(11.04, 3, 3)
    assert merge_segments(first, first) == first
    many = []
    for day in range(LOSS_GROUP_SIZE + 5):
        many += _segments(11.04, 3, 1, 1_760_000_000.0 + day * 86400)
    merged = merge_segments([], many)
    assert len(merged) == LOSS_GROUP_SIZE
    assert merged[-1]["start"] == max(s["start"] for s in many)


def test_statistics_segments_from_variable_power_hours() -> None:
    kw, share = 11.04, P0 / 11.04 + C3
    powers = [8.0, 10.0, 12.0, 14.0]
    hours = []
    soc = 20.0
    for h, power_kw in enumerate(powers):
        soc_mid = soc + power_kw * (1 - share) / BATTERY * 50
        hours.append({
            "start": 1_760_000_000.0 + h * 3600, "power_mean": power_kw * 1000,
            "power_min": 0.0, "power_max": (power_kw + 2) * 1000,
            "kwh": power_kw, "soc": soc_mid,
        })
        soc += power_kw * (1 - share) / BATTERY * 100
    # an hour where the charging stopped ends the run
    hours.append({"start": hours[-1]["start"] + 3600, "power_mean": 0.0, "power_min": 0.0, "power_max": kw * 1000, "kwh": 0.0, "soc": soc})
    segments = find_statistics_segments(hours, BATTERY, 3)
    assert len(segments) == 1
    assert segments[0]["source"] == "statistics"
    assert segments[0]["loss"] == pytest.approx(share, abs=0.005)
    assert segments[0]["hours"] == pytest.approx(3)


def test_statistics_power_segments_need_steady_hours_and_certain_phases() -> None:
    from custom_components.cable_juice_planner.engine.loss import find_statistics_power_segments

    def hour(i: int, kwh: float, soc: float, pmin: float = 5000.0) -> dict:
        return {"start": 1_760_000_000.0 + i * 3600, "power_mean": kwh * 1000, "power_min": pmin, "power_max": kwh * 1000 + 100, "kwh": kwh, "soc": soc}

    steady = [hour(0, 6.0, 40.0), hour(1, 6.0, 50.0), hour(2, 6.0, 60.0)]
    one = find_statistics_power_segments(steady, BATTERY, 1)
    assert len(one) == 2 and one[0]["phases"] == 1 and one[0]["source"] == "statistics"
    assert not one[0]["phase_observed"]
    assert find_statistics_power_segments(steady, BATTERY, 3)[0]["phases"] == 3
    low = [hour(0, 3.0, 40.0), hour(1, 3.0, 50.0)]
    assert find_statistics_power_segments(low, BATTERY, 3) == []
    assert find_statistics_power_segments([hour(0, 6.0, 40.0), hour(1, 6.0, 50.0, pmin=0.0)], BATTERY, 1) == []
    assert find_statistics_power_segments([hour(0, 6.0, 40.0), hour(2, 6.0, 50.0)], BATTERY, 1) == []
    assert find_statistics_power_segments([hour(0, 6.0, 40.0), hour(1, 6.0, 41.0)], BATTERY, 1) == []


def test_old_segments_are_invalidated_for_backfill() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)))
    old_database = {"segments": [{"start": 1.0}], "backfilled": True}
    result = engine.run_job(snap, engine.startup, {"charging_loss": old_database})
    assert result.error is None, result.error
    assert engine.charging_loss_db["segments"] == []
    assert not engine.charging_loss_backfilled()
    assert engine.charging_loss_db["segment_version"] == 2


def test_resample_holds_the_value_until_the_next_reading() -> None:
    rows = resample_steps([(0.0, 1000.0), (700.0, 2000.0)], 0.0, 1200.0)
    assert [r[0] for r in rows] == [0.0, 300.0, 600.0, 900.0]
    assert rows[1][1:] == (1000.0, 1000.0, 1000.0)
    assert rows[2][2:] == (1000.0, 2000.0)
    assert rows[3][1] == 2000.0


def test_engine_job_publishes_the_model() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)))
    assert engine.run_job(snap, engine.startup, {}).error is None
    start = 1_760_000_000.0
    data = {"soc": [], "meter": [], "power": [], "phases": [], "backfill": True}
    for offset, (kw, phases, hours) in enumerate([(11.04, 3, 3), (4.14, 3, 4), (1.38, 1, 9)]):
        soc, meter, power = _session(start + offset * 86400, kw, phases, hours)
        data["soc"] += soc
        data["meter"] += [(t, v + offset * 1000) for t, v in meter]
        data["power"] += power
    result = engine.run_job(snap, engine.charging_loss_update, data)
    assert result.error is None, result.error
    attrs = result.attributes["charging_loss_model"]
    assert attrs["status"] == "model" and attrs["backfilled"]
    assert attrs["fixed_kw"] == pytest.approx(P0, abs=0.05)
    assert [p["amps"] for p in attrs["curve"]["3"]] == list(range(6, 17))
    assert attrs["loss_low"]["loss"] > attrs["loss_high"]["loss"]
    assert result.states["charging_loss_model"] == pytest.approx((P0 / 11.04 + C3) * 100, abs=1.5)
    assert "charging_loss" in result.db_saves
    # restored after a restart
    saved = engine.charging_loss_db
    engine2 = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine2.run_job(snap, engine2.startup, {"charging_loss": saved}).error is None
    assert engine2.charging_loss_backfilled()


def test_reset_forgets_the_measurements() -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)))
    assert engine.run_job(snap, engine.startup, {}).error is None
    soc, meter, power = _session(1_760_000_000.0, 11.04, 3, 3)
    groups = engine.run_job(snap, engine.charging_loss_update, {"soc": soc, "meter": meter, "power": power}).value
    assert groups["> 7 kW"] > 0 and groups["< 2,5 kW"] == 0
    assert engine.run_job(snap, engine.charging_loss_update, {"backfill": True}).error is None
    assert engine.charging_loss_backfilled()
    result = engine.run_job(snap, engine.charging_loss_reset)
    assert result.attributes["charging_loss_model"]["status"] == "no_data"
    assert not engine.charging_loss_backfilled() and "charging_loss" in result.db_saves


def test_one_group_only_draws_where_it_was_measured() -> None:
    """Like the Tesla: only night charging at 3x16 A. kWh per % is the headline, no 1 phase curve."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)))
    assert engine.run_job(snap, engine.startup, {}).error is None
    soc, meter, power = _session(1_760_000_000.0, 11.04, 3, 3)
    result = engine.run_job(snap, engine.charging_loss_update, {"soc": soc, "meter": meter, "power": power})
    attrs = result.attributes["charging_loss_model"]
    assert attrs["status"] == "one_group"
    assert list(attrs["curve"]) == ["3"]
    assert all(point["kw"] >= 7 for point in attrs["curve"]["3"])
    assert attrs["charger_loss_1_phase"] is None
    # kWh from the charger per 1 %: battery size / 100 / (1 - loss), independent of the model
    share = P0 / 11.04 + C3
    assert attrs["kwh_per_percent"] == pytest.approx(BATTERY / 100 / (1 - share), rel=0.02)
    assert attrs["groups_kwh_per_percent"]["> 7 kW"] == attrs["kwh_per_percent"]
    assert attrs["loss_low"]["phases"] == attrs["loss_high"]["phases"] == 3
    assert all(segment["soc_delta"] >= 5 for segment in attrs["segments"])


@pytest.mark.parametrize(("switch", "with_data", "measured_used"), [(True, True, True), (False, True, False), (True, False, False)])
def test_plan_uses_the_measured_loss_when_enabled(switch: bool, with_data: bool, measured_used: bool) -> None:
    """With use_measured_charging_loss the plan's % <-> kWh uses the measured loss at the max power."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)), settings={"use_measured_charging_loss": switch})
    assert engine.run_job(snap, engine.startup, {}).error is None
    if with_data:
        soc, meter, power = _session(1_760_000_000.0, 11.04, 3, 3)
        assert engine.run_job(snap, engine.charging_loss_update, {"soc": soc, "meter": meter, "power": power}).error is None
    result = engine.run_job(snap, engine.recalculate)
    assert result.error is None, result.error
    engine._snap, engine._job_cache = snap, {}
    kwh = engine.percentage_to_kwh(100, include_charging_loss=True)
    engine._snap = None
    share = P0 / 11.04 + C3  # the simulated session is 3x16 A, the configured max power
    configured = abs(const.build_config(OPTIONS)["charger"]["charging_loss"])
    expected = BATTERY / (1 - share) if measured_used else BATTERY * (1 + configured)
    assert kwh == pytest.approx(expected, rel=0.02)
    attrs = result.attributes["charging_loss_model"]
    assert attrs["plan_uses_measured"] is measured_used
    assert attrs["kwh_per_percent_plan"] == pytest.approx(expected / 100, rel=0.02)


def test_plan_uses_the_loss_at_the_hours_power() -> None:
    """With a model (two power groups) a low power loses more: solar and a limited hour take more kWh per %."""
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    snap = snapshot(datetime.datetime.combine(DAY, datetime.time(12, 0)), settings={"use_measured_charging_loss": True})
    assert engine.run_job(snap, engine.startup, {}).error is None
    start = 1_760_000_000.0
    for offset, (kw, phases, hours) in enumerate([(11.04, 3, 3), (4.14, 3, 4), (1.38, 1, 9), (2.3, 1, 6)]):
        soc, meter, power = _session(start + offset * 86400, kw, phases, hours)
        assert engine.run_job(snap, engine.charging_loss_update, {"soc": soc, "meter": meter, "power": power}).error is None
    engine._snap, engine._job_cache = snap, {}
    try:
        high, low = engine.charging_loss_factor(11.04), engine.charging_loss_factor(1.38)
        assert engine.charging_loss_factor() == pytest.approx(high)  # the default: the max power
        share = P0 / 1.38 + C1
        assert low == pytest.approx(share / (1 - share), abs=0.03)
        assert low > high
        # 1 % of the battery takes more kWh from the charger at 6 A on 1 phase than at 3x16 A
        assert engine.percentage_to_kwh(1, True, kw=1.38) > engine.percentage_to_kwh(1, True, kw=11.04)
    finally:
        engine._snap = None
