"""The comparison under the departure plan: what the other charging method would plan (a shadow run, see shadow.py)."""
from __future__ import annotations

import datetime
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ...prices.intervals import price_interval_at
from ...utils.formatting import emoji_parse, emoji_text_format, join_unique_emojis
from .shadow import ShadowPlan

_LOGGER = logging.getLogger(__name__)

# The method the plan is compared with: the one the user is not on. Smart and the weekly method are shown against Foresighted
# AI charging (the default); Foresighted AI charging against Smart, the other method that charges every day.
OTHER_METHOD = {"fremsynet": "smart", "smart": "fremsynet", "weekly": "fremsynet"}

# below this neither plan charges anything worth a comparison
MIN_KWH = 0.05

MARK_FORECAST = "🔮"  # the hour is priced by the price provider's forecast (the published prices do not reach that far yet)
MARK_DATABASE = "🗄️"  # the hour has no price from the provider at all and is priced from the price history
MARK_UNKNOWN = "❓"  # the price cache does not say where the hour's price is from: never shown as a published price
FORECAST = "forecast"
DATABASE = "database"
UNKNOWN = "unknown"


def price_source_kind(timestamp: datetime.datetime, prices: Mapping[datetime.datetime, float], sources: Mapping[Any, str]) -> str:
    """What priced the hour at `timestamp`: FORECAST, DATABASE, "" (a published price) or UNKNOWN (the cache has no source for the
    hour: it is not taken for a published price). A planned hour can start inside its price interval (the minute of a departure),
    so the interval that covers it is looked up first."""
    interval = price_interval_at(dict(prices), timestamp)
    source = sources.get(interval[0] if interval else timestamp)
    if source is None:
        return UNKNOWN
    source = str(source)
    if source.endswith(":forecast"):
        return FORECAST
    if source in ("database", "offline"):
        return DATABASE
    return ""


@dataclass(frozen=True)
class ComparedHour:
    """One hour of the other plan."""

    timestamp: datetime.datetime
    emoji: str
    percentage: float
    kwh: float
    price: float | None  # None: an hour the user chose, without a known price
    cost: float | None
    source: str  # FORECAST, DATABASE or ""


@dataclass(frozen=True)
class MethodComparison:
    """The plan of the live method against the plan of `method`, from the same prices, battery level and forecasts. The totals
    are the grid purchases the plans book: solar and the home battery are not in them, and the plans may charge different
    amounts (each method charges to its own level), so each side's kWh and cost are shown, not only the cost. An empty plan
    is no saving when no rule that plans is on or the car can be charged outside it: that is told instead of the numbers."""

    method: str
    until: datetime.date  # the last day of the plan
    kwh: float
    cost: float
    nothing_planned: bool  # the other plan is empty and says nothing about what would be charged: not cheap
    live_kwh: float
    live_cost: float
    hours: tuple[ComparedHour, ...]
    unpriced_kwh: float = 0.0  # of kwh: they have no known price, so they are in neither the cost nor the price per kWh
    live_unpriced_kwh: float = 0.0

    @staticmethod
    def per_kwh(cost: float, kwh: float) -> float:
        return cost / kwh if kwh > 0.0 else 0.0

    def _hours_priced_by(self, source: str) -> int:
        """The clock hours (not the price periods: 15 minute prices make four of them an hour) priced from `source`."""
        return len({hour.timestamp.replace(minute=0, second=0, microsecond=0) for hour in self.hours if hour.source == source})

    @property
    def forecast_hours(self) -> int:
        return self._hours_priced_by(FORECAST)

    @property
    def database_hours(self) -> int:
        return self._hours_priced_by(DATABASE)

    @property
    def unknown_hours(self) -> int:
        return self._hours_priced_by(UNKNOWN)


def _totals(charge_hours: Mapping[Any, Any]) -> tuple[float, float]:
    return float(charge_hours.get("total_kwh") or 0.0), float(charge_hours.get("total_cost") or 0.0)


class PlannerComparison:
    """The comparison of the live method with the other one."""

    def comparison_plan(self) -> ShadowPlan | None:
        """The plan of the other method (a shadow run: nothing is published or changed), None when there is none to make or it
        failed: the comparison is an extra, the live plan never depends on it. Run before the live plan, which changes what the
        checks of the car and the charger see."""
        if self.is_shadow:
            return None
        other = OTHER_METHOD.get(self.charging_method())
        if other is None:
            return None
        try:
            return self.shadow_plan({"charging_method": other})
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("The comparison with the %s method could not be planned: %s %s", other, err, type(err))
            return None

    def method_comparison(self, charge_hours, charging_plan, other: ShadowPlan | None, grid_prices) -> MethodComparison | None:
        """The live plan against `other`, None when there is nothing to compare: no other plan, or neither plan charges."""
        if other is None:
            return None
        try:
            live_kwh, live_cost = _totals(charge_hours)
            kwh, cost = _totals(other.charge_hours)
            nothing_planned = kwh <= MIN_KWH and (other.no_planned_rules or other.charges_outside_plan)
            # neither buys anything, or the live plan is empty while the car can be charged outside it: against that empty
            # plan the other one would read as the dearer
            if live_kwh <= MIN_KWH and (kwh <= MIN_KWH or self.charges_outside_the_plan()):
                return None
            sources = self.grid_price_cache.get("sources") or {}
            hours = tuple(
                ComparedHour(
                    timestamp=timestamp,
                    emoji=emoji_parse(value),
                    percentage=float(value.get("battery_level", self.kwh_to_percentage(value["kWh"], include_charging_loss=True))),
                    kwh=float(value["kWh"]),
                    price=None if value["Price"] is None else float(value["Price"]),
                    cost=None if value["Cost"] is None else float(value["Cost"]),
                    source=price_source_kind(timestamp, grid_prices, sources),
                )
                for timestamp, value in sorted(
                    ((key, hour) for key, hour in other.charge_hours.items() if isinstance(key, datetime.datetime)), key=lambda item: item[0]
                )
            )
            last_day = max((day for day in charging_plan if isinstance(day, int)), default=0)
            return MethodComparison(
                method=OTHER_METHOD[self.charging_method()],
                until=charging_plan[last_day]["start_of_day"].date(),
                kwh=kwh,
                cost=cost,
                nothing_planned=nothing_planned,
                live_kwh=live_kwh,
                live_cost=live_cost,
                hours=hours,
                unpriced_kwh=self.unpriced_kwh(other.charge_hours),
                live_unpriced_kwh=self.unpriced_kwh(charge_hours),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("The comparison of the charging methods could not be made: %s %s", err, type(err))
            return None

    def method_comparison_overview(self, charge_hours, charging_plan, other: ShadowPlan | None, grid_prices) -> list[str]:
        """The markdown of the comparison, a section under the departure plan: nothing when there is nothing to compare or it
        could not be made (the rest of the overview does not depend on it)."""
        try:
            comparison = self.method_comparison(charge_hours, charging_plan, other, grid_prices)
            return self._comparison_lines(comparison) if comparison is not None else []
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("The comparison of the charging methods could not be shown: %s %s", err, type(err))
            return []

    @staticmethod
    def _per_kwh_text(cost: float, kwh: float) -> str:
        """The price per kWh of the kWh that have a price, a dash when there are none (0.00 would read as free power)."""
        return f"{cost / kwh:.2f}" if round(kwh, 2) > 0.0 else "–"

    def _comparison_windows(self, hours: tuple[ComparedHour, ...]) -> list[tuple[datetime.datetime, datetime.datetime, list[ComparedHour]]]:
        """(start, end, hours) of the charging that runs on without a break, as in the charging overview. A window holds one
        day and one price source, so its mark is true for all of it."""
        windows: list[tuple[datetime.datetime, datetime.datetime, list[ComparedHour]]] = []
        for hour in hours:
            end = self.charge_plan_end(hour.timestamp, hour.kwh)
            if windows:
                start, last_end, held = windows[-1]
                if hour.timestamp == last_end and hour.source == held[0].source and hour.timestamp.date() == start.date():
                    windows[-1] = (start, end, [*held, hour])
                    continue
            windows.append((self.charge_plan_start(hour.timestamp), end, [hour]))
        return windows

    def _comparison_lines(self, comparison: MethodComparison) -> list[str]:
        t = self.t
        base = "ui.cheap_grid_charge_hours.departure_plan"
        if comparison.nothing_planned:
            summary = t(f"{base}.comparison_no_rules", method=t(f"{base}.method.{comparison.method}"))
            return ["<details>", f"<summary>{summary}</summary>\n", "</details>\n"]
        live_cost = self.total_cost_text(comparison.live_cost, comparison.live_kwh, comparison.live_unpriced_kwh)
        other_cost = self.total_cost_text(comparison.cost, comparison.kwh, comparison.unpriced_kwh)
        # the two costs can be compared only when the same kWh have no price in both
        comparable = "–" not in (live_cost, other_cost) and round(abs(comparison.unpriced_kwh - comparison.live_unpriced_kwh), 1) == 0.0
        fmt = {
            "method": t(f"{base}.method.{comparison.method}"),
            "kwh": f"{comparison.live_kwh:.1f}",
            "cost": live_cost,
            "per_kwh": self._per_kwh_text(comparison.live_cost, comparison.live_kwh - comparison.live_unpriced_kwh),
            "other_kwh": f"{comparison.kwh:.1f}",
            "other_cost": other_cost,
            "other_per_kwh": self._per_kwh_text(comparison.cost, comparison.kwh - comparison.unpriced_kwh),
            "difference_kwh": f"{comparison.kwh - comparison.live_kwh:+.1f}",
            "difference_cost": f"{comparison.cost - comparison.live_cost:+.2f}" if comparable else "–",
        }
        notes = [t(f"{base}.comparison_note", until=comparison.until.strftime("%d/%m"))]
        marks = []
        if comparison.forecast_hours:
            marks.append(f"{MARK_FORECAST} {t(f'{base}.comparison_forecast_hours', hours=comparison.forecast_hours)}")
        if comparison.database_hours:
            marks.append(f"{MARK_DATABASE} {t(f'{base}.comparison_database_hours', hours=comparison.database_hours)}")
        if comparison.unknown_hours:
            marks.append(f"{MARK_UNKNOWN} {t(f'{base}.comparison_unknown_hours', hours=comparison.unknown_hours)}")

        lines = ["<details>", f"<summary>{t(f'{base}.comparison_summary', **fmt)}</summary>\n"]
        lines.append(f"### {t(f'{base}.comparison_plan', method=fmt['method'])} ###")
        head = [
            f"|  | {t('ui.common.time')} | % | kWh | {t('ui.common.valuta_kwh')} | {t('ui.common.price')} |",
            "|---:|:---:|---:|---:|:---:|---:|",
        ]
        source_marks = {FORECAST: MARK_FORECAST, DATABASE: MARK_DATABASE, UNKNOWN: MARK_UNKNOWN}
        windows = self._comparison_windows(comparison.hours)
        lines += head
        for start, end, hours in windows:
            emojis = hours[0].emoji
            for hour in hours[1:]:
                emojis = join_unique_emojis(emojis, hour.emoji)
            until = end.strftime("%H:%M" if start.date() == end.date() else "%d/%m %H:%M")
            kwh = sum(hour.kwh for hour in hours)
            cost = None if any(hour.cost is None for hour in hours) else sum(hour.cost for hour in hours)
            unit = hours[0].price if len(hours) == 1 or kwh <= 0.0 else None if cost is None else cost / kwh
            lines.append(
                f"| {emoji_text_format(emojis, group_size=3)} | **{start.strftime('%d/%m %H:%M')}-{until}**{source_marks.get(hours[0].source, '')} | "
                f"**{int(round(sum(hour.percentage for hour in hours), 0))}** | **{kwh:.2f}** | **{self.price_text(unit)}** | **{self.price_text(cost)}** |"
            )
        total = (
            f"{t('ui.common.total')} {comparison.kwh:.1f}kWh {other_cost}{t('ui.common.valuta')} "
            f"{self._per_kwh_text(comparison.cost, comparison.kwh - comparison.unpriced_kwh)}{t('ui.common.valuta_kwh')}"
        )
        if len(windows) < len(comparison.hours):  # the hours of the joined rows, folded under the total
            lines.append(f"\n<details><summary><b>{total}</b></summary>\n")
            lines += head
            for hour in comparison.hours:
                lines.append(
                    f"| {hour.emoji} | **{hour.timestamp.strftime('%d/%m %H:%M')}**{source_marks.get(hour.source, '')} | "
                    f"**{int(round(hour.percentage, 0))}** | **{hour.kwh:.2f}** | **{self.price_text(hour.price)}** | **{self.price_text(hour.cost)}** |"
                )
            lines.append("</details>\n")
        else:
            lines.append(f"\n**{total}**")
        for method, unpriced in ((comparison.method, comparison.unpriced_kwh), (self.charging_method(), comparison.live_unpriced_kwh)):
            if unpriced > 0.0:
                lines.append(f"\n{t(f'{base}.method.{method}')}: {t('ui.common.kwh_without_price', kwh=unpriced)}")
        lines.append(f"\n{' '.join(notes)}")
        if marks:
            lines.append(f"\n{' · '.join(marks)}")
        lines.append("</details>\n")
        return lines
