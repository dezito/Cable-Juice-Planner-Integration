"""docs/ai-setup.md: the prompt users paste into an AI chat names the inputs of the charger and the car blueprint, their
paths and files of this repository, so an assistant never works from names that do not exist."""
from __future__ import annotations

import json
import pathlib
import re

import pytest

from homeassistant.util import yaml as yaml_util

from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.management.blueprint_install import SOURCE

ROOT = pathlib.Path(__file__).parents[1]
DOCS = ROOT / "docs"
PAGE = DOCS / "ai-setup.md"
# the blueprints a new automation is made from; charger_control.yaml (the earlier one) is no longer used
BLUEPRINTS = ("control_charger.yaml", "control_car.yaml")
RAW = "https://raw.githubusercontent.com/dezito/Cable-Juice-Planner-Integration/feature/charger-units/"


def _text() -> str:
    return PAGE.read_text(encoding="utf-8").replace("\r\n", "\n")


def _blueprint(name: str) -> dict:
    return yaml_util.parse_yaml((SOURCE / name).read_text(encoding="utf-8"))


def _inputs(name: str) -> set[str]:
    """Every input of a blueprint, also the ones inside a section."""
    names: set[str] = set()
    for key, value in _blueprint(name)["blueprint"]["input"].items():
        if isinstance(value, dict) and "input" in value:
            names.update(value["input"])
        else:
            names.add(key)
    return names


@pytest.mark.parametrize("name", BLUEPRINTS)
def test_the_fallback_list_has_every_input_of_the_blueprint_and_no_other(name: str) -> None:
    """The lists are for an assistant that cannot open the blueprints: a missing input is never filled in, and Home
    Assistant silently drops a name that is not an input, so a setting the user believes in would do nothing."""
    listed = re.search(rf"^ *- `{re.escape(name)}`:(.*?)(?=^ *- |\Z)", _text(), re.S | re.M)
    assert listed, f"the prompt has no list of the inputs of {name}"
    assert set(re.findall(r"`([a-z0-9_]+)`", listed.group(1))) == _inputs(name)


def test_the_prompt_names_files_that_exist() -> None:
    text = _text()
    raw = re.findall(re.escape(RAW) + r"(\S+)", text)
    assert {pathlib.PurePosixPath(path).name for path in raw} >= set(BLUEPRINTS)
    for path in raw:
        assert (ROOT / path.rstrip(".,)")).is_file(), path
    for name in set(re.findall(r"\b([a-z0-9-]+\.md)\b", text)):
        assert any(path for path in DOCS.rglob(name) if "development" not in path.parts), name
    paths = re.findall(rf"\b{DOMAIN}/([a-z0-9_]+\.yaml)\b", text)
    assert set(BLUEPRINTS) <= set(paths)
    for name in paths:
        assert (SOURCE / name).is_file(), name


def test_the_prompt_gives_the_home_assistant_version_and_the_blueprint_names_of_the_repository() -> None:
    text = _text()
    minimum = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))["homeassistant"]
    assert re.findall(r"needs (\d{4}\.\d+) or newer", text) == [minimum.removesuffix(".0")]
    flat = re.sub(r"\s+", " ", text)
    for name in BLUEPRINTS:
        assert f"**{_blueprint(name)['blueprint']['name']}**" in flat, name


def _claimed(flat: str, start: str, end: str) -> set[str]:
    """The names in backticks in the part of the prompt between two sentences."""
    part = re.search(rf"{re.escape(start)}(.*?){re.escape(end)}", flat)
    assert part, start
    return set(re.findall(r"`([a-z0-9_]+)`", part.group(1)))


@pytest.mark.parametrize("name", BLUEPRINTS)
def test_the_variables_the_prompt_says_a_blueprint_has_are_there(name: str) -> None:
    """What the prompt claims about the variables each blueprint gives the actions (the charger's circuit limit, the
    car's charge limit and preheating, and what both have) holds in the two blueprint files."""
    flat = re.sub(r"\s+", " ", _text())
    both = _claimed(flat, "Both blueprints have", "Only the charger blueprint has") - {"message"}
    only_charger = _claimed(flat, "Only the charger blueprint has", "Only the car blueprint has")
    only_car = _claimed(flat, "Only the car blueprint has", " - Fill in")
    variables = set(_blueprint(name)["variables"])
    mine, other = (only_charger, only_car) if name == "control_charger.yaml" else (only_car, only_charger)
    assert both | mine <= variables, (both | mine) - variables
    assert not other & variables, other & variables
    # a range such as `phase_1` ... `phase_3` names the first and the last
    assert both >= {"phase_1", "max_phase", "phases", "charger_enabled", "fail_safe"}
    assert only_charger >= {"circuit_phase_1"} and only_car >= {"charging_limit", "preheat_departure", "preheat_defrost"}


def test_the_prompt_names_the_earlier_blueprint_as_it_is_called_now() -> None:
    """The earlier blueprint is still in the integration, and its name says it is no longer used."""
    assert "charger_control.yaml" in _text() and (SOURCE / "charger_control.yaml").is_file()
    assert _blueprint("charger_control.yaml")["blueprint"]["name"].endswith("(no longer used)")
    flat = re.sub(r"\s+", " ", _text())
    assert f"*{_blueprint('charger_control.yaml')['blueprint']['name']}*" in flat
