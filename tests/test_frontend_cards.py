"""The dashboard cards bundled with the integration (management/frontend.py and frontend/cjp-cards.js)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

import custom_components.cable_juice_planner as integration
import asyncio

from custom_components.cable_juice_planner.management import frontend as cards

from .conftest import async_setup, async_unload_and_join, make_entry, set_source_states

GENERAL = re.compile(r"/\* ---- general ---- \*/\n(.*?)/\* ---- end general ---- \*/\n", re.S)
INTEGRATION = re.compile(r"/\* ---- integration ---- \*/\n(.*?)/\* ---- end integration ---- \*/\n", re.S)
# names of an integration: none may appear in a general region (the powerRole "powerwall" is a product name and allowed)
FOREIGN = re.compile(
    r"battmind|cjp|Cable Juice|charge_timestamps|battery_level_flow|battery_forecast|charging_watts|charge_plan"
    r"|distance_forecast|powerwall_action|charger_action",
    re.IGNORECASE,
)
LANGS = {"da", "en", "de", "pl", "uk", "nl", "sv", "nb", "fr", "fi", "es", "it"}


@pytest.fixture
def urls(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """The URLs added to and removed from the frontend's extra JavaScript (no frontend is set up in these tests)."""
    calls: dict[str, list[str]] = {"add": [], "remove": []}
    monkeypatch.setattr(cards.frontend, "add_extra_js_url", lambda hass, url, *args, **kwargs: calls["add"].append(url))
    monkeypatch.setattr(cards.frontend, "remove_extra_js_url", lambda hass, url, *args, **kwargs: calls["remove"].append(url))
    return calls


def _js() -> str:
    return cards.CARDS_FILE.read_text(encoding="utf-8")


async def test_two_entries_add_one_url(hass: HomeAssistant, urls) -> None:
    await async_setup_component(hass, "http", {})
    await cards.async_load_cards(hass, "car_a")
    await cards.async_load_cards(hass, "car_b")
    assert len(urls["add"]) == 1
    assert urls["add"][0].startswith(f"{cards.CARDS_PATH}?v=")


async def test_unload_one_keeps_the_url_and_the_last_removes_it(hass: HomeAssistant, urls) -> None:
    await async_setup_component(hass, "http", {})
    await cards.async_load_cards(hass, "car_a")
    await cards.async_load_cards(hass, "car_b")
    await cards.async_unload_cards(hass, "car_a")
    assert urls["remove"] == []
    await cards.async_unload_cards(hass, "car_b")
    assert urls["remove"] == urls["add"]


async def test_load_again_after_unload(hass: HomeAssistant, urls, monkeypatch: pytest.MonkeyPatch) -> None:
    await async_setup_component(hass, "http", {})
    registered: list[object] = []
    original = hass.http.async_register_static_paths

    async def record(configs):
        registered.append(configs)
        return await original(configs)

    monkeypatch.setattr(hass.http, "async_register_static_paths", record)
    await cards.async_load_cards(hass, "car_a")
    await cards.async_unload_cards(hass, "car_a")
    await cards.async_load_cards(hass, "car_a")
    assert len(registered) == 1, "a static path cannot be removed, so it is registered once per instance"
    assert len(urls["add"]) == 2
    assert len(urls["remove"]) == 1


async def test_the_file_is_served(hass: HomeAssistant, hass_client_no_auth, urls) -> None:
    await async_setup_component(hass, "http", {})
    await cards.async_load_cards(hass, "car_a")
    client = await hass_client_no_auth()
    response = await client.get(cards.CARDS_PATH)
    assert response.status == 200
    assert "customElements.define" in await response.text()


async def test_the_url_hash_follows_the_content(hass: HomeAssistant, urls, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    first = tmp_path / "first.js"
    second = tmp_path / "second.js"
    first.write_text("// first release", encoding="utf-8")
    second.write_text("// second release", encoding="utf-8")
    await async_setup_component(hass, "http", {})
    monkeypatch.setattr(cards, "CARDS_FILE", first)
    await cards.async_load_cards(hass, "car_a")
    await cards.async_unload_cards(hass, "car_a")
    monkeypatch.setattr(cards, "CARDS_FILE", second)
    await cards.async_load_cards(hass, "car_a")
    assert re.fullmatch(rf"{re.escape(cards.CARDS_PATH)}\?v=[0-9a-f]{{12}}", urls["add"][0])
    assert urls["add"][0] != urls["add"][1]


async def test_no_http_is_not_an_error(hass: HomeAssistant, urls) -> None:
    assert getattr(hass, "http", None) is None
    await cards.async_load_cards(hass, "car_a")
    await cards.async_unload_cards(hass, "car_a")
    assert urls == {"add": [], "remove": []}


async def test_missing_file_adds_no_url(
    hass: HomeAssistant, urls, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    await async_setup_component(hass, "http", {})
    monkeypatch.setattr(cards, "CARDS_FILE", tmp_path / "missing.js")
    await cards.async_load_cards(hass, "car_a")
    assert urls["add"] == []
    assert "Could not read the dashboard cards" in caplog.text


def test_the_file_has_its_regions_once() -> None:
    text = _js()
    assert len(GENERAL.findall(text)) == 2
    assert len(INTEGRATION.findall(text)) == 1
    # the general code, the integration's own parts, then the general code again (the second general region is the last)
    markers = re.findall(r"/\* ---- (general|end general|integration|end integration) ---- \*/", text)
    assert markers == ["general", "end general", "integration", "end integration", "general", "end general"]


def test_the_general_regions_name_no_integration() -> None:
    for body in GENERAL.findall(_js()):
        found = FOREIGN.search(body)
        assert found is None, found.group(0) if found else ""


def test_the_file_names_no_other_integration() -> None:
    # no other integration's name, not even in a comment
    assert "battmind" not in _js().lower()


def test_the_elements_are_defined_with_the_cjp_prefix() -> None:
    text = _js()
    general = "".join(GENERAL.findall(text))
    assert "prefix: 'cjp'" in text
    for name in ("chart-card", "template-card", "status-card", "demo-card", "effects-panel"):
        assert f"`${{P}}-{name}`" in general, name
    assert "`ll-strategy-view-${P}-effects`" in general
    assert "type: 'cjp-chart-card'" in text
    assert "type: 'cjp-status-card'" in text


_TABLE_EXTRA = {
    "LTXT": {"car"},
    "STATUS_TXT": {"next_departure"},
    "INSIGHT_TXT": {"next_charge", "next_trip", "at_departure", "expected"},
}


def _keys_by_language(body: str) -> dict[str, set[str]]:
    return {lang: set(re.findall(r"(\w+): '", rest)) for lang, rest in re.findall(r"^\s+(\w\w): \{(.*)\},?$", body, re.M)}


@pytest.mark.parametrize("table", sorted(_TABLE_EXTRA))
def test_text_tables_have_the_same_keys_in_every_language(table: str) -> None:
    text = _js()
    shared = re.search(rf"const {table} = \{{\n((?:  \w\w: \{{.*\}},\n)+)\}};", text)
    spec = re.search(rf"^    {table}: \{{\n((?:      \w\w: \{{.*\}},\n)+)    \}},", text, re.M)
    assert shared and spec, table
    base = _keys_by_language(shared.group(1))
    extra = _keys_by_language(spec.group(1))
    merged = {lang: base[lang] | extra.get(lang, set()) for lang in base}
    assert set(merged) == LANGS, table
    assert len({frozenset(keys) for keys in merged.values()}) == 1, (table, merged)
    assert _TABLE_EXTRA[table] <= merged["da"], table


def test_every_language_table_has_every_language() -> None:
    tables = re.findall(r"^const (\w+) = \{\n((?:  \w\w: .*\n)+)\};", _js(), re.M)
    assert tables
    for name, body in tables:
        assert set(re.findall(r"^  (\w\w): ", body, re.M)) == LANGS, name


async def test_a_car_entry_adds_one_url_and_unloading_removes_it(hass: HomeAssistant, urls) -> None:
    await async_setup_component(hass, "http", {})
    set_source_states(hass)
    entry = make_entry()
    await async_setup(hass, entry)
    assert len(urls["add"]) == 1
    assert urls["remove"] == []
    await async_unload_and_join(hass, entry)
    assert urls["remove"] == urls["add"]


async def test_a_later_setup_step_failing_leaves_no_url(hass: HomeAssistant, urls, monkeypatch: pytest.MonkeyPatch) -> None:
    await async_setup_component(hass, "http", {})
    set_source_states(hass)

    def failing_step(hass_: HomeAssistant, entry_: object) -> None:
        raise RuntimeError("a later setup step fails")

    # the voltage check runs after the cards are loaded
    monkeypatch.setattr(integration, "async_check_voltage", failing_step)
    entry = make_entry()
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert len(urls["add"]) == 1
    assert urls["remove"] == urls["add"]
    coordinator = getattr(entry, "runtime_data", None)
    for name in ("_executor", "_what_if_executor"):
        if coordinator is not None and hasattr(coordinator, name):
            await hass.async_add_executor_job(getattr(coordinator, name).shutdown, True)


async def test_a_failing_static_path_still_sets_the_entry_up(
    hass: HomeAssistant, urls, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await async_setup_component(hass, "http", {})
    await async_setup_component(hass, "frontend", {})
    set_source_states(hass)

    async def refused(configs) -> None:
        raise RuntimeError("the static path is refused")

    monkeypatch.setattr(hass.http, "async_register_static_paths", refused)
    entry = make_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert urls["add"] == []
    assert "Could not serve the dashboard cards" in caplog.text
    await async_unload_and_join(hass, entry)


async def test_two_car_entries_share_one_url(hass: HomeAssistant, urls) -> None:
    await async_setup_component(hass, "http", {})
    set_source_states(hass)
    first, second = make_entry(), make_entry("second")
    await async_setup(hass, first)
    await async_setup(hass, second)
    assert len(urls["add"]) == 1
    await async_unload_and_join(hass, first)
    assert urls["remove"] == []
    await async_unload_and_join(hass, second)
    assert urls["remove"] == urls["add"]


async def test_reloading_one_car_keeps_one_url(hass: HomeAssistant, urls) -> None:
    await async_setup_component(hass, "http", {})
    set_source_states(hass)
    first, second = make_entry(), make_entry("second")
    await async_setup(hass, first)
    await async_setup(hass, second)
    await async_unload_and_join(hass, first)
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(urls["add"]) == 1
    assert urls["remove"] == []
    await async_unload_and_join(hass, first)
    await async_unload_and_join(hass, second)


async def test_two_loads_at_the_same_time_add_one_url_and_register_once(
    hass: HomeAssistant, urls, monkeypatch: pytest.MonkeyPatch
) -> None:
    await async_setup_component(hass, "http", {})
    registered: list[object] = []
    original = hass.http.async_register_static_paths

    async def record(configs):
        registered.append(configs)
        return await original(configs)

    monkeypatch.setattr(hass.http, "async_register_static_paths", record)
    await asyncio.gather(cards.async_load_cards(hass, "car_a"), cards.async_load_cards(hass, "car_b"))
    assert len(urls["add"]) == 1
    assert len(registered) == 1


def test_a_header_cell_follows_the_alignment_of_its_column() -> None:
    """The header of a right-aligned (---:) or centred (:---:) markdown column stands above its values, not to the left."""
    css = _js().split("const MARKDOWN_CSS = `", 1)[1].split("`;", 1)[0]
    assert "th{text-align:left;" in css
    assert 'th[align=right],th[style*="text-align: right"],th[style*="text-align:right"]{text-align:right}' in css
    assert 'th[align=center],th[style*="text-align: center"],th[style*="text-align:center"]{text-align:center}' in css
    assert css.index("th{text-align:left;") < css.index("th[align=right]")


def test_a_chart_with_its_own_x_labels_gets_no_kpi_tiles() -> None:
    """The weekday charts put weekday names on stand-in dates: tiles would name those dates ("Mon 7/12" for a Saturday)."""
    condition = next(line for line in _js().splitlines() if "fxk('kpitiles')" in line)
    assert "!this._hasXf" in condition
