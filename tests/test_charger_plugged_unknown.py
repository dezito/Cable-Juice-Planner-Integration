"""The plugged-in states that do not say whether the car charges (CHARGER_PLUGGED_UNKNOWN_STATUS) and the consumers of the sets.

Zaptec connected_finished (a full car or a stop command), go-e wait_for_car and the OCPP states Preparing, SuspendedEV,
SuspendedEVSE and Finishing: the car is plugged in (plug-in and unplug are seen), but it is never full or done, never
charging by the status, and never a reason to restart the charger. Load balancing reads the measured power for them
(test_site_status_states.py). Each consumer that reads the sets is listed in the parametrized tests below.
"""
from __future__ import annotations

import pytest

from custom_components.cable_juice_planner.charger_unit import PLUGGED_STATUS
from custom_components.cable_juice_planner.const import (
    CHARGER_CHARGING_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_PLUGGED_UNKNOWN_STATUS,
    CHARGER_READY_STATUS,
    EV_PLUGGED_STATES,
    EV_UNPLUGGED_STATES,
)
from custom_components.cable_juice_planner.coordinator.constants import CONNECTED_STATUS
from custom_components.cable_juice_planner.management.automation_inputs import status_aliases
from custom_components.cable_juice_planner.management.health_checks import KNOWN_STATUS

PLUGGED_UNKNOWN = ["connected_finished", "wait_for_car", "Preparing", "SuspendedEV", "SuspendedEVSE", "Finishing"]
OTHER_SETS = (CHARGER_READY_STATUS, CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS, CHARGER_NOT_READY_STATUS)


@pytest.mark.parametrize("state", [*PLUGGED_UNKNOWN, "CONNECTED_FINISHED", " preparing ", "suspendedev", "Finishing"])
def test_a_plugged_unknown_state_is_in_its_set_in_any_case(state: str) -> None:
    assert state in CHARGER_PLUGGED_UNKNOWN_STATUS


@pytest.mark.parametrize("state", PLUGGED_UNKNOWN)
def test_a_plugged_unknown_state_is_in_no_other_charger_set(state: str) -> None:
    """Never ready (no restart, no plan that expects a charge), never charging, never done (no learning, no full car)."""
    for states in OTHER_SETS:
        assert state not in states


@pytest.mark.parametrize("state", ["available", "idle", "unknown", "error", "faulted", "unavailable", "paused", "unplugged"])
def test_a_state_that_is_no_plugged_unknown_state_stays_out_of_the_set(state: str) -> None:
    assert state not in CHARGER_PLUGGED_UNKNOWN_STATUS


@pytest.mark.parametrize("state", PLUGGED_UNKNOWN)
def test_plug_in_detection_sees_the_plugged_unknown_states(state: str) -> None:
    """charger_unit: a plug-in and an unplug are seen; the connection window of the economy (coordinator/constants)."""
    assert state in PLUGGED_STATUS
    assert state in CONNECTED_STATUS
    assert state not in CHARGER_NOT_READY_STATUS


@pytest.mark.parametrize("state", PLUGGED_UNKNOWN)
def test_the_health_check_knows_the_plugged_unknown_states(state: str) -> None:
    """No charger_status_unknown repair for them (health_checks.KNOWN_STATUS)."""
    assert state in KNOWN_STATUS


@pytest.mark.parametrize("state", PLUGGED_UNKNOWN)
def test_the_charger_test_and_the_restart_treat_them_as_not_ready(state: str) -> None:
    """engine/control/charger_test and the restart (schedule, events) take the READY and CHARGING sets: a state in neither is
    "not_ready" for the test, and no restart starts for it (the restart problem needs a READY status)."""
    assert state not in CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS
    assert state not in EV_PLUGGED_STATES and state not in EV_UNPLUGGED_STATES


def test_a_blueprint_list_still_names_a_plugged_unknown_state() -> None:
    """The states the user lists in the blueprint keep working as documented: an OCPP Finishing the user lists as done is done."""
    inputs = [{"charger_status": ["sensor.x_status"], "completed_states": ["Finishing"], "charging_states": ["wait_for_car"]}]
    assert status_aliases(inputs, "sensor.x_status") == {"finishing": "completed", "wait_for_car": "charging"}


# --- engine level: the real methods, with the few things they read given ------------------------------------------------

def _charger_stub(status: str):
    from types import SimpleNamespace  # noqa: PLC0415

    charger = {
        "entity_ids": {"charger_power_entity_id": "sensor.power", "status_entity_id": "sensor.status"},
        "power_voltage": 230, "charging_max_amp": 16, "charging_phases": 1,
    }
    return SimpleNamespace(
        config={"charger": charger},
        is_entity_configured=lambda entity_id: True,
        get_state=lambda entity_id, **_: status if entity_id == "sensor.status" else None,
        charger_hold_active=lambda: False,
        is_solar_configured=lambda: False,
        charging_power_dict=lambda: {},
    )


@pytest.mark.parametrize("status", PLUGGED_UNKNOWN)
def test_the_charger_test_can_start_from_a_plugged_unknown_state(status: str) -> None:
    """engine/control/charger_test.py charger_test_begin: a Zaptec shows connected_finished after the test's own stop, so the test
    starts (and a state that does not say why is no reason for not_ready)."""
    from custom_components.cable_juice_planner.engine.control.charger_test import ChargerTest  # noqa: PLC0415

    out = ChargerTest.charger_test_begin(_charger_stub(status))
    assert out["ok"] is True, out


@pytest.mark.parametrize("status", ["disconnected", "idle", "Available"])
def test_the_charger_test_still_does_not_start_when_nothing_is_connected(status: str) -> None:
    from custom_components.cable_juice_planner.engine.control.charger_test import ChargerTest  # noqa: PLC0415

    out = ChargerTest.charger_test_begin(_charger_stub(status))
    assert out["ok"] is False and out["reason"] == ("not_connected" if status == "disconnected" else "not_ready")


def test_drive_statistics_find_the_last_plug_in_when_the_charger_waits_for_the_car() -> None:
    """engine/history/efficiency.py peak_battery_level_after_last_plug: the last status before the unplug is wait_for_car (plugged in,
    not charging), so the plug-in is still found and the peak of the battery counts."""
    import datetime  # noqa: PLC0415
    from types import SimpleNamespace  # noqa: PLC0415

    from custom_components.cable_juice_planner.engine.history.efficiency import HistoryEfficiency  # noqa: PLC0415

    now = datetime.datetime(2026, 6, 1, 12, 0)
    statuses = {now - datetime.timedelta(hours=3): "charging", now - datetime.timedelta(hours=2): "wait_for_car"}

    class History:
        def get_values(self, entity_id, start, end, include_timestamps=False, error_state=None):
            return statuses if entity_id == "sensor.status" else [40.0, 62.0]

    stub = SimpleNamespace(
        is_charger_configured=lambda: True, now=lambda: now, history=History(), is_ev_configured=lambda: True,
        config={"charger": {"entity_ids": {"status_entity_id": "sensor.status"}}, "ev_car": {"entity_ids": {"usable_battery_level_entity_id": "sensor.level"}}},
        own_entity_id=lambda *_: "sensor.own",
    )
    assert HistoryEfficiency.peak_battery_level_after_last_plug(stub) == 62.0
