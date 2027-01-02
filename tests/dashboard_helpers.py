"""What the dashboard tests share: the entities of an instance, and the cards of a generated dashboard."""
from __future__ import annotations

import yaml

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.management.dashboard_build import render_dashboard


def _own(prefix: str) -> set[str]:
    own = const.object_prefix(prefix)
    ids = {f"switch.{own}_{key}" for key, info in const.SWITCH_SETTINGS.items() if info.get("requires") in (None, "ev")}
    ids |= {f"number.{own}_{key}" for key, info in const.NUMBER_SETTINGS.items() if info.get("requires") in (None, "ev", "public_charging")}
    ids |= {f"sensor.{own}_{key}" for key, info in const.SENSOR_DEFS.items() if info[3] in (None, "ev")}
    ids |= {f"time.{own}_{key}" for key in const.TIME_SETTINGS} | {f"datetime.{own}_{key}" for key in const.DATETIME_SETTINGS}
    ids |= {f"select.{own}_{key}" for key in const.SELECT_SETTINGS} | {f"button.{own}_{key}" for key in (*const.BUTTON_KEYS, *const.EV_BUTTON_KEYS)}
    return ids


def _cards(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _cards(value)
    elif isinstance(node, list):
        for item in node:
            yield from _cards(item)


def _block(view: dict, key: str, value: str) -> list[dict]:
    """The heading with this key (e.g. "heading" or "icon") and the cards under it, up to the next heading of its
    section: a section can hold several headings."""
    for section in view["sections"]:
        cards = section["cards"]
        starts = [index for index, card in enumerate(cards) if card.get("type") == "custom:cjp-heading-card"]
        for start, stop in zip(starts, [*starts[1:], len(cards)]):
            if cards[start].get(key) == value:
                return cards[start:stop]
    raise AssertionError(f"no heading with {key} {value}")


def _settings_sections(options: dict, existing: set[str]) -> dict[str, list[str]]:
    """Section heading -> entity ids of the Settings view."""
    return _sections_of(yaml.safe_load(render_dashboard(const.build_config(options), "tesla", "entry1", existing))["views"][1])


def _sections_of(settings: dict) -> dict[str, list[str]]:
    sections = {}
    for grid in (card for card in _cards(settings) if card.get("type") == "grid"):
        heading = None
        for card in grid["cards"]:
            if card.get("type") == "custom:cjp-heading-card":
                heading = card["heading"]
            elif card.get("type") == "entities":
                sections.setdefault(heading, []).extend(row if isinstance(row, str) else row["entity"] for row in card["entities"] if isinstance(row, str) or "entity" in row)
    return sections


def _analysis_groups(dashboard: dict) -> list[tuple[str, list[str]]]:
    """The analysis view as (group heading, [section headings]); the History has its own heading and closes the last group."""
    view = next(view for view in dashboard["views"] if view["path"] == "analysis")
    assert "dense_section_placement" not in view  # dense placement could pull a section above its group heading
    groups: list[tuple[str, list[str]]] = []
    for section in view["sections"]:
        cards = section.get("cards") or []
        headings = [card for card in cards if card.get("type") == "custom:cjp-heading-card"]
        if len(cards) == 1 and headings and headings[0].get("heading_style") == "title":
            assert section["column_span"] == 4
            groups.append((headings[0]["heading"], []))
        elif not headings:  # the History: its heading and Read more are dropped as empty (as before), the graphs stay
            if groups[-1][0] != "Historik":
                groups.append(("Historik", []))
        else:
            groups[-1][1].extend(card["heading"] for card in headings)  # a section can hold several
    return groups
