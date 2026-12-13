"""BattMind's main fuse (its site entry): while it protects the main fuse, the site uses its fuses, margin, voltage and phase
sensors instead of its own (BattMind's site is the house's, the cars are guests). CJP does not import BattMind: it reads the
entry's options by key, so these keys are a contract with BattMind (``const/site.py`` there)."""
from __future__ import annotations

import math
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

BATTMIND_DOMAIN = "battmind"
# BattMind marks its main fuse entry with this in the entry's data
BATTMIND_SITE_FLAG = "site"
BATTMIND_PROTECTION = "fuse_protection"
# what the site takes from BattMind's main fuse; the rest of its options stay its own
BATTMIND_NUMBERS = ("fuse_l1", "fuse_l2", "fuse_l3", "margin", "voltage")
BATTMIND_SENSORS = ("phase_l1_entity_id", "phase_l2_entity_id", "phase_l3_entity_id")
BATTMIND_KEYS = (*BATTMIND_NUMBERS, *BATTMIND_SENSORS)
# BattMind's option "the system limits export" (zero export or an export cap; the key of its setup page)
BATTMIND_EXPORT_LIMITED = "solar_export_limited"


def battmind_site_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """BattMind's main fuse entry, unless it is disabled (or there is none)."""
    for entry in hass.config_entries.async_entries(BATTMIND_DOMAIN):
        if entry.data.get(BATTMIND_SITE_FLAG) and entry.disabled_by is None:
            return entry
    return None


def battmind_export_limited(hass: HomeAssistant) -> bool | None:
    """BattMind's setup option "the system limits export" (``solar_export_limited``; off by default there): None without a
    BattMind battery entry (its main fuse entry has no solar options), True when one says the system limits its export,
    else False. BattMind is the master of CJP's curtailment test of the solar charging (user decision: it is the house part):
    True runs the test and False blocks it; without BattMind the same option of CJP's own setup (``solar_export_limited``,
    hidden in the flow when BattMind is installed) decides. A value that is no bool counts as BattMind's default (False)."""
    flags = [
        entry.options.get(BATTMIND_EXPORT_LIMITED) is True
        for entry in hass.config_entries.async_entries(BATTMIND_DOMAIN)
        if not entry.data.get(BATTMIND_SITE_FLAG) and entry.disabled_by is None
    ]
    return any(flags) if flags else None


def battmind_site(hass: HomeAssistant) -> dict[str, Any] | None:
    """The fuses, margin, voltage and phase sensors of BattMind's main fuse while it protects it, else None (the site uses
    its own). A value BattMind's page would not have saved (a missing or unreadable number, a missing sensor: the protection
    needs all three) is no reason to guess one: None, the site keeps its own. The switch reads as BattMind reads it: on
    unless it is off (its default is on)."""
    entry = battmind_site_entry(hass)
    if entry is None or not entry.options.get(BATTMIND_PROTECTION, True):
        return None
    values: dict[str, Any] = {}
    for key in BATTMIND_NUMBERS:
        try:
            values[key] = float(entry.options[key])
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(values[key]):
            return None
    for key in BATTMIND_SENSORS:
        sensor = entry.options.get(key)
        if not isinstance(sensor, str) or not sensor:
            return None
        values[key] = sensor
    if min(values["fuse_l1"], values["fuse_l2"], values["fuse_l3"]) <= 0 or values["margin"] < 0 or values["voltage"] <= 0:
        return None
    return values
