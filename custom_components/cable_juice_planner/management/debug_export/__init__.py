"""Debug export: one anonymised file a user attaches to a GitHub issue.

The coordinator keeps the last jobs (name, duration, error, charging rule), the snapshots of
the last jobs and of the last failed job, and the package log goes to a ring buffer. The
export_debug service/button writes them with the configuration, the settings, the engine
state and the databases to <config>/cable_juice_planner_debug/<prefix>_debug_<time>.json.gz and
creates a notification with a download link and a prefilled GitHub issue.

The file also holds the automations of the bundled blueprint (read from automations.yaml,
inputs included) with their state, the installed blueprint files (the content only when
it differs from the bundled one), and for the entities they and the configuration use the
integration, the device (manufacturer, model, firmware) and the integration's version.

The file is meant to hold nothing personal: entity ids of other integrations are replaced by
the config key or blueprint input they are used for (sensor.power_consumption), names of
people, the car, the home and notify services are replaced by <redacted>, the names of zones and
other places a tracker shows by zone_1, zone_2 ... (home and not_home stay), coordinates are
rounded to whole degrees and keys, addresses and locations are removed. Web addresses, e-mails, IP
and MAC addresses, VINs, Bearer and JWT tokens and .local host names are also removed from free
text, in their usual forms. Free text can still hold something the patterns don't know.
Service names (number.set_value) are kept. Device and config entry names, serial numbers and
identifiers are not exported. The snapshots can be replayed with tests/debug_replay.py.
"""
from .export import DEBUG_DIR, async_debug_data, async_export_debug, async_notify_debug, DebugDownloadView, jsonable
from .recorder import MAX_ARG_ITEMS, PLANNING_JOBS, _arg_summary, DebugRecorder, install_log_buffer
from .redactor import REDACTED, _SENSITIVE_KEY_RE, Redactor

__all__ = [
    "DEBUG_DIR",
    "MAX_ARG_ITEMS",
    "PLANNING_JOBS",
    "REDACTED",
    "_SENSITIVE_KEY_RE",
    "_arg_summary",
    "async_debug_data",
    "async_export_debug",
    "async_notify_debug",
    "DebugDownloadView",
    "DebugRecorder",
    "install_log_buffer",
    "jsonable",
    "Redactor",
]
