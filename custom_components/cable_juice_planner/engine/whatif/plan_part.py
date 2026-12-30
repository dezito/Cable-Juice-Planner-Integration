"""What-if Scenario D in the engine: the planned charging with the grid only (no solar) over the selected period.

The solar energy is taken out completely: the period's connections are planned again, with CJP's current
reserve and maximum level and the recorded driving, and all energy is bought from the grid at the hourly
price (engine/whatif/replay.py, replay_plan). The recorded charging of the same period (with solar, valued
the way CJP values it) is shown next to it as a reference. The "difference vs plan" is the recorded cost minus
the recorded energy priced at the planned grid price per kWh (positive: the recorded charging cost more than the
plan's price per kWh). It is NOT the value of the solar energy: it also holds the difference in charging times
and price choices between the plan and what happened. Nothing live is changed. The result is saved
separately (economy database, key "what_if_no_solar") and shown on sensor.<prefix>_what_if_no_solar.

It shares the period, the starting battery level and the input data with Scenario A and B.
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Any

from .engine_part import _round
from .charts import points_no_solar
from .replay import CjpSettings, PlanResult, drop_removed_codes, replay_plan


class WhatIfNoSolar:
    """Scenario D: what the charging would cost from the grid only."""

    def what_if_no_solar_settings(self) -> CjpSettings:
        return CjpSettings(
            reserve=float(self.get_min_daily_battery_level()), maximum=float(self.get_max_recommended_charge_limit_battery_level())
        )

    # ------------------------------------------------------------------ #
    # jobs
    # ------------------------------------------------------------------ #

    def what_if_no_solar_prepare(self) -> dict[str, Any]:
        period_start, period_end = self.what_if_period()
        settings = self.what_if_no_solar_settings()
        _, coverage, _ = self._what_if_inputs(period_start, period_end, None, "unavailable", settings.maximum, None)
        manual = self.setting("what_if_start_battery_level", 0.0)
        manual = float(manual) if isinstance(manual, (int, float)) and not isinstance(manual, bool) and math.isfinite(manual) and manual > 0 else None
        self._what_if_no_solar_attempt("running")
        return {"first_window_start": coverage["first_window"], "manual_start_soc": manual, "period": [period_start, period_end]}

    def what_if_no_solar_run(self, start: dict[str, Any]) -> dict[str, Any]:
        """start: {"soc": percent | None, "source": text, "period", "first_window_start"}. Returns the result and publishes it."""
        now = self._economy_ts(self.now())
        prepared_period = start.get("period")
        period_start, period_end = (float(prepared_period[0]), float(prepared_period[1])) if prepared_period else self.what_if_period()
        settings = self.what_if_no_solar_settings()
        data, coverage, sessions = self._what_if_inputs(
            period_start, period_end, start.get("soc"), str(start.get("source") or "unavailable"), settings.maximum, None
        )
        reason = None
        if "first_window_start" in start and coverage["first_window"] != start["first_window_start"]:
            reason = "start_level_stale"  # a connection ended meanwhile: the level read belongs to another first connection
        elif coverage["windows"] > 1 and coverage["drives_in_gaps"] == 0:
            reason = "no_drives"  # without a drive that can be applied the demand is unknown, not zero
        if reason is not None:
            result = PlanResult(
                status="unavailable", reason=reason, windows_total=coverage["windows"], provenance=dict(data.provenance), warnings=data.warnings,
            )
        else:
            result = replay_plan(data, settings)
        published = self._what_if_no_solar_result(result, coverage, now, period_start, period_end, settings, sessions, data)
        self._what_if_no_solar_attempt(result.status, result.reason)
        if result.status == "ok":
            self.economy_db["what_if_no_solar"] = published  # only a calculation with a result replaces the saved one
            self.mark_dirty("economy")
        self.publish_what_if_no_solar(published if result.status == "ok" else None)
        return published

    # ------------------------------------------------------------------ #
    # result
    # ------------------------------------------------------------------ #

    @staticmethod
    def _plan_policy(result: PlanResult) -> dict[str, Any] | None:
        policy = result.plan
        if policy is None:
            return None
        return {
            "cost": _round(policy.cost, 2), "kwh": _round(policy.grid_kwh, 3),
            "unit": _round(policy.cost / policy.grid_kwh, 3) if policy.grid_kwh > 1e-9 else None,
            "estimated_cost": _round(policy.estimated_cost, 2), "start_soc": _round(policy.start_soc, 1),
        }

    def _what_if_no_solar_result(
        self, result: PlanResult, coverage: dict, now: float, period_start: float, period_end: float, settings: CjpSettings,
        sessions: list[dict], data: Any,
    ) -> dict[str, Any]:
        published: dict[str, Any] = {
            "model_version": result.model_version,
            "status": result.status,
            "reason": result.reason,
            "computed_at": now,
            "period": {"start": period_start, "end": period_end, "days": self.what_if_days()},
            "settings": {"reserve": settings.reserve, "maximum": settings.maximum},
            "battery_kwh": self.config["ev_car"].get("battery_size"),
            "coverage": coverage,
            "windows": {"total": result.windows_total, "replayed": result.windows_replayed},
            "method": result.method,
            "estimated_windows": result.estimated_windows,
            "price_estimate": _round(result.price_estimate, 4),
            "calibrated_start": result.calibrated_start,
            "warnings": list(result.warnings),
            "notes": list(result.notes),
            "provenance": dict(result.provenance),
            "conservation_error_kwh": _round(result.max_conservation_error_kwh, 9),
            "plan": self._plan_policy(result),
            "plan_measured": None,
            "average_price": _round(result.average_price, 4),
            "recorded": None,
            "estimate": None,
            "months": [],
        }
        if result.plan is None:
            return published

        # CJP's recorded sessions only exist from when it began recording, like the measured connections: the recorded span
        # and the price per kWh the estimate uses are those of the measured connections, not of the connections that were
        # estimated from the battery level statistics (a different, possibly much longer and differently priced, span)
        measured_rows = [w for w in result.plan.windows if not w.derived] or result.plan.windows
        # the calibrating first connection charges nothing in the plan: the recorded span starts after it
        # (the calibrating first connection is a measured one only when no estimated or modelled connection comes before it)
        skip_first = result.plan.calibrated and not result.plan.windows[0].derived and len(measured_rows) > 1
        first = measured_rows[1].start if skip_first else measured_rows[0].start
        last = result.plan.windows[-1].end
        measured_grid = sum(w.grid_kwh for w in measured_rows)
        measured_cost = sum(w.cost for w in measured_rows)
        measured_unit = _round(measured_cost / measured_grid, 3) if measured_grid > 1e-9 else None
        # the same span as the recorded charging it is compared with (the plan over the whole period is in "plan")
        published["plan_measured"] = {"cost": _round(measured_cost, 2), "kwh": _round(measured_grid, 3), "unit": measured_unit}
        published["windows"]["derived"] = sum(1 for w in result.plan.windows if w.derived)
        inside = [s for s in sessions if first <= s["ts"] < last and not s["public"]]
        kwh = sum(s["kwh"] for s in inside)
        cost_valid = bool(inside) and all(s["cost_valid"] and s["kwh_unpriced"] <= 0.0 for s in inside)  # kWh without a price: no cost
        recorded_cost = sum(s["cost"] for s in inside) if cost_valid else None
        # sessions that started before the solar energy was recorded as energy have an unusable solar part (see
        # load_economy_db): their energy and cost count, their solar kWh do not
        since = self.economy_db.get("solar_energy_since")
        solar_known = isinstance(since, (int, float)) and not isinstance(since, bool) and math.isfinite(since)
        solar = sum(s["solar"] for s in inside if not solar_known or s["ts"] >= since)
        published["recorded"] = {
            "sessions": len(inside), "kwh": _round(kwh, 3), "cost": _round(recorded_cost, 2), "solar_kwh": _round(solar, 3),
            "powerwall_kwh": _round(sum(s["powerwall"] for s in inside), 3),
            "unit": _round(recorded_cost / kwh, 3) if recorded_cost is not None and kwh > 1e-9 else None,
        }
        plan = published["plan"]
        # the recorded energy at the price per kWh the planned grid-only charging paid, against the recorded cost:
        # difference_vs_plan = recorded cost - recorded kWh x planned price per kWh (positive: the recorded charging cost
        # more). It is not the value of the solar energy: it mixes the solar with the charging times and price choices
        # (and the recorded energy also holds drives and standby that the replay does not have). Only with recorded
        # solar energy, as the card compares the charging with solar against the plan without it.
        if recorded_cost is not None and kwh > 1e-9 and solar > 1e-9 and plan and measured_unit is not None:
            at_plan_price = kwh * measured_unit
            published["estimate"] = {
                "cost_at_plan_price": _round(at_plan_price, 2), "recorded_cost": _round(recorded_cost, 2),
                "difference_vs_plan": _round(recorded_cost - at_plan_price, 2), "kwh": _round(kwh, 3), "unit": measured_unit,
            }

        # CJP before its own records: what the car charged in the connections that were estimated from the battery level
        # statistics, from the hourly statistics of the charger and the solar production (the same estimate as Scenario A). A month
        # only gets a CJP figure when every connection of it has one: the plan covers all of them, and a partial month would make a
        # large, false difference.
        history_start = min((s["ts"] for s in sessions), default=None)
        before = [w for w in result.plan.windows if w.derived and history_start is not None and w.end <= history_start]
        estimates, refused, outside, assumed_hours = self._what_if_booking_estimates(data, before, list(result.plan.windows))
        if before:
            published["recorded_estimated"] = {
                "connections": len(estimates), "left_out": dict(Counter(refused.values())),
                "kwh": _round(sum(e["kwh"] for e in estimates.values()), 3),
                "solar_kwh": _round(sum(e["local_kwh"] for e in estimates.values()), 3),
                "cost": _round(sum(e["cost"] for e in estimates.values()), 2),
                "outside_kwh": _round(outside, 3), "assumed_production_hours": assumed_hours,
            }
        else:
            published["recorded_estimated"] = None

        months: dict[str, dict[str, Any]] = {}

        def month_of(key: str) -> dict[str, Any]:
            return months.setdefault(key, {
                "month": key, "windows": 0, "planned_kwh": 0.0, "planned_cost": 0.0, "recorded_kwh": 0.0, "recorded_cost": 0.0,
                "recorded_valid": None, "recorded_estimated": 0, "recorded_missing": 0, "estimated_connections": 0,
            })

        # both sides by the start of the connection / the session
        for row in result.plan.windows:
            month = month_of(self._economy_local(row.start).strftime("%Y-%m"))
            month["windows"] += 1
            month["estimated_connections"] += 1 if row.derived or row.estimated else 0  # (the connection or a price in it is an estimate)
            month["planned_kwh"] += row.grid_kwh
            month["planned_cost"] += row.cost
        # (every connection before the first measured one that the recorded sessions count from: an estimated one that straddles the
        # start of the history, or one without an estimate, leaves its month without a CJP figure; the calibrating one charges nothing)
        for window in (w for w in result.plan.windows if w.start < first and not w.calibrated):
            month = month_of(self._economy_local(window.start).strftime("%Y-%m"))
            estimate = estimates.get(window.start)
            if estimate is None:
                month["recorded_missing"] += 1
                continue
            month["recorded_kwh"] += estimate["kwh"]
            month["recorded_cost"] += estimate["cost"]
            month["recorded_estimated"] += 1
            month["recorded_valid"] = month["recorded_valid"] is not False
        for session in inside:
            month = month_of(self._economy_local(session["ts"]).strftime("%Y-%m"))
            month["recorded_kwh"] += session["kwh"]
            month["recorded_cost"] += session["cost"]
            month["recorded_valid"] = month["recorded_valid"] is not False and session["cost_valid"] and session["kwh_unpriced"] <= 0.0  # None: no session yet
        published["months"] = [
            {
                "month": m["month"], "windows": m["windows"], "estimated_connections": m["estimated_connections"], "planned_kwh": _round(m["planned_kwh"], 2), "planned_cost": _round(m["planned_cost"], 2),
                "recorded_kwh": None if m["recorded_missing"] else _round(m["recorded_kwh"], 2),
                "recorded_cost": None if m["recorded_missing"] or not m["recorded_valid"] else _round(m["recorded_cost"], 2),
                "recorded_estimated": m["recorded_estimated"], "recorded_missing": m["recorded_missing"],
            }
            for _, m in sorted(months.items())
        ]
        return published

    # ------------------------------------------------------------------ #
    # publishing
    # ------------------------------------------------------------------ #

    def _what_if_no_solar_attempt(self, status: str, reason: str | None = None) -> None:
        self.economy_db["what_if_no_solar_attempt"] = {"status": status, "reason": reason, "at": self._economy_ts(self.now())}
        self.mark_dirty("economy")
        self.set_attr("what_if_no_solar", "attempt", self.economy_db["what_if_no_solar_attempt"])

    def what_if_no_solar_fail(self, reason: str) -> None:
        """job: the coordinator could not prepare the calculation (the saved result stays)."""
        self._what_if_no_solar_attempt("unavailable", reason)
        self.publish_what_if_no_solar()

    def load_what_if_no_solar(self) -> None:
        """Startup: a calculation that was running when Home Assistant stopped did not finish."""
        if not isinstance(self.economy_db.get("what_if_no_solar"), dict):
            self.economy_db.pop("what_if_no_solar", None)
        else:
            self._what_if_no_solar_migrate(self.economy_db["what_if_no_solar"])
            if drop_removed_codes(self.economy_db["what_if_no_solar"]):
                self.mark_dirty("economy")
        attempt = self.economy_db.get("what_if_no_solar_attempt")
        if isinstance(attempt, dict) and attempt.get("status") == "running":
            self.economy_db["what_if_no_solar_attempt"] = {**attempt, "status": "unavailable", "reason": "interrupted"}
        elif not isinstance(attempt, dict):
            self.economy_db.pop("what_if_no_solar_attempt", None)
        self.publish_what_if_no_solar()

    def _what_if_no_solar_migrate(self, saved: dict[str, Any]) -> None:
        """A result saved with the older estimate (cost_without_solar, solar_advantage = that minus the recorded cost) gets
        the current keys: cost_at_plan_price and difference_vs_plan = recorded cost - cost at the plan price."""
        estimate = saved.get("estimate")
        if not isinstance(estimate, dict) or "difference_vs_plan" in estimate:
            return
        at_plan_price, recorded = estimate.get("cost_without_solar"), estimate.get("recorded_cost")
        if _round(at_plan_price, 2) is None or _round(recorded, 2) is None:
            saved["estimate"] = None
        else:
            saved["estimate"] = {
                "cost_at_plan_price": _round(at_plan_price, 2), "recorded_cost": _round(recorded, 2),
                "difference_vs_plan": _round(recorded - at_plan_price, 2), "kwh": estimate.get("kwh"), "unit": estimate.get("unit"),
            }
        self.mark_dirty("economy")

    def publish_what_if_no_solar(self, result: dict[str, Any] | None = None) -> None:
        """The latest successful calculation (or the saved one after a restart); the state is the difference vs plan
        (recorded cost minus the recorded energy at the planned price per kWh)."""
        result = result or self.economy_db.get("what_if_no_solar")
        estimate = (result or {}).get("estimate")
        self.set_state("what_if_no_solar", estimate.get("difference_vs_plan") if isinstance(estimate, dict) else None)
        self.set_attr("what_if_no_solar", "result", result)
        for key, points in points_no_solar(result).items():
            self.set_attr("what_if_no_solar", key, points)  # (the dashboard hides a chart that has no points)
        self.set_attr("what_if_no_solar", "attempt", self.economy_db.get("what_if_no_solar_attempt"))
