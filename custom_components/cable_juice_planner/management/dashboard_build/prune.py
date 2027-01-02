"""Removes the cards, headings, sections and groups of the template that have nothing to show."""
from __future__ import annotations

from typing import Any

from .template import HEADING_CARD, MARKDOWN_CARD

_DROP = object()


def _is_heading(node: Any) -> bool:
    return isinstance(node, dict) and node.get("type") in (HEADING_CARD, "heading")


def _is_markdown(node: Any) -> bool:
    return isinstance(node, dict) and node.get("type") in (MARKDOWN_CARD, "markdown")


def _own_missing(missing: set[str]) -> set[str]:
    """The missing entities of the integration (markdown texts are checked for these)."""
    return {entity_id for entity_id in missing if ".cjp_" in entity_id}


def _prune(node: Any, missing: set[str]) -> Any:
    """Remove cards/series/list items bound to a missing entity, and containers left empty."""
    if isinstance(node, list):
        items = []
        for item in node:
            if isinstance(item, str) and item in missing:
                continue
            item = _prune(item, missing)
            if item is not _DROP:
                items.append(item)
        return items
    if isinstance(node, dict):
        if node.get("entity") in missing:
            return _DROP
        # a text that shows an entity that does not exist (e.g. the car's analysis without a car)
        # (read more texts look for the help of several entities and show nothing when they are missing)
        content = str(node.get("content", ""))
        if _is_markdown(node) and "@@read_more@@" not in content and any(entity_id in content for entity_id in _own_missing(missing)):
            return _DROP
        # (also visibility: without its entity the card must not end up always visible)
        if any(isinstance(cond, dict) and cond.get("entity") in missing for key in ("conditions", "visibility") for cond in node.get(key) or ()):
            return _DROP
        result = {}
        for key, value in node.items():
            pruned = _prune(value, missing)
            if pruned is _DROP:  # e.g. the single `card:` of a conditional
                return _DROP
            # "conditions": an and/or left without conditions would always be true
            if isinstance(value, list) and value and not pruned and key in ("cards", "series", "entities", "sections", "badges", "chips", "conditions"):
                return _DROP
            result[key] = pruned
        return result
    return node


def _drop_sections(node: Any, headings: tuple[str, ...]) -> Any:
    """Remove the sections (grids) with one of the headings."""
    if isinstance(node, list):
        return [_drop_sections(item, headings) for item in node if not (
            isinstance(item, dict) and item.get("type") == "grid"
            and any(isinstance(card, dict) and card.get("heading") in headings for card in item.get("cards") or ())
        )]
    if isinstance(node, dict):
        return {key: _drop_sections(value, headings) for key, value in node.items()}
    return node


def _drop_empty_headings(node: Any) -> Any:
    """In a section: a heading with nothing but read more texts or fixed explanations left below it is removed with them."""
    if isinstance(node, list):
        return [_drop_empty_headings(item) for item in node]
    if not isinstance(node, dict):
        return node
    node = {key: _drop_empty_headings(value) for key, value in node.items()}
    cards = node.get("cards")
    if node.get("type") == "grid" and isinstance(cards, list) and any(_is_heading(card) for card in cards):
        kept: list = []
        block: list = []
        for card in [*cards, {"type": HEADING_CARD}]:
            if _is_heading(card):
                # only read more or fixed explanations left: nothing to show under the heading
                read_more_only = all(
                    _is_markdown(c) and ("@@read_more@@" in str(c.get("content", "")) or "{" not in str(c.get("content", "")))
                    for c in block[1:]
                )
                # (a group heading stands alone on purpose: _drop_empty_groups removes it)
                if not block or not _is_heading(block[0]) or block[0].get("heading_style") == "title" or not read_more_only:
                    kept.extend(block)
                block = [card]
            else:
                block.append(card)
        node["cards"] = kept
    return node


def _drop_empty_sections(node: Any) -> Any:
    """Remove the sections (grids) left without cards (a heading and its read more removed with the rest)."""
    if isinstance(node, list):
        items = [_drop_empty_sections(item) for item in node]
        return [item for item in items if not (isinstance(item, dict) and item.get("type") == "grid" and item.get("cards") == [])]
    if isinstance(node, dict):
        return {key: _drop_empty_sections(value) for key, value in node.items()}
    return node


def _is_group_heading(item: Any) -> bool:
    """A full-width section with only a title heading: the heading of a group of sections (analysis and settings view)."""
    cards = item.get("cards") if isinstance(item, dict) else None
    return (
        isinstance(item, dict) and item.get("type") == "grid" and item.get("column_span") == 4
        and isinstance(cards, list) and len(cards) == 1 and isinstance(cards[0], dict)
        and _is_heading(cards[0]) and cards[0].get("heading_style") == "title"
    )


def _starts_history(item: Any) -> bool:
    """The history graphs end the last group: they are sections without any heading (or, with a heading of their own, one
    with the icon mdi:chart-line)."""
    if not isinstance(item, dict) or item.get("type") != "grid":
        return False
    cards = [card for card in item.get("cards") or () if isinstance(card, dict)]
    headings = [card for card in cards if _is_heading(card)]
    return not headings or any(card.get("icon") == "mdi:chart-line" for card in headings)


def _drop_empty_groups(node: Any) -> Any:
    """In the analysis and settings view: a group heading with no section below it (before the next group, the history
    graphs of the analysis or the end) is removed."""
    if isinstance(node, list):
        return [_drop_empty_groups(item) for item in node]
    if not isinstance(node, dict):
        return node
    node = {key: _drop_empty_groups(value) for key, value in node.items()}
    sections = node.get("sections")
    if node.get("path") in ("analysis", "settings") and isinstance(sections, list):
        history_ends = node["path"] == "analysis"  # only the analysis has history graphs after its last group
        node["sections"] = [
            item for index, item in enumerate(sections)
            if not (_is_group_heading(item) and (
                index + 1 >= len(sections) or _is_group_heading(sections[index + 1]) or (history_ends and _starts_history(sections[index + 1]))
            ))
        ]
    return node


def _drop_block(node: Any, heading: str) -> Any:
    """Remove a heading and the cards under it, up to the next heading of its section (a section left without cards goes
    too)."""
    if isinstance(node, list):
        return [item for item in (_drop_block(item, heading) for item in node) if item is not _DROP]
    if not isinstance(node, dict):
        return node
    node = {key: _drop_block(value, heading) for key, value in node.items()}
    cards = node.get("cards")
    if node.get("type") == "grid" and isinstance(cards, list):
        kept, dropping = [], False
        for card in cards:
            if _is_heading(card):
                dropping = card.get("heading") == heading
            if not dropping:
                kept.append(card)
        if cards and not kept:
            return _DROP  # a section that held only that block goes with it
        node["cards"] = kept
    return node
