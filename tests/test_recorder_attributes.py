"""Guard for the recorder's attribute limit.

Home Assistant's recorder drops ALL attributes of a state (not just the large one) when the encoded attributes
exceed 16384 bytes, after removing the entity's unrecorded attributes. A subclass REPLACES `_unrecorded_attributes`
(`Entity.__init_subclass__` rebuilds the combined set from the most derived class only), so a subclass that sets its
own set silently loses what the base excluded. These tests make that visible:

* every CJP entity class that publishes attributes is MATCH_ALL (nothing but device class, unit, friendly name and state
  class is recorded) or is named, with a reason, in SMALL_ATTRIBUTES;
* every CJPEntity subclass keeps `description` and `help` out of the recorder;
* every key of `sensor.UNRECORDED` is created as a MATCH_ALL sensor by the real `async_setup_entry`;
* the recorder's own function stores a MATCH_ALL state with 100 KB of attributes as a few bytes.
"""
from __future__ import annotations

import importlib
import inspect
import json
from types import SimpleNamespace

import pytest

from homeassistant.const import EVENT_STATE_CHANGED, MATCH_ALL
from homeassistant.core import Event, State
from homeassistant.helpers.entity import Entity

from custom_components.cable_juice_planner import sensor as sensor_platform
from custom_components.cable_juice_planner.const import CHARGER_PHASE_SENSORS, SENSOR_DEFS
from custom_components.cable_juice_planner.entity import CJPEntity

PACKAGE = "custom_components.cable_juice_planner"
# every module that defines entity classes (datetime and time keep theirs in utils/, the platform modules import them)
ENTITY_MODULES = (
    "sensor", "binary_sensor", "select", "event", "switch", "number", "button", "datetime", "time", "utils.datetime", "utils.time",
)
# what the recorder stores of a MATCH_ALL state (homeassistant.components.recorder.db_schema._MATCH_ALL_KEEP)
MATCH_ALL_KEEP = {"device_class", "unit_of_measurement", "friendly_name", "state_class"}
HELP_ATTRIBUTES = {"description", "help"}

# Classes that publish attributes and are NOT MATCH_ALL, with why their attributes stay under the 16384 bytes the recorder
# allows. A CJPEntity subclass listed here must also keep `description` and `help` (the static texts) out of the recorder,
# the base class does (test_cjp_entity_subclasses_keep_help_texts_out). The large attributes (markdown, plans, charts, models)
# are only on the keys of sensor.UNRECORDED, which are created as a MATCH_ALL sensor (test_unrecorded_keys_are_match_all_sensors).
SMALL_ATTRIBUTES = {
    # generic bases: the attributes of coordinator.attributes[key] for keys that are not in sensor.UNRECORDED are scalars,
    # short strings and the amps of the three phases; a settings entity (number, select, switch, ...) has only description/help
    "CJPEntity": "base: small scalar attributes of the keys outside UNRECORDED; description and help excluded",
    "CJPUpdatingEntity": "base: as CJPEntity, adds only the update signal",
    # Checked against every set_attr() of the engine: outside UNRECORDED the largest are the dict expensive_hours of
    # forced_charging_daily_battery_level (one 'timestamp: price' entry per expensive hour of the price horizon, a few days
    # at most, about 40 bytes each), the two months of company_car_report (11 values each), unused_solar_production_availability_prediction (at most 6 entries) and
    # last_drive_efficiency_data of drive_efficiency_last_battery_level (9 fields). A new growing attribute belongs on a key of UNRECORDED.
    "CJPSensor": "scalar attributes of the keys outside sensor.UNRECORDED (price breakdown strings, learned distance, ...) and the bounded dicts above",
    "CJPActionSensor": "charger_action: mode, amps of the phases and the circuit, preheat times, decision string; 'updated' excluded",
    "CJPChargerFacingSensor": "as CJPSensor: the amps of the phases and the power of the plugged-in car, scalars",
    "CJPChargerActionSensor": "charger_unit_action: mode, amps of the phases and the circuit, the decision string and the label of the car; 'updated' excluded",
    "CJPChargerCarsSensor": "the cars of one charger (name and a flag each, about 100 bytes per car) and the charger's entity ids (a handful)",
    "CJPCarChargersSensor": "the titles of the chargers of one car and the chargers that look for or ask about the car (about 150 bytes per charger)",
    "CJPActiveCarSelect": "one string: how the plugged-in car was chosen",
    "CJPNumber": "settings entity: description/help only (excluded)",
    "CJPSelect": "settings entity: description/help only (excluded)",
    "CJPChosenHourSelect": "the chosen hours are excluded (at most one short row per hour of the plan), so are the options (Home Assistant's own)",
    "CJPChosenHourActionSelect": "form field: description/help only (excluded)",
    "CJPChosenHourButton": "button: description/help only (excluded)",
    "CJPSwitch": "settings entity: description/help only (excluded)",
    "CJPChargerTestSwitch": "settings entity: description/help only (excluded)",
    "CJPButton": "button: description/help only (excluded)",
    "_AdminButton": "button base: description/help only (excluded)",
    "CJPExportButton": "admin button: description/help only (excluded)",
    "CJPExportDebugButton": "admin button: description/help only (excluded)",
    "CJPExportHistoryButton": "admin button: description/help only (excluded)",
    "CJPExportCompanyCarButton": "admin button: description/help only (excluded)",
    "CJPResetDashboardButton": "admin button: description/help only (excluded)",
    "CJPDateTime": "settings entity: description/help only (excluded)",
    "CJPTime": "settings entity: description/help only (excluded)",
    "CJPEvRequest": "event entity: help_attributes() only, i.e. description/help (excluded)",
    # site entities (not CJPEntity): a handful of numbers and booleans
    "CJPSiteSensor": "fuse, margin, phase flags and the list of cars of the site (about 400 bytes per car; 'cars' is excluded)",
    "CJPSiteIslanded": "island_limit and island_binds",
}


def _effective(cls: type) -> frozenset[str]:
    """What the recorder leaves out for this class (Entity.__init_subclass__ builds the same union)."""
    return frozenset(cls._unrecorded_attributes | cls._entity_component_unrecorded_attributes)


def _subclasses(cls: type) -> set[type]:
    found: set[type] = set()
    for sub in cls.__subclasses__():
        found.add(sub)
        found |= _subclasses(sub)
    return found


def _publishes_attributes(cls: type) -> bool:
    """The class (or a base of this package) defines extra_state_attributes or sets _attr_extra_state_attributes."""
    return any(
        base.__module__.startswith(PACKAGE)
        and (
            "extra_state_attributes" in vars(base)
            or "_attr_extra_state_attributes" in vars(base)
            or "_attr_extra_state_attributes" in inspect.getsource(base)  # also one assigned in __init__
        )
        for base in cls.__mro__
    )


def _entity_classes() -> dict[str, type]:
    """Every entity class defined in this package that publishes attributes, by class name."""
    for name in ENTITY_MODULES:
        importlib.import_module(f"{PACKAGE}.{name}")
    classes = [cls for cls in _subclasses(Entity) if cls.__module__.startswith(PACKAGE) and _publishes_attributes(cls)]
    by_name = {cls.__name__: cls for cls in classes}
    assert len(by_name) == len(classes), "two entity classes share a name: the allowlist is keyed by class name"
    return dict(sorted(by_name.items()))


ENTITY_CLASSES = _entity_classes()
MATCH_ALL_CLASSES = {name: cls for name, cls in ENTITY_CLASSES.items() if MATCH_ALL in _effective(cls)}


def test_entity_classes_are_found() -> None:
    """The discovery finds the platforms' classes (a broken discovery would let every other test pass on nothing)."""
    assert {"CJPSensor", "CJPUnrecordedSensor", "CJPNumber", "CJPSelect", "CJPSwitch", "CJPButton", "CJPEvRequest", "CJPSiteSensor"} <= set(
        ENTITY_CLASSES
    )


@pytest.mark.parametrize("name", sorted(ENTITY_CLASSES))
def test_attributes_are_match_all_or_listed_as_small(name: str) -> None:
    cls = ENTITY_CLASSES[name]
    assert MATCH_ALL in _effective(cls) or name in SMALL_ATTRIBUTES, (
        f"{name} publishes attributes but is neither MATCH_ALL in _unrecorded_attributes nor in SMALL_ATTRIBUTES: "
        "the recorder drops all of a state's attributes above 16384 bytes. Set frozenset({MATCH_ALL}), or add the "
        "class to SMALL_ATTRIBUTES with the reason its attributes stay small."
    )


def test_small_attributes_list_is_current() -> None:
    stale = sorted(set(SMALL_ATTRIBUTES) - set(ENTITY_CLASSES))
    assert not stale, f"SMALL_ATTRIBUTES names classes that no longer publish attributes: {stale}"
    redundant = sorted(name for name in SMALL_ATTRIBUTES if name in MATCH_ALL_CLASSES)
    assert not redundant, f"SMALL_ATTRIBUTES lists classes that are MATCH_ALL now, remove them: {redundant}"
    assert all(SMALL_ATTRIBUTES.values()), "every SMALL_ATTRIBUTES entry needs a reason"


def test_cjp_entity_base_keeps_help_texts_out() -> None:
    assert HELP_ATTRIBUTES <= _effective(CJPEntity)


@pytest.mark.parametrize("name", sorted(name for name, cls in ENTITY_CLASSES.items() if issubclass(cls, CJPEntity)))
def test_cjp_entity_subclasses_keep_help_texts_out(name: str) -> None:
    """A subclass replaces the set, so one that sets its own must list description and help again."""
    effective = _effective(ENTITY_CLASSES[name])
    required = _effective(CJPEntity) & HELP_ATTRIBUTES
    assert MATCH_ALL in effective or required <= effective, (
        f"{name} replaces _unrecorded_attributes and lost {sorted(required - effective)} of CJPEntity's: the static help texts "
        "would be stored with every state change. Repeat them in the subclass's set."
    )


async def test_unrecorded_keys_are_match_all_sensors(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real sensor.async_setup_entry creates every key of UNRECORDED (and the charger test) as a MATCH_ALL sensor."""
    created: list[tuple[type, str]] = []

    def spy(real: type) -> type:
        """A subclass that only records the key; it inherits the unrecorded set of the real class."""

        def __init__(self, coordinator, key: str = "charger_test", *definition) -> None:
            created.append((real, key))

        return type(real.__name__, (real,), {"__init__": __init__})

    for name in ("CJPSensor", "CJPActionSensor", "CJPUnrecordedSensor", "CJPChargerTestSensor", "CJPChargerFacingSensor"):
        monkeypatch.setattr(sensor_platform, name, spy(getattr(sensor_platform, name)))
    monkeypatch.setattr(sensor_platform, "requirement_met", lambda *_: True)  # every key of SENSOR_DEFS is created
    entities: list = []
    entry = SimpleNamespace(runtime_data=SimpleNamespace(object_prefix="cjp"), entry_id="entry")
    await sensor_platform.async_setup_entry(None, entry, lambda new, *_: entities.extend(new))  # type: ignore[arg-type]

    routed = {key: real for real, key in created}
    assert len(routed) == len(created), "a key is created twice"
    missing = [key for key in sensor_platform.UNRECORDED if key not in SENSOR_DEFS]
    assert not missing, f"UNRECORDED names keys that are not sensors (SENSOR_DEFS): {missing}"
    for key in sensor_platform.UNRECORDED:
        assert MATCH_ALL in _effective(routed[key]), f"sensor {key} is in UNRECORDED but routed to {routed[key].__name__}, which records its attributes"
    assert MATCH_ALL in _effective(routed["charger_test"]), "the charger test sensor (markdown of every step) must be MATCH_ALL"
    for key, real in routed.items():
        if key in CHARGER_PHASE_SENSORS:
            assert real.__name__ == "CJPChargerFacingSensor", f"sensor {key} follows the plugged-in car but is routed to {real.__name__}"
        elif key not in sensor_platform.UNRECORDED and key not in ("charger_test", "charger_action"):
            assert real is sensor_platform.CJPSensor.__mro__[1], f"sensor {key} is routed to {real.__name__}, not the plain sensor"


def _recorded(unrecorded: frozenset[str], attributes: dict) -> bytes:
    """The bytes the recorder stores for a state change, by the recorder's own function."""
    db_schema = pytest.importorskip(
        "homeassistant.components.recorder.db_schema", reason="the recorder (SQLAlchemy) can't be imported: size test skipped"
    )
    state_attributes = getattr(db_schema, "StateAttributes", None)
    shared_attrs_bytes_from_event = getattr(state_attributes, "shared_attrs_bytes_from_event", None)
    if shared_attrs_bytes_from_event is None:
        pytest.skip("StateAttributes.shared_attrs_bytes_from_event is gone in this Home Assistant: size test skipped")
    state = State("sensor.cjp_test_analysis", "on", attributes, state_info={"unrecorded_attributes": unrecorded})
    event = Event(EVENT_STATE_CHANGED, {"entity_id": state.entity_id, "new_state": state, "old_state": None})
    return shared_attrs_bytes_from_event(event, None)


def _big_attributes() -> dict:
    attributes = {
        "friendly_name": "Analysis",
        "unit_of_measurement": "kWh",
        "device_class": "energy",
        "state_class": "measurement",
        "markdown": "x" * 60_000,
        "plan": [{"hour": hour, "price": 1.2345, "reason": "cheap hour"} for hour in range(1500)],
    }
    assert len(json.dumps(attributes)) > 100_000
    return attributes


@pytest.mark.parametrize("name", sorted(MATCH_ALL_CLASSES))
def test_match_all_state_with_100_kb_attributes_is_recorded_small(name: str) -> None:
    """Through the recorder's own function: MATCH_ALL leaves only device class, unit, name and state class (< 12 KiB)."""
    result = _recorded(_effective(MATCH_ALL_CLASSES[name]), _big_attributes())
    assert len(result) < 12 * 1024, f"{name}: {len(result)} bytes recorded"
    assert set(json.loads(result)) == MATCH_ALL_KEEP, f"{name}: the recorder kept {sorted(json.loads(result))}"


def test_oversized_attributes_without_match_all_are_dropped_whole() -> None:
    """The failure the guard prevents: without MATCH_ALL the recorder stores {} for the whole state, unit and name too."""
    assert _recorded(frozenset(HELP_ATTRIBUTES), _big_attributes()) == b"{}"
