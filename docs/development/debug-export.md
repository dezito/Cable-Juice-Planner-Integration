# Debug export

For contributors and coding agents. Linked from `AGENTS.md`, which keeps the
rules for what the export may contain.

- `management/debug_export.py`, service `cable_juice_planner.export_debug`,
  diagnostic button `export_debug`, and a discreet "Problem or error?" section
  at the bottom of the dashboard's Settings view (not an overview badge).
  Writes `<config>/cable_juice_planner_debug/<prefix>_debug_<ts>.json.gz`
  (newest 5 kept) plus a persistent notification with a signed 24 h link and a
  prefilled `.github/ISSUE_TEMPLATE/bug_report.yml` link. CJP snapshots carry
  the prices are read by the scheduled reads and the price trial after a change of a price sensor; the export carries the current prices once, as `price_data` at the top level (shared by all snapshots, not one per snapshot). A price trial is not a job of the history or the snapshots: it is not recorded, so it never pushes out another job.
- The download view and the signed link are in `management/downloads.py`, shared with the history as CSV (`management/history_transfer.py`).
- Imported charges (`imported_history` in the analysis database) are in the export with the other databases: they have times, energy and money as the recorded history, and no names or texts of the file. The rows of an import are never kept as the arguments of a job.
- To analyse a file handed in by the user, run from the repo root:
  `PYTHONPATH=../ha-dev/windows %LOCALAPPDATA%/ha-dev-tests/venv/Scripts/python.exe tests/debug_replay.py <file> [failed|planning|<index>]`.
