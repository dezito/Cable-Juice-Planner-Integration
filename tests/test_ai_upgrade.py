"""docs/ai-upgrade.md: the prompt users paste into an AI chat to upgrade from CJP 1.x to 2.x quotes the repairs, files,
blueprints and versions of this repository, so an assistant never works from names that do not exist."""
from __future__ import annotations

import json
import pathlib
import re

import pytest

from custom_components.cable_juice_planner.management.backup import BACKUP_DIR
from custom_components.cable_juice_planner.management.blueprint_install import SOURCE
from custom_components.cable_juice_planner.management.blueprint_recipe import recipe_name
from custom_components.cable_juice_planner.management.downgrade import UPGRADE_BACKUP_REASON

ROOT = pathlib.Path(__file__).parents[1]
DOCS = ROOT / "docs"
PAGE = DOCS / "ai-upgrade.md"
SOURCES = ROOT / "custom_components" / "cable_juice_planner"
RAW = "https://raw.githubusercontent.com/dezito/Cable-Juice-Planner-Integration/main/"
# the repairs the prompt walks through, by their key in strings.json
REPAIRS = (
    "charger_upgrade",
    "blueprint_update",
    "old_blueprint_in_use",
    "shared_charger",
    "car_automation_commands_charger",
    "car_automation_duplicates_charger",
    "blueprint_automation_lost",
    "downgraded_from_charger_units",
)


def _text() -> str:
    return PAGE.read_text(encoding="utf-8").replace("\r\n", "\n")


def _flat() -> str:
    return re.sub(r"\s+", " ", _text())


def _strings() -> dict:
    return json.loads((SOURCES / "strings.json").read_text(encoding="utf-8"))


def _blueprint_name(file: str) -> str:
    text = (SOURCE / file).read_text(encoding="utf-8")
    return re.search(r"^  name: (.+)$", text, re.M).group(1).strip().strip("\"'")


def test_the_prompt_links_files_that_exist() -> None:
    text = _text()
    raw = re.findall(re.escape(RAW) + r"(\S+)", text)
    assert raw
    for path in raw:
        assert (ROOT / path.rstrip(".,)")).is_file(), path
    for name in set(re.findall(r"\b([a-z0-9-]+\.md)\b", text)):
        assert any(path for path in DOCS.rglob(name) if "development" not in path.parts), name
    for name in set(re.findall(r"cable_juice_planner/([a-z0-9_]+\.yaml)\b", text)):
        assert (SOURCE / name).is_file(), name
    blueprints = {pathlib.PurePosixPath(path).name for path in raw}
    assert {"control_charger.yaml", "control_car.yaml", "charger_control.yaml"} <= blueprints


def test_the_prompt_gives_the_home_assistant_version_of_the_repository() -> None:
    minimum = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))["homeassistant"]
    assert re.findall(r"needs (\d{4}\.\d+) or newer", _text()) == [minimum.removesuffix(".0")]


def test_the_prompt_names_the_blueprints_as_they_are_called_now() -> None:
    flat = _flat()
    for file in ("control_charger.yaml", "control_car.yaml"):
        assert f"**{_blueprint_name(file)}**" in flat, file
    assert _blueprint_name("charger_control.yaml").endswith("(no longer used)")
    assert f"*{_blueprint_name('charger_control.yaml')}*" in flat


@pytest.mark.parametrize("key", REPAIRS)
def test_every_repair_the_prompt_quotes_has_that_title(key: str) -> None:
    """The title in strings.json has placeholders ({car}, {name}): what is left between and after them is quoted."""
    title = _strings()["issues"][key]["title"]
    fixed = [part.strip(" :()") for part in re.split(r"\{[a-z_]+\}", title) if part.strip(" :()")]
    assert fixed, key
    assert any(f"*{part}*" in _flat() for part in fixed), (key, fixed)


def test_the_prompt_names_the_downgrade_support_like_the_faq() -> None:
    """The 1.x version that can be installed over 2.x is named in the prompt and in the FAQ, and is the same one."""
    faq = (DOCS / "faq-troubleshooting.md").read_text(encoding="utf-8")
    section = faq.split("## Going back from version 2.0 to version 1.x", 1)[1].split("\n## ", 1)[0]
    versions = set(re.findall(r"\b(1\.\d+\.\d+) or newer", re.sub(r"\s+", " ", section)))
    prompt = set(re.findall(r"\*\*(1\.\d+\.\d+) or newer\*\*", _text()))
    assert len(versions) == 1, versions
    assert versions <= prompt, (versions, prompt)


def test_the_files_the_prompt_talks_about_are_the_ones_the_code_makes() -> None:
    """The setup file of the repair (with and without a prefix), the backup folder and the backup of a car."""
    text = _text()
    assert recipe_name("ev") == "cable_juice_planner_ev_blueprint_setup.yaml"
    assert "cable_juice_planner_<prefix>_blueprint_setup.yaml" in text
    assert f"`{recipe_name('')}`" in text
    assert BACKUP_DIR in text
    assert f"_{UPGRADE_BACKUP_REASON}.json" in text


@pytest.mark.parametrize("file", ["strings.json", *(f"translations/{code}.json" for code in ("da", "de", "en", "en-GB", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"))])
def test_the_upgrade_repair_says_what_the_faq_says_about_going_back(file: str) -> None:
    """The repair names the 1.x version of the FAQ that can be installed over 2.0, and the FAQ section to read first."""
    heading = "Going back from version 2.0 to version 1.x"
    faq = (DOCS / "faq-troubleshooting.md").read_text(encoding="utf-8")
    assert f"## {heading}" in faq
    section = faq.split(f"## {heading}", 1)[1].split("\n## ", 1)[0]
    version = re.search(r"\b(1\.\d+\.\d+) or newer", re.sub(r"\s+", " ", section)).group(1)
    description = json.loads((SOURCES / file).read_text(encoding="utf-8"))["issues"]["charger_upgrade"]["description"]
    assert version in description and f"*{heading}*" in description, file
