"""Preheating the car (engine/control/preheat.py): one start per departure, remembered over a restart, and published on the
charger action for the charger blueprint."""
from __future__ import annotations

import datetime

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.sensor import charger_decision
from custom_components.cable_juice_planner.utils.codec import decode, encode
from custom_components.cable_juice_planner.utils.helpers import reset_datetime

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, TZ, snapshot
from .test_workplan_learning import _preheat_at, _thursday_engine

LAST_WEEK = DAY - datetime.timedelta(weeks=1)  # also a Thursday


def at(hour: int, minute: int, day: datetime.date = DAY) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour, minute))


def iso(moment: datetime.datetime) -> str:
    return moment.replace(tzinfo=TZ).isoformat()


def _entered_only() -> tuple[CJPEngine, dict]:
    """Thursday 14:00 entered, learning off: the departure is 14:00 (20 minutes of lead time in _preheat_at)."""
    engine, settings = _thursday_engine()
    return engine, {**settings, "learn_departure_time": False}


def _restarted(engine: CJPEngine, settings: dict, now: datetime.datetime) -> CJPEngine:
    """A new engine started from what the first one stored, encoded as the store keeps it."""
    runtime = decode(encode(engine._runtime_state()))
    fresh = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert fresh.run_job(snapshot(now, level=20, settings=settings, **PLUGGED_IN), fresh.startup, {"runtime": runtime}).error is None
    return fresh


def _kinds(fired: list[tuple[str, dict]]) -> list[str]:
    return [kind for kind, _data in fired]


def _published(engine: CJPEngine) -> dict:
    return {key: value for key, value in engine.sensor_attrs.get("charger_action", {}).items() if key.startswith("preheat")}


def test_a_restart_while_preheating_does_not_start_it_again_and_still_stops_it() -> None:
    """The regression: the running preheating was not remembered, so after a restart it was started again and never stopped."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    fresh = _restarted(engine, settings, at(13, 47))
    assert _preheat_at(fresh, settings, at(13, 50), integration="other", **PLUGGED_IN) == []
    assert _kinds(_preheat_at(fresh, settings, at(15, 5), integration="other", **PLUGGED_IN)) == ["preheat_stop"]


def test_a_tessie_car_turned_off_by_hand_is_not_started_again_for_the_same_departure() -> None:
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), climate_state="off", **PLUGGED_IN)) == ["preheat_start"]
    assert _preheat_at(engine, settings, at(13, 50), climate_state="off", **PLUGGED_IN) == []
    assert _preheat_at(engine, settings, at(13, 55), climate_state="off", **PLUGGED_IN) == []


def test_the_preheating_is_published_on_the_charger_action_and_in_the_event() -> None:
    engine, settings = _entered_only()
    fired = _preheat_at(engine, settings, at(13, 45), integration="other", keys=None, **PLUGGED_IN)
    assert fired == [("preheat_start", {"departure": "14:00", "defrost": False, "departure_at": iso(at(14, 0)), "until": iso(at(15, 10))})]
    assert _published(engine) == {
        "preheat": "on",
        "preheat_departure": iso(at(14, 0)),
        "preheat_started_at": iso(at(13, 45)),
        # the last moment CJP stops it when the car did not leave: 3 x the lead time + 10 minutes after the departure
        "preheat_until": iso(at(15, 10)),
        "preheat_defrost": False,
    }
    fired = _preheat_at(engine, settings, at(15, 5), integration="other", keys=None, **PLUGGED_IN)
    assert fired == [("preheat_stop", {"departure": "14:00", "departure_at": iso(at(14, 0))})]
    assert _published(engine) == {
        "preheat": "stop",
        "preheat_departure": iso(at(14, 0)),
        "preheat_started_at": iso(at(13, 45)),
        "preheat_until": iso(at(15, 5)),  # when CJP asked for the stop
        "preheat_defrost": False,
    }


def test_the_start_publishes_an_explicit_off() -> None:
    """The blueprint starts only on a change from off: after a restart the first real start must come from off, not from nothing."""
    engine, settings = _entered_only()
    fresh = _restarted(engine, settings, at(12, 0))
    assert _published(fresh)["preheat"] == "off"


def test_a_preheating_left_from_an_earlier_day_does_not_block_today() -> None:
    """A preheating whose stop was never seen (the car left while Home Assistant was down) is forgotten the next day without a stop,
    in the running engine and after a restart."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45, LAST_WEEK), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    fresh = _restarted(engine, settings, at(12, 0))
    assert _published(fresh)["preheat"] == "off"
    assert fresh.preheating is False
    assert _kinds(_preheat_at(fresh, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]


def test_an_unplug_ends_the_preheating_without_a_stop() -> None:
    """The car drove away: the blueprint must not turn its climate off, so the preheating ends as off, not as stop."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    result = engine.run_job(snapshot(at(14, 5), level=20, settings=settings), engine.charger_unplugged, "disconnected")
    assert result.error is None, result.error
    assert _published(engine)["preheat"] == "off"
    assert engine.preheating is False
    assert all(kind != "preheat_stop" for kind, _data in result.events)


def test_a_wake_up_counts_up_the_wake_request() -> None:
    now = at(12, 10)
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    assert engine.run_job(snapshot(now), engine.startup, {}).error is None
    assert engine.run_job(snapshot(now), engine.wake_up_ev).error is None
    assert engine.sensor_attrs["charger_action"]["wake_request"] == 1
    engine.last_wake_up_datetime = reset_datetime()
    assert engine.run_job(snapshot(now), engine.wake_up_ev).error is None
    assert engine.sensor_attrs["charger_action"]["wake_request"] == 2


def test_the_preheating_and_the_wake_request_are_not_part_of_the_charger_decision() -> None:
    """The charging part of the blueprint triggers on the decision: a preheating must never run it."""
    attributes = {"mode": "normal", "charger_enabled": True, "phase_1_amps": 16, "charging_limit": 80}
    with_preheat = {**attributes, "preheat": "on", "preheat_until": iso(at(15, 10)), "wake_request": 3}
    assert charger_decision("charge", with_preheat) == charger_decision("charge", attributes)


def test_an_unplug_seen_only_at_the_next_known_status_ends_the_preheating() -> None:
    """The unplug happened while the charger was unavailable: no charger_unplugged follows, the preheating still ends. The
    flag of the drive statistics is over at the next plug-in, so the unplug after that saves them again."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    engine.charger_plugged = True
    snap = snapshot(at(14, 5), level=20, settings=settings)
    assert engine.run_job(snap, engine.charger_status_changed, "disconnected", "unavailable").error is None
    assert _published(engine)["preheat"] == "off"
    assert engine.preheat_info is None
    assert engine.run_job(snapshot(at(17, 0), level=20, settings=settings), engine.drive_efficiency, "on").error is None
    assert engine.preheating is False


def test_a_plan_that_sees_the_unplug_first_leaves_the_drive_statistics_flag_to_the_unplug() -> None:
    """A plan job (cron, a setting) can read the new status before the status event's job: it ends the preheating, but the
    unplug that follows must still find the flag and not save the statistics a second time."""
    from unittest.mock import patch  # noqa: PLC0415

    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    engine.charger_plugged = True
    snap = snapshot(at(14, 5), level=20, settings=settings)
    with patch.object(engine, "drive_efficiency_save_car_stats") as saved:
        assert engine.run_job(snap, engine.charge_if_needed).error is None
        assert _published(engine)["preheat"] == "off"
        assert engine.run_job(snap, engine.charger_status_changed, "disconnected", "awaiting_start").error is None
    assert saved.call_count == 0
    assert engine.preheating is False


def test_a_plug_in_straight_to_charging_ends_the_flag_of_an_unplug_not_seen() -> None:
    """Unplugged across unavailable, then plugged in to a charger that reports charging at once: the next unplug saves the
    drive statistics again."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    engine.charger_plugged = True
    snap = snapshot(at(14, 5), level=20, settings=settings)
    assert engine.run_job(snap, engine.charger_status_changed, "disconnected", "unavailable").error is None
    assert engine.preheating is True  # the statistics have not seen this unplug
    assert engine.run_job(snapshot(at(17, 0), level=20, settings=settings), engine.drive_efficiency, "charging").error is None
    assert engine.preheating is False


def test_the_cars_port_does_not_end_the_preheating_while_the_charger_shows_it_plugged_in() -> None:
    """A wrong port or cable off of the car while the charger still shows it plugged in: the preheating keeps its stop."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    engine.charger_plugged = True
    assert engine.run_job(snapshot(at(14, 5), level=20, settings=settings, **PLUGGED_IN), engine.ev_port_changed, "off", "on").error is None
    assert _published(engine)["preheat"] == "on"
    assert _kinds(_preheat_at(engine, settings, at(15, 5), integration="other", **PLUGGED_IN)) == ["preheat_stop"]


def test_an_unplug_of_the_cars_port_ends_the_preheating_without_a_stop() -> None:
    """The car's own port (or cable) tells of the unplug: the preheating ends as off, never as a later stop or a max."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    engine.charger_plugged = None  # a car whose charger has no status (or one already unplugged)
    assert engine.run_job(snapshot(at(14, 5), level=20, settings=settings), engine.ev_port_changed, "off", "on").error is None
    assert _published(engine)["preheat"] == "off"
    assert engine.preheat_info is None
    assert _preheat_at(engine, settings, at(15, 5), integration="other", **PLUGGED_IN) == []


def test_a_live_unplug_reads_the_preheating_for_the_drive_statistics_before_it_ends() -> None:
    """The statistics were saved at the start of the preheating: the unplug must not save them again (the preheating's
    energy would drop out of the drive), so the preheating ends only after the drive statistics read it."""
    from unittest.mock import patch  # noqa: PLC0415

    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    engine.charger_plugged = True
    snap = snapshot(at(14, 5), level=20, settings=settings)
    with patch.object(engine, "drive_efficiency_save_car_stats") as saved:
        assert engine.run_job(snap, engine.charger_status_changed, "disconnected", "awaiting_start").error is None
    assert saved.call_count == 0
    assert _published(engine)["preheat"] == "off"
    assert engine.preheating is False


NOT_PLUGGED = {"device_tracker.ev": "not_home", "binary_sensor.ev_charge_port": "off"}


def test_a_car_away_from_home_ends_the_preheating_without_a_stop() -> None:
    """A car whose unplug was not seen: away from home, with nothing showing it plugged in, it drives."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    engine.charger_plugged = None
    assert _preheat_at(engine, settings, at(14, 10), integration="other", home=False, states=NOT_PLUGGED, **PLUGGED_IN) == []
    assert _published(engine)["preheat"] == "off"
    assert engine.preheat_info is None


def test_a_car_without_a_location_is_away_only_on_a_status_that_can_be_read() -> None:
    """Without a location the charger status and cable decide: unavailable is no proof, disconnected is."""
    from unittest.mock import patch  # noqa: PLC0415

    engine, settings = _entered_only()
    engine.config["ev_car"]["entity_ids"]["location_entity_id"] = ""
    engine.charger_plugged = None
    answers = []
    for status in ("unavailable", "disconnected"):
        states = {"sensor.charger_status": status, "binary_sensor.ev_charge_port": "off"}
        with (
            patch.object(engine, "is_ev_home", return_value=False),
            patch.object(engine, "get_state", side_effect=lambda entity_id, *_a, states=states, **_k: states.get(entity_id, "off")),
        ):
            assert engine.run_job(snapshot(at(14, 10), settings=settings), lambda: answers.append(engine._ev_surely_away())).error is None
    assert answers == [False, True]


def test_a_car_still_plugged_in_is_not_away_on_a_wrong_location() -> None:
    """A location that reads away (GPS drift) while the charger or the car's port shows it plugged in: the preheating stays
    and is stopped when the car did not leave (an off would leave the climate running)."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    engine.charger_plugged = True
    assert _preheat_at(engine, settings, at(14, 10), integration="other", home=False, states=NOT_PLUGGED, **PLUGGED_IN) == []
    assert _published(engine)["preheat"] == "on"
    engine.charger_plugged = None
    port_on = {**NOT_PLUGGED, "binary_sensor.ev_charge_port": "on"}
    assert _preheat_at(engine, settings, at(14, 15), integration="other", home=False, states=port_on, **PLUGGED_IN) == []
    assert _published(engine)["preheat"] == "on"
    assert _kinds(_preheat_at(engine, settings, at(15, 5), integration="other", home=False, states=port_on, **PLUGGED_IN)) == ["preheat_stop"]


def test_an_unavailable_location_does_not_end_the_preheating_and_the_stop_still_follows() -> None:
    """Away read from a source that is unavailable right now is no proof: the preheating stays on and is stopped when the car
    did not leave (an off would leave the climate running)."""
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)) == ["preheat_start"]
    engine.charger_plugged = None
    lost = {**NOT_PLUGGED, "device_tracker.ev": "unavailable"}
    assert _preheat_at(engine, settings, at(14, 10), integration="other", home=False, states=lost, **PLUGGED_IN) == []
    assert _published(engine)["preheat"] == "on"
    fired = _preheat_at(engine, settings, at(15, 5), integration="other", home=False, states=lost, **PLUGGED_IN)
    assert _kinds(fired) == ["preheat_stop"]


def test_a_tessie_car_preheated_again_the_same_day_gets_a_new_start_time() -> None:
    """The blueprint starts on a new start time: a second departure the same day while preheat is still on (the climate was
    turned off, so no stop was published) must give one."""
    engine, settings = _thursday_engine()  # learned 06:30, entered 14:00
    assert _kinds(_preheat_at(engine, settings, at(6, 15), climate_state="off", **PLUGGED_IN)) == ["preheat_start"]
    first = _published(engine)
    assert _preheat_at(engine, settings, at(7, 35), climate_state="off", **PLUGGED_IN) == []  # turned off: no stop
    assert _kinds(_preheat_at(engine, settings, at(13, 45), climate_state="off", **PLUGGED_IN)) == ["preheat_start"]
    second = _published(engine)
    assert first["preheat"] == second["preheat"] == "on"
    assert second["preheat_started_at"] == iso(at(13, 45)) != first["preheat_started_at"]
    assert second["preheat_departure"] == iso(at(14, 0))


def test_a_tessie_car_is_not_started_again_after_a_restart() -> None:
    engine, settings = _entered_only()
    assert _kinds(_preheat_at(engine, settings, at(13, 45), climate_state="off", **PLUGGED_IN)) == ["preheat_start"]
    fresh = _restarted(engine, settings, at(13, 47))
    assert _preheat_at(fresh, settings, at(13, 50), climate_state="off", **PLUGGED_IN) == []
    assert _kinds(_preheat_at(fresh, settings, at(15, 5), climate_state="heat_cool", **PLUGGED_IN)) == ["preheat_stop"]


def test_a_remembered_stop_is_kept_the_same_day_and_forgotten_the_next() -> None:
    engine, settings = _entered_only()
    _preheat_at(engine, settings, at(13, 45), integration="other", **PLUGGED_IN)
    assert _kinds(_preheat_at(engine, settings, at(15, 5), integration="other", **PLUGGED_IN)) == ["preheat_stop"]
    assert _published(_restarted(engine, settings, at(15, 20)))["preheat"] == "stop"
    assert _published(_restarted(engine, settings, at(0, 5, DAY + datetime.timedelta(days=1))))["preheat"] == "off"


def test_unreadable_remembered_preheating_is_none() -> None:
    engine, settings = _entered_only()
    for saved in ({"state": "on", "departure": "14:00", "until": None}, {"state": "running", "departure": at(14, 0), "until": at(15, 10)}, "on", None):
        engine.preheat_info = None
        fresh = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
        runtime = {**decode(encode(engine._runtime_state())), "preheat": saved}
        assert fresh.run_job(snapshot(at(13, 47), level=20, settings=settings, **PLUGGED_IN), fresh.startup, {"runtime": runtime}).error is None
        assert fresh.preheat_info is None and fresh.preheating is False
        assert _published(fresh)["preheat"] == "off"
