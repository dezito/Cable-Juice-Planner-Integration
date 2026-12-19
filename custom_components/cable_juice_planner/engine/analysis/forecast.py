"""Price, consumption and efficiency forecasts."""
from __future__ import annotations

import datetime
import logging
from ...const import price_decimals, price_scale
from .backtest import clean_consumption_backtest, replay
from .helpers import ANALYSIS_DAYS, FORECAST_WEEKDAY_DAYS, FORECAST_AUTO_DAYS, FORECAST_AUTO_MIN_DAYS, FORECAST_AUTO_MIN_DRIVES, FORECAST_DRIVES, FORECAST_DRIVES_RECENT, FORECAST_TYPES, PRICE_CHART_DAYS, PRICE_CHART_LEADS, PRICE_CORRECTION_DAYS, PRICE_CORRECTION_MAX, PRICE_CORRECTION_MIN_DAYS, PRICE_FORECAST_DAYS, PRICE_RANK_HOURS, _is_num, _num, auto_forecast_choice

_LOGGER = logging.getLogger(__name__)


def _weekday(date: str) -> int | None:
    """The weekday (Monday 0) of an ISO date key; None for a key that is no date (an old or imported database), so it is
    left out rather than failing the whole analysis."""
    try:
        return datetime.date.fromisoformat(date).weekday()
    except (TypeError, ValueError):
        return None


class AnalysisForecast:
    """Price, consumption and efficiency forecasts."""

    def _price_correction_on(self) -> bool:
        return self.switch_state("price_forecast_correction", "on") == "on"

    def price_forecast_corrections(self) -> dict[int, float]:
        """Currency/kWh added to the price forecast per days ahead: minus its bias the last 30 days.

        Only for days ahead with PRICE_CORRECTION_MIN_DAYS judged days, at most
        PRICE_CORRECTION_MAX either way, and only when the option is on.
        """
        if not self._price_correction_on():
            return {}
        first = (self.now().date() - datetime.timedelta(days=PRICE_CORRECTION_DAYS)).isoformat()
        selected = [day for date, day in self.analysis_db.get("price_days", {}).items() if date >= first and isinstance(day, dict)]
        corrections = {}
        for lead in range(1, PRICE_FORECAST_DAYS + 1):
            entries = [day[str(lead)] for day in selected if isinstance(day.get(str(lead)), dict)]
            hours = sum(_num(entry.get("n")) for entry in entries)
            if len(entries) >= PRICE_CORRECTION_MIN_DAYS and hours:
                bias = sum(_num(entry.get("bias")) for entry in entries) / hours
                limit = PRICE_CORRECTION_MAX * price_scale(self.config)
                corrections[lead] = round(min(max(-bias, -limit), limit), 3 if price_decimals(self.config) == 2 else 4)
        return corrections

    def _price_forecast_attributes(self) -> dict:
        today = self.now().date()
        price_days = self.analysis_db["price_days"]

        def price_errors(first: datetime.date) -> list[dict]:
            selected = [day for date, day in price_days.items() if date >= first.isoformat()]
            result = []
            for lead in range(1, PRICE_FORECAST_DAYS + 1):
                entries = [day[str(lead)] for day in selected if isinstance(day.get(str(lead)), dict)]
                hours = sum(_num(entry.get("n")) for entry in entries)
                if not hours:
                    continue
                ranked = len(entries) * PRICE_RANK_HOURS
                result.append({
                    "lead": lead,
                    "days": len(entries),
                    "mae": round(sum(_num(entry.get("abs")) for entry in entries) / hours, 3),
                    "bias": round(sum(_num(entry.get("bias")) for entry in entries) / hours, 3),
                    "max": round(max(_num(entry.get("max")) for entry in entries), 3),
                    "cheap": round(sum(_num(entry.get("cheap")) for entry in entries) / ranked, 3),
                    "cheap_miss": round(sum(_num(entry.get("cheap_miss")) for entry in entries) / len(entries), 3),
                    "dear": round(sum(_num(entry.get("dear")) for entry in entries) / ranked, 3),
                    "dear_miss": round(sum(_num(entry.get("dear_miss")) for entry in entries) / len(entries), 3),
                })
            return result

        corrections = self.price_forecast_corrections()
        last_30 = price_errors(today - datetime.timedelta(days=PRICE_CORRECTION_DAYS))
        for entry in last_30:
            entry["correction"] = corrections.get(entry["lead"])

        def corrected(key: str, row: dict) -> float | None:
            """The newest forecast of a coming hour as the plan uses it (with the correction)."""
            lead = (datetime.date.fromisoformat(key[:10]) - today).days
            if not corrections or _is_num(row.get("real")) or not _is_num(row.get(str(lead))):
                return None
            return round(row[str(lead)] + corrections.get(lead, 0.0), 3)

        chart_first = (today - datetime.timedelta(days=PRICE_CHART_DAYS)).isoformat()
        return {
            "rank_hours": PRICE_RANK_HOURS,
            "correction_on": self._price_correction_on(),
            "correction_min_days": PRICE_CORRECTION_MIN_DAYS,
            "last_7": price_errors(today - datetime.timedelta(days=7)),
            "last_30": last_30,
            "days": [
                {"date": date, **{f"d{lead}": round(day[str(lead)]["abs"] / day[str(lead)]["n"], 3) for lead in PRICE_CHART_LEADS if str(lead) in day}}
                for date, day in sorted(price_days.items())[-31:]
                if day
            ],
            "hours": [
                {"t": key, "real": row.get("real"), "corrected": corrected(key, row), **{f"d{lead}": row.get(str(lead)) for lead in PRICE_CHART_LEADS}}
                for key, row in sorted(self.analysis_db["price_hours"].items())
                if key[:10] >= chart_first
            ],
        }

    def analysis_consumption_forecast(self, history: list, watt: float) -> None:
        """power_values_to_db, before the hour is added: each type's forecast of it (W = Wh in an hour)."""
        try:
            if not history or not _is_num(watt):
                return
            days = self.analysis_db["consumption_days"]
            day = days.setdefault(self.now().date().isoformat(), {"hours": 0, "use": 0.0, **{kind: [0.0, 0.0] for kind in FORECAST_TYPES}})
            day["hours"] += 1
            day["use"] = round(day["use"] + watt / 1000.0, 3)
            for kind in FORECAST_TYPES:
                # never below 0, like the forecast the solar surplus uses (engine/energy/forecast.py)
                error = (max(self.get_forecast_value(history, kind), 0.0) - watt) / 1000.0
                day[kind] = [round(day[kind][0] + abs(error), 3), round(day[kind][1] + error, 3)]
            for key in sorted(days)[:-ANALYSIS_DAYS]:
                del days[key]
            self.mark_dirty("analysis")
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Recording the consumption forecast failed")

    def analysis_efficiency_forecast(self, history: list, km_per_kwh: float) -> None:
        """drive_efficiency, before the drive is added: each type's forecast of its km/kWh."""
        try:
            if not history or not _is_num(km_per_kwh):
                return
            drives = self.analysis_db["efficiency_drives"]
            drives.append({"date": self.now().date().isoformat(), "actual": round(km_per_kwh, 2), **{kind: self.get_forecast_value(history, kind) for kind in FORECAST_TYPES}})
            del drives[:-FORECAST_DRIVES]
            self.mark_dirty("analysis")
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Recording the km/kWh forecast failed")

    def forecast_backtest_update(self) -> None:
        """hour_end: the consumption forecast replayed on the stored history, once a day (display only: backtest.py)."""
        today = self.now().date().isoformat()
        try:
            stored = self.analysis_db.get("consumption_backtest")
            if isinstance(stored, dict) and stored.get("date") == today:
                return
            self.analysis_db["consumption_backtest"] = {"date": today, **replay(self.power_values_db, self.get_forecast_value)}
            self.mark_dirty("analysis")
        except Exception:  # noqa: BLE001
            # a failure that repeats every hour is logged with its traceback once a day, the rest at debug level
            if getattr(self, "_backtest_failed_on", None) == today:
                _LOGGER.debug("Replaying the consumption forecast failed again", exc_info=True)
            else:
                self._backtest_failed_on = today
                _LOGGER.exception("Replaying the consumption forecast failed")

    def _consumption_errors(self, days: int, weekday: int | None = None) -> dict | None:
        """Each type's error forecasting the house consumption over the closed days of the last days (of one weekday,
        Monday 0, when given)."""
        today = self.now().date()
        first = (today - datetime.timedelta(days=days)).isoformat()
        selected = [
            day for date, day in self.analysis_db["consumption_days"].items()
            if first <= date < today.isoformat() and isinstance(day, dict) and _num(day.get("hours"))
            and (weekday is None or _weekday(date) == weekday)
        ]
        hours = sum(_num(day.get("hours")) for day in selected)
        use = sum(_num(day.get("use")) for day in selected)
        if not hours:
            return None
        # the measured kWh per hour, and per type what it forecast on average (measured + bias)
        result = {"days": len(selected), "hours": int(hours), "actual": round(use / hours, 3)}
        for kind in FORECAST_TYPES:
            absolute = sum(_num((day.get(kind) or [0, 0])[0]) for day in selected)
            bias = sum(_num((day.get(kind) or [0, 0])[1]) for day in selected)
            result[kind] = {
                "mae": round(absolute / hours, 3),
                "bias": round(bias / hours, 3),
                "relative": round(absolute / use, 3) if use > 0 else None,
                "forecast": round((use + bias) / hours, 3),
            }
        return result

    def _consumption_days(self, days: int) -> list[dict]:
        """The closed days of the last days with a recorded house consumption forecast, oldest first: per type the error per
        hour (kWh). A key that is no date is left out."""
        today = self.now().date()
        first = (today - datetime.timedelta(days=days)).isoformat()
        result = []
        for date, day in sorted(self.analysis_db["consumption_days"].items(), key=lambda item: str(item[0])):
            if _weekday(date) is None or not first <= date < today.isoformat() or not isinstance(day, dict):
                continue
            hours = _num(day.get("hours"))
            if hours > 0:
                # a type without a recorded error is no point (None), never a perfect forecast
                result.append({"date": date, **{
                    kind: round(day[kind][0] / hours, 3) if isinstance(day.get(kind), list) and day[kind] and _is_num(day[kind][0]) else None
                    for kind in FORECAST_TYPES
                }})
        return result

    def _drive_errors(self, count: int) -> dict | None:
        """Each type's error forecasting the km/kWh of the last count drives."""
        selected = [drive for drive in self.analysis_db["efficiency_drives"][-count:] if _is_num(drive.get("actual"))]
        if not selected:
            return None
        actual = sum(drive["actual"] for drive in selected)
        result = {"drives": len(selected), "actual": round(actual / len(selected), 2)}
        for kind in FORECAST_TYPES:
            errors = [_num(drive.get(kind)) - drive["actual"] for drive in selected]
            result[kind] = {
                "mae": round(sum(abs(error) for error in errors) / len(errors), 2),
                "bias": round(sum(errors) / len(errors), 2),
                "relative": round(sum(abs(error) for error in errors) / actual, 3) if actual > 0 else None,
                "forecast": round(sum(_num(drive.get(kind)) for drive in selected) / len(selected), 2),
            }
        return result

    def _auto_forecast_on(self) -> bool:
        return self.switch_state("auto_forecast_type", "off") == "on"

    def auto_forecast_types(self, manual: str) -> tuple[str | None, str | None]:
        """The forecast types the house consumption and the km/kWh use with the switch auto_forecast_type.

        Each starts at the selected (manual) type and moves to the type that hit best (house
        consumption: FORECAST_AUTO_DAYS days, km/kWh: FORECAST_DRIVES drives) when its error is
        FORECAST_AUTO_MARGIN smaller; kept in analysis_db["forecast_auto"]. None while there are
        too few measurements (FORECAST_AUTO_MIN_DAYS / FORECAST_AUTO_MIN_DRIVES) or the switch is off.
        """
        known = self.analysis_db.get("forecast_auto")
        known = known if isinstance(known, dict) else {}
        choices: dict[str, str | None] = {"consumption": None, "drives": None}
        if self._auto_forecast_on():
            choices["consumption"] = auto_forecast_choice(
                self._consumption_errors(FORECAST_AUTO_DAYS), known.get("consumption") or manual, FORECAST_AUTO_MIN_DAYS, "days"
            )
            choices["drives"] = auto_forecast_choice(
                self._drive_errors(FORECAST_DRIVES), known.get("drives") or manual, FORECAST_AUTO_MIN_DRIVES, "drives"
            )
        # off: the next time it is turned on, it starts at the selected type again
        stored = {key: value for key, value in choices.items() if value}
        if stored != known:
            if stored:
                self.analysis_db["forecast_auto"] = stored
            else:
                self.analysis_db.pop("forecast_auto", None)
            self.mark_dirty("analysis")
        return choices["consumption"], choices["drives"]

    def forecast_state(self) -> tuple[bool, str, str]:
        """The switch auto_forecast_type and the forecast types the house consumption and the km/kWh use."""
        return self._auto_forecast_on(), self.consumption_forecast_type, self.drive_forecast_type

    def republish_forecast_if_changed(self) -> None:
        """The analysis shows the types in use: published again when the switch or an automatic choice changed."""
        if self.published_forecast_state is None or self.published_forecast_state == self.forecast_state():
            return
        try:
            self.publish_analysis()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Publishing the analysis failed")

    def _forecast_attributes(self) -> dict:
        def best(errors: dict | None) -> str | None:
            return min(FORECAST_TYPES, key=lambda kind: errors[kind]["mae"]) if errors else None

        manual = self.get_forecast_type()
        auto = self._auto_forecast_on()
        consumption_30 = self._consumption_errors(30)
        drives_30 = self._drive_errors(FORECAST_DRIVES)
        self.published_forecast_state = self.forecast_state()
        return {
            # the select's type; consumption/drives "selected": the type each of them uses
            "selected": manual,
            "auto": auto,
            "auto_min_days": FORECAST_AUTO_MIN_DAYS,
            "auto_min_drives": FORECAST_AUTO_MIN_DRIVES,
            "consumption": {
                "last_7": self._consumption_errors(7),
                "last_30": consumption_30,
                "best": best(consumption_30),
                "selected": self.consumption_forecast_type,
                "auto_waiting": auto and self.forecast_type_auto["consumption"] is None,
                # the replay of the planner's forecast on the stored history (backtest.py), None until it has run
                "backtest": clean_consumption_backtest(self.analysis_db.get("consumption_backtest")),
                # each closed day of the last 30 for the chart (31 days to the end of today): each type's error per hour (kWh)
                "days": self._consumption_days(30),
                # the same per weekday (Monday 0), the last 8 weeks: the forecast of an hour reads the same weekday
                "weekday_days": FORECAST_WEEKDAY_DAYS,
                "weekdays": [
                    {"weekday": weekday, **errors, "best": best(errors)} if errors else {"weekday": weekday, "days": 0}
                    for weekday in range(7)
                    for errors in (self._consumption_errors(FORECAST_WEEKDAY_DAYS, weekday),)
                ],
            },
            "drives": {
                "recent": self._drive_errors(FORECAST_DRIVES_RECENT),
                "all": drives_30,
                "best": best(drives_30),
                "selected": self.drive_forecast_type,
                "auto_waiting": auto and self.forecast_type_auto["drives"] is None,
            },
        }
