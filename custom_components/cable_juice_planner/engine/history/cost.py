"""The cost of the energy in the battery."""
from __future__ import annotations

import logging

_LOGGER = logging.getLogger(__name__)


class HistoryCost:
    """The cost of the energy in the battery."""

    def current_battery_level_expenses(self) -> dict:
        expenses = {
            "battery_level_expenses_kwh": 0.0,
            "battery_level_expenses_percentage": 0.0,
            "battery_level_expenses_solar_percentage": 0.0,
            "battery_level_expenses_cost": 0.0,
            "battery_level_expenses_unit": None,
            "battery_level_expenses_unpriced_kwh": 0.0,
        }
        self.battery_level_expenses = expenses
        try:
            current_battery_level = self.battery_level()
            db = self.charging_history_db
            unpriced_kwh = 0.0
            if db:
                for key in sorted(db, reverse=True):
                    if round(expenses["battery_level_expenses_percentage"]) >= round(current_battery_level):
                        break
                    entry = db[key]
                    if entry.get("guest"):
                        continue  # a guest's car has its own battery
                    if "cost" not in entry or "kWh" not in entry or "kWh_from_local_energy" not in entry or "percentage" not in entry:
                        continue
                    cost = entry["cost"]
                    kwh = entry["kWh"]
                    percentage = entry["percentage"]
                    solar_percentage = self.kwh_to_percentage(entry["kWh_from_local_energy"], include_charging_loss=True)
                    unpriced = float(entry.get("kWh_unpriced") or 0.0)  # kWh with no known price: their cost is not a price (0 is not one)
                    new_battery_level = percentage + expenses["battery_level_expenses_percentage"]
                    if new_battery_level > current_battery_level and percentage > 0.0:
                        diff = (percentage - (new_battery_level - current_battery_level)) / percentage
                        cost = cost * diff
                        kwh = kwh * diff
                        unpriced = unpriced * diff
                        percentage = percentage * diff
                        solar_percentage = solar_percentage * diff
                    expenses[key] = {
                        "cost": round(cost, 3),
                        "kWh": round(kwh, 3),
                        "percentage": round(percentage, 1),
                        "solar_percentage": round(solar_percentage, 1),
                        # the unit is per priced kWh only; None when every kWh of this entry is unpriced (unknown, not free)
                        "unit": (round(cost / (kwh - unpriced), 3) if round(kwh - unpriced, 3) > 0.0 else None) if kwh > 0.0 else 0.0,
                    }
                    unpriced_kwh = round(unpriced_kwh + unpriced, 3)  # rounded like the kWh total, so the priced kWh are not a rounding residue
                    expenses["battery_level_expenses_kwh"] = round(expenses["battery_level_expenses_kwh"] + kwh, 3)
                    expenses["battery_level_expenses_percentage"] = round(expenses["battery_level_expenses_percentage"] + percentage, 1)
                    expenses["battery_level_expenses_solar_percentage"] = round(expenses["battery_level_expenses_solar_percentage"] + solar_percentage, 1)
                    expenses["battery_level_expenses_cost"] = round(expenses["battery_level_expenses_cost"] + cost, 3)
                expenses["battery_level_expenses_unpriced_kwh"] = unpriced_kwh
                if expenses["battery_level_expenses_kwh"] > 0.0:
                    priced_kwh = round(expenses["battery_level_expenses_kwh"] - unpriced_kwh, 3)
                    # the unit is the cost per priced kWh; None when no kWh of the battery has a price (the caller must not read it as free).
                    # Under 0.01 priced kWh beside unpriced ones is what the rounding of the entries leaves, not a price
                    known = priced_kwh > (0.01 if unpriced_kwh > 0.0 else 0.0)
                    expenses["battery_level_expenses_unit"] = round(expenses["battery_level_expenses_cost"] / priced_kwh, 3) if known else None
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Error in battery level cost calculation: %s %s", err, type(err))
        return expenses
