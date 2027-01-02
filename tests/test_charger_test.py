"""The test of the user's charger automation: the steps, judging the power, the search for the current that works, the texts."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from custom_components.cable_juice_planner.const import CHARGER_TEST_STATUSES, build_config
from custom_components.cable_juice_planner.engine.control.charger_test import (
    MAX_ADJUSTMENTS,
    SKIP_REASONS,
    STOP_REASONS,
    amps_list,
    amps_unproven,
    build_charger_test_markdown,
    build_steps,
    car_phases_of,
    charger_step_text,
    judge_at_measured_voltage,
    judge_power,
    measured_voltage,
    next_amps,
    overdraw_w,
    power_is_capped,
)
from custom_components.cable_juice_planner.management.automation_inputs import (
    AMPS_INPUTS,
    START_INPUTS,
    STOP_INPUTS,
    automations_using_blueprint,
    has_steps,
)
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard
from custom_components.cable_juice_planner.utils.formatting import translate

from .charger_test_helpers import ACTION, VOLTAGE, _table_rows
from .dashboard_helpers import _own
from .engine_helpers import OPTIONS as ENGINE_OPTIONS

TEXT_DIR = Path(__file__).parents[1] / "custom_components" / "cable_juice_planner" / "texts"


def _steps(phases: int = 3, max_amp: int = 16, solar: bool = True) -> list[dict]:
    power_dict = {}
    for amps in range(6, 17):
        power_dict[amps * VOLTAGE] = {"amp": float(amps), "phase": 1.0, "watt": amps * VOLTAGE}
    for amps in range(5, max_amp + 1):
        watt = amps * VOLTAGE * phases
        if watt > 16 * VOLTAGE:
            power_dict[watt] = {"amp": float(amps), "phase": float(phases), "watt": watt}
    return build_steps(power_dict if solar else {}, max_amp, phases, VOLTAGE, solar)


# --- the steps ----------------------------------------------------------------------------------------------------


def test_the_steps_are_the_maximum_and_the_lowest_and_highest_step_of_each_number_of_phases() -> None:
    steps = {step["name"]: step for step in _steps()}
    assert list(steps) == ["max", "min", "single_max", "single_min"]
    assert (steps["max"]["phases"], steps["max"]["amps"], steps["max"]["search"]) == (3, 16, -1)
    assert (steps["min"]["phases"], steps["min"]["amps"], steps["min"]["search"]) == (3, 6, 1)  # 5 A on three phases is less than 16 A on one
    assert (steps["single_max"]["phases"], steps["single_max"]["amps"], steps["single_max"]["search"]) == (1, 16, -1)
    assert (steps["single_min"]["phases"], steps["single_min"]["amps"], steps["single_min"]["search"]) == (1, 6, 1)
    assert steps["max"]["expected_w"] == 16 * 3 * VOLTAGE and steps["single_min"]["expected_w"] == 6 * VOLTAGE


def test_without_solar_steps_only_the_maximum_is_a_step() -> None:
    assert [step["name"] for step in _steps(solar=False)] == ["max"]


def test_a_single_phase_charger_has_one_group() -> None:
    steps = _steps(phases=1)
    assert [step["name"] for step in steps] == ["max", "min"] and all(step["phases"] == 1 for step in steps)


def test_the_amps_are_put_on_the_first_phases() -> None:
    assert amps_list(10, 1) == [10, 0, 0] and amps_list(10, 3) == [10, 10, 10]


def test_the_power_must_match_the_amps_within_five_percent_and_150_watt() -> None:
    assert judge_power(3680.0, 3600.0) and judge_power(3680.0, 3800.0)
    assert not judge_power(3680.0, 4300.0)  # one amp more on three phases
    assert not judge_power(10350.0, 9660.0)  # 15 A on three phases, the charger gave 14 A
    assert not judge_power(3680.0, 0.0)
    assert judge_power(1380.0, 1250.0) and not judge_power(1380.0, 1000.0)


def _tries(*pairs) -> list[dict]:
    return [{"amps": amps, "ok": ok} for amps, ok in pairs]


def test_the_search_goes_two_amps_towards_the_middle_and_then_one_back() -> None:
    low = {"search": 1, "low": 6, "high": 16}
    assert next_amps(low, _tries((6, False))) == 8
    assert next_amps(low, _tries((6, False), (8, True))) == 7  # between the failing and the working one
    assert next_amps(low, _tries((6, False), (8, True), (7, True))) is None  # 7 works and 6 does not: done
    assert next_amps(low, _tries((6, False), (8, True), (7, False))) is None  # 8 is the lowest that works
    assert next_amps(low, _tries((6, False), (8, False))) == 10
    assert next_amps(low, _tries((6, True))) is None  # the step's own current works
    high = {"search": -1, "low": 6, "high": 16}
    assert next_amps(high, _tries((16, False))) == 14
    assert next_amps(high, _tries((16, False), (14, True))) == 15
    assert next_amps(high, _tries((16, False), (14, True), (15, False))) is None
    assert next_amps(high, _tries((16, False), (14, False), (12, True))) == 13


def test_power_clearly_above_the_published_amps_is_an_overdraw() -> None:
    assert overdraw_w(1380.0) == 1880.0  # at least 500 W
    assert overdraw_w(11040.0) == 13800.0  # 25 %
    assert 16 * 3 * VOLTAGE > overdraw_w(16 * VOLTAGE)  # a charger that does not switch to one phase


def test_a_car_that_charges_on_fewer_phases_is_found() -> None:
    assert car_phases_of(16, 3, VOLTAGE, 16 * VOLTAGE) == 1
    assert car_phases_of(16, 3, VOLTAGE, 16 * 2 * VOLTAGE) == 2
    assert car_phases_of(16, 3, VOLTAGE, 5000.0) is None  # matches no number of phases
    assert car_phases_of(16, 1, VOLTAGE, 16 * VOLTAGE) is None  # one phase can not be fewer


def _watts(*triples) -> list[dict]:
    return [{"amps": amps, "watt": watt, "ok": ok} for amps, watt, ok in triples]


def test_power_that_does_not_rise_with_the_amps_is_a_limit_of_the_car_or_the_charger() -> None:
    threshold = 5 * VOLTAGE
    capped = _watts((16, 8000, False), (14, 8000, False), (12, 8000, True), (13, 8000, False))
    assert power_is_capped(-1, capped, capped[2], threshold)
    rising = _watts((16, 0, False), (14, 9660, True), (15, 0, False))  # the higher currents gave nothing: not a cap
    assert not power_is_capped(-1, rising, rising[1], threshold)
    assert not power_is_capped(1, capped, capped[2], threshold)  # a lowest step searches upwards: higher currents are not "nearer"
    flat = _watts((6, 3000, False), (8, 3000, False), (10, 3050, False))  # charges, at the same power whatever the amps
    assert power_is_capped(1, flat, None, threshold)
    assert not power_is_capped(1, _watts((6, 0, False), (8, 0, False)), None, threshold)  # does not charge at all
    assert not power_is_capped(1, _watts((6, 3000, False)), None, threshold)  # one current says nothing


def test_the_voltage_is_measured_when_the_power_follows_the_amps_at_another_voltage() -> None:
    threshold = 5 * VOLTAGE
    # a debug export: the 1-phase steps of a Tesla on an Easee charger, 240 V set, the grid gave about 223 V under the load
    real = _watts((16, 3563, False), (14, 3131, False), (12, 2669, False), (10, 2246, False), (8, 1776, True), (6, 1348, True))
    assert measured_voltage(real, 1, 240.0, threshold) == pytest.approx(223.3, abs=0.5)
    # attempts that gave nothing do not count
    assert measured_voltage(_watts((16, 0, False), (12, 2669, True), (6, 1348, True)), 1, 240.0, threshold) == pytest.approx(223.5, abs=0.6)
    # a charger that always gives one amp less: the power per amp drifts with the amps
    short = _watts(*((amps, (amps - 1) * VOLTAGE, False) for amps in (16, 14, 12, 10, 8)))
    assert measured_voltage(short, 1, VOLTAGE, threshold) is None
    # two currents close together can't tell an amp short from a voltage
    assert measured_voltage(_watts((16, 15 * VOLTAGE, False), (14, 13 * VOLTAGE, False)), 1, VOLTAGE, threshold) is None
    assert measured_voltage(_watts((16, 3400, False)), 1, VOLTAGE, threshold) is None
    # a car that limits its power
    assert measured_voltage(_watts((16, 8000, False), (14, 8000, False), (12, 8000, True), (8, 5520, True)), 3, VOLTAGE, threshold) is None
    # a voltage far from the setting: a car on fewer phases than published, not the grid
    assert measured_voltage(_watts((16, 16 * VOLTAGE, False), (8, 8 * VOLTAGE, False)), 3, VOLTAGE, threshold) is None


def _export_step(name: str, phases: int, configured: int, *triples, status: str = "ok") -> dict:
    attempts = _watts(*triples)
    best = attempts[-1]
    return {
        "name": name, "status": status, "reason": None, "phases": phases, "configured_amps": configured, "amps": best["amps"], "watt": best["watt"],
        "expected_w": best["amps"] * phases * 240.0, "attempts": attempts, "seconds": 60, "limited": False,
    }


# a debug export: 240 V set, the grid gave about 229 V on three phases and 223 V on one; the 1-phase maximum ended on 8 A
EXPORT_STEPS = [
    _export_step("max", 3, 16, (16, 10967, True)),
    _export_step("min", 3, 6, (6, 4137, True)),
    _export_step("single_max", 1, 16, (16, 3563, False), (14, 3131, False), (12, 2669, False), (10, 2246, False), (8, 1776, True), status="adjusted"),
    _export_step("single_min", 1, 6, (6, 1348, True)),
    {"name": "stop", "status": "ok", "reason": None, "phases": 0, "configured_amps": 0, "amps": 0, "watt": 0, "expected_w": 0, "attempts": []},
]


def test_the_steps_are_judged_again_at_the_measured_voltage() -> None:
    threshold = 5 * 240.0
    judged = {step["name"]: step for step in judge_at_measured_voltage(EXPORT_STEPS, 240.0, threshold)}
    single = judged["single_max"]
    assert single["status"] == "ok" and single["amps"] == 16 and single["watt"] == 3563 and not single["limited"]
    assert single["voltage"] == pytest.approx(223.3, abs=0.5) and single["voltage_setting"] == 240.0
    assert judge_power(single["expected_w"], single["watt"]) and all(attempt["ok"] for attempt in single["attempts"])
    assert judged["single_min"]["status"] == "ok" and judged["single_min"]["voltage"] == single["voltage"]
    assert judged["max"]["status"] == "ok" and judged["max"]["voltage"] == pytest.approx(229.2, abs=0.5)
    assert judged["stop"] == EXPORT_STEPS[4]
    assert EXPORT_STEPS[2]["status"] == "adjusted" and "voltage" not in EXPORT_STEPS[2]  # a copy, not changed in place
    assert judge_at_measured_voltage(list(judged.values()), 240.0, threshold) == list(judged.values())  # judged once is judged


def test_a_voltage_near_the_setting_or_a_step_that_proves_nothing_is_left_as_it_is() -> None:
    threshold = 5 * VOLTAGE
    near = [_export_step("max", 3, 16, (16, 16 * 3 * 227, True)), _export_step("min", 3, 6, (6, 6 * 3 * 227, True))]
    assert judge_at_measured_voltage(near, VOLTAGE, threshold) == near  # 227 V is within 2 % of 230 V
    started = {**EXPORT_STEPS[0], "status": "adjusted", "already_charging": True}
    overdraw = {**EXPORT_STEPS[2], "status": "fail", "reason": "overdraw", "attempts": _watts((16, 11000, False))}
    judged = {step["name"]: step for step in judge_at_measured_voltage([started, EXPORT_STEPS[1], overdraw, EXPORT_STEPS[3]], 240.0, 5 * 240.0)}
    assert judged["max"]["status"] == "adjusted" and judged["max"]["voltage"]  # a start that is not proven stays a note
    assert judged["single_max"] == overdraw and "voltage" not in judged["single_min"]  # one current on one phase proves nothing


def _record(name: str, phases: int, *triples, status: str = "adjusted") -> dict:
    return {"name": name, "status": status, "phases": phases, "attempts": _watts(*triples)}


def test_the_amps_are_not_proven_when_the_power_was_the_same_at_every_current() -> None:
    threshold = 5 * VOLTAGE
    stuck = [  # a charger that stays at 6 A on three phases whatever is published
        _record("max", 3, (16, 4140, False), (14, 4140, False), (12, 4140, False)),
        _record("min", 3, (6, 4140, True), status="ok"),
        {"name": "stop", "status": "ok", "phases": 0, "attempts": []},
    ]
    assert amps_unproven(stuck, VOLTAGE, threshold)
    capped = [_record("max", 3, (16, 7360, False), (11, 7360, True)), _record("min", 3, (6, 4140, True), status="ok")]
    assert not amps_unproven(capped, VOLTAGE, threshold)  # a car that limits the power at the top: the lowest step follows the amps
    assert not amps_unproven([_record("max", 3, (16, 11040, True), status="ok")], VOLTAGE, threshold)  # one power asked for proves nothing
    paused = [_record("max", 3, (16, 4140, False), (14, 0, False)), _record("min", 3, (6, 4140, True), status="ok")]
    assert amps_unproven(paused, VOLTAGE, threshold)  # a current that gave nothing is not a power that followed the amps
    skipped = [_record("max", 3, (16, 4140, False)), _record("min", 3, (6, 2000, False), status="skip")]
    assert not amps_unproven(skipped, VOLTAGE, threshold)  # a step that was not judged does not count
    switching = [  # a charger that switches the phases but stays at 6 A: other powers on one and three phases, none per amps
        _record("max", 3, (16, 4140, False), (14, 4140, False)), _record("min", 3, (6, 4140, True), status="ok"),
        _record("single_max", 1, (16, 1380, False), (14, 1380, False)), _record("single_min", 1, (6, 1380, True), status="ok"),
    ]
    assert amps_unproven(switching, VOLTAGE, threshold)
    one_group_follows = [*switching[:2], _record("single_max", 1, (16, 3680, True), status="ok"), switching[3]]
    assert not amps_unproven(one_group_follows, VOLTAGE, threshold)


def test_a_limited_step_tells_the_highest_current_and_what_a_car_that_always_takes_less_needs() -> None:
    texts = _texts("en")
    t = lambda key, **fmt: translate(texts, key, **fmt)  # noqa: E731
    top = {"name": "max", "status": "adjusted", "limited": True, "phases": 3, "configured_amps": 25, "amps": 16, "watt": 11040,
           "expected_w": 11040, "attempts": _watts((25, 11040, False), (23, 11040, False))}
    text = charger_step_text(t, top)
    assert "11040 W" in text and "25 A" in text and "16 A" in text and "full or cold" in text
    low = {**top, "name": "min", "configured_amps": 6, "amps": 6, "watt": 3000, "attempts": _watts((6, 3000, False), (8, 3000, False), (10, 3000, False))}
    text = charger_step_text(t, low)
    assert "from 6 A to 10 A" in text and "maximum" not in text  # a car that takes less than the lowest step: no maximum to lower
    unproven = {**top, "status": "skip", "reason": "amps_unproven", "watt": 4140}
    assert "4140 W" in charger_step_text(t, unproven)


def test_the_search_stays_in_the_group_and_gives_up_after_a_few() -> None:
    low = {"search": 1, "low": 6, "high": 9}
    assert next_amps(low, _tries((6, False), (8, False))) == 9  # the jump is cut at the top of the group
    assert next_amps(low, _tries((6, False), (8, False), (9, False))) is None
    wide = {"search": 1, "low": 6, "high": 40}
    tries = [(6 + 2 * index, False) for index in range(MAX_ADJUSTMENTS + 1)]
    assert next_amps(wide, _tries(*tries)) is None and next_amps(wide, _tries(*tries[:-1])) is not None


# --- which steps the automation has -----------------------------------------------------------------------------


def _file(tmp_path, automations) -> str:
    import yaml

    path = tmp_path / "automations.yaml"
    path.write_text(yaml.safe_dump(automations), encoding="utf-8")
    return str(path)


def _use(inputs: dict, path: str = "cable_juice_planner/charger_control.yaml") -> dict:
    return {"alias": "charger", "use_blueprint": {"path": path, "input": inputs}}


def test_the_inputs_of_the_automation_of_this_action_sensor_are_found(tmp_path) -> None:
    steps = [{"action": "test.set_current"}]
    file = _file(tmp_path, [
        _use({"action_sensor": ACTION, "amps_actions": steps}),
        _use({"action_sensor": "sensor.cjp_other_charger_action", "stop_actions": steps}),
        _use({"action_sensor": ACTION, "stop_actions": steps}, path="someone/else.yaml"),
        {"alias": "plain", "actions": []},
    ])
    found = automations_using_blueprint(file, ACTION)
    assert found == [{"action_sensor": ACTION, "amps_actions": steps}]
    assert has_steps(found, "amps_actions") is True and has_steps(found, "circuit_actions") is False
    assert has_steps([], "amps_actions") is None  # not found: not known


def test_the_current_start_and_stop_can_be_done_by_several_inputs() -> None:
    steps = [{"action": "test.step"}]
    car = [{"car_start_actions": steps, "car_stop_actions": steps, "car_amps_actions": steps}]
    assert has_steps(car, *AMPS_INPUTS) and has_steps(car, *START_INPUTS) and has_steps(car, *STOP_INPUTS)
    master = [{"circuit_actions": steps}]
    assert has_steps(master, *AMPS_INPUTS) and not has_steps(master, *START_INPUTS)
    pausing = [{"amps_actions": steps}]  # a charger that pauses at 0 A
    assert has_steps(pausing, *START_INPUTS) and has_steps(pausing, *STOP_INPUTS)
    car_amps = [{"car_amps_actions": steps}]  # the car's current is never set to 0
    assert not has_steps(car_amps, *START_INPUTS) and not has_steps(car_amps, *STOP_INPUTS)


def test_an_automation_that_is_not_found_is_not_known(tmp_path) -> None:
    assert automations_using_blueprint(str(tmp_path / "missing.yaml"), ACTION) == []
    broken = tmp_path / "broken.yaml"
    broken.write_text("- [unclosed", encoding="utf-8")
    assert automations_using_blueprint(str(broken), ACTION) == []


# --- the texts ----------------------------------------------------------------------------------------------------


def _texts(language: str) -> dict[str, str]:
    texts: dict[str, str] = {}

    def flatten(data: dict, prefix: str = "") -> None:
        for key, value in data.items():
            if isinstance(value, dict):
                flatten(value, f"{prefix}{key}.")
            else:
                texts[f"{prefix}{key}"] = value

    flatten(json.loads((TEXT_DIR / f"{language}.json").read_text(encoding="utf-8")))
    return texts


STEP_RESULTS = [
    {"name": name, "status": status, "reason": reason, "phases": 3, "configured_amps": 16, "amps": 15, "watt": 3400, "expected_w": 3680,
     "attempts": [{"amps": 16, "watt": 0, "ok": False}, {"amps": 15, "watt": 3400, "ok": True}], "seconds": 80}
    for name in ("max", "min", "single_max", "single_min", "stop")
    for status, reason in (
        ("ok", None), ("adjusted", None), ("fail", None), ("fail", "overdraw"),
        *(("skip", r) for r in SKIP_REASONS),
    )
] + [
    {**STEP_BASE, "status": "adjusted", **extra}
    for STEP_BASE in [
        {"name": name, "reason": None, "phases": 3, "configured_amps": 16, "amps": 12, "watt": 8000, "expected_w": 8280, "attempts": []}
        for name in ("max", "min", "single_max", "single_min")
    ]
    for extra in (
        {"limited": True}, {"already_charging": True}, {"limited": True, "already_charging": True}, {"judged_phases": 1},
        {"voltage": 223.3, "voltage_setting": 240.0}, {"voltage": 223.3, "voltage_setting": 240.0, "judged_phases": 1},
    )
] + [
    {**STEP_BASE, "status": "ok", "voltage": 229.2, "voltage_setting": 240.0}
    for STEP_BASE in [
        {"name": name, "reason": None, "phases": 3, "configured_amps": 16, "amps": 16, "watt": 10967, "expected_w": 11002, "attempts": []}
        for name in ("max", "single_max")
    ]
] + [
    {"name": "limit", "status": status, "reason": reason, "phases": 0, "configured_amps": 0, "amps": 0, "watt": 0, "expected_w": 0,
     "attempts": [], "seconds": 40, "limit_from": 80, "limit_to": 90, "limit_seen": 80}
    for status, reason in (("ok", None), ("fail", None), *(("skip", r) for r in SKIP_REASONS))
]


@pytest.mark.parametrize("language", ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
def test_every_text_of_the_result_exists_in_every_language(language) -> None:
    texts = _texts(language)

    def t(key, **fmt):
        assert key in texts, f"{language}: {key}"
        return translate(texts, key, **fmt)

    for status in CHARGER_TEST_STATUSES:
        for reason in (None, *STOP_REASONS):
            for automation, amps_control, car_phases in (("found", True, 1), ("unknown", False, None)):
                for put_back in (None, {"ok": True, "limit": 80}, {"ok": False, "limit": 80}):
                    markdown = build_charger_test_markdown(t, {
                        "status": status, "steps": STEP_RESULTS, "reason": reason, "automation": automation, "amps_control": amps_control,
                        "car_phases": car_phases, "limit_put_back": put_back,
                    })
                    assert "{" not in markdown and "ui.charger_test" not in markdown
        assert "ui.charger_test" not in build_charger_test_markdown(t, {"status": status, "steps": [], "reason": "completed"})
    # a running test: every step is a row from the start (waiting, or tested now), with the progress and the legend
    plan = [{"name": name, "amps": 16, "phases": 3} for name in ("max", "min", "single_max", "single_min", "stop", "limit")]
    for current in (None, "min", "limit"):
        markdown = build_charger_test_markdown(t, {"status": "running", "steps": STEP_RESULTS[:1], "reason": None, "plan": plan, "current": current})
        assert "{" not in markdown and "ui.charger_test" not in markdown
    assert "ui.charger_test" not in build_charger_test_markdown(t, {"status": "idle", "steps": [], "reason": None})
    for key in ("dashboard.section_charger_test", "dashboard.help_charger_test"):
        assert key in texts


def test_the_placeholders_of_a_text_are_the_same_in_every_language() -> None:
    english = {key: value for key, value in _texts("en").items() if key.startswith("ui.charger_test.")}
    assert len(english) > 40
    for language in ("da", "de", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"):
        texts = _texts(language)
        for key, value in english.items():
            assert key in texts, f"{language}: {key}"
            assert sorted(re.findall(r"{(\w+)}", texts[key])) == sorted(re.findall(r"{(\w+)}", value)), f"{language}: {key}"


@pytest.mark.parametrize("language", ["da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"])
def test_the_dashboard_shows_the_switch_the_status_and_the_result(language) -> None:
    existing = _own("mycar") | {"switch.cjp_mycar_charger_test_run", "sensor.cjp_mycar_charger_test"}
    content = render_dashboard(build_config({**ENGINE_OPTIONS, "language": language}), "mycar", "entry1", existing)
    for entity in ("switch.cjp_mycar_charger_test_run", "sensor.cjp_mycar_charger_test"):
        assert entity in content
    assert content.count("sensor.cjp_mycar_charger_test") >= 2 and "@@" not in content
    assert _texts(language)["dashboard.section_charger_test"] in content


def test_the_markdown_shows_a_row_per_step_and_what_was_tried() -> None:
    texts = _texts("da")
    t = lambda key, **fmt: translate(texts, key, **fmt)  # noqa: E731
    steps = [STEP_RESULTS[0], {**STEP_RESULTS[2], "status": "fail"}, {**STEP_RESULTS[4], "status": "skip", "reason": "no_data"}]
    markdown = build_charger_test_markdown(t, {"status": "done", "steps": steps, "reason": None, "automation": "found", "amps_control": True})
    rows = [line for line in markdown.splitlines() if line.startswith("| ") and "---" not in line][1:]
    assert [row.split(" | ")[0] for row in rows] == ["| ✅", "| ❌", "| 🔧"]
    assert "Prøvet" in rows[1] and "16 A: 0 W" in rows[1]
    assert "1 af 3" in markdown


def test_a_running_test_lists_every_step_from_the_start_with_the_progress() -> None:
    texts = _texts("da")
    t = lambda key, **fmt: translate(texts, key, **fmt)  # noqa: E731
    plan = [
        {"name": "max", "amps": 16, "phases": 3}, {"name": "min", "amps": 6, "phases": 3}, {"name": "stop", "amps": 0, "phases": 0},
        {"name": "limit", "amps": 0, "phases": 0},
    ]
    done = STEP_RESULTS[0]
    assert done["name"] == "max"
    base = {"status": "running", "reason": None, "automation": "found", "amps_control": True, "plan": plan}
    # started: nothing is done, every step waits (the first is not "testing now" until it is measured), with the progress
    start = build_charger_test_markdown(t, {**base, "steps": [], "current": None})
    rows = _table_rows(start)
    assert [row[0] for row in rows] == ["⏳"] * 4
    assert rows[0][1] == "Maksimum: 16 A på 3 fase(r)" and rows[2][1] == "Stop opladning" and rows[3][1] == "Ladegrænse i bilen"
    assert "0 af 4" in start and "▶️" in start.splitlines()[-1] and "⏳" in start.splitlines()[-1]  # the progress and the legend
    # one done, the second is measured now, the rest waits: the stop and the charge limit are last
    mid = build_charger_test_markdown(t, {**base, "steps": [done], "current": "min"})
    rows = _table_rows(mid)
    assert [row[0] for row in rows] == ["✅", "▶️", "⏳", "⏳"]
    assert rows[1][2] == texts["ui.charger_test.testing"] and rows[2][2] == texts["ui.charger_test.waiting"]
    assert "1 af 4" in mid
    # the note on the car's charge limit still sits above the legend while the test runs
    note = build_charger_test_markdown(t, {**base, "steps": [done], "current": None, "limit_put_back": {"ok": None, "limit": 80}})
    assert "80 %" not in note  # ok None: shown only when the test has ended
    # a test that is done (or has no plan, like one restored from before) shows only what has a result, with no waiting rows
    assert [row[0] for row in _table_rows(build_charger_test_markdown(t, {**base, "status": "done", "steps": [done], "current": None}))] == ["✅"]
    old = build_charger_test_markdown(t, {"status": "running", "steps": [done], "reason": None, "automation": "found", "amps_control": True})
    assert [row[0] for row in _table_rows(old)] == ["✅"] and "⏳" not in old


def test_the_markdown_tells_the_measured_voltage_once_per_number_of_phases() -> None:
    texts = _texts("da")
    t = lambda key, **fmt: translate(texts, key, **fmt)  # noqa: E731
    steps = judge_at_measured_voltage(EXPORT_STEPS, 240.0, 5 * 240.0)
    markdown = build_charger_test_markdown(t, {"status": "done", "steps": steps, "reason": None, "automation": "found", "amps_control": True})
    assert "Ret indstillingen" not in markdown
    assert markdown.count("229 V") >= 2 and markdown.count("223 V") >= 2 and markdown.count("240 V") == 2  # in the steps and the notes
