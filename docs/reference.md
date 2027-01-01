# Entities and services

[← Back to the README](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/README.md)

## Entities

The settings from the dashboard are entities that are kept across restarts:

| Type | Examples |
|---|---|
| `switch` | charging rules, driving on days off, workdays and preheating per day, the What-if Smart days, manual charging, forced charging, quiet hours, charge anyway when needed, charge on cheap power, calculate charging loss, use measured charging loss, learn driving distance, learn departure and homecoming, adjust driving efficiency to temperature, correct the price forecast, choose the forecast type automatically |
| `number` | km per workday, battery levels, charge level on cheap power, trip, full charge every X days, price of public charging (with location), virtual EV / simulated battery level, fixed monthly charging price and the What-if period, start level, alternative reserve and the maximum recommended level (also the target level of Smart and Always charge in What-if) |
| `time` | departure and arrival per workday, quiet hours from and to |
| `datetime` | the trip's departure and arrival |
| `select` | forecast type, What-if Smart days, the hour to decide about and the choice for it (only kept until a restart) |
| `button` | force planning, use the choice for the hour, remove all chosen hours, reset trip, run what-if, run what-if settings, run what-if without solar, recalculate charging loss (with a car integration), reset charging curve (without one), export data, reset dashboard |
| `binary_sensor` | [needs attention](faq-troubleshooting.md#one-sensor-for-everything-that-needs-attention) (`problem`: on while something is wrong, with the list as attributes), public charging session done (waiting for the price; with location) |

If you click a setting, a short explanation is shown under **Attributes** (`description`
and `help`). The plan is recalculated 5 seconds after a change (not for the What-if settings, which never
affect the plan).

The results include `sensor.cjp_current_charging_rule`, `_overview`, `_charging_history`,
`_this_charge` (the charge [so far](how-it-works.md#this-charge-so-far)),
`_company_car_report` (only with a [reimbursement per kWh](company-car.md)),
`_emoji_description`, `_kwh_cost_price`, `_drive_efficiency`, `_km_per_kwh`, `_estimated_range`,
`_kwh_charged_by_solar`, `_last_full_charge` (set by the integration when the battery was
full), `_charging_loss_model`, `_economy`, `_what_if`, `_what_if_settings`, `_what_if_no_solar` and `_what_if_solar` (the What-if results) and `_analysis`. Large attributes (markdown, plans, measurements)
are not stored in the recorder database.

## Services

| Service | Description |
|---|---|
| `cable_juice_planner.enforce_planning` | Recalculate the plan now |
| `cable_juice_planner.choose_hours` | Charge from the grid in chosen hours, or keep them free of it (see [Chosen hours](rules/quiet-hours.md#the-action)). Answers with the hours that are chosen |
| `cable_juice_planner.manual_add_public_charging_session` | Calculate (and optionally save) a public charging session |
| `cable_juice_planner.debug_info` | Returns internal state for troubleshooting |
| `cable_juice_planner.export_debug` | Save an anonymised debug file for a GitHub issue |
| `cable_juice_planner.export_data` | Save a backup of data and settings (see [Backup](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/README.md#backup-export-and-import-of-data)) |
| `cable_juice_planner.import_data` | Replace data and settings with a backup |
| `cable_juice_planner.export_history` | Save the charging history as a CSV file for a spreadsheet (see [The charging history as CSV](history-csv.md)) |
| `cable_juice_planner.import_history` | Add older charges to the history from a CSV file. It only checks the file until `dry_run` is turned off, and its `file_hash` makes the import stop if the file was changed after the check |
| `cable_juice_planner.export_company_car_report` | Save the monthly report of a [company car](company-car.md) as a CSV file, by default for last month |

All services optionally take `config_entry_id` so they only affect one car (`import_data`, `import_history` and `export_company_car_report` require it).

`debug_info`, `export_debug`, `export_data`, `import_data`, `export_history`, `import_history` and `export_company_car_report` require an administrator, and so do the
buttons for export data, export debug info, export history, export company car report and reset dashboard. Automations can run them. The download link in the notification
of a debug file works for any logged in user who opens it (the file is anonymised). A history file is not anonymised: only an administrator
can download it, or whoever has the link of the notification, which works for 24 hours.
