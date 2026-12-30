"""The phase meter check (engine/energy/phase_meter_watch.py): does the phase current sensor include the charger? Judged from the
charger's own steps. Pure: no Home Assistant."""
from __future__ import annotations

import datetime

import pytest

from custom_components.cable_juice_planner.engine.energy import phase_meter_watch as pmw
from custom_components.cable_juice_planner.engine.energy.phase_meter_watch import (
    EVAL_AFTER_S,
    NOT_SEEN,
    PRE_S,
    SEEN,
    SETTLE_S,
    PhaseMeterWatch,
)

CHARGER = "sensor.charger_power"
SOLAR = "sensor.solar_power"
OTHER = "sensor.other_charger_power"
VOLTAGE = 230.0
T0 = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)


def at(seconds: float) -> datetime.datetime:
    return T0 + datetime.timedelta(seconds=seconds)


def one_step(
    watch: PhaseMeterWatch,
    *,
    before_w: float = 0.0,
    after_w: float = 2300.0,
    phases_before=(6.0, 0.5, 0.5),
    phases_after=(16.0, 0.5, 0.5),
    t: float = 0.0,
    phases_reported_after: float = SETTLE_S + 20,
    voltage: float = VOLTAGE,
    maskers_readable: bool = True,
    maskers_reported: tuple = (),
) -> str | None:
    """One charger step at `t`: the readings before it, the step, the readings EVAL_AFTER_S later. Returns the verdict."""
    watch.sample_phases(at(t - 400), phases_before)  # the phases from before the lag window (the watch keeps one older reading)
    watch.sample_phases(at(t - 30), phases_before)
    watch.sample_power(CHARGER, at(t - 30), before_w)
    assert watch.sample_power(CHARGER, at(t), after_w) is True
    # (a series of steps: the reading before each one is the previous step's 0 W, which is a step of its own, not judged here)
    (step,) = [item for item in watch.due(at(t + EVAL_AFTER_S)) if item.entity == CHARGER and item.at == at(t)]
    now = at(t + EVAL_AFTER_S)
    reported = at(t + phases_reported_after)
    return watch.judge(
        step, now, voltage, phases_after, (reported, reported, reported), after_w, reported, maskers_readable=maskers_readable,
        maskers_reported=maskers_reported,
    )


def steps_with(watch: PhaseMeterWatch, verdicts: list[str], start: float = 0.0) -> None:
    """Clean steps with the given verdicts, one after another (each one minute apart)."""
    for index, verdict in enumerate(verdicts):
        t = start + index * 300
        if verdict == SEEN:
            result = one_step(watch, t=t)
        else:
            result = one_step(watch, t=t, phases_after=(6.0, 0.5, 0.5))
        assert result == verdict


def test_single_phase_step_that_the_phase_sensor_shows_is_seen():
    watch = PhaseMeterWatch()
    assert one_step(watch) == SEEN
    assert watch.evidence(CHARGER)[0].ratio == pytest.approx(1.0)


def test_step_down_is_judged_the_same_way():
    watch = PhaseMeterWatch()
    result = one_step(watch, before_w=2300.0, after_w=0.0, phases_before=(16.0, 0.5, 0.5), phases_after=(6.0, 0.5, 0.5))
    assert result == SEEN


def test_three_phase_step_is_seen_whatever_the_number_of_phases():
    watch = PhaseMeterWatch()
    # 6900 W on three phases: 10 A on each, 30 A in all, the same sum as 2300 W on one phase
    result = one_step(watch, after_w=6900.0, phases_before=(4.0, 4.0, 4.0), phases_after=(14.0, 14.0, 14.0))
    assert result == SEEN


def test_phase_sensor_that_does_not_follow_the_step_is_not_seen():
    watch = PhaseMeterWatch()
    assert one_step(watch, phases_after=(6.0, 0.5, 0.5)) == NOT_SEEN


def test_half_the_expected_change_is_no_conclusion():
    watch = PhaseMeterWatch()
    assert one_step(watch, phases_after=(11.0, 0.5, 0.5)) is None
    assert watch.evidence(CHARGER) == []


def test_a_step_below_the_threshold_is_not_a_step():
    watch = PhaseMeterWatch()
    watch.sample_power(CHARGER, at(-30), 0.0)
    assert watch.sample_power(CHARGER, at(0), pmw.STEP_W - 1) is False
    assert watch.pending == 0


def test_a_step_too_small_in_amps_is_no_conclusion():
    # 1000 W on 230 V is 4.3 A, above the minimum; on 690 V the same step is 1.4 A, too small to tell
    assert one_step(PhaseMeterWatch(), after_w=pmw.STEP_W, phases_after=(10.3, 0.5, 0.5)) == SEEN
    assert one_step(PhaseMeterWatch(), after_w=pmw.STEP_W, voltage=690.0, phases_after=(6.0, 0.5, 0.5)) is None


def test_no_judgement_before_the_step_is_due():
    watch = PhaseMeterWatch()
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    assert watch.due(at(EVAL_AFTER_S - 1)) == []
    assert len(watch.due(at(EVAL_AFTER_S))) == 1
    assert watch.pending == 0


def test_phase_sensor_that_did_not_report_after_the_step_is_no_conclusion():
    watch = PhaseMeterWatch()
    assert one_step(watch, phases_reported_after=SETTLE_S - 5) is None


def test_phase_sensor_that_moved_before_the_step_is_no_conclusion():
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-50), (6.0, 0.5, 0.5))
    watch.sample_phases(at(-20), (9.0, 0.5, 0.5))  # the house moved 3 A just before the step
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    (step,) = watch.due(at(EVAL_AFTER_S))
    reported = at(SETTLE_S + 20)
    result = watch.judge(step, at(EVAL_AFTER_S), VOLTAGE, (16.0, 0.5, 0.5), (reported,) * 3, 2300.0, reported)
    assert result is None


def test_phase_that_changes_after_the_step_is_no_conclusion():
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-30), (6.0, 0.5, 0.5))
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    watch.sample_phases(at(30), (16.0, 0.5, 0.5))
    watch.sample_phases(at(45), (22.0, 0.5, 0.5))  # the house added 6 A in the window
    (step,) = watch.due(at(EVAL_AFTER_S))
    reported = at(SETTLE_S + 20)
    assert watch.judge(step, at(EVAL_AFTER_S), VOLTAGE, (22.0, 0.5, 0.5), (reported,) * 3, 2300.0, reported) is None


def test_charger_still_moving_after_the_step_is_no_conclusion():
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-30), (6.0, 0.5, 0.5))
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    watch.sample_power(CHARGER, at(30), 4000.0)  # a second step in the window
    (step,) = watch.due(at(EVAL_AFTER_S))
    reported = at(SETTLE_S + 20)
    assert watch.judge(step, at(EVAL_AFTER_S), VOLTAGE, (16.0, 0.5, 0.5), (reported,) * 3, 4000.0, reported) is None


def test_another_charger_on_the_meter_that_moved_is_no_conclusion():
    watch = PhaseMeterWatch()
    watch.sample_power(OTHER, at(-40), 0.0)
    watch.sample_power(OTHER, at(-10), 1500.0)  # another car started in the window
    assert one_step(watch) is None


def test_solar_that_changed_in_the_window_is_no_conclusion():
    watch = PhaseMeterWatch()
    watch.sample_power(SOLAR, at(-40), 0.0, role="masker")
    watch.sample_power(SOLAR, at(20), 2000.0, role="masker")  # a cloud gap or a sunny spell, 2 kW
    assert one_step(watch) is None


def test_solar_that_is_steady_does_not_block_a_conclusion():
    watch = PhaseMeterWatch()
    watch.sample_power(SOLAR, at(-200), 1800.0, role="masker")
    assert one_step(watch) == SEEN


def test_unreadable_home_battery_or_solar_is_no_conclusion():
    watch = PhaseMeterWatch()
    assert one_step(watch, maskers_readable=False) is None


def test_no_voltage_or_no_phase_reading_is_no_conclusion():
    watch = PhaseMeterWatch()
    assert one_step(watch, voltage=0.0) is None
    watch = PhaseMeterWatch()
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    (step,) = watch.due(at(EVAL_AFTER_S))
    reported = at(SETTLE_S + 20)
    assert watch.judge(step, at(EVAL_AFTER_S), VOLTAGE, None, (reported,) * 3, 2300.0, reported) is None


def test_no_phase_sample_before_the_step_is_no_conclusion():
    watch = PhaseMeterWatch()
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    (step,) = watch.due(at(EVAL_AFTER_S))
    reported = at(SETTLE_S + 20)
    assert watch.judge(step, at(EVAL_AFTER_S), VOLTAGE, (16.0, 0.5, 0.5), (reported,) * 3, 2300.0, reported) is None


def test_three_agreeing_steps_are_a_verdict_and_two_are_not():
    watch = PhaseMeterWatch()
    steps_with(watch, [SEEN, SEEN])
    assert watch.verdict(CHARGER) is None
    steps_with(watch, [SEEN], start=600)
    assert watch.verdict(CHARGER) == SEEN


def test_three_not_seen_steps_are_a_verdict():
    watch = PhaseMeterWatch()
    steps_with(watch, [NOT_SEEN, NOT_SEEN, NOT_SEEN])
    assert watch.verdict(CHARGER) == NOT_SEEN


def test_a_disagreeing_step_blocks_the_verdict_until_it_leaves_the_window():
    watch = PhaseMeterWatch()
    steps_with(watch, [SEEN, SEEN, SEEN, NOT_SEEN])
    assert watch.verdict(CHARGER) is None
    watch = PhaseMeterWatch()
    steps_with(watch, [NOT_SEEN, NOT_SEEN, NOT_SEEN, SEEN])
    assert watch.verdict(CHARGER) is None
    # the window holds the last ten clean steps: the old disagreement leaves it
    steps_with(watch, [SEEN] * 9, start=3000)
    assert watch.verdict(CHARGER) == SEEN


def test_unclear_steps_are_never_counted():
    watch = PhaseMeterWatch()
    for index in range(5):
        assert one_step(watch, t=index * 300, phases_after=(11.0, 0.5, 0.5)) is None
    assert watch.verdict(CHARGER) is None
    assert watch.evidence(CHARGER) == []


def test_pending_steps_are_capped():
    watch = PhaseMeterWatch()
    watch.sample_power(CHARGER, at(-600), 0.0)
    for index in range(pmw.MAX_PENDING + 5):
        watch.sample_power(CHARGER, at(index * 2), 2300.0 if index % 2 == 0 else 0.0)
    assert watch.pending == pmw.MAX_PENDING


def test_samples_older_than_the_window_are_dropped():
    watch = PhaseMeterWatch()
    watch.sample_phases(at(0), (1.0, 1.0, 1.0))
    watch.sample_phases(at(pmw.RETAIN_S + 100), (2.0, 2.0, 2.0))
    series = watch._series[pmw.PHASES]  # noqa: SLF001 - the retained samples are internal
    assert len(series) == 2 and series[0][0] == at(0), "the last sample before the retention stays: the value before a change"
    watch.sample_phases(at(2 * pmw.RETAIN_S + 200), (3.0, 3.0, 3.0))
    assert series[0][0] == at(pmw.RETAIN_S + 100), "an older sample leaves once a newer one is before the cutoff"
    assert PRE_S < pmw.RETAIN_S


# --- review round 3: false alarms -------------------------------------------------------------------------------------


def test_phases_that_moved_before_a_late_charger_report_are_no_not_seen():
    """A cloud charger reports its power minutes after the change; the phases already moved (their change is 3 minutes before
    the reported step). The steady readings around the report look like no change at all: this is no NOT_SEEN."""
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-200), (6.0, 0.5, 0.5))
    watch.sample_phases(at(-180), (16.0, 0.5, 0.5))  # the charger really started 3 minutes before it was reported
    watch.sample_power(CHARGER, at(-200), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    (step,) = watch.due(at(pmw.EVAL_AFTER_S))
    reported = at(pmw.EVAL_AFTER_S - 1)
    result = watch.judge(step, at(pmw.EVAL_AFTER_S), VOLTAGE, (16.0, 0.5, 0.5), (reported,) * 3, 2300.0, reported)
    assert result is None


def test_a_phase_change_in_the_lag_window_after_the_step_is_never_not_seen():
    """The phases follow a step late (after the settling time, inside the lag window): the step is seen, never not seen."""
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-30), (6.0, 0.5, 0.5))
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    watch.sample_phases(at(200), (16.0, 0.5, 0.5))  # the phases moved late, after the settling time
    (step,) = watch.due(at(pmw.EVAL_AFTER_S))
    reported = at(pmw.EVAL_AFTER_S - 1)
    verdict = watch.judge(step, at(pmw.EVAL_AFTER_S), VOLTAGE, (16.0, 0.5, 0.5), (reported,) * 3, 2300.0, reported)
    assert verdict != pmw.NOT_SEEN


def test_unsigned_phase_sensor_with_solar_near_zero_is_no_not_seen():
    """An unsigned sensor shows |current|: export through zero (-3.5 A to +3.5 A) reads as 0 A both sides, so a near-zero
    reading with solar or a home battery configured can hide a step: no NOT_SEEN."""
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-30), (0.2, 0.5, 0.5))
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 1610.0)  # 7 A on 230 V
    (step,) = watch.due(at(pmw.EVAL_AFTER_S))
    reported = at(pmw.EVAL_AFTER_S - 1)
    result = watch.judge(
        step, at(pmw.EVAL_AFTER_S), VOLTAGE, (0.2, 0.5, 0.5), (reported,) * 3, 1610.0, reported, maskers_configured=True,
    )
    assert result is None


def test_an_unsigned_export_turned_import_of_the_step_size_is_no_not_seen():
    """4 A export before, 4 A import after, an 8 A step: an unsigned sensor reads 4 A both sides, so this is no NOT_SEEN."""
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-400), (4.0, 0.0, 0.0))
    watch.sample_phases(at(-30), (4.0, 0.0, 0.0))
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 1840.0)  # 8 A on 230 V
    (step,) = watch.due(at(pmw.EVAL_AFTER_S))
    reported = at(pmw.SETTLE_S + 20)
    result = watch.judge(
        step, at(pmw.EVAL_AFTER_S), VOLTAGE, (4.0, 0.0, 0.0), (reported,) * 3, 1840.0, reported, maskers_configured=True, maskers_reported=(reported,),
    )
    assert result is None


def test_a_signed_phase_crossing_zero_is_seen_when_the_sign_is_kept():
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-30), (-3.5, 0.5, 0.5))
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 1610.0)  # 7 A
    (step,) = watch.due(at(pmw.EVAL_AFTER_S))
    reported = at(pmw.EVAL_AFTER_S - 1)
    result = watch.judge(step, at(pmw.EVAL_AFTER_S), VOLTAGE, (3.5, 0.5, 0.5), (reported,) * 3, 1610.0, reported, maskers_configured=True)
    assert result == SEEN


def test_the_verdict_follows_the_latest_steps_so_moved_clamps_clear_an_old_disagreement():
    watch = PhaseMeterWatch()
    steps_with(watch, [NOT_SEEN] * 3)
    assert watch.verdict(CHARGER) == NOT_SEEN
    steps_with(watch, [SEEN] * 3, start=3000)  # the clamps were moved: three clean steps now see the charger
    assert watch.verdict(CHARGER) == SEEN


def test_a_step_that_is_unclear_for_a_late_report_keeps_the_verdict_open_not_wrong():
    watch = PhaseMeterWatch()
    steps_with(watch, [SEEN, SEEN])
    assert one_step(watch, t=900, phases_after=(6.0, 0.5, 0.5), phases_reported_after=SETTLE_S + 20) == NOT_SEEN
    assert watch.verdict(CHARGER) is None


BATTERY = "sensor.home_battery_power"


def test_a_battery_that_rests_then_covers_the_car_is_no_not_seen():
    """A home battery at 0 W for longer than the lag window, which jumps to 3.6 kW just before the charger steps: the phases do not
    move (the battery covers the car), so this is no evidence that the charger is not in the phase sensors."""
    watch = PhaseMeterWatch()
    watch.sample_power(BATTERY, at(-1000), 0.0, role="masker")
    watch.sample_power(BATTERY, at(-10), 3600.0, role="masker")
    assert one_step(watch, t=0) is None


def test_a_phase_move_just_before_the_lag_window_is_no_not_seen():
    """A phase moved by 10 A at -290 s (inside the window of 300 s, after the value at -400 s, which is before the window): the value at the window's start
    must count, else the late move is read as steady and the charger as not seen."""
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-400), (6.0, 0.5, 0.5))
    watch.sample_phases(at(-290), (16.0, 0.5, 0.5))
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    (step,) = watch.due(at(EVAL_AFTER_S))
    reported = at(EVAL_AFTER_S - 1)
    assert watch.judge(step, at(EVAL_AFTER_S), VOLTAGE, (16.0, 0.5, 0.5), (reported,) * 3, 2300.0, reported) is None


def test_a_ramp_is_one_step_per_lag_window():
    """A charger that ramps 0 -> 1.5 kW -> 3 kW within seconds is one step: one judgement per LAG_S and sensor, not one per sample."""
    watch = PhaseMeterWatch()
    watch.sample_power(CHARGER, at(-30), 0.0)
    assert watch.sample_power(CHARGER, at(0), 1500.0) is True
    assert watch.sample_power(CHARGER, at(10), 3000.0) is False
    assert watch.sample_power(CHARGER, at(20), 3300.0) is False
    assert len(watch.due(at(EVAL_AFTER_S + 100))) == 1


def test_the_next_timer_is_for_the_earliest_pending_step_not_a_fixed_period():
    """Two steps 100 s apart: at the time of the first, the timer waits for the second (its own full period after it)."""
    watch = PhaseMeterWatch()
    watch.sample_power(CHARGER, at(-30), 0.0)
    assert watch.sample_power(CHARGER, at(0), 2300.0) is True
    watch.sample_power(CHARGER, at(60), 0.0)
    assert watch.sample_power(CHARGER, at(100), 2300.0) is True
    assert watch.next_delay(at(0)) == pytest.approx(EVAL_AFTER_S + 1)
    watch.due(at(301))  # the first step is judged now
    assert watch.next_delay(at(301)) == pytest.approx(60.0)  # the earliest pending is the drop at 60 s, due at 360 s


def test_an_unreadable_phase_value_drops_the_readings_before_it():
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-100), (6.0, 0.5, 0.5))
    watch.forget_phases()
    assert watch._series.get(pmw.PHASES) is None  # noqa: SLF001


def test_a_solar_sensor_not_reported_since_the_step_is_no_not_seen():
    """A solar or battery sensor that did not report after the step settled may hide it: no NOT_SEEN."""
    watch = PhaseMeterWatch()
    stale = at(0)  # reported at the step itself, before it settled
    assert one_step(watch, phases_after=(6.0, 0.5, 0.5), maskers_reported=(stale,)) is None


def test_a_solar_sensor_reported_after_the_step_settled_lets_not_seen_stand():
    watch = PhaseMeterWatch()
    fresh = at(SETTLE_S + 20)
    assert one_step(watch, phases_after=(6.0, 0.5, 0.5), maskers_reported=(fresh,)) == NOT_SEEN


def test_a_masker_that_never_reported_is_no_not_seen():
    watch = PhaseMeterWatch()
    assert one_step(watch, phases_after=(6.0, 0.5, 0.5), maskers_reported=(None,)) is None


def test_not_seen_needs_a_phase_reading_at_or_before_the_lag_window():
    """The charger step starts with a lag: without a phase reading from before that window, the step is not judged."""
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-30), (6.0, 0.5, 0.5))
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 2300.0)
    (step,) = watch.due(at(pmw.EVAL_AFTER_S))
    now = at(pmw.EVAL_AFTER_S)
    reported = at(SETTLE_S + 20)
    assert watch.judge(step, now, VOLTAGE, (6.0, 0.5, 0.5), (reported,) * 3, 2300.0, reported) is None


def _unsigned_step(phases: tuple[float, float, float], solar_now: float, *, solar_before: float | None = None):
    """An 8 A step with an unsigned phase sensor that reads the same before and after, solar at the given power."""
    watch = PhaseMeterWatch()
    watch.sample_phases(at(-400), phases)
    watch.sample_phases(at(-30), phases)
    if solar_before is not None:
        watch.sample_power(SOLAR, at(-400), solar_before, "masker")
    watch.sample_power(CHARGER, at(-30), 0.0)
    watch.sample_power(CHARGER, at(0), 1840.0)
    (step,) = watch.due(at(pmw.EVAL_AFTER_S))
    reported = at(pmw.SETTLE_S + 20)
    return watch.judge(
        step, at(pmw.EVAL_AFTER_S), VOLTAGE, phases, (reported,) * 3, 1840.0, reported, maskers_configured=True,
        maskers_reported=(reported,), maskers_now=(solar_now,),
    )


@pytest.mark.parametrize("phases", [(4.0, 0.0, 0.0), (2.0, 1.5, 0.3), (6.0, 0.5, 0.5)])
def test_without_active_solar_an_unsigned_sensor_that_does_not_follow_the_step_is_not_seen(phases) -> None:
    """At night the house cannot export, so a phase near 0 A or a sum like the step hides nothing: the missing charger is found."""
    assert _unsigned_step(phases, 0.0) == NOT_SEEN
    assert _unsigned_step(phases, 3000.0) is None


def test_an_export_turned_import_on_one_phase_is_found_beside_loads_on_the_others() -> None:
    """-4 A to +4 A on L1 with 5 A on L2 and L3: the sum of the readings (28 A) is far from the step, the turn of L1 alone is it."""
    assert _unsigned_step((4.0, 5.0, 5.0), 3000.0) is None
    assert _unsigned_step((14.0, 15.0, 13.0), 3000.0) == NOT_SEEN  # no turn on any phases gives 8 A


def test_solar_earlier_in_the_window_counts_as_active() -> None:
    assert _unsigned_step((4.0, 0.0, 0.0), 0.0, solar_before=250.0) is None
