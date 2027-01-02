"""Generated sidebar dashboard: the bundled template mapped onto one instance.

The template (dashboard/cable_juice_planner.yaml) is written for the entities of the
integration with the prefix ``cjp`` and the author's car, charger, price and solar
entities. The price chart, one for every price integration, is a file of its own
(dashboard/price_chart.yaml) that the template includes with a ``# @include`` line.
At setup it is rewritten for this config entry:

* own entities ``<platform>.cjp_*`` -> ``<platform>.cjp_<prefix>_*``
* external entities (charger, car, Energi Data Service, Strømligning, Solcast) -> the
  configured ones; extra car entities (frunk, sentry mode, ...) are derived from the
  name of the car's battery level entity
* with the simulated battery level (number.cjp_battery_level with a car integration), conditions
  on the car's battery level use it instead and the virtual EV section is named after it
* settings the configuration doesn't use are removed (preheating without the car's climate
  entity, the min. charge limit without its charge limit entity: ``hidden_settings()``)
* cards bound to an entity that does not exist are removed, and a heading left
  without settings below it, a section left without cards and a group heading of the analysis or the settings left
  without sections; without a car also the analysis headings, with their cards, that only show its data
  and the What-if scenarios that replay recorded drives (A, B, no solar)
* ``@@key@@`` placeholders -> ``dashboard.key`` of texts/<language>.json
* live sensors for the cards (``live``: the battery level the plan uses, the charger power, the outdoor temperature),
  the status card's simulated gauge (hero) while the simulation is on, the buy sensor of the plan chart (its cheapest hours' unit),
  and the debug tab (only with the debug switch)

The result is written to .storage and served as a Lovelace dashboard that can be edited in
the UI: once the user saves it, the saved copy is shown instead of the generated one until
it is reset (reset_dashboard button, or deleting the config in the raw configuration editor).
"""
from .prune import _drop_block, _drop_empty_groups
from .render import live_sensors, render_dashboard
from .setup import (
    DASHBOARD_ISSUE,
    _async_check_custom_copy,
    async_remove_dashboard_file,
    async_reset_dashboard,
    async_setup_dashboard,
    custom_store,
    dashboard_issue_id,
    uses_old_cards,
)
from .template import TEMPLATE_DIR, expand_includes, external_entities, template_text

__all__ = [
    "DASHBOARD_ISSUE",
    "TEMPLATE_DIR",
    "_async_check_custom_copy",
    "async_remove_dashboard_file",
    "async_reset_dashboard",
    "async_setup_dashboard",
    "custom_store",
    "dashboard_issue_id",
    "_drop_block",
    "_drop_empty_groups",
    "expand_includes",
    "external_entities",
    "live_sensors",
    "render_dashboard",
    "template_text",
    "uses_old_cards",
]
