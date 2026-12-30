"""The states of the go-e integrations that CJP reads by the status entity's platform (automation_inputs.PLATFORM_STATUS_ALIASES).

The same word is another state elsewhere ("idle" is no car on go-e, not on every integration), so the table applies only to the
entity whose registry platform says go-e. The user's own blueprint lists win over the table."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.cable_juice_planner.coordinator.status_states import CoordinatorStatusStates
from custom_components.cable_juice_planner.management.automation_inputs import PLATFORM_STATUS_ALIASES

API2 = [("Idle", "disconnected"), ("Inaktiv/Frei", "disconnected"), ("Fehler", "error"), ("Wait for car", "wait_for_car"),
        ("Warte auf Fahrzeug", "wait_for_car"), ("Laden", "charging"), ("Abgeschlossen", "complete")]


def _aliases(platform: str) -> dict[str, str]:
    return dict(PLATFORM_STATUS_ALIASES.get(platform, {}))


@pytest.mark.parametrize(("label", "built_in"), API2)
def test_a_go_e_api2_label_reads_as_its_built_in_state_in_any_case(label: str, built_in: str) -> None:
    stub = SimpleNamespace(status_aliases=_aliases("goecharger_api2"))
    assert CoordinatorStatusStates.canonical_status(stub, label) == built_in
    assert CoordinatorStatusStates.canonical_status(stub, label.upper()) == built_in


def test_go_e_mqtt_idle_is_no_car() -> None:
    stub = SimpleNamespace(status_aliases=_aliases("goecharger_mqtt"))
    assert CoordinatorStatusStates.canonical_status(stub, "idle") == "disconnected"
    assert CoordinatorStatusStates.canonical_status(stub, "wait_for_car") == "wait_for_car"  # built in already


@pytest.mark.parametrize("platform", ["mqtt", "ocpp", "easee", None])
def test_idle_of_another_integration_stays_a_state_cjp_does_not_know(platform) -> None:
    stub = SimpleNamespace(status_aliases=_aliases(platform) if platform else {})
    assert CoordinatorStatusStates.canonical_status(stub, "idle") == "idle"


@pytest.mark.parametrize("label", ["Unbekannt/Fehler", "Unknown/Error", "Error"])
def test_go_e_faults_stay_faults(label: str) -> None:
    stub = SimpleNamespace(status_aliases=_aliases("goecharger_api2"))
    assert CoordinatorStatusStates.canonical_status(stub, label) == label


def test_the_platform_is_read_from_the_entity_registry(hass: HomeAssistant) -> None:
    registry = er.async_get(hass)
    entry = registry.async_get_or_create("sensor", "goecharger_api2", "uid-car-state", suggested_object_id="go_e_car_state")
    stub = SimpleNamespace(hass=hass)
    assert CoordinatorStatusStates._platform_status_aliases(stub, entry.entity_id) == _aliases("goecharger_api2")  # noqa: SLF001
    other = registry.async_get_or_create("sensor", "mqtt", "uid-other", suggested_object_id="other_status")
    assert CoordinatorStatusStates._platform_status_aliases(stub, other.entity_id) == {}  # noqa: SLF001
    assert CoordinatorStatusStates._platform_status_aliases(stub, "sensor.not_in_registry") == {}  # noqa: SLF001



def _stub_for(platforms: dict[str, str], blueprint: dict[str, str] | None = None) -> SimpleNamespace:
    """A coordinator of another charger (the first car's): its own status entity has no go-e platform."""
    stub = SimpleNamespace(status_aliases={}, blueprint_status_aliases=dict(blueprint or {}))
    stub._platform_status_aliases = lambda entity_id: _aliases(platforms[entity_id]) if entity_id in platforms else {}
    stub.canonical_status_for = lambda entity_id, value: CoordinatorStatusStates.canonical_status_for(stub, entity_id, value)
    return stub


def test_another_chargers_go_e_idle_is_read_by_its_own_platform() -> None:
    stub = _stub_for({"sensor.go_e_status": "goecharger_api2"})
    assert CoordinatorStatusStates.canonical_status_for(stub, "sensor.go_e_status", "Idle") == "disconnected"
    assert CoordinatorStatusStates.canonical_status_for(stub, "sensor.other_status", "Idle") == "Idle"


def test_the_blueprint_lists_of_the_charger_win_over_the_platform() -> None:
    stub = _stub_for({"sensor.go_e_status": "goecharger_api2"}, blueprint={"idle": "charging"})
    assert CoordinatorStatusStates.canonical_status_for(stub, "sensor.go_e_status", "Idle") == "charging"


def test_the_charger_unit_reads_its_own_status_entity_not_the_first_cars() -> None:
    from custom_components.cable_juice_planner.charger_unit import ChargerUnit

    unit = ChargerUnit.__new__(ChargerUnit)
    unit._coordinator = lambda: _stub_for({"sensor.go_e_status": "goecharger_api2"})
    assert unit._status(SimpleNamespace(entity_id="sensor.go_e_status", state="Idle")) == "disconnected"
    assert unit._status(SimpleNamespace(entity_id="sensor.other_status", state="Idle")) == "idle"
