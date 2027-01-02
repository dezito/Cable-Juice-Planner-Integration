# Charger units: work plan (branch `feature/charger-units`)

Living task list for splitting chargers out of the car entries. Update it with
every change on the branch. Remove it, or turn what stays into documentation,
before the branch is merged.

## Target model

- **Grid connection** (optional): main fuse, phases, circuits. Shows its chargers.
- **Charger** (required): charger sensors and limits. Shows the grid connection,
  its cars and which car is plugged in.
- **Car**: battery, car sensors and limits, plan, history, dashboard. Shows its
  chargers, its default charger and where it is plugged in now.

A charger has at most one active car, a car is active on at most one charger.

## User decisions

- Existing setups are converted automatically, as far as at all possible.
- A new car needs a charger. One is created only when there is no matching one.
- A car can use several chargers.
- Cars and chargers are separate devices. The links are visible from both sides,
  also between the grid connection and its chargers. A charger holds no car data.
- When it cannot be told which car is plugged in, charging stops and the user is
  notified (stage 3). The last car is not kept.

## Stage 1: charger entry and automatic conversion (no change in behaviour)

- [x] One helper that tells car, charger and grid entries apart, used wherever
  entries are listed (today everything that is not the grid entry is a car)
- [x] Charger entry type with its own device, `via_device` to the grid connection
- [x] Automatic, repeatable conversion: one charger per set of charger sensors
- [x] Car stores a **list** of charger ids plus a default charger
- [x] Charger fields stay in the car options (the engine still reads them)
- [x] Sensors: grid connection shows chargers, charger shows cars, car shows chargers
- [x] Removing a car or a charger leaves no stale links
- [x] PyScript import and backup restore end up with a charger (a backup holds no charger links)
- [x] The car's dashboard shows its chargers
- [x] Every car is backed up (`…_before_migration.json`) before its stored setup is migrated; a failing backup does not stop the migration
- [x] Translations (da, de, en, en-GB, pl, uk), icons
- [x] Tests, `ha-dev` shows the structure
- [x] Review (`cjp-reviewer`)

## Blocks merging

- [x] **The raw links point to `main`:** `docs/ai-setup.md` and `docs/ai-upgrade.md` link the docs and the blueprints at
  `.../Cable-Juice-Planner-Integration/main/` (during the beta they pointed at `feature/charger-units`), and so do `RAW` in
  `tests/test_ai_setup.py` and `tests/test_ai_upgrade.py` and `DOCS_URL` in `const/base.py` (the links to the two prompt pages in the
  first set-up page and in the repairs *charger_upgrade* and *old_blueprint_in_use*). The links only work once `main` has 2.0: the
  two new blueprints and *Moving from the earlier blueprint* are not on it before then.
- [x] **BattMind takes a charger entry for a car:** BattMind skips entries with `charger_unit` in their data (`utils/cjp.py`
  `is_cjp_car_entry`, used by `coordinator/data.py` `_ev_charging_snapshot` and the charger sensors), with tests
  (`test_cjp_chargers.py`). In the BattMind repository since 7301520; it must be released no later than 2.0. It is only that
  filter, not a restructuring of BattMind (no separate battery or inverter entries).
- [x] Going back to an older version: done on `develop` (commits `dfe87b8`, `2ddd704`) and merged into this branch. Only a 1.x
  release that has it can be installed over 2.0; it must be released before 2.0 is stable. See "Going back to 1.x" below.

## Fixed on this branch, still wrong on `develop`

- [x] User decision: the solar trigger is each car's own lowest step (volts x amps x phases, `solar_min_watt`). It was
  `charging_three_phase_min_amp * 3` for a 1-phase car, and the 1-phase minimum for a 3-phase car with 1-phase
  charging off. It sets the estimated kWh price and the threshold of the grid allowance
- [x] `solar_charging_kw()` (`battery.py`) took the middle of the 1-phase range, also for a car with 1-phase solar
  charging off (0.69 kW, where it charges at 3.45 kW or more); with 1-phase off it is now the car's lowest solar step.
  Used for the charging loss of the expected sun. Fixed on this branch only, still wrong on `develop`

## From the review of stage 1 (not blocking)

- [x] A charger entry is only created from a charger payload; two cars set up at once get one charger (test)
- [ ] A charger without cars stays (last car removed, or a car moved to another charger)
- [ ] Names go stale until the next link change (renamed car; charger that followed new sensors keeps its title)
- [ ] A linked car whose sensors become incomplete keeps its old link
- [x] A new car cannot take the prefix `charger_<n>` (existing ones are kept)
- [x] Tests: PyScript import, backup restore, `import_data` with a charger id, disabled entries, restart writes nothing
- [ ] Not verified on the oldest supported Home Assistant
## Stage 2: setting up and editing chargers

- [x] New car: pick a charger or set up another; a car's options have *Linked charger*.
  The car's *Charger* menu chooses among the chargers and has only the car's own fields; the charger has menus for sensors,
  specifications and load balancing
- [x] Charger options flow: the charger owns its sensors (entry data, never options) and copies them to its cars
- [x] The charger page also changes `close_circuit_on_stop`, the phase order and the two *in meter* flags for all its cars
  (kept in the car options; shown where the cars agree, nothing picked for them)
- [x] Charger limits (phases, max. amps; unset after conversion) are copied to `charger_limit_*` in the car options;
  `build_config` takes the lowest of car and charger, so every reader of `config["charger"]` follows.
  `_max_watt` in `utils/chargers.py` deliberately keeps the car's value (higher is the safe side)
- [x] Review of the limits with the strongest reviewer; findings fixed
- [x] Docs: getting started, and the wrong claim in `docs/migration.md`

## From the review of stage 2 (not blocking)

- [ ] `import_data` with configuration: the car runs a few seconds with the backup's copy of the limits
  until it is linked again
- [ ] A charger that follows a car's new sensors keeps its limit (safe side, but easy to miss)
- [ ] Not tested: a disabled car when a limit changes (a phase limit with load balancing is tested)
- [ ] Not tested: a circuit move with a device another car reads, sensors without a device, a disabled car
- [ ] The charger's pages still say `this car's charger` in some labels
- [x] User decision: cars only choose among chargers; a new charger is added as its own entry (*Add entry* →
  *Charger*). Only the very first car makes its charger from its own sensor page

## Stage 3: several cars on one charger

- [x] Choice of the plugged-in car on the charger, saved over restarts (`select.cjp_charger_<n>_active_car`,
  `active_car_id()`; a charger with one car always has it)
- [x] One decision per charger: every car on it publishes the active car's on its own sensors, or the same stop when
  none is chosen (`published_charger_state()`). No new action entity: the existing automations keep working
- [x] Car commands separated from the charger's, so one car is never commanded while another is plugged in (attribute
  `car_active`, skipped by the blueprint)
- [x] Repair for setups that already share charger sensors (no car active until chosen)
- [x] A passive car sees nothing plugged in (`Snapshot.charger_away`) and books nothing of the charger; it books its
  own charge when it loses the charger, and counts the meter anew when it gets it (`engine/charger_meter/`). A real unplug
  drops the choice
- [ ] Gaps: the recorder does not say which car a past hour belongs to, so a shared car learns no charging loss from it
  and gets no backfill of connections or drives (`refresh.py`). The solar share of the current hour, the status history
  behind *battery fully charged* and the What-if solar hours can still include another car's charging. A log of the
  active car would close these
- [x] Load balancing counts a shared charger once: one car stands for its power (`_counted_members()`), an away car
  asks for nothing, and the reservations of one charger's cars count as the largest, not the sum
- [x] Unknown car: publish an explicit stop (never `unknown` / `unavailable`, see the fail-safe below) and notify
- [x] Notification and repeated stop while no car is chosen (the charger entry watches its own status and power);
  repair `shared_charger`; the blueprint skips the car actions while `car_active` is false
- [ ] Known limits (documented in `docs/charger-control.md`): car-only setups cannot stop an unknown car, energy before
  the choice is booked to nobody, an unseen unplug keeps the choice
- [x] Closed, not fixed: Not atomic: the old car books and the new car takes its meter baseline in separate jobs; kWh charged between
  them (normally seconds) can be counted twice or not at all. Closed as accepted: storing the old booking's end meter for the
  new car would not remove the risk when the new car's job runs first, and a handover in one job is a bigger change
  Reason: a full fix is one handover job for both cars, a bigger change; storing the old booking's end meter for the new car would not remove the risk when the new car's job runs first. The window is normally seconds.
- [x] A shared circuit published the old circuit values on a car on the same charger before the new ones: the publishing car's
  circuit values are now patched before the others are told (`site.update_from_result` returns whether they changed)
- [ ] Not tested: a Home Assistant restart with a stored choice, on a running instance
- [x] A car away from the charger at a start no longer loses an entry that was open (`load.py`): it ends with what the meter had
  counted until the last save, or goes when nothing was counted. Limits: only in the same clock hour as the entry (as the
  restore itself), and a planned hour counts nothing before it ends (its end meter equals its start), so it goes
- [x] Booking from the charger's power without any price (no price on the entry, none in the price list or history) books
  nothing instead of a cost of 0 (`_book_from_power`); with no power readings either it is kept (`unbooked_sessions`, a runtime record)
  and tried again every ten minutes for 24 hours (`retry_unbooked_sessions`), with a warning; a charger that drew almost nothing keeps nothing
- [x] Closed, not fixed: Low findings of the last review: a reopened entry left with an unreadable meter keeps only what was counted before the
  restart; a wrong or stale choice with unlike cars and no phase sensors counts the draw on the chosen car's phases only
  (load balancing output: needs a decision on how an uncertain choice is counted)
  Reason: a wrong or stale choice with unlike cars and no phase sensors counts only the chosen car's phases. Counting the whole charger for an uncertain choice changes the load balancing output, so it needs a decision of the user. A reopened entry with an unreadable meter keeps what was counted before the restart (the safe side).
- [ ] Not tested: the stop count above the cars' own (`_book_from_power` without power, without a price and with a unit of 0 are tested, and the retry)
- [ ] `AGENTS.md` (*Load balancing*) does not describe how a shared charger is counted

## Stage 4: several chargers per car

User decisions: every charger gets its own action sensor, one charger automation per physical charger (the car's own
commands stay in the car's automation); the extra chargers are only at home, on the same grid connection.

Design: a switch writes the new charger's sensors and limits to the car's options, so the car reloads (BattMind, load
balancing and the other cars' ignore lists read the options). The charger's sensor never goes unknown meanwhile.

- [x] Slice 1: `sensor.cjp_charger_<n>_charger_action`, publishing the decision of the car on the charger, or stop.
  The charger test, the health checks and the status aliases also find an automation that uses it
- [x] Data model: `default_charger` is the user's choice, `current_charger` the one whose sensors and limits the car has
  now (`current_charger_id()`, stored only when it differs). A charger without a car on it publishes stop, with the
  circuit values of a car on its circuit (nothing while such a car has not started)
- [x] Slice 2: allowed chargers and default charger on the car's options page (only for an existing car)
- [x] Slice 3: switching (`async_move_car`: book on the former charger, one write, the plug-in processed by the new
  start). A car is active on one charger; a charger sees every car that can use it; a car with several chargers that is
  the only one for a charger is taken to it on its plug-in unless plugged in elsewhere. Repair for charger steps in such
  a car's own automation. Charger settings kept on the charger entry. Charging loss only on the default charger
- [x] The plan uses the default charger when the car is not plugged in (it goes back at the unplug)
- [ ] Slice 4, not built: the charging history records the charger used (nothing reads it yet)
- [x] Review with the strongest reviewer, findings fixed, full test suite: "none" for a guest also with one car; a dialog
  open during a move keeps the new charger's sensors; unstored charger settings are the defaults; a failed move leaves the
  car where it is; a reload mid-charge keeps the decision on the charger's sensor; repair when a car sharing such a
  charger and the charger's own automation both command it
- [x] Second review of those fixes: "none" only on a further charger of the car, no question after it, a stored "none"
  also stops the car finding after a restart, a move that fails after booking leaves the car where it is, the guest's
  booking tested
- [x] A car whose setup fails for good leaves its last decision on the charger's sensor, and the fail-safe then charges.
  Closed as a design decision: it is the same as a single car's own sensor going unavailable, and the decision with its old
  `updated` is the only thing that still fires the fail-safe for that car (a stop there would remove it quietly)
- [ ] An unplug while the car is set up again leaves its decision until it has started
- [x] A stored "none" is asked again after a start (the plug may have changed while Home Assistant was down): the charger
  stays stopped, the car is not chosen for the user, and the answer (or the unplug) ends it (`_confirm_none`). A reload of the
  charger entry while it is plugged in and "none" is stored asks again too
- [ ] Test gaps left from the review: unreadable meter on the new charger, a move during unload, restart while away,
  `_charger_group` of a moved car with a grid connection (the circuit of an empty charger in a shared circuit is tested)
- [x] A charger no car can use shows a stop without `updated` (not `unknown`): the blueprint's fail-safe does not start it
- [x] The master of a shared circuit without a car on it follows every car that publishes (its circuit values are those of a car
  elsewhere on the circuit), not only a car that can use it (`CJPChargerActionSensor._follow`)
- [ ] Not tried with two real chargers; how long the car takes to set up again on a large installation

## Stage 5: find the plugged-in car automatically

- [x] Only on positive evidence from the car (`car_detection.py`): its cable sensor seen to go from unplugged to
  plugged within 15 minutes of the charger's plug-in, its location home, and the only one. A car without a cable sensor
  or location is never chosen from its own sensors (one exception: the virtual car, see "assumed when every other car says away"
  below); the charge port door does not count
- [x] Seen in `ha-dev`: only a car that has started is found (chosen earlier, every car on the charger published no
  decision, which the blueprint's fail-safe ends in charging), and the charger forgets a choice at an unplug the chosen
  car cannot see because it is still starting
- [x] A car the user chooses while it is not started: the charger shows a stop without `updated` while another car has
  published (tested). Only when no car at all has started (a start of Home Assistant) it shows nothing until one has: a stop
  there could end a charge that is running, and the fail-safe is minutes away
- [x] Closed, not fixed: Low findings of the review (all end stopped or keep what was chosen): after a quick swap of cars, reports that came before the former car was
  forgotten are not used (intended: they belong to the connection that ended; a fix needs the former car passed to
  `charger_unplugged`). A found car whose cable already shows out after a restart is checked again (`_recheck_found_car`,
  tested in `test_car_finding.py`)
  Reason: after a quick swap, reports that came before the former car was forgotten are dropped: they belong to the connection that ended, and the result is a stop or the kept choice. A fix would pass the former car to `charger_unplugged` and change what the detection trusts.
- [x] The user's choice stands; a found car is dropped on contradicting evidence, never swapped for another
- [x] A car that tells nothing of itself (no cable sensor, no location) is assumed when every other car was seen to report that it
  is away after the plug-in, or is plugged in on another charger on evidence (`excluded`, `_assume_by_exclusion`,
  `_on_another_charger`): user decision after a virtual car had to be chosen while the
  Tesla was far away. Evidence is a changed location (device tracker) or *Last update* seen after the plug-in, never a state
  written again (`last_reported`), a state back from unavailable or a person. Not a sample for the log guess, not with a guest
  suspected, not restored after a short unplug, silent message on the phone. Not tried with a real car: a location that never
  changes while the car is parked far away is only ruled out by a *Last update* sensor
- [x] The cable of a car that is surely on another charger no longer drops the assumption, and nothing is assumed while the
  virtual car is chosen on another charger that has something plugged in
- [ ] The excluded car is not dropped when another car only says it is home later (only by its cable), kept on purpose
- [x] `AGENTS.md` (*User decisions*) has the exclusion rule, also the part about a car on another charger
- [x] Stop at once, the question waits 5 minutes while a car may still report
- [ ] Not tried with real car integrations: how late their cable sensors report decides how often it works
- [ ] Not built: the user cannot turn it off other than by leaving a car's cable sensor empty, and nothing shows
  whether the shown car was found or chosen

## Stage 6: finding the plugged-in car, second round

Chosen by the user after a comparison with how another integration (SpotNav) identifies a car. Defaults decided here are
written next to the item. Slices are built in this order; every slice has tests, texts in all languages and docs.

- [x] Upgrade: each car is backed up before its migration, and a persistent repair (`issues.charger_upgrade`, kept over a
  restart until it is ignored) says what was done and what is new (only for a setup that is upgraded, never for a new car)
- [x] **A2** Plug-in log in a Store (the last plug-ins of the charger: time, weekday, car, method, evidence as ids and
  states only, redacted in the debug export). The method of the choice (`manual`, `plug_sensor`, `only_candidate`,
  `history`, ...) is stored on the charger and shown as an attribute of `select.cjp_charger_<n>_active_car`
- [x] **A1** Switch per charger "Find the car automatically": off disables every automatic choice (the cable sensors, the
  trial charge and the guess from the history); the question is then asked at once
- [x] **A3** After a restart the cable of a car that was found automatically is checked again
- [x] **B6** A choice made while nothing is plugged in lapses after 10 minutes
- [x] The waiting time before the user is asked follows the cars' update interval (learned from the gaps between the
  reports of the car's own sensors), 15 minutes when it is not known; the window in which a car's plug-in counts is at
  least as long
- [x] **B5** An unplug shorter than 120 s is the same plug-in: the choice is restored on the replug unless the chosen car
  reported unplugged or away, or another car's cable went on. Nothing else is restored (the car's own unplug is still
  processed)
- [x] **C7** Per car, in the config flow: re-read the car's cable and location sensors with `homeassistant.update_entity`
  at the plug-in and before asking (off by default: some car integrations answer with a real refresh that can wake the car
  or use quota). At most once a minute per car
- [x] **G** "Guest car" on a charger: the charger does what the last chosen car's manual charging switches say
  (`allow_manual_charging_now` / `allow_manual_charging_solar`), nothing is planned; what is charged is booked in the
  history of the last chosen car, as a manual session that is flagged as a guest's. When that car is found on another charger,
  the guest is handed to another car's manual switches and charging goes on (message `ui.charger_choice.guest_moved`); it ends only without one.
  The cars that handed it over are kept on the charger (`guest_moved_from`); when the guest ends, their guest entries are folded into the last
  car's guest entry (`history/guest_move.py`: export, import with the marker `guest_from`, drop; retried while the last car's session is open)
- [x] **A4** Actionable buttons in the question (nonce, the first valid answer wins, replaced by a silent "selected"
  message, a swipe keeps things as they are). Android shows at most 3 buttons: the question has 3 (user decision, no setting), the most
  likely cars first, "Guest car" and "Open" last; other notify services keep the link and the persistent notification
- [x] **C8** A car whose position is old "away" is put first in the buttons, never chosen from it
- [x] **P** Trial charge as the last resort before the user is asked: 6 A for 3 to 10 minutes (the cars' report interval),
  once per plug-in (2 to 4 minutes), published on the charger's and the cars' `charger_action` with `car_active: false`;
  the evidence is the cars' own cable report (the existing finding), the trial only wakes them. Not made with a grid
  connection (load balancing cannot count it), without amps steps, after a restart. Not used as evidence: the charge port
  and the battery level (a 1 % step takes about 25 minutes at 1.4 kW). Drew power and nobody reported: a guest suspicion
- [x] **H** After one hour without an answer the most likely car is chosen from the log of the same weekday (at least 3
  such plug-ins within 12 weeks, the plug-in hour within 3 hours, at least 70 % and twice the next car), only when the car
  is home and not on another charger, and never when the trial charge suggested a guest. Marked as assumed (method `history`, the question on the phone is replaced silently); a guess is never a
  sample for the next guess, and a given-up guess is not made again for the plug-in
- [ ] Not built: changing a car that was found from its cable sensor to another one; the camera
- [x] `ha-dev`: a car of the old setup (before charger entries) that is migrated at the start, to see the upgrade

## Stage 7: a blueprint for the charger and one for the car

User decision (breaking change accepted): the earlier blueprint, which commands the charger and the car in one
automation per car, is split in one for the charger and one for the car. The old file is kept and works.

- [x] The car's action sensor says which charger it is on (`charger`, `charger_number`, `charger_status_entity`,
  `charger_power_entity`) and the charger's which car (`car`); not part of `decision`
- [x] `control_charger.yaml`: one automation per charger, on the charger's sensor, the charger's actions only
- [x] `control_car.yaml`: one automation per car; the charger's status and power come from the sensor's attributes
  (wait for the charger, check that it charges), so it does not matter which charger the car is on. Preheating and
  wake-up moved here; its tests run on both blueprints
- [x] The readers (`management/automation_inputs.py`) take a set of blueprint paths; the input names are the same in all
  three, and the trial charge, status aliases, the "car automation commands a charger" repair and the health check
  use the union of a car's and its charger's automations
- [x] The earlier blueprint's name and description say "(no longer used)", nothing else changed (user decision: the
  `blueprint_update` repair then opens for every installed copy, and while it is open the charger power units are
  limited to W and kW, `OLD_BLUEPRINT_POWER_UNITS`; one click on the repair ends both)
- [x] Repair `old_blueprint_in_use` (not fixable) and the file `cable_juice_planner_<prefix>_blueprint_setup.yaml` with
  the setup split in the two (`management/blueprint_recipe.py`); never writes `automations.yaml`
- [ ] Not built: removing the earlier blueprint
- [ ] Not built: a normalised "charger is ready" on the car's sensor; the car's automation compares the charger's status
  with its own `not_ready_states` list

### From the review of stage 7 (open)

- [x] The health check `blueprint_automation_lost` judges the charger blueprint's and the car blueprint's automations
  each on its own action sensor (seen on once per sensor, kept in the health store as `blueprint_seen_sensors`); the
  earlier blueprint's is judged as a group and is satisfied by any automation of the new ones that is on, and the other
  way round (also for a car's non-default chargers); an unclear automation holds back only its own group; a sensor that
  is no longer the car's is forgotten with its repair
- [x] A car-only setup keeps the status aliases: the lists of states of a car blueprint automation count without the
  status entity in `charger_status` (`blueprint_inputs_of`, `status_aliases(..., car_inputs)`)
- [x] `car_start_delay` is counted from the run of the car's automation (after the wait for the charger to be ready), not
  from after the charger's command chain: the charger's automation runs apart and its end can't be known. Closed as a
  design decision; the input's description says so
- [x] The charger blueprint's fail-safe no longer fires for a charger that no car can use: its sensor shows a stop without
  `updated` (user decision); a charger whose cars have not started yet still shows nothing
- [x] The car blueprint's fail-safe notification says the car is started only when `fail_safe_car` and `car_active`; the
  notification with `fail_safe_car: false` has a test
- [x] Restart and notification are not part of the disagreement check of a shared charger's automations (decided the same in
  every car's file, `_once_modes`): the same in all that have them -> once in the charger's automation; different, all from
  cars -> none there, each car keeps its own (a car automation is made for it when needed); different with one from the
  charger's own sensor -> the charger's automations as versions to choose from
- [x] Closed, not fixed: The state lists of car blueprint automations apply to CJP's status entity of each car's coordinator: on a shared
  charger two cars can read the same status differently (and a state listed as charging in one and done in another is
  dropped for that car). (A car blueprint automation set on the charger's action sensor by mistake no longer counts)
  Needs a decision: one map per status entity, from the car automations of all the charger's cars
  Reason: one map per status entity from the car automations of all the charger's cars is a change of what each car reads as charging or done, wider than the comment in `status_states.py` allows. Both cars of a charger normally share one blueprint setup, so it needs a real case to decide it.
- [x] A car automation without charger steps has the restart/notification left out when the charger's automation has the
  same one (it would run twice); a different one stays in the car's block. A file of a car that does not own the charger has
  no "Use ONE of the automations below" note (it has no charger block)
- [x] Closed, not fixed: "Mixed" restart (one from the charger's own sensor, one from a car, different) gives versions that differ only in the
  restart: choosing the wrong one loses the restart of the charger's sensor. Rare (an automation on a charger's sensor
  only exists for testers of this branch)
  Left as it is (needs a decision: keeping the charger's own restart in the charger's automation and the car's in the car's)
  Reason: it only occurs for an automation on a charger's own sensor with a different restart on a car, which only testers of this branch have. Choosing the version is the documented way.
- [x] A restart that only some of a shared charger's cars have stays in those cars' automations (the car blueprint runs the
  restart only while the car is `car_active`), not in the charger's, which would run it for the other cars too. Chosen as the
  way that reproduces each car's earlier setup; the user did not pick it. A single car, or one from the charger's own sensor,
  still has it in the charger's automation. A notification is not tied to `car_active` (the car blueprint sends it from every
  car's automation), so one that only some have stays once in the charger's
- [ ] From the review of that: "some of the cars" counts only earlier automations with charger steps (a car with car steps only,
  or none, is not counted, so a restart of the one car with charger steps stays in the charger's automation and runs for the
  other car too); a car whose setup fails has a part but gets no file. The user has not decided how these should be
- [x] Closed, not fixed: A car in `FAILED_UNLOAD` may still charge but does not count as one that can publish (`CAR_CANNOT_START`): with no other car on
  the circuit an empty charger of it shows a circuit of 0 A. The charger's sensor is only worked out again when a car starts or the
  links change, not when an entry changes its state, so a single car failing after the first calculation leaves it `unknown`
  (the blueprint's fail-safe then starts the empty charger, as it does for any `unknown` sensor)
  Reason: an unload that fails is rare and could not be tried; reading a started car's values before its state is not verified for every supported Home Assistant version. The blueprint's fail-safe is the safe end.
- [ ] A "none" that is asked again after a start can only be ended by a car, *Guest car* or the unplug: the question has no
  "still none" button (the select shows none already)
- [ ] A charger that no car can use: a maximum set on the charger leaves its circuit open at it, otherwise it gets 0 A (the
  engine's own default for a stop is the maximum): the user has not chosen this. Alternatives: always 0 A, or nothing
- [x] Closed, not fixed: `blueprint_automation_lost` is raised once per car, so a charger shared by cars gives the same repair under each
  car's prefix; and an earlier-blueprint automation of one car is satisfied by another car's charger automation
  (needs a decision: only the owner of the charger's block would raise the charger's part, and the repair of a car that is not
  the owner any more must go when the ownership moves)
  Reason: letting only the owner of the charger's block raise it means deleting the other cars' repairs when the ownership moves (a stale repair if it is missed); the cost today is the same repair under each car's prefix, which ends when the automation is on again.
- [x] The list of the lost-automation repair names the disabled automations and, for a group whose automation was deleted
  from the file, its action sensor with a dash after it (a deleted charger automation is not hidden by a disabled car one; the
  group of the earlier blueprint is named by the car's own action sensor)
- [x] While `blueprint_update_charger_control` is open, `_async_check_single_entity_inputs` skips the earlier blueprint: with
  the new name that is every user until the update is done. Correct as it is: the installed copy is treated as old, and the
  check starts after the one click update
- [x] `blueprint_automation_ids` removed (the tests have a helper on `blueprint_automations`)
- [x] The owner of a charger's block (lowest entry id) is not a car that cannot set up (`CAR_CANNOT_START`): the next car writes
  it. A car that is still loading owns it. Not done: the file of the car that had written the block before is not rewritten
  until its next check, and the repair and file of a car that stays in a failed setup stay as they were; the owner can also change
  while cars are in `SETUP_IN_PROGRESS` and `SETUP_RETRY` in turn
- [ ] ha-dev (charger-units instance) restarted; the repair, the recipe file and the log (blocking calls) not read: needs
  `docker exec`
- [ ] Not seen in ha-dev yet: whether a block of the recipe file is accepted in the automation editor's "Edit in YAML"

## Known risks

- **Blueprint fail-safe:** an unknown or unavailable `charger_action` starts
  charging after the fail-safe delay. A passive or replaced sensor must not do that.
- **Passive car side effects** to switch off: enabling the charger in
  `ready_to_charge`, `charging_without_rule`, the restart in `is_charging`, the
  forced stop on plug-in, manual charging reset on unplug, `wake_up_ev`, session
  and virtual battery booking, charging loss, charger test, notices and repairs,
  site request and reservation.
- `other_ev_connected` reads an option nothing sets any more: replace it, do not
  build on it.
- `_house()` in `site/measurements.py` subtracts a power sensor shared by two cars twice.
- **Going back to `develop`:** a `develop` with commits `dfe87b8` and `2ddd704` copes with it (see "Going back to 1.x" below). Older
  code accepts entries with a higher minor version, but loads a charger entry as a car: charger entries must be removed first
  and the backup from before the upgrade imported; in `ha-dev` use `dev.ps1 reset`.

## Seeing it in ha-dev

This branch lives in the worktree `Claude/Cable-Juice-Planner-Integration-charger-units`. A second dev
instance runs it on <http://localhost:8124> (login `dev` / `dev`); the normal one on 8123 is untouched.

```powershell
$env:HA_DEV_INSTANCE = 'charger-units'
..\ha-dev\dev.ps1 up        # first time; then: restart | reset | stop | down
..\ha-dev\run_tests_windows.ps1 cjp
```

Settings → Devices & services → Cable Juice Planner. The links show on the device pages and in the
diagnostic sensors `*_chargers`, `cjp_charger_<n>_cars` and `cjp_site_chargers`.

## Releasing this as 2.0 while `develop` carries on

The 2.0 line stays on its own branch; `develop` keeps taking fixes for 1.x.

- **Test in Home Assistant with a beta.** Run the workflow *Draft release* (Actions) with
  *Use workflow from* set to `feature/charger-units` and the tag `v2.0.0-beta.<n>` (or empty tag
  and *beta* ticked): it takes the notes from this branch and the draft prerelease targets it.
  Run from `main` it would describe `main` (nothing new) and fail with "Claude did not write
  .release/notes.md". Merge `main` and `develop` into this branch first, so that the notes compare
  with the latest release without showing its changes as removed. Then publish the draft.
  `release.yml` sets the manifest
  version from the tag (the value in the file is overwritten, do not edit it),
  validates it with `.github/check_version.py` and attaches the zip. In HACS turn
  on "Show beta versions" for the integration. Users without that switch keep
  getting the latest stable `1.x`. Pushing and creating the release is done by the
  maintainer, not by an agent.
- **Back up Home Assistant first.** The upgrade converts the entries to charger
  entries (config entry version 2) and no 1.x build can read them again; see
  "Going back to `develop`" under Known risks.
- **Fixes for 1.x** go on `develop` and are released as `v1.3.x`. Merge `develop`
  into this branch often so the conflicts stay small; `develop` was already 5
  commits ahead when this note was written.
- **Config entry minor version.** `develop` now uses minor version 8 for the consumption
  history (`HISTORY_DAYS_VERSION`), so the charger entry migration is minor version 9
  (`flow/entry.py` `MINOR_VERSION`, the guard `entry.minor_version < 9` in `__init__.py`).
  The order in `async_migrate_entry` is history (8), then chargers (9). Release 1.3.2 already
  contains the history step, so an entry from the released 1.x is at 2.8 and only runs the
  charger step; entries older than that run both (`tests/test_migration.py`, parametrised over
  2.2, 2.7 and 2.8). A dev entry that this branch had migrated to 8 before the merge is migrated
  again: the car is marked again, gets a new backup and a new notice, and `async_link_car` may
  create a charger if none matches its sensors (a charger the user removed can come back once).
  `ha-dev/devcontainer/old_setup.py` now makes a car at 2.8 for that reason. The next change to
  either side takes 10.
- **Check before the first beta:** which branch the stable `v1.x` tags are cut
  from (they are not on any local branch), so the 1.x and 2.0 releases cannot be
  mixed up. `main` is far behind `develop`; `v1.3.2` is a merge of a pull request from `develop`.

## Going back to 1.x (done on `develop`, merged into this branch)

What `develop` does with a setup that 2.0 upgraded: a charger entry (`charger_unit`) is never set up (`ConfigEntryError`, translated),
never changed, and deleting it deletes nothing else. Every car keeps the sensors and settings of the charger it is on in its own
options, and `build_config` applies the charger limits (`CHARGER_LIMIT_KEYS`, the same code as here). A car at minor 9 with the
backup `<prefix>_<time>_before_migration.json` still there gets the repair `downgraded_from_charger_units` (`management/downgrade.py`);
**Submit** restores the backup (`async_import`, the current state is saved as `before_import` first), removes the options and
link keys that 2.0 added and sets the entry back to the minor version `develop` knows, so 2.0 migrates it again. Ignore keeps the car.

- **The merge of `develop` into this branch (done):** `is_car_entry`/`is_charger_entry`/`CHARGER_PREFIX_RE` and the `build_config` limits
  exist in both with the same text; `async_import` has the new `entry_changes` argument; `repairs.py`, `__init__.py`, `strings.json` and
  the translations have the new repair. The conflicts were resolved towards this branch (`__init__.py`, `const/site.py`,
  `diagnostics.py`, `flow/entry.py`, `flow/options.py`, `flow/pages.py`): `develop` does not set up a charger entry and has a stub for
  its options and diagnostics, this branch has the real ones. The repair is only raised when the known minor version is below 9
  (`CHARGER_UNITS_MINOR`), and the deletion of the issue `cjp_upgrade_charger_units` in `async_setup` only below 9: both must
  stay as they are, or 2.0 deletes its own notice (`test_2_0_keeps_its_upgrade_notice_over_a_restart_and_offers_no_restore`).
  Next minor version after 9 is 10, on both sides. In 2.0 the code of the repair is inert and its strings
  (`charger_needs_newer_version`, `downgraded_from_charger_units`) are not used; they stay so that later merges from `develop` have
  no conflicts. `tests/test_downgrade.py` is the file of `develop`, with `only_1x`/`only_2x` marks: the tests that simulate the 1.x
  runtime are skipped here and run on `develop`.
- **Seen in `ha-dev`** (develop snapshot instance `develop`, port 8125, copy of the migrated instance `charger-units`, 8124):
  3 charger entries `setup_error`, 14 cars and the grid connection loaded, one repair per car, the only errors in the log are the
  three charger entries (one line each per start). **Submit** on one car: loaded, minor 8, no link keys, none of the 2.0 options,
  `before_import` file written, the other 13 cars unchanged. Back in 2.0 (state copied to 8124): that car migrated to 2.9 again, got a
  new backup, found its existing charger by the sensors and linked to it; still 3 charger entries, no duplicate.
- **Test setup:** a copy made before the merge has the cars at minor 8 and shows no repair; restart the 2.0 instance first so that it
  migrates to 9, then copy it (`HA_DEV_INSTANCE=develop HA_DEV_CLONE_FROM=charger-units dev.ps1 clone-main`). The folder
  `Claude/Cable-Juice-Planner-Integration-develop` is a `git archive` of `develop` (refresh it after every change of `develop`).
- **Known limits:** a car that had several chargers gets only the one it is linked to again (the others are not relinked). A charger
  deleted while on 1.x: the stale ids are removed when the car is set up here (`async_link_car`), the car then has no charger and none
  is made, as after a removal here. An automation of the blueprint *charger* (2.0) reads a charger action sensor that 1.x does not
  have: its fail-safe starts charging after the delay. Only the FAQ warns about it (no repair in 1.x; open, needs texts in six
  languages and a read of `automations.yaml`). The blueprint *car* keeps working on the car's own sensor, without the charger status.
  BattMind (skips charger entries, reads the chargers' own power sensors) is changed in its own repository, not committed with this.
- Not checked: the repair in the UI language by language, a disabled car, a backup that was deleted after the repair was raised (both are
  unit tests), the old 1.x versions without this support.

## From the review of the merge of `develop` with the island, live status and curtailment work

The merge had two conflicts (`engine/engine.py`: both sides kept; `site.py` `snapshot_for`: `plan_fuse` of `develop` with the
reservation per charger of this branch). Fixed on this branch: live status and the "level does not move" notice did not know the
explicit guest of 2.0 (`charger_guest()`), only `is_ev_home()`; both now treat a guest like another car on the charger
(`tests/test_live_status.py`, `tests/test_notices.py`). Still open:

- [x] Tests of island operation with a shared charger (`tests/test_site_island.py`, fake cars with a patched `_charger_group` and
  `_counted_members`, as in `tests/test_site.py`): the charger counts once in the `live` limit, `_grid_changed` limits only the car
  that asks for current, and the hour capacity (fuse less the largest reservation of the other chargers ahead) is the same with and
  without the island. Not covered: `_cars_draw()`/`_check_overload()` with a real shared charger (they run without phase meter in
  `tests/test_site.py` with the same patches).
- [x] Docs: the blueprint *charger* is named for *Set charging current*, *Set circuit current* and *Wait between charger commands*
  (`docs/chargers.md`, `docs/charger-control.md`); *Set charging current in the car* is the blueprint *car*'s.
- [x] Docs: `docs/getting-started.md` (live status and "The car's level does not move") says that a guest is chosen on the charger
  (*Guest car*) and that nothing is told for the own car then. There is no such text in `texts/` or `translations/` (docs are English).
- [ ] `AGENTS.md`: the live status note says "(`is_ev_home`)" and the notice note says a guest car drops or holds the anchor; add
  `charger_guest()` there (tell the user the wording before editing `AGENTS.md`).
- [ ] Not checked: that curtailment reads `charger_amps_steps` from the right automation (charger or car blueprint) in 2.0, the
  seeded `ha-dev` data for island, curtailment and live status, and the "Read more" text `solar_charging` in full.

## The choose-car line and the charger select of the car (built after the merge of `develop`)

Done: while the question "which car is plugged in?" is open, the *Charger* section of the car dashboards (settings view) says so
and links to the charger's select (attribute `choose_car_on` of the car's *Chargers* sensor, only for a car that is not plugged in
on another charger). A car with several chargers has `select.cjp_<car>_charger` (a row in the status card of the overview; the bundled status card got the row option `hide_unavailable`, in both repositories): the charger that has the car as its plugged-in car, or *Not chosen*; choosing a charger is `async_set_active_car`. The
select was first added and removed with the car's chargers; it is now **always there and `unavailable` with one charger**
(disabled ones do not count), so a name or an area the user gave it is kept; the dashboard row is always built with
`hide_unavailable: true` (an option of the bundled status card) and the card leaves it out while it is unavailable. Review findings were fixed (disabled chargers, the choice shown before the move, *Not chosen* only as
the state, the icon, signal order, the "none" answer). Still open:

- [x] Tests for the choose-car line: `_guess_car` closing the question (`tests/test_history_guess.py`), the answer *Guest car* by
  button, a car that is no candidate of the charger, the select entity missing (the charger is named without a link)
  (`tests/test_choose_notification.py`). The car with several chargers is covered in `tests/test_car_charger_select.py`.
- [x] Tests for the select: a guest's stand-in is *Not chosen*, a choice while nothing is plugged in (shown, lapses), an empty prefix
  (`select.cjp_charger`), an entity removed by an earlier version comes back unavailable at start, a charger disabled while the car is on it.
- [x] The three design choices: the choose-car line also right under the status card of the overview, "finding which car is plugged
  in" (`finding_car_on`, `ChargerUnit.finds_car`: asked-for, no question yet, held, finding on) in both places, and the select as
  a persistent entity (`unavailable` with one charger, `hide_unavailable` on its row). Tests in `tests/test_choose_notification.py`,
  `tests/test_car_charger_select.py` and `tests/test_dashboard_bundled_cards.py`. Not seen in a browser: the empty markdown card
  of the overview takes the same space as the one in the settings view does when nothing is asked
- [x] A narrower signal for the dashboard state: `SIGNAL_CHARGER_QUESTION` (sent when a question is asked and when it is closed;
  the cars' *Chargers* sensor listens to it) replaces `SIGNAL_CHARGER_LINKS` there, so nothing reads `automations.yaml` for it.
- [x] Design (decided by the user): the choose-car line is also right under the status card of the overview, it says "finding which
  car is plugged in" during the wait, and the select is kept as an entity (`unavailable` with one charger).
- [x] The select offers the chargers by name with the likeliest one first (`likeliest_charger_id`, only an order; a plug-in or an
  unplug now also sends `SIGNAL_CHARGER_QUESTION`, and the select listens to it too, so that the order follows). `select_next` and
  the like step through the names in a fixed order.
- [x] The backup leaves out the select's state (`select.car_charger`, runtime state, not a setting): `_collect_settings` skips it.
- [ ] `ha-dev`: no seeded car has several chargers, so the select and a real question (two cars on a charger, as the Tesla and the
  virtual Citroen: charger 2) were only tested in unit tests. Seed a car with two chargers and try both on the dashboard.
- [ ] Not checked: the more-info dialog of a select in the status card live (the tap opens it, the dropdown picks the charger).
  `docs/ai-setup.md` and `docs/ai-upgrade.md` mention the select now.

## Open points from the merge of `develop` (island, live status, curtailment)

(See "From the review of the merge of `develop` ..." above for the first list.) Done: a guest on the charger in live status and in the
"level does not move" notice, the island test with a shared charger, the docs. Open: the `AGENTS.md` line about `charger_guest()`
(the wording is shown to the user before it is written), and the seeded `ha-dev` data for island, curtailment and live status.

## Not yet decided or checked

- A repair when two charger entries share only some sensors (today they are simply separate).
- "Plugged in now" on car and charger: not built (needs stage 3).
- Charger names come from the charger's device; without one they are `Charger <n>` in English.
- Most seeded `ha-dev` cars share the simulator's charger sensors, so conversion
  puts them on one charger. Good for testing that case; the two priority cars have
  their own power sensors.
- The backfill of the consumption history (`coordinator/refresh.py`, `_async_power_values_backfill()`) reads
  only the charger the car has at start (`charger_power_entity_id`). A car that uses several chargers
  has the power of another of its chargers counted as house consumption in a backfilled hour where it
  charged there, while the live values (`derive_power_values()`) use the charger of that hour. The
  error is on the careful side (less expected solar surplus) and only touches days that are missing.
  Fix: take the power sensors of all the car's chargers (`chargers_of`) into the backfill.
