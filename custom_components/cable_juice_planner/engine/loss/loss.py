"""The engine part: the stored segments, the virtual EV's charging curve, and the loss the plan and the sensors use."""
from __future__ import annotations

import datetime
import logging
import math

from ...const import CHARGER_CHARGING_STATUS, CHARGER_COMPLETED_STATUS
from ..history.history import NUM_POINTS
from ..soc_power import (
    VIRTUAL_DONE_DRAW_MINUTES,
    VIRTUAL_DONE_ENDS,
    VIRTUAL_DONE_LOOKBACK_MINUTES,
    VIRTUAL_DONE_MIN_CHARGING_MINUTES,
    VIRTUAL_DONE_MIN_KW,
    VIRTUAL_SOC_POWER_MIN_KW,
    add_pending_virtual_sample,
    add_virtual_sample,
    build_soc_power_model,
    build_virtual_soc_power_model,
    merge_power_segments,
    merge_statistics_segments,
    virtual_done_fits,
    virtual_samples_from_done,
)
from .model import fit_model, loss_share, _fit_model, _outlier_segments
from .segments import (
    LOSS_GROUPS,
    LOSS_THREE_PHASE_MIN_KW,
    find_segments,
    find_statistics_power_segments,
    find_statistics_segments,
    merge_segments,
    _group,
)

_LOGGER = logging.getLogger(__name__)

LOSS_SEGMENT_VERSION = 2
SOC_POWER_STATISTICS_VERSION = 1
CAPACITY_MONTHS = 36
VIRTUAL_SETTLE_MINUTES = 2  # a virtual EV is measured only this long after full current and charging began (its ramp)


class Loss:
    """The measured charging loss per power (database charging_loss)."""

    def load_charging_loss_db(self, database) -> None:
        self.charging_loss_db = database if isinstance(database, dict) and isinstance(database.get("segments"), list) else {"segments": [], "backfilled": False}
        if self.charging_loss_db.get("segment_version") != LOSS_SEGMENT_VERSION:
            self.charging_loss_db.update(segments=[], backfilled=False, segment_version=LOSS_SEGMENT_VERSION)
            self.mark_dirty("charging_loss")
        self.charging_loss_db.setdefault("soc_power_segments", [])
        self.charging_loss_db.setdefault("soc_power_statistics", [])
        self.charging_loss_db.setdefault("virtual_soc_power_charges", [])
        self.charging_loss_db.setdefault("virtual_soc_power_pending", [])
        self.charging_loss_db.setdefault("virtual_charge_end_kw", [])
        self._rebuild_soc_power_model()

    def _rebuild_soc_power_model(self) -> None:
        # the two never mix: a virtual EV's level is counted from the charger meter, not the car's
        if not self.is_ev_configured():
            self.soc_power_model = build_virtual_soc_power_model(self.charging_loss_db.get("virtual_soc_power_charges", []))
            return
        self.soc_power_model = build_soc_power_model([
            *self.charging_loss_db.get("soc_power_segments", []),
            *self.charging_loss_db.get("soc_power_statistics", []),
        ])

    def record_virtual_charge_power(self) -> None:
        """Every cron without a car integration: what the car drew in the last cron interval while CJP asked for full
        current, kept until the charger is done and the level it was at is known. Never stops the rest of the cron."""
        try:
            self._record_virtual_charge_power()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Charging power by battery level: could not record the virtual EV's charging power")

    def _watch_virtual_charge_meter(self) -> None:
        """Every cron while measurements wait: a meter that is lower than the last time (it started over) can't tell how
        much was charged after them."""
        pending = self.charging_loss_db.get("virtual_soc_power_pending")
        if not pending:
            return
        meter = self.charger_meter_kwh()
        if meter is None:
            return
        if meter < pending[-1].get("meter_seen", pending[-1]["meter"]) - 0.001:
            self.drop_virtual_charge_power()
        elif meter > pending[-1].get("meter_seen", pending[-1]["meter"]):
            pending[-1] = {**pending[-1], "meter_seen": round(meter, 4)}
            self.mark_dirty("charging_loss")

    def _record_virtual_charge_power(self) -> None:
        if self.is_ev_configured() or self.charger_guest():
            return
        self._watch_virtual_charge_meter()
        if self.charger_action != "charge" or self.charger_hold_active():
            return
        interval = min(int(self.config["cron_interval"]), 15)  # as the planner runs (coordinator/events.py)
        # full current, and charging, since a while before the interval: the car ramps up after both, and solar steps, load
        # balancing and the charger test are no limit of the car (a minute of slack: the cron is not to the second)
        settled = interval + VIRTUAL_SETTLE_MINUTES
        full = self._minutes_since(self.full_current_since)
        released = self._minutes_since(self._charger_test_released_at)
        if full is None or full < settled - 1 or (released is not None and released < settled):
            return
        meter = self.charger_meter_kwh()
        if meter is None:
            return
        charger = self.config["charger"]["entity_ids"]
        status_id, power_id = charger["status_entity_id"], charger["charger_power_entity_id"]
        now = self.now()
        start = now - datetime.timedelta(minutes=interval)
        if self.get_state(status_id, try_history=False, error_state="unavailable") not in CHARGER_CHARGING_STATUS:
            return
        statuses = self.history.get_values(status_id, now - datetime.timedelta(minutes=settled), now, error_state=[])
        if not statuses or any(value not in CHARGER_CHARGING_STATUS for value in statuses):
            return
        if not self.is_entity_configured(power_id) or not self._charger_power_readable(power_id):
            return
        if self.get_state(power_id, float_type=True, try_history=False, error_state=None) is None:
            return
        # a reading under the minimum is a start, a stop or the trickle at the very end: no measurement
        watts = self.history.get_values(power_id, start, now, float_type=True, convert_to="W", error_state=[])
        if not watts or not all(watt >= VIRTUAL_SOC_POWER_MIN_KW * 1000 for watt in watts):
            return
        phases = sum(1 for amps in self.current_charging_amps if amps > 0)
        timestamp = self._snap.now.timestamp()
        sample = {
            "time": timestamp,
            "hours": round(interval / 60, 4),
            "kw": round(sum(watts) / len(watts) / 1000, 3),
            "commanded_kw": round(sum(self.current_charging_amps) * self.config["charger"]["power_voltage"] / 1000, 3),
            "phases": 3 if phases >= 3 else 1,
            "meter": round(meter, 4),
        }
        self.charging_loss_db["virtual_soc_power_pending"] = add_pending_virtual_sample(
            self.charging_loss_db.get("virtual_soc_power_pending", []), sample, timestamp
        )
        self.mark_dirty("charging_loss")

    def judge_virtual_charge_done(self) -> tuple[bool, bool]:
        """A virtual EV's charger reports done: (is the car full, may the charge be learned from).

        The charger must have been charging for VIRTUAL_DONE_MIN_CHARGING_MINUTES since it last started (a done a few
        seconds after a start is not the car being full), the car must have drawn power for VIRTUAL_DONE_DRAW_MINUTES in
        the last VIRTUAL_DONE_LOOKBACK_MINUTES, and the last of that must fit how the car ends a charge
        (virtual_done_fits). The power is read from when the car last drew, not from now: the charger's done, and this job,
        can come minutes later. A power that can't be read can't be judged: the car counts as full, as before, and nothing
        is learned. Never stops the status handling.
        """
        try:
            return self._judge_virtual_charge_done()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Charging power by battery level: could not judge the virtual EV's finished charge")
            return True, False

    def _judge_virtual_charge_done(self) -> tuple[bool, bool]:
        power_id = self.config["charger"]["entity_ids"]["charger_power_entity_id"]
        if not self.is_entity_configured(power_id) or not self._charger_power_readable(power_id):
            return True, False
        now = self.now()
        lookback = VIRTUAL_DONE_LOOKBACK_MINUTES
        # evenly spaced points, each holding the power at its time
        watts = self.history.get_values(power_id, now - datetime.timedelta(minutes=lookback), now, float_type=True, convert_to="W", error_state=[])
        if not watts:
            return True, False
        charged = self._minutes_charged_before_done(now - datetime.timedelta(minutes=lookback), now)
        if charged is not None and charged < VIRTUAL_DONE_MIN_CHARGING_MINUTES:
            _LOGGER.info("The charger reports done %.1f minutes after it started charging: the car does not count as full", charged)
            return False, False
        minutes_each = lookback / (NUM_POINTS - 1)
        drawing = [watt / 1000 for watt in watts if watt >= VIRTUAL_DONE_MIN_KW * 1000]
        needed = math.ceil(VIRTUAL_DONE_DRAW_MINUTES / minutes_each) - 1  # a point of slack at the edges
        if len(drawing) < needed:
            _LOGGER.info("The charger reports done, but the car has hardly drawn anything: it does not count as full")
            return False, False
        end_kw = sum(drawing[-needed:]) / needed
        ends = list(self.charging_loss_db.get("virtual_charge_end_kw", []))
        fits = virtual_done_fits(ends, end_kw)
        # every end after real charging is remembered, also one that did not fit: a wrong first impression corrects itself
        if not self.charger_hold_active():
            self.charging_loss_db["virtual_charge_end_kw"] = [*ends, round(end_kw, 3)][-VIRTUAL_DONE_ENDS:]
            self.mark_dirty("charging_loss")
        if not fits:
            _LOGGER.info("The charger reports done after ending at %.2f kW, not how this car ends a charge: it does not count as full", end_kw)
        return fits, fits

    def _minutes_charged_before_done(self, start: datetime.datetime, now: datetime.datetime) -> float | None:
        """How long the charger had been charging, without a break, when it reported done. None when the history does not
        show it."""
        status_id = self.config["charger"]["entity_ids"]["status_entity_id"]
        rows = self.history.get_values(status_id, start, now, include_timestamps=True, error_state={})
        done, since = now, None
        for moment, value in sorted(rows.items(), reverse=True):
            if since is None and value in CHARGER_COMPLETED_STATUS:
                done = moment
            elif value in CHARGER_CHARGING_STATUS:
                since = moment
            else:
                break
        return None if since is None else (done - since).total_seconds() / 60

    def reset_virtual_charging_curve(self) -> None:
        """button reset_charging_curve: forget everything the virtual EV's charging curve was learned from."""
        self.charging_loss_db.update(virtual_soc_power_charges=[], virtual_soc_power_pending=[], virtual_charge_end_kw=[])
        self.mark_dirty("charging_loss")
        self._rebuild_soc_power_model()
        self.publish_soc_power_model()

    def complete_virtual_charge_power(self) -> None:
        """The charger is done while CJP asked for charge: the car is at the completed level, so the waiting measurements
        get the level they were taken at. Never stops the handling of the status."""
        try:
            self._complete_virtual_charge_power()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Charging power by battery level: could not learn from the virtual EV's finished charge")

    def _complete_virtual_charge_power(self) -> None:
        self._watch_virtual_charge_meter()
        pending = self.charging_loss_db.get("virtual_soc_power_pending", [])
        if self.is_ev_configured() or not pending or self.charger_action != "charge" or self.charger_hold_active() or self.charger_meter_pending():
            return
        meter = self.charger_meter_kwh()
        if meter is None:
            return
        timestamp = self._snap.now.timestamp()
        learned = virtual_samples_from_done(
            pending, meter, min(self.get_completed_battery_level(), 100.0), self.percentage_to_kwh(1.0, include_charging_loss=True), timestamp
        )
        self.charging_loss_db["virtual_soc_power_pending"] = []
        samples = self.charging_loss_db.get("virtual_soc_power_charges", [])
        for sample in learned:
            samples = add_virtual_sample(samples, sample, timestamp)
        self.charging_loss_db["virtual_soc_power_charges"] = samples
        _LOGGER.debug("Charging power by battery level: %s of %s measurements learned from a finished charge", len(learned), len(pending))
        self.mark_dirty("charging_loss")
        self._rebuild_soc_power_model()
        self.publish_soc_power_model()

    def drop_virtual_charge_power(self) -> None:
        """Unplugged before the charger was done: the levels of the waiting measurements stay unknown."""
        if self.charging_loss_db.get("virtual_soc_power_pending"):
            self.charging_loss_db["virtual_soc_power_pending"] = []
            self.mark_dirty("charging_loss")

    def soc_power_statistics_read(self) -> bool:
        return self.charging_loss_db.get("soc_power_statistics_version") == SOC_POWER_STATISTICS_VERSION

    def _fallback_loss_share(self) -> float:
        loss = abs(self.config["charger"]["charging_loss"])  # kWh from the charger = kWh in the car * (1 + loss)
        return loss / (1 + loss)

    def charging_loss_update(self, data: dict) -> dict | None:
        """data from the coordinator: raw history (soc, meter, power, phases) and/or hourly statistics.

        Returns the segments per power group, so the coordinator knows which groups still
        need older statistics. backfill=True marks the history as read.
        """
        if not self.is_ev_configured():
            return None
        battery_size = float(self.config["ev_car"]["battery_size"])
        configured = int(self.config["charger"]["charging_phases"])
        found = []
        if data.get("soc") and data.get("meter"):
            voltage = float(self.config["charger"]["power_voltage"]) or None
            found += find_segments(
                data["soc"], data["meter"], data.get("power") or [], data.get("phases") or [], battery_size, configured,
                data.get("source", "history"), voltage,
            )
        if data.get("hours"):
            found += find_statistics_segments(data["hours"], battery_size, configured)
        if data.get("soc") and data.get("meter"):
            power_segments = merge_power_segments(
                self.charging_loss_db.get("soc_power_segments", []),
                found,
                min(data["soc"][0][0], data["meter"][0][0]),
                self._snap.now.timestamp(),
            )
            if power_segments != self.charging_loss_db.get("soc_power_segments", []):
                self.charging_loss_db["soc_power_segments"] = power_segments
                self.mark_dirty("charging_loss")
        if data.get("hours"):
            statistics_segments = merge_statistics_segments(
                self.charging_loss_db.get("soc_power_statistics", []),
                find_statistics_power_segments(data["hours"], battery_size, configured),
                self._snap.now.timestamp(),
            )
            if statistics_segments != self.charging_loss_db.get("soc_power_statistics", []):
                self.charging_loss_db["soc_power_statistics"] = statistics_segments
                self.mark_dirty("charging_loss")
        if data.get("soc_power_statistics_done"):
            self.charging_loss_db["soc_power_statistics_version"] = SOC_POWER_STATISTICS_VERSION
            self.mark_dirty("charging_loss")
        self._rebuild_soc_power_model()
        segments = merge_segments(self.charging_loss_db.get("segments", []), found)
        # every segment counts per month, also those not kept: kWh per % over time (battery capacity)
        months = self.charging_loss_db.setdefault("months", {})
        for segment in found:
            month = datetime.datetime.fromtimestamp(segment["start"], self._snap.tz).strftime("%Y-%m")
            entry = months.setdefault(month, {}).setdefault(segment["group"], {"kwh": 0.0, "soc": 0.0, "starts": []})
            if segment["start"] not in entry["starts"]:
                entry["starts"].append(segment["start"])
                entry["kwh"] = round(entry["kwh"] + segment["kwh"], 3)
                entry["soc"] = round(entry["soc"] + segment["soc_delta"], 1)
                self.mark_dirty("charging_loss")
        for month in sorted(months)[:-CAPACITY_MONTHS]:
            del months[month]
        changed = segments != self.charging_loss_db.get("segments")
        if changed or data.get("backfill"):
            self.charging_loss_db["segments"] = segments
            if data.get("backfill"):
                self.charging_loss_db["backfilled"] = True
            self.mark_dirty("charging_loss")
        _LOGGER.debug("Charging loss: %s new segments, %s kept", len(found), len(segments))
        self.publish_charging_loss_model()
        self.publish_soc_power_model()
        return {name: sum(1 for s in segments if s["group"] == name) for _, _, name in LOSS_GROUPS}

    def charging_loss_reset(self) -> None:
        """button recalculate_charging_loss: forget the segments, the coordinator reads the history again."""
        self.charging_loss_db = {
            "segments": [], "soc_power_segments": [], "soc_power_statistics": [],
            "virtual_soc_power_charges": [], "virtual_soc_power_pending": [], "virtual_charge_end_kw": [],
            "backfilled": False, "segment_version": LOSS_SEGMENT_VERSION,
        }
        self._rebuild_soc_power_model()
        self.mark_dirty("charging_loss")
        self.publish_charging_loss_model()
        self.publish_soc_power_model()

    def publish_soc_power_model(self) -> None:
        self.set_state("soc_charging_power_model", self.soc_power_model["status"])
        self.set_attr("soc_charging_power_model", "bands", self.soc_power_model["bands"])
        self.set_attr("soc_charging_power_model", "minimum_sessions", self.soc_power_model["min_sessions"])
        self.set_attr("soc_charging_power_model", "best_sessions", self.soc_power_model.get("best_sessions", 0))

    def publish_charging_loss_model(self) -> None:
        """The sensor: the loss at the max charging power, kWh from the charger per 1 % (what the
        plan needs, independent of the battery size), the curves and the measurements."""
        if not self.is_ev_configured():
            return
        segments = self.charging_loss_db.get("segments", [])
        fallback_share = self._fallback_loss_share()
        display_segments, rejected_segments = _outlier_segments(segments)
        model = _fit_model(display_segments, fallback_share)
        voltage = float(self.config["charger"]["power_voltage"])
        max_amps = int(self.config["charger"]["charging_max_amp"])
        configured = int(self.config["charger"]["charging_phases"])
        battery_size = float(self.config["ev_car"]["battery_size"])
        measured_groups = {s["group"] for s in display_segments}
        measured_phases = {3 if s["phases"] >= 3 else 1 for s in display_segments}

        def per_percent(share: float) -> float:
            return battery_size / 100 / (1 - share) if share < 1 else 0.0

        curve: dict[str, list] = {}
        # without data the configured loss (one flat line), with one group only where it was measured,
        # with a model for every phase count that has measurements
        phase_counts = sorted({configured}) if model["status"] == "no_data" else sorted(measured_phases)
        for phases in phase_counts:
            points = []
            for amps in range(6, max(max_amps, 6) + 1):
                kw = amps * voltage * phases / 1000
                if model["status"] == "one_group" and _group(kw) not in measured_groups:
                    continue
                fixed = model["p0"] / kw
                loss = fixed + model["c"][phases]
                points.append({
                    "amps": amps, "phases": phases, "kw": round(kw, 3), "loss": round(loss, 4), "fixed": round(fixed, 4),
                    "charger": round(model["c"][phases], 4), "kwh_per_percent": round(per_percent(loss), 4),
                })
            if points:
                curve[str(phases)] = points
        all_points = sorted((p for points in curve.values() for p in points), key=lambda p: p["kw"])
        low, top = (all_points[0], all_points[-1]) if all_points else (None, None)

        # measured: kWh from the charger per 1 % of the battery level
        def measured(group_segments):
            soc = sum(s["soc_delta"] for s in group_segments)
            return round(sum(s["kwh"] for s in group_segments) / soc, 4) if soc else None

        def segment_attributes(s):
            return {
                "time": local(s["start"]), "kw": s["kw"], "loss": s["loss"], "phases": s["phases"], "soc_delta": s["soc_delta"],
                "kwh": s["kwh"], "kwh_per_percent": round(s["kwh"] / s["soc_delta"], 4), "source": s["source"],
            }

        local = lambda ts: datetime.datetime.fromtimestamp(ts, self._snap.tz).isoformat(timespec="minutes")  # noqa: E731
        self.set_state("charging_loss_model", round(top["loss"] * 100, 1) if top else None)
        attrs = {
            "status": model["status"],
            "kwh_per_percent": measured(display_segments),
            "kwh_per_percent_configured": round(per_percent(self._fallback_loss_share()), 4),
            # what the plan uses now: the configured or (use_measured_charging_loss) the measured loss
            "plan_uses_measured": self.switch_state("use_measured_charging_loss", error_state="off") == "on" and model["status"] != "no_data",
            "kwh_per_percent_plan": round(battery_size / 100 * (1 + self.charging_loss_factor()), 4),
            "fixed_kw": round(model["p0"], 3),
            "charger_loss_1_phase": round(model["c"][1], 4) if 1 in measured_phases else None,
            "charger_loss_3_phases": round(model["c"][3], 4) if 3 in measured_phases else None,
            "configured_loss": round(self._fallback_loss_share(), 4),
            "battery_size": battery_size,
            "loss_low": low,
            "loss_high": top,
            "groups": {name: sum(1 for s in display_segments if s["group"] == name) for _, _, name in LOSS_GROUPS},
            "groups_kwh_per_percent": {name: measured([s for s in display_segments if s["group"] == name]) for _, _, name in LOSS_GROUPS},
            "segments": [segment_attributes(s) for s in display_segments],
            "rejected_segments": [segment_attributes(s) for s in rejected_segments],
            "curve": curve,
            # kWh per % per month and group: falling over the years = less battery capacity (or less loss), rising = more loss
            "capacity_months": [
                {"month": month, "group": group, "kwh_per_percent": round(v["kwh"] / v["soc"], 4), "segments": len(v["starts"])}
                for month, groups in sorted(self.charging_loss_db.get("months", {}).items())
                for group, v in groups.items() if v["soc"]
            ],
            "backfilled": bool(self.charging_loss_db.get("backfilled")),
            # how far back each group had to go for its measurements
            "group_oldest": {
                name: local(min(s["start"] for s in group)) if (group := [s for s in display_segments if s["group"] == name]) else None
                for _, _, name in LOSS_GROUPS
            },
        }
        for key, value in attrs.items():
            self.set_attr("charging_loss_model", key, value)

    def measured_charging_loss_factor(self, kw: float | None = None) -> float | None:
        """The measured loss as kWh from the charger / kWh in the car - 1 (None without measurements).

        At kw when the model knows more than one power (one group: the measured loss at any
        power), else at the max charging power, which the planned grid charging uses.
        """
        segments = self.charging_loss_db.get("segments", [])
        model = fit_model(segments, self._fallback_loss_share())
        if model["status"] == "no_data":
            return None
        configured = int(self.config["charger"]["charging_phases"])
        if kw is None or kw <= 0 or model["status"] != "model":
            kw = int(self.config["charger"]["charging_max_amp"]) * float(self.config["charger"]["power_voltage"]) * configured / 1000
        share = loss_share(model, kw, 3 if configured >= 3 and kw > LOSS_THREE_PHASE_MIN_KW else 1)
        # may be a little negative when the battery size is set too high: the plan still fits
        return share / (1 - share) if share < 1 else None

    def charging_loss_backfilled(self) -> bool:
        return bool(self.charging_loss_db.get("backfilled"))
