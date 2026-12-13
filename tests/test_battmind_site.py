"""BattMind's main fuse: while it protects the main fuse, the shared grid connection uses its fuses, margin, voltage and
phase sensors (and says so in a repair and on its page); otherwise, and when it is disabled or deleted, its own."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry, MockModule, mock_integration

from custom_components.cable_juice_planner.const import CONF_CIRCUITS, DOMAIN
from custom_components.cable_juice_planner.site import battmind_issue_id
from custom_components.cable_juice_planner.utils.battmind import BATTMIND_DOMAIN, battmind_site

from .conftest import async_setup, form_defaults, make_site_entry, set_source_states

MAIN = {f"phase_l{i}_entity_id": f"sensor.main_l{i}" for i in (1, 2, 3)}
BATTMIND_OPTIONS = {
    "fuse_protection": True,
    "fuse_l1": 35.0,
    "fuse_l2": 35.0,
    "fuse_l3": 35.0,
    "margin": 2.0,
    "voltage": 230.0,
    **MAIN,
    "home_battery_priority": "cars_first",
}


async def _set_up(hass: HomeAssistant, entry) -> bool:
    return True


def _battmind(hass: HomeAssistant, **options) -> MockConfigEntry:
    """BattMind's main fuse entry (BattMind itself is not loaded: CJP only reads the entry)."""
    mock_integration(hass, MockModule(BATTMIND_DOMAIN, async_setup_entry=_set_up, async_unload_entry=_set_up))
    entry = MockConfigEntry(domain=BATTMIND_DOMAIN, title="BattMind – main fuse", data={"site": True}, options={**BATTMIND_OPTIONS, **options})
    entry.add_to_hass(hass)
    return entry


def _issue(hass: HomeAssistant, entry: MockConfigEntry):
    return ir.async_get(hass).async_get_issue(DOMAIN, battmind_issue_id(entry.entry_id))


async def _changed(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_battminds_values_are_used_only_while_it_protects_the_main_fuse(hass: HomeAssistant) -> None:
    assert battmind_site(hass) is None  # no BattMind
    entry = _battmind(hass)
    assert battmind_site(hass) == {
        **{key: value for key, value in BATTMIND_OPTIONS.items() if key not in ("fuse_protection", "home_battery_priority")},
    }  # no island keys: an older BattMind main fuse leaves the site's own island settings
    hass.config_entries.async_update_entry(entry, options={**BATTMIND_OPTIONS, "grid_available_entity_id": "", "offgrid_limit": 0.0})
    assert battmind_site(hass)["grid_available_entity_id"] == "" and battmind_site(hass)["offgrid_limit"] == 0.0  # set, but none
    hass.config_entries.async_update_entry(entry, options=BATTMIND_OPTIONS)
    for options, reason in (
        ({"fuse_protection": False}, "protection off"),
        ({"phase_l2_entity_id": ""}, "a phase sensor missing"),
        ({"fuse_l1": "x"}, "an unreadable fuse"),
        ({"fuse_l3": 0}, "no fuse"),
        ({"margin": -1}, "a negative margin"),
        ({"fuse_l2": float("inf")}, "an endless fuse"),
        ({"voltage": float("nan")}, "no number"),
    ):
        hass.config_entries.async_update_entry(entry, options={**BATTMIND_OPTIONS, **options})
        assert battmind_site(hass) is None, reason
    # the switch reads as BattMind reads it: on unless it is off
    hass.config_entries.async_update_entry(entry, options={key: value for key, value in BATTMIND_OPTIONS.items() if key != "fuse_protection"})
    assert battmind_site(hass) is not None
    # a battery entry of BattMind is no main fuse
    hass.config_entries.async_update_entry(entry, options=BATTMIND_OPTIONS)
    battery = MockConfigEntry(domain=BATTMIND_DOMAIN, title="Battery", data={}, options=BATTMIND_OPTIONS)
    battery.add_to_hass(hass)
    assert battmind_site(hass) is not None
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    assert battmind_site(hass) is None  # disabled


async def test_battminds_island_fields_are_read_as_they_are_saved_and_never_drop_the_protection(hass: HomeAssistant) -> None:
    entry = _battmind(hass, grid_available_entity_id=" binary_sensor.grid ", offgrid_limit=12)
    assert battmind_site(hass)["grid_available_entity_id"] == "binary_sensor.grid"
    assert battmind_site(hass)["offgrid_limit"] == 12.0
    for value in ("x", None, -3, float("nan"), float("inf"), 0):  # set but unreadable: none, the protection stays
        hass.config_entries.async_update_entry(entry, options={**BATTMIND_OPTIONS, "grid_available_entity_id": 5, "offgrid_limit": value})
        site = battmind_site(hass)
        assert site is not None and site["offgrid_limit"] == 0.0 and site["grid_available_entity_id"] == "", value


async def test_a_main_fuse_saved_before_the_island_fields_leaves_the_sites_own_island_settings(hass: HomeAssistant) -> None:
    _battmind(hass)
    set_source_states(hass)
    hass.states.async_set("binary_sensor.own_grid", "off")
    entry = make_site_entry(grid_available_entity_id="binary_sensor.own_grid", offgrid_limit=20.0)
    await async_setup(hass, entry)
    site = entry.runtime_data
    assert site.battmind is not None and site.islanded() and site.fuse() == [18.0, 18.0, 18.0]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_site_uses_battminds_island_fields_while_it_protects_and_its_own_otherwise(hass: HomeAssistant) -> None:
    battmind = _battmind(hass, grid_available_entity_id="binary_sensor.battmind_grid", offgrid_limit=10)
    set_source_states(hass)
    hass.states.async_set("binary_sensor.battmind_grid", "off")
    hass.states.async_set("binary_sensor.own_grid", "on")
    entry = make_site_entry(grid_available_entity_id="binary_sensor.own_grid", offgrid_limit=20.0)
    await async_setup(hass, entry)
    site = entry.runtime_data
    assert site.islanded() and site.offgrid_limit == 10.0 and site.fuse() == [8.0, 8.0, 8.0]  # BattMind's sensor and limit
    # BattMind's limit changes: the site follows
    hass.config_entries.async_update_entry(battmind, options={**battmind.options, "offgrid_limit": 15})
    await _changed(hass)
    assert entry.runtime_data.fuse() == [13.0, 13.0, 13.0]
    # BattMind no longer protects: the site's own sensor (on) and limit
    hass.config_entries.async_update_entry(battmind, options={**battmind.options, "fuse_protection": False})
    await _changed(hass)
    site = entry.runtime_data
    assert not site.islanded() and site.offgrid_limit == 20.0 and site.config["grid_available_entity_id"] == "binary_sensor.own_grid"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_site_uses_battminds_main_fuse_and_follows_its_changes(hass: HomeAssistant, monkeypatch) -> None:
    battmind = _battmind(hass)
    set_source_states(hass)
    entry = make_site_entry(fuse_l2=20.0, phase_l1_entity_id="sensor.own_l1")
    await async_setup(hass, entry)
    site = entry.runtime_data
    assert site.fuse() == [33.0, 33.0, 33.0]
    assert site.phase_entities == list(MAIN.values())
    assert _issue(hass, entry).translation_placeholders == {"battmind": battmind.title}
    # an entry of BattMind changes, but not the main fuse: no reload
    battery = MockConfigEntry(domain=BATTMIND_DOMAIN, title="Battery", data={})
    battery.add_to_hass(hass)
    hass.config_entries.async_update_entry(battery, options={"anything": 1})
    hass.config_entries.async_update_entry(battmind, options={**battmind.options, "home_battery_priority": "battery_first"})
    await _changed(hass)
    assert entry.runtime_data is site
    # the protection off: the site's own values, and the repair goes
    hass.config_entries.async_update_entry(battmind, options={**battmind.options, "fuse_protection": False})
    await _changed(hass)
    site = entry.runtime_data
    assert site.battmind is None
    assert site.fuse() == [24.0, 19.0, 24.0]
    assert site.phase_entities == ["sensor.own_l1", "", ""]
    assert _issue(hass, entry) is None
    # on again, with another fuse
    hass.config_entries.async_update_entry(battmind, options={**battmind.options, "fuse_protection": True, "fuse_l1": 40.0})
    await _changed(hass)
    assert entry.runtime_data.fuse() == [38.0, 33.0, 33.0]
    assert _issue(hass, entry) is not None
    # off, and on again with another fuse while the site starts again (its platforms are set up): the last one counts
    forward = hass.config_entries.async_forward_entry_setups
    changes = []

    async def forward_and_change(*args, **kwargs):
        if not changes:
            changes.append(True)
            hass.config_entries.async_update_entry(battmind, options={**battmind.options, "fuse_protection": True, "fuse_l1": 30.0})
        return await forward(*args, **kwargs)

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward_and_change)
    hass.config_entries.async_update_entry(battmind, options={**battmind.options, "fuse_protection": False})
    await _changed(hass)
    assert changes and entry.runtime_data.fuse() == [28.0, 33.0, 33.0]
    assert _issue(hass, entry) is not None
    monkeypatch.undo()
    # disabled: its own again
    await hass.config_entries.async_set_disabled_by(battmind.entry_id, ConfigEntryDisabler.USER)
    await _changed(hass)
    assert entry.runtime_data.battmind is None and _issue(hass, entry) is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_deleted_battmind_main_fuse_gives_the_site_its_own_values_back(hass: HomeAssistant) -> None:
    battmind = _battmind(hass)
    set_source_states(hass)
    entry = make_site_entry(fuse_l1=16.0)
    await async_setup(hass, entry)
    assert entry.runtime_data.fuse()[0] == 33.0
    await hass.config_entries.async_remove(battmind.entry_id)
    await _changed(hass)
    assert entry.runtime_data.battmind is None and entry.runtime_data.fuse()[0] == 15.0
    assert _issue(hass, entry) is None
    # a BattMind main fuse added later is used at once (added as its config flow adds it)
    await hass.config_entries.async_add(
        MockConfigEntry(domain=BATTMIND_DOMAIN, title="BattMind – main fuse", data={"site": True}, options=BATTMIND_OPTIONS)
    )
    await _changed(hass)
    assert entry.runtime_data.fuse()[0] == 33.0
    # the site's repair goes with the site
    await hass.config_entries.async_remove(entry.entry_id)
    await _changed(hass)
    assert _issue(hass, entry) is None


async def test_the_sites_page_leaves_out_what_battmind_sets_and_keeps_its_own_values(hass: HomeAssistant) -> None:
    _battmind(hass)
    entry = make_site_entry(
        fuse_l2=20.0, phase_l1_entity_id="sensor.own_l1", grid_available_entity_id="binary_sensor.own_grid", offgrid_limit=9.0,
        **{CONF_CIRCUITS: [["a", "b"]]},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "site_battmind"
    assert set(form_defaults(result)) == {"urgent_trip_hours"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"urgent_trip_hours": 6})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["urgent_trip_hours"] == 6
    assert entry.options["fuse_l2"] == 20.0 and entry.options["phase_l1_entity_id"] == "sensor.own_l1"
    # BattMind's main fuse sets the island fields too: the site's own stay as they were, for when it no longer protects
    assert entry.options["grid_available_entity_id"] == "binary_sensor.own_grid" and entry.options["offgrid_limit"] == 9.0
    assert entry.options[CONF_CIRCUITS] == [["a", "b"]]
    assert "home_battery_priority" not in entry.options


async def test_a_new_site_with_battminds_main_fuse_asks_only_for_the_rest(hass: HomeAssistant) -> None:
    _battmind(hass)
    set_source_states(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "site"})
    assert result["step_id"] == "site_battmind"
    assert set(form_defaults(result)) == {"urgent_trip_hours"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"urgent_trip_hours": 8})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    await _changed(hass)
    assert entry.options["urgent_trip_hours"] == 8
    # its own are BattMind's of now (no defaults nobody saw): they count when BattMind no longer protects the main fuse
    assert {key: entry.options[key] for key in ("fuse_l1", "margin", "voltage", "phase_l1_entity_id")} == {
        "fuse_l1": 35.0, "margin": 2.0, "voltage": 230.0, "phase_l1_entity_id": "sensor.main_l1",
    }
    assert entry.runtime_data.fuse() == [33.0, 33.0, 33.0]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_new_site_gets_the_full_page_when_battmind_stopped_protecting_meanwhile(hass: HomeAssistant) -> None:
    battmind = _battmind(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "site"})
    assert result["step_id"] == "site_battmind"
    hass.config_entries.async_update_entry(battmind, options={**BATTMIND_OPTIONS, "fuse_protection": False})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"urgent_trip_hours": 8})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "site"


async def test_a_cleared_phase_sensor_on_the_sites_own_page_is_cleared(hass: HomeAssistant) -> None:
    entry = make_site_entry(phase_l1_entity_id="sensor.own_l1", phase_l2_entity_id="sensor.own_l2")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "site"
    values = {key: value for key, value in form_defaults(result).items() if key != "phase_l1_entity_id"}
    values["phase_l2_entity_id"] = "sensor.own_l2"
    result = await hass.config_entries.options.async_configure(result["flow_id"], values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["phase_l1_entity_id"] == "" and entry.options["phase_l2_entity_id"] == "sensor.own_l2"
