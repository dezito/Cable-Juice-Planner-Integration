"""The chart presets of the cards file are generated from the dashboard template (tools/gen_presets.py).

The block must be up to date, and a preset card with the options the dashboard builder used must give the same chart as the generated
dashboard: tests/frontend/generated_parity.js compares them (series, axes, texts, sensors, code) in several languages and units, with
another prefix and with the optional sensors left out.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.management.dashboard_build import external_entities, live_sensors, render_dashboard
from custom_components.cable_juice_planner.utils.formatting import load_texts

from .test_dashboard import _own
from .test_engine import OPTIONS
from .test_frontend_js import CARDS, FRONTEND, RUNTIME

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "cable_juice_planner"
_spec = importlib.util.spec_from_file_location("gen_presets", ROOT / "tools" / "gen_presets.py")
GEN = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(GEN)


# The names are what a user writes in `preset:`; a rename or a reorder of the template must not change them silently (add a name here, never edit one).
PRESET_NAMES = [
    "battery_forecast",
    "price",
    "economy_sources",
    "economy_prices",
    "planned",
    "drive_temperature",
    "price_forecast",
    "price_forecast_error",
    "forecast_consumption",
    "forecast_weekday",
    "loss",
    "loss_parts",
    "soc_power",
    "capacity",
    "what_if_chart_cost",
    "what_if_chart_diff",
    "what_if_chart_saving",
    "what_if_chart_settings",
    "what_if_chart_cumulative_diff",
    "what_if_chart_ns",
    "what_if_chart_unit",
    "what_if_chart_energy",
    "what_if_chart_solar_value",
    "what_if_chart_solar_cumulative",
    "what_if_chart_subscription",
    # parts of a chart (tools/gen_presets.py SPLITS)
    "price_only",
    "price_solar",
    "price_plan",
    "battery_level",
    "battery_distance",
]


def test_the_preset_names_are_the_ones_users_write() -> None:
    presets, _ = GEN.preset_records()
    assert list(presets) == PRESET_NAMES


def test_no_preset_uses_a_text_the_builder_swaps_for_a_virtual_car() -> None:
    # without a car integration the builder swaps these texts (dashboard_build.render_dashboard); they sit in a history-style card
    # and in a markdown table. A chart preset that came to use one would show the car's wording to a virtual car.
    swapped = {"history_battery", "soc_power_samples", "soc_power_tapers", "soc_power_explain"}
    _, texts = GEN.preset_records()
    assert not swapped & set(texts["en"])
    assert not swapped & {p for unit in GEN.units(GEN.template()) for p in GEN.placeholders(unit)}


def test_a_part_of_a_chart_holds_the_series_and_axes_it_is_named_for() -> None:
    # written out, not derived: the parity test builds both sides with the same split, so a wrong index would pass it
    presets, texts = GEN.preset_records()
    expected = {
    "price_only": (["@@incl_taxes@@", "@@sell_price@@", "@@forecast@@"], ["price", "zone"], [0, 1]),
    "price_solar": (["@@solar_forecast@@"], ["solar"], [0]),
    "price_plan": (["@@incl_taxes@@", "@@sell_price@@", "@@forecast@@", "@@planned_charging@@"], ["price", "zone", "charge"], [0, 1, 3]),
    "battery_level": (["@@battery_forecast@@", "@@planned_charging@@"], ["level", "charge"], None),
    "battery_distance": (["@@distance_per_day@@"], ["distance"], None),
    }
    assert list(expected) == [sp["name"] for sp in GEN.SPLITS[GEN.PREFIX]]
    for name, (series, axes, tooltip) in expected.items():
        record = presets[name]
        chart = GEN.chart_of({"kind": "template" if record.get("template") else "chart", "node": record["config"]})
        assert [s["name"] for s in chart["series"]] == series, name
        assert [a["id"] for a in chart["yaxis"]] == axes, name
        assert {s["yaxis_id"] for s in chart["series"]} <= set(axes), name
        assert chart["apex_config"].get("tooltip", {}).get("enabledOnSeries") == tooltip or tooltip is None, name
        assert all(f"preset_{name}" in texts[lang] for lang in texts if lang != "en-GB"), name
    # the part that is the solar forecast alone cannot be drawn without a forecast sensor: the card says so instead of showing a flat 0
    assert "solar_forecast" in presets["price_solar"]["need"]


def test_the_generated_presets_are_up_to_date() -> None:
    text, _ = GEN.current()
    assert GEN.merged(text) == text, "run python tools/gen_presets.py"


def test_every_chart_of_the_template_is_a_preset_with_a_text_in_every_language() -> None:
    presets, texts = GEN.preset_records()
    assert len(presets) == len(GEN.units(GEN.template())) + len(GEN.SPLITS.get(GEN.PREFIX, [])) and presets
    for lang in [lang for lang in const.LANGUAGES if lang != "en-GB"]:
        assert all(f"preset_{name}" in texts[lang] for name in presets), lang
    # the keys of every language are the same (English is the fallback only of en-GB, which holds just what differs)
    assert len({tuple(sorted(table)) for lang, table in texts.items() if lang != "en-GB"}) == 1


def _scenario(name: str, language: str, prefix: str, distance: str = "km", **options) -> dict:
    config = const.build_config({**OPTIONS, "language": language, **options})
    own = const.object_prefix(prefix)
    mapping = external_entities(config)
    existing = _own(prefix) | {target for target in mapping.values() if target} | {"sensor.ev_battery_level", "sensor.charger_status", "sensor.price"}
    text = render_dashboard(config, prefix, "entry1", existing, distance=distance)
    built = GEN.units(yaml.safe_load(text))
    units = GEN.units(GEN.template())
    assert len(built) == len(units), "a chart of the template is missing in the built dashboard: the scenario must keep them all"
    presets, _ = GEN.preset_records()
    names = GEN.main_names(units, GEN.base_default(), GEN.NAMES.get(GEN.PREFIX, {}))
    live = live_sensors(config, own, existing)
    values = {
        "price_unit": load_texts(language)["dashboard.valuta"], "refund": abs(config["prices"].get("refund", 0.0)) > 0,
        "price_sensor": mapping["sensor.price_chart_provider"], "solar_forecast": mapping["sensor.solcast_pv_forecast_forecast_today"],
        "soc": live.get("soc"), "charger_power": live.get("charger_power"), "temp": live.get("temp"),
    }
    charts = []
    # the parts of a chart (SPLITS) are compared with the same split of the built chart
    parts = [(GEN.split_unit(built[names.index(sp["parent"])], sp, load_texts(language, distance=distance)), sp["name"]) for sp in GEN.SPLITS.get(GEN.PREFIX, [])]
    unbuildable: list[str] = []
    for unit, preset in [*zip(built, names), *parts]:
        record = presets[preset]
        chosen = {o["name"]: values[o["name"]] for o in record.get("options", []) if values[o["name"]]}
        if any(n not in chosen for n in record.get("need", [])):
            unbuildable.append(preset)  # (cannot be drawn without it: the card says so, which the needs check of the script covers)
            continue
        expected = GEN.cleaned(unit)
        GEN.chart_of({"kind": "template" if record.get("template") else "chart", "node": expected}).pop("live_axis", None)
        charts.append({"preset": preset, "entity": f"sensor.{own}_{record['entity']}", "options": chosen, "expected": expected})
    return {
        "unbuildable": unbuildable, "name": name, "language": language, "length": distance, "charts": charts,
        # every sensor of the integration: the card finds its own sensor among them, as it does on a page of the user's own
        "sensors": sorted({c["entity"] for c in charts} | {e for e in existing if e.startswith(f"sensor.{own}_")} | set(re.findall(rf"sensor\.{own}_[a-z0-9_]+", text))),
    }


SCENARIOS = [
    ("default", ("da", "tesla"), {}),
    ("english in miles, another prefix", ("en", "house2", "mi"), {}),
    ("german, solar forecast and a refund", ("de", "tesla"), {"production_entity_id": "sensor.solar", "forecast_entity_id": "sensor.my_solcast_today", "refund": 0.2}),
    ("polish", ("pl", "tesla"), {}),
    ("ukrainian", ("uk", "tesla"), {}),
]


@pytest.mark.skipif(RUNTIME is None, reason="Node is not installed (or set CARDS_JS_RUNTIME)")
def test_a_preset_card_gives_the_chart_of_the_generated_dashboard(tmp_path: Path) -> None:
    scenarios = [_scenario(name, *args, **options) for name, args, options in SCENARIOS]
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"domain": DOMAIN, "scenarios": scenarios}), encoding="utf-8")
    runtime, env = RUNTIME
    result = subprocess.run(
        [runtime, str(FRONTEND / "generated_parity.js"), str(CARDS[0]), str(cases)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300, cwd=FRONTEND, env=env, check=False,
    )
    failed = [line for line in result.stdout.splitlines() if line.startswith("FAILED")]
    assert result.returncode == 0 and not failed and not result.stderr.strip(), "\n".join(failed) + result.stderr[-600:]
    assert re.search(r"\d+ checks, 0 FAILED", result.stdout)
    assert "ok     the price unit is the card's own, else the currency" in result.stdout  # (not skipped)
