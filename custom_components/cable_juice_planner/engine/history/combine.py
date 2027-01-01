"""Combining sessions into the charging history and its totals."""
from __future__ import annotations

import datetime
import logging
import math

from ...const import price_decimals
from ...utils.formatting import (
    emoji_parse,
    emoji_sorting,
    emoji_text_format,
    emoji_update_local_energy,
    join_unique_emojis,
)
from ...utils.history_csv import end_time
from ...utils.helpers import (
    add_months,
    days_between,
    get_closest_key,
    hours_between,
    minutes_between,
    month_first_day,
)
from .company_car import CHARGES_KEY
from .imported import is_public_only

_LOGGER = logging.getLogger(__name__)


class HistoryCombine:
    """Combining sessions into the charging history and its totals."""

    def charging_history_combine_and_set(self, get_ending_byte_size=False) -> None:  # noqa: C901
        t = self.t
        history: list[str] = []
        combined_db: dict = {}
        current_history_bytes_size = 0
        own = self.charging_history_db
        imported_store = self.imported_history()  # (imported.py) in the table and its sums only: never in combined_db, which is stored
        db = {**self.imported_table_entries(), **own}
        now = self.now()

        def history_loop_append(lines):
            nonlocal current_history_bytes_size
            if isinstance(lines, list):
                history.extend(lines)
                current_history_bytes_size += len("\n".join(lines).encode("utf-8"))
            else:
                history.append(lines)
                current_history_bytes_size += len(lines.encode("utf-8"))

        if db:
            total = {
                "cost": {"total": 0.0},
                "public_cost": {"total": 0.0},
                "kwh": {"total": 0.0},
                "kwh_unpriced": {"total": 0.0},
                "percentage": {"total": 0.0},
                "kWh_from_local_energy": {"total": 0.0},
                "kWh_from_public": {"total": 0.0},
                "kWh_from_grid": {"total": 0.0},
                "charging_kwh_day": {"total": 0.0},
                "charging_kwh_night": {"total": 0.0},
                "km": {"total": 0.0},
                "odometer": {},
            }
            imported_months: dict = {}  # month -> imported charges (when, kWh, cost, kWh without a price), for the distance of the months
            odometer_from: dict = {}  # month -> its first charge with an odometer, and whether that is an imported one
            public_unpriced = 0.0
            details = False
            length = 10
            sub_length = 50
            sub_details_count = 0
            max_history_bytes_size = 16384 - (0 if self.charging_history_ending_byte_size is None else self.charging_history_ending_byte_size)
            history_to_big_anounced = False
            current_history_counter = 0
            skip_counter = 0
            solar_in_months = False
            sorted_db = sorted(db.items(), key=lambda item: item[0], reverse=True)
            sorted_own = [item for item in sorted_db if item[0] in own]
            sorted_own_length = len(sorted_own)
            own_index = -1
            header = f"| {t('ui.common.time')} |  | % | kWh | {t('ui.common.price')} |"
            align = "|:---:|:---|:---:|:---:|:---:|"
            add_header = False

            history_loop_append("<center>\n")
            history_loop_append(header)
            history_loop_append(align)

            for i, (when, data) in enumerate(sorted_db):
                imported = when not in own  # shown as it was imported: it is never merged, and changes nothing in how the others are
                own_index += not imported
                if skip_counter == 0 or imported:
                    if not history_to_big_anounced:
                        if current_history_bytes_size >= max_history_bytes_size:
                            history_to_big_anounced = True
                            history_loop_append(f"##### {t('ui.charging_history_combine_and_set.too_big_warning')}\n")
                        elif current_history_counter == length and not details:
                            details = True
                            history_loop_append(["<details>", f"<summary><b>{t('ui.charging_history_combine_and_set.more_history')}</b></summary>\n"])
                            add_header = True
                        elif (
                            current_history_bytes_size < max_history_bytes_size - 1
                            and current_history_counter > length
                            and current_history_counter >= sub_length
                            and current_history_counter % sub_length == 0
                            and (len(db) - i) >= sub_length
                        ):
                            history_loop_append(["\n", "<details>", f"<summary><b>{t('ui.charging_history_combine_and_set.more_history')}</b></summary>\n"])
                            sub_details_count += 1
                            add_header = True

                    started = when
                    charging_session = data["charging_session"] if "charging_session" in data else None
                    ended = data["ended"]
                    emoji = data["emoji"]
                    percentage = data.get("percentage", 0.0)
                    kWh = data.get("kWh", 0.0)  # noqa: N806
                    unpriced = data.get("kWh_unpriced", 0.0)  # noqa: N806
                    carries_unpriced = "kWh_unpriced" in data  # the merged entry gets the key only when a part has it (old entries keep their shape)
                    kWh_from_public = data.get("kWh_from_public", 0.0)  # noqa: N806
                    kWh_from_grid = data.get("kWh_from_grid", 0.0)  # noqa: N806
                    kWh_from_local_energy = data.get("kWh_from_local_energy", 0.0)  # noqa: N806
                    solar_kwh_of_local_energy = data.get("solar_kwh_of_local_energy", 0.0)
                    powerwall_kwh_of_local_energy = data.get("powerwall_kwh_of_local_energy", 0.0)
                    cost = data.get("cost", 0.0)
                    public_cost = data.get("public_cost", 0.0)
                    unit = data["unit"]
                    start_charger_meter = None
                    end_charger_meter = None
                    odometer = None
                    charging_type: list = []
                    guest = bool(data.get("guest"))  # a guest's car (charger_unit.py): never merged with the car's own charging

                    if "start_charger_meter" in data and "end_charger_meter" in data:
                        start_charger_meter = data["start_charger_meter"]
                        end_charger_meter = data["end_charger_meter"]
                    if "odometer" in data:
                        odometer = data["odometer"]
                    if "charging_type" in data:
                        if isinstance(data["charging_type"], str):
                            data["charging_type"] = [data["charging_type"]]
                        charging_type.extend(data["charging_type"])

                    from_to = "-"
                    parts = [(when, data)]
                    if own_index > 5 and ended != ">" and not imported:
                        charging_session = None
                        for x in range(own_index + 1, sorted_own_length + 1):
                            if x + 1 > sorted_own_length:
                                break
                            next_when, next_data = sorted_own[x]
                            if bool(next_data.get("guest")) != guest:
                                break
                            if days_between(when, now) > 7:
                                if days_between(when, next_when) != 0:
                                    break
                                emoji = join_unique_emojis(emoji, next_data["emoji"])
                            elif not (days_between(when, next_when) == 0 and hours_between(when, next_when) <= 1 and emoji == next_data["emoji"]):
                                break
                            started = next_when
                            parts.append((next_when, next_data))
                            percentage += next_data["percentage"]
                            kWh += next_data["kWh"]  # noqa: N806
                            unpriced += next_data.get("kWh_unpriced", 0.0)  # noqa: N806
                            carries_unpriced = carries_unpriced or "kWh_unpriced" in next_data
                            kWh_from_public += next_data.get("kWh_from_public", 0.0)  # noqa: N806
                            kWh_from_grid += next_data.get("kWh_from_grid", 0.0)  # noqa: N806
                            kWh_from_local_energy += next_data.get("kWh_from_local_energy", 0.0)  # noqa: N806
                            solar_kwh_of_local_energy += next_data.get("solar_kwh_of_local_energy", 0.0)
                            powerwall_kwh_of_local_energy += next_data.get("powerwall_kwh_of_local_energy", 0.0)
                            cost += next_data["cost"]
                            public_cost += next_data.get("public_cost", 0.0)
                            if kWh - unpriced > 1e-9:
                                unit = cost / (kWh - unpriced)  # the kWh without a price are not in the price
                            if "start_charger_meter" in next_data:
                                start_charger_meter = next_data["start_charger_meter"]
                            if "odometer" in next_data and odometer:
                                odometer = min(odometer, next_data["odometer"])
                            if "charging_type" in next_data and next_data["charging_type"] not in charging_type:
                                if isinstance(next_data["charging_type"], str):
                                    next_data["charging_type"] = [next_data["charging_type"]]
                                charging_type.extend(next_data["charging_type"])
                                charging_type = list(set(charging_type))
                            skip_counter += 1

                    emoji = emoji_sorting(emoji_update_local_energy(emojis=emoji, kwh_from_local_energy=kWh_from_local_energy, solar_kwh_of_local_energy=solar_kwh_of_local_energy, powerwall_kwh_of_local_energy=powerwall_kwh_of_local_energy))
                    combined_db[started] = {
                        "cost": round(cost, 3),
                        "public_cost": round(public_cost, 3),
                        "emoji": emoji,
                        "ended": ended,
                        "kWh": round(kWh, 3),
                        **({"kWh_unpriced": round(unpriced, 3)} if carries_unpriced else {}),
                        "kWh_from_public": round(kWh_from_public, 3),
                        "kWh_from_grid": round(kWh_from_grid, 3),
                        "kWh_from_local_energy": round(kWh_from_local_energy, 3),
                        "solar_kwh_of_local_energy": round(solar_kwh_of_local_energy, 3),
                        "powerwall_kwh_of_local_energy": round(powerwall_kwh_of_local_energy, 3),
                        "percentage": round(percentage, 1),
                        "unit": round(unit, 3),
                    }
                    if start_charger_meter is not None and end_charger_meter is not None:
                        combined_db[started]["start_charger_meter"] = start_charger_meter
                        combined_db[started]["end_charger_meter"] = end_charger_meter
                    if odometer is not None:
                        combined_db[started]["odometer"] = odometer
                    if charging_type:
                        combined_db[started]["charging_type"] = charging_type
                    if guest:
                        combined_db[started]["guest"] = True
                    if charging_session:
                        combined_db[started]["charging_session"] = charging_session
                    if started == when:
                        # kept until it is merged by day: booked after the fact at the price of its own intervals (unbooked.py),
                        # and what the monthly summary counted of the session (deviations.py)
                        for marker in ("booked_late", "deviation", "left_charger", "guest_from"):  # left_charger: see charger_meter.py, guest_from: guest_move.py
                            if data.get(marker):
                                combined_db[started][marker] = data[marker]
                    # the first reading of the home meter in it (imported.py): of a charge added by hand (session.py), else when the charge was
                    readings = [part.get("meter_read") or at for at, part in parts if part.get("meter_read") or part.get("end_charger_meter") is not None]
                    if readings and (any(part.get("meter_read") for _at, part in parts) or (end_charger_meter is None and is_public_only(combined_db[started]))):
                        combined_db[started]["meter_read"] = min(readings)  # (else the meter values and the time of the entry tell it)
                    end, shown_end = end_time(when, data), end_time(started, {"ended": ended})
                    if end is not None and shown_end is not None and end.date() > shown_end.date():
                        combined_db[started]["ended_next_day"] = True  # the last charge of a merged day went on past midnight (the export, imported.py)
                    if not imported and (charges := self.charges_of_merged(parts)):
                        combined_db[started][CHARGES_KEY] = charges  # (company_car.py) only with a rate: the charges the merged ones were
                    if imported:
                        del combined_db[started]  # shown below, and never in what is stored: it has its own store

                    if current_history_bytes_size < max_history_bytes_size:
                        if add_header:
                            add_header = False
                            history_loop_append([header, align])
                        ended_hour = int(ended.split(":")[0]) if ended != ">" and len(ended) > 0 else now.hour
                        end_unknown = imported and not ended
                        if end_unknown:
                            from_to = ""
                        elif started.hour != ended_hour:
                            from_to = "»"
                        started_text = f"**{started.strftime('%d/%m %H:%M')}**" if started else ""
                        ended_text = f"**{ended}**" if ended else "" if end_unknown else ">"
                        emoji_text = f"**{emoji_text_format(emoji)}**" if emoji else ""
                        if imported and imported_store[when].get("percentage") is None:
                            percentage_text = "**–**"
                        elif isinstance(percentage, (float, int)):
                            shown = get_closest_key(percentage, {1 / 4: "¼", 1 / 2: "½", 3 / 4: "¾"}) if 0.0 < percentage < 1.0 else int(percentage)
                            percentage_text = f"**{shown}**"
                        else:
                            percentage_text = "**0**"
                        kwh_text = f"**{kWh:.1f}**" if isinstance(kWh, (float, int)) else "**0.0**"
                        fully_unpriced = unpriced > 0.0 and kWh - unpriced <= 1e-9
                        cost_text = "**–**" if fully_unpriced else f"**{cost:.2f}**" if isinstance(cost, (float, int)) else ""
                        unit_text = "**–**" if fully_unpriced else f"**{unit:.2f}**" if isinstance(unit, (float, int)) else ""
                        history_loop_append(f"| {started_text}{from_to}{ended_text} | {emoji_text} | {percentage_text} | {kwh_text} | {cost_text} ({unit_text}) |")
                        current_history_counter += 1
                else:
                    skip_counter = max(skip_counter - 1, 0)

                if current_history_counter > length and (len(db) - i) == 1:
                    history_loop_append(["</details>", "\n"] * (sub_details_count + 1))

                month = month_first_day(when)
                if month not in total["cost"]:
                    for key in ("cost", "public_cost", "kwh", "kwh_unpriced", "percentage", "kWh_from_public", "kWh_from_local_energy", "charging_kwh_day", "charging_kwh_night", "km"):
                        total[key][month] = 0.0
                if data.get("guest"):
                    continue  # a guest's charging is in the list, not in the car's monthly sums (cost, kWh, km per kWh)
                total["cost"][month] += data.get("cost", 0.0)
                total["kwh"][month] += data.get("kWh", 0.0)
                total["kwh_unpriced"][month] += data.get("kWh_unpriced", 0.0)
                total["percentage"][month] += data.get("percentage", 0.0)
                day_or_night = "charging_kwh_day" if self.is_day(when) else "charging_kwh_night"
                total[day_or_night][month] += data.get("kWh", 0.0)
                total[day_or_night]["total"] += data.get("kWh", 0.0)
                if "kWh_from_local_energy" in data and data["kWh_from_local_energy"] > 0.0:
                    total["kWh_from_local_energy"][month] += data.get("kWh_from_local_energy", 0.0)
                    total["kWh_from_local_energy"]["total"] += data.get("kWh_from_local_energy", 0.0)
                    solar_in_months = True
                if "kWh_from_public" in data and data["kWh_from_public"] > 0.0:
                    total["kWh_from_public"][month] += data.get("kWh_from_public", 0.0)
                    total["kWh_from_public"]["total"] += data.get("kWh_from_public", 0.0)
                    total["public_cost"][month] += data.get("public_cost", 0.0)
                    total["public_cost"]["total"] += data.get("public_cost", 0.0)
                    if imported and imported_store[when].get("public_cost") is None:
                        public_unpriced += data["kWh_from_public"]
                total["cost"]["total"] += data.get("cost", 0.0)
                total["kwh"]["total"] += data.get("kWh", 0.0)
                total["kwh_unpriced"]["total"] += data.get("kWh_unpriced", 0.0)
                total["percentage"]["total"] += data.get("percentage", 0.0)
                if imported:
                    imported_months.setdefault(month, []).append((when, data.get("kWh", 0.0), data.get("cost", 0.0), data.get("kWh_unpriced", 0.0)))
                if "odometer" in data:
                    odometer_from[month] = (when, imported)  # (the newest charge comes first: the last one written is the first of the month)
                    if month not in total["odometer"]:
                        total["odometer"][month] = data["odometer"]
                    else:
                        total["odometer"][month] = min(total["odometer"][month], data["odometer"])

            if details:
                history.extend(["</details>", "\n"])

            odometer_entity = self.config["ev_car"]["entity_ids"]["odometer_entity_id"]
            for month in total["odometer"]:
                if add_months(month, 1) in total["odometer"]:
                    total["km"][month] = round(total["odometer"][add_months(month, 1)] - total["odometer"][month], 1)
                elif odometer_from[month][1] and month != month_first_day(now):
                    continue  # an imported month without an odometer in the month after it: the distance now is not the month's
                else:
                    total["km"][month] = round(self.get_state(odometer_entity, float_type=True, error_state=total["odometer"][month]) - total["odometer"][month], 1)
                total["km"]["total"] += total["km"][month]

            # imported charges whose distance is not known: their kWh and cost are not divided by the distance of the others
            without_km = {month: {"kwh": 0.0, "cost": 0.0, "kwh_unpriced": 0.0} for month in total["cost"]}
            for month, charges in imported_months.items():
                first = odometer_from[month][0] if total["km"][month] > 0.0 else None
                for when, *amounts in charges:
                    if first is None or when < first:
                        for name, value in zip(("kwh", "cost", "kwh_unpriced"), amounts):
                            without_km[month][name] += value
                            without_km["total"][name] += value
            total["without_km"] = without_km
            total["public_unpriced"] = public_unpriced

            if odometer_entity:
                for month in total["km"]:
                    if month == "total":
                        continue
                    km_kwh = 0.0
                    wh_km = 0.0
                    driven_kwh = total["kwh"][month] - without_km[month]["kwh"]
                    if total["km"][month] > 0.0 and driven_kwh > 0.0:
                        km_kwh = round(total["km"][month] / driven_kwh, 2)
                        wh_km = round(1000 / km_kwh, 2) if km_kwh > 0.0 else 0.0
                    efficiency_label = f"{km_kwh:.1f}<br>({wh_km:.1f})" if km_kwh > 0.0 else ""
                    total["km"][month] = [total["km"][month], f"{int(round(total['km'][month], 0))}", efficiency_label]
            else:
                for month in total["km"]:
                    if month != "total":
                        total["km"][month] = [total["km"][month], "", ""]

            if total["kwh"]["total"] > 0.0:
                self._history_totals(history, total, solar_in_months)
            history.append("</center>")

        total_history_bytes_size = len("\n".join(history).encode("utf-8"))
        self.charging_history_ending_byte_size = total_history_bytes_size - current_history_bytes_size + 1000

        if not get_ending_byte_size:
            self.set_attr("charging_history", "history", "\n".join(history) if history else f"**{self.t('ui.charging_history_combine_and_set.no_history')}**")
            self.charging_history_db = combined_db
            self.save_charging_history()
            self.run_step("the company car's months after a change of the history", self.publish_company_car)

    def _history_totals(self, history: list, total: dict, solar_in_months: bool) -> None:
        """The monthly totals table and the day/night allocation below the history."""
        t = self.t
        valuta = t("ui.common.valuta")
        solar_string = ""
        if total["kWh_from_local_energy"]["total"] > 0.0:
            total_local_energy_percentage = round(total["kWh_from_local_energy"]["total"] / total["kwh"]["total"] * 100.0, 1)
            solar_string = f" ({emoji_parse({'solar': True})}{total['kWh_from_local_energy']['total']:.1f}/{total_local_energy_percentage}%)"

        priced_total_kwh = total["kwh"]["total"] - total["kwh_unpriced"]["total"]  # kWh with a known price: the cost is theirs
        header_unit = f"{round(total['cost']['total'] / priced_total_kwh, 2):.2f}" if priced_total_kwh > 1e-9 else "–"

        def amount(key) -> str:
            """The cost of a month or the total: a dash when it has kWh and none of them has a known price."""
            unpriced = total["kwh_unpriced"][key]
            return "–" if unpriced > 0.0 and total["kwh"][key] - unpriced <= 1e-9 else f"{round(total['cost'][key], 2):.2f}"

        history.append("---")
        history.append("<details>")
        history.append(
            f"\n<summary><b>{t('ui.common.total')} {round(total['kwh']['total'], 1)}kWh {solar_string} {amount('total')}{valuta if amount('total') != '–' else ''} ({header_unit})</b></summary>\n"
        )
        solar_header = f"<br>({emoji_parse({'solar': True})})" if solar_in_months else ""
        km_header = t("ui.common.distance_type").capitalize() if total["km"]["total"] > 0.0 else ""
        km_kwh_header = f"{t('ui.common.distance_kwh')}<br>({t('ui.common.wh_distance')})" if total["km"]["total"] > 0.0 else ""
        history.extend([
            f"| {t('ui.charging_history_combine_and_set.month')} | {km_header} | {km_kwh_header} | kWh{solar_header} | {t('ui.common.price')}<br>{t('ui.common.valuta_kwh')}<br>({t('ui.common.valuta_distance')}) |",
            "|:---:|:---:|:---:|:---:|:---:|",
        ])

        datetime_keys = [key for key in total["cost"] if isinstance(key, datetime.datetime)]
        for month in sorted(datetime_keys):
            local_energy = ""
            solar_percentage = ""
            if total["kWh_from_local_energy"][month] > 0.0 and total["kwh"][month] > 0.0:
                percentage = round(total["kWh_from_local_energy"][month] / total["kwh"][month] * 100.0, 1)
                local_energy = f"<br>({round(total['kWh_from_local_energy'][month], 1)})"
                solar_percentage = f"<br>({round(percentage, 1)}%)"
            priced_kwh = total["kwh"][month] - total["kwh_unpriced"][month]
            unit_price = round(total["cost"][month] / priced_kwh, 2) if priced_kwh > 1e-9 else None
            unit_label = "–" if unit_price is None else f"{unit_price:.2f}"
            # the price per km leaves out a month with kWh that have no price (as economy.py does)
            without_km = total["without_km"][month]
            if total["km"][month][0] > 0.0 and total["kwh_unpriced"][month] - without_km["kwh_unpriced"] <= 1e-9:
                unit_string = f"<br>{unit_label}<br>({round((total['cost'][month] - without_km['cost']) / total['km'][month][0], 2):.2f})"
            else:
                unit_string = f"<br>{unit_label}"
            month_name = t(f"ui.calendar.month_names.{month.strftime('%b').lower()}")
            history.append(
                f"| {month_name}<br>{month.strftime('%Y')} | {total['km'][month][1]} | {total['km'][month][2]}"
                f" | {round(total['kwh'][month], 1)}{local_energy}{solar_percentage} | {amount(month)}{unit_string} |"
            )

        total_local_energy = ""
        if total["kWh_from_local_energy"]["total"] > 0.0 and total["kwh"]["total"] > 0.0:
            percentage = round(total["kWh_from_local_energy"]["total"] / total["kwh"]["total"] * 100.0, 1)
            total_local_energy = f"<br>**({round(total['kWh_from_local_energy']['total'], 1)})**<br>**({round(percentage, 1)}%)**"
        km_kwh = 0.0
        wh_km = 0.0
        without_km = total["without_km"]["total"]
        if total["km"]["total"] > 0.0 and total["kwh"]["total"] - without_km["kwh"] > 0.0:
            km_kwh = round(total["km"]["total"] / (total["kwh"]["total"] - without_km["kwh"]), 2)
            wh_km = round(1000 / km_kwh, 2)
        efficiency_label = f"**{km_kwh:.1f}<br>({wh_km:.1f})**" if km_kwh > 0.0 else ""
        total_km = f"**{round(total['km']['total'], 1)}**" if total["km"]["total"] > 0.0 else ""
        unit_price = round(total["cost"]["total"] / priced_total_kwh, 2) if priced_total_kwh > 1e-9 else None
        unit_label = "–" if unit_price is None else f"{unit_price:.2f}"
        if total["km"]["total"] > 0.0 and total["kwh_unpriced"]["total"] - without_km["kwh_unpriced"] <= 1e-9:  # no price per km with kWh that have no price
            unit_string = f"{unit_label}<br>({round((total['cost']['total'] - without_km['cost']) / total['km']['total'], 2):.2f})"
        else:
            unit_string = unit_label
        history.append(
            f"| **{t('ui.common.total')}** | {total_km} | {efficiency_label} | **{round(total['kwh']['total'], 1)}**{total_local_energy} | **{amount('total')}<br>{unit_string}** |"
        )
        if total["kwh_unpriced"]["total"] > 0.0:
            history.append(f"\n{t('ui.common.kwh_without_price', kwh=round(total['kwh_unpriced']['total'], 1))}")
        history.append("---")
        history.append(f"\n**{t('ui.charging_history_combine_and_set.charging_allocation')}**")
        history.append(f"| {t('ui.charging_history_combine_and_set.month')} | {t('ui.charging_history_combine_and_set.day_kwh')} | {t('ui.charging_history_combine_and_set.night_kwh')} |")
        history.append("|:---|:---:|:---:|")
        for month in sorted(key for key in total["charging_kwh_day"] if isinstance(key, datetime.datetime)):
            procent_day = round(total["charging_kwh_day"][month] / total["kwh"][month] * 100.0, 1) if total["kwh"][month] > 0.0 else 0.0
            procent_night = round(total["charging_kwh_night"][month] / total["kwh"][month] * 100.0, 1) if total["kwh"][month] > 0.0 else 0.0
            month_name = t(f"ui.calendar.month_names.{month.strftime('%b').lower()}")
            history.append(
                f"| {month_name} {month.strftime('%Y')} | {round(total['charging_kwh_day'][month], 1)} ({procent_day}%) | {round(total['charging_kwh_night'][month], 1)} ({procent_night}%) |"
            )
        procent_day = round(total["charging_kwh_day"]["total"] / total["kwh"]["total"] * 100.0, 1) if total["kwh"]["total"] > 0.0 else 0.0
        procent_night = round(total["charging_kwh_night"]["total"] / total["kwh"]["total"] * 100.0, 1) if total["kwh"]["total"] > 0.0 else 0.0
        history.append(
            f"| **{t('ui.common.total')}** | **{round(total['charging_kwh_day']['total'], 1)} ({procent_day}%)** | **{round(total['charging_kwh_night']['total'], 1)} ({procent_night}%)** |"
        )
        if total["kWh_from_public"]["total"] > 0.0 and total["kwh"]["total"] > 0.0:
            public_known = total["kWh_from_public"]["total"] - total["public_unpriced"] > 1e-9
            total_public_cost = f"{round(total['public_cost']['total'], 2)}{valuta}" if public_known else "–"
            percentage = round(total["kWh_from_public"]["total"] / total["kwh"]["total"] * 100.0, 1)
            total_public_charging = f"{total_public_cost} {round(total['kWh_from_public']['total'], 1)}kWh ({round(percentage, 1)}%)"
            history.append("---")
            history.append(f"\n**{emoji_parse({'public_charging': True})} {t('ui.charging_history_combine_and_set.public_charging_total')} {total_public_charging}**")
        history.append("\n</details>\n")

    def charging_power_to_emulated_battery_level(self) -> None:
        """Without a car integration the virtual battery level follows the charger meter.

        Counted from an anchor (meter kWh, level, base) that is kept across CJP's hourly sessions and restarts (runtime
        state): only whole percents are added, and the anchor moves by their kWh, so a slow charge (under 1 % per cron)
        still adds up instead of being rounded away. A level that is not the one counted (entered by the user, or set when
        the car was done), a meter that went back (a meter per session) or an unplug (virtual_charge_unplugged) starts
        again from the meter now: never from an older meter, whose kWh may be another car's or already counted (a less
        favourable level, at most one cron of charging). base is the level the count started from: 0 % is the level of an
        unplugged car, no level entered (the departure notices need a real level). An unknown meter changes nothing."""
        if self.is_ev_configured() or not self.current_charging_session.get("start") or self.charger_meter_pending() or self.charger_guest():
            return  # a changed kWh meter not read yet: nothing is counted from the old one (nor from a guest's car)
        now = self.now()
        past = now - datetime.timedelta(minutes=self.config["cron_interval"])
        charger = self.config["charger"]["entity_ids"]
        watt = self.history.get_average_value(charger["charger_power_entity_id"], past, now, convert_to="W", error_state=0.0)
        if watt == 0.0:
            return
        meter = self.charger_meter_kwh()
        if meter is None:
            return
        level = float(self.battery_level())
        anchor = self.virtual_charge_anchor
        entered = not isinstance(anchor, dict) or abs(level - anchor["level"]) > 0.5
        if entered or anchor["meter"] is None or meter < anchor["meter"]:
            # a new meter (unplugged, a meter per session) does not make the counted level an entered one
            anchor = {"meter": meter, "level": level, "base": level if entered else anchor["base"]}
        added = math.floor(self.kwh_to_percentage(meter - anchor["meter"], include_charging_loss=True))
        if added >= 1:
            ceiling = max(level, self.get_completed_battery_level() - 1.0)
            new_level = min(level + added, ceiling)
            # at the ceiling the rest is not kept for later
            used = self.percentage_to_kwh(added, include_charging_loss=True) if new_level == level + added else meter - anchor["meter"]
            anchor = {"meter": anchor["meter"] + used, "level": new_level, "base": anchor["base"]}
            _LOGGER.debug("Adding %s%% to virtual battery level: %s%% -> %s%%", added, level, new_level)
            self.set_setting("battery_level", new_level)
        if anchor != self.virtual_charge_anchor:
            self.virtual_charge_anchor = anchor
            self.mark_dirty("runtime")

    def virtual_charge_unplugged(self) -> None:
        """Unplugged: the next charge counts from the meter then. The level and its base are kept: plugged in again before
        the cron set the level to 0 %, a level counted up from 0 % is still no entered one."""
        anchor = self.virtual_charge_anchor
        if isinstance(anchor, dict) and anchor["meter"] is not None:
            self.virtual_charge_anchor = {**anchor, "meter": None}
            self.mark_dirty("runtime")

    def virtual_charge_level_cleared(self) -> None:
        """The cron set an unplugged car's level to 0 %: the count is at 0 % from 0 % (no level entered), so any level
        entered after it is one (also the one counted before the unplug), and a charge without one is counted from 0 %."""
        anchor = self.virtual_charge_anchor
        cleared = {"meter": None, "level": 0.0, "base": 0.0}
        if isinstance(anchor, dict) and anchor != cleared:
            self.virtual_charge_anchor = cleared
            self.mark_dirty("runtime")

    def charging_history(self, charging_data=None, charging_type="") -> dict | None:
        """Start, update or end the current charging session (the old queue worker)."""
        try:
            result = self._charging_history(charging_data=charging_data, charging_type=charging_type)
            self.charging_history_last_result = result
            return result
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Exception in charging_history_worker: %s %s", err, type(err))
            self.persistent_notification(f"Charging history queue failed: {err} {type(err)}", f"{self.title} Failed", f"{self.name}_charging_history_worker_failed")
            return None

    def session_amounts(self, session: dict) -> dict:
        """What the open session has charged until now, as it is booked when it ends (_charging_history) and shown while it goes on
        (this_charge.py). Raises ValueError when its energy is not known."""
        when = session.get("start", None)
        charger_meter = self.charger_meter_kwh(try_history=True)
        if when is None:
            raise ValueError("No current charging session start time, cannot update charging history")
        if self.charger_meter_pending():
            raise ValueError("The charger's kWh meter changed and its first reading is not there yet, cannot update charging history")
        if charger_meter is None:
            raise ValueError(f"Charger meter entity {self.config['charger']['entity_ids']['kwh_meter_entity_id']} is not available (or its unit is no energy), cannot update charging history")
        kwh = round(charger_meter - session["start_charger_meter"], 1)
        added_percentage = round(self.kwh_to_percentage(kwh, include_charging_loss=True), 1)
        minutes = minutes_between(session["start"], self.now(), error_value=self.now().minute)
        kwh_from_local_energy = solar_kwh_of_local_energy = powerwall_kwh_of_local_energy = 0.0
        price = None
        kwh_unpriced = 0.0  # kWh of this charge that no price was found for (none booked as a price of 0)
        try:
            kwh_from_local_energy, solar_kwh_of_local_energy, powerwall_kwh_of_local_energy = self.calc_local_energy_kwh(minutes, kwh, solar_period_current_hour=False)
            price = self.calc_kwh_price(minutes, solar_period_current_hour=True)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error calculating local energy kWh or price: %s %s", err, type(err))
            self.persistent_notification(
                f"Charging history failed to calculate local energy kWh or price: {err} {type(err)}",
                f"{self.title} failed",
                f"{self.name}__charging_history_calc_local_energy_kwh_or_price_failed",
            )
        if price is None:
            # as for charging no session booked (unbooked.py): the highest buy price of the window. Without any price at
            # all the cost stays 0 and the kWh are marked unpriced (kWh_unpriced): a price of 0 is never read from it
            highest = self._highest_buy_price(when, self.now())
            if highest is None:
                kwh_unpriced = round(kwh, 3) if kwh > 0.0 else 0.0
            price = 0.0 if highest is None else highest
        price = round(price, 3)
        cost = round(kwh * price, price_decimals(self.config))
        return {
            "kwh": kwh, "percentage": added_percentage, "charger_meter": charger_meter, "local": kwh_from_local_energy, "solar": solar_kwh_of_local_energy,
            "powerwall": powerwall_kwh_of_local_energy, "price": price, "cost": cost, "kwh_unpriced": kwh_unpriced,
        }

    def _charging_history(self, charging_data=None, charging_type="") -> dict | None:  # noqa: C901
        db = self.charging_history_db
        session = self.current_charging_session
        charger = self.config["charger"]["entity_ids"]
        added_kwh = None
        start = None

        def get_current_statistic(charging_ended=False):
            session = self.current_charging_session
            when = session.get("start", None)
            amounts = self.session_amounts(session)
            kwh, added_percentage, charger_meter = amounts["kwh"], amounts["percentage"], amounts["charger_meter"]
            kwh_from_local_energy, solar_kwh_of_local_energy, powerwall_kwh_of_local_energy = amounts["local"], amounts["solar"], amounts["powerwall"]
            price, cost, kwh_unpriced = amounts["price"], amounts["cost"], amounts["kwh_unpriced"]
            entry = db[when]
            # a guest's car has its own battery: what this car's battery would have gained is not booked
            entry["percentage"] = 0.0 if entry.get("guest") else round(added_percentage, 1)
            entry["kWh"] = round(kwh, 3)
            entry["kWh_from_grid"] = round(max(kwh - kwh_from_local_energy, 0.0), 3)
            entry["kWh_from_local_energy"] = round(kwh_from_local_energy, 3)
            entry["solar_kwh_of_local_energy"] = solar_kwh_of_local_energy
            entry["powerwall_kwh_of_local_energy"] = powerwall_kwh_of_local_energy
            entry["cost"] = round(cost, 3)
            entry["unit"] = round(price, 3)
            # no price at all for this charge: its kWh are kept, unpriced (not a price of 0)
            if kwh_unpriced or "kWh_unpriced" in entry:  # written only where it says something: older entries keep their shape
                entry["kWh_unpriced"] = kwh_unpriced
            entry["start_charger_meter"] = session["start_charger_meter"]
            entry["end_charger_meter"] = charger_meter
            entry["charging_session"] = session
            if charging_ended:
                ended = self.now().strftime("%H:%M")
                _LOGGER.info(
                    "Charging session ended %s: %s%% %skWh %s (%s/kWh) %s %s",
                    ended, added_percentage, kwh, cost, price, session["charging_type"], session["emoji"],
                )
                entry["ended"] = ended
                if entry["charging_session"]["charging_type"] == "local_energy":
                    if entry["kWh_from_local_energy"] > 0.0:
                        solar_ratio = entry["kWh_from_local_energy"] / entry["kWh"]
                        if solar_ratio < 0.5:
                            entry["emoji"] = join_unique_emojis(entry["emoji"], emoji_parse({"grid_charging": True}))
            return [kwh, when]

        try:
            update_entity = False
            if len(db) == 0:
                self.load_charging_history(db)
                db = self.charging_history_db

            if session["charging_type"] is None and session["start"] is None:
                for i, when in enumerate(sorted(db.keys(), reverse=True)):
                    if i > 10:
                        break
                    if db[when]["ended"] == ">" or db[when]["kWh"] == 0.0:
                        _LOGGER.warning("Removing unfinished string: %s", db[when])
                        del db[when]
                        update_entity = True

            # a guest's car and the car's own are never one session, also when both charge "manual"
            guest_changed = bool(charging_data) and bool(charging_data.get("guest")) != bool(session.get("guest"))
            if session["start"] is not None and (charging_type != session["charging_type"] or guest_changed):
                added_kwh, when = get_current_statistic(True)
                self.charging_power_to_emulated_battery_level()
                if added_kwh <= 0.1 and f"{emoji_parse({'charging_error': True})}" not in session["emoji"]:
                    _LOGGER.warning("Removing unfinished string added_kwh:%s <= min_kwh:0.1: %s", added_kwh, db[when])
                    del db[when]
                elif when in db:
                    self.record_session_deviation(when, db[when])  # for the monthly summary (deviations.py)
                update_entity = True
                self.reset_current_charging_session()
                session = self.current_charging_session

            if session["start"] is None and charging_data and not self.charger_elsewhere():
                # what the meter shows after the newest entry is booked first, at its own time and price: the session starts
                # from the end meter of that entry, so it does not take the energy of another time into its own price
                self.book_unbooked_charging(force=True, at_session_start=True)
                db = self.charging_history_db  # an entry booked now has rebuilt the database: write to the new one
                start = self.now()
                start_charger_meter = self.charger_meter_kwh(try_history=True)
                if start_charger_meter is None:
                    self.reset_current_charging_session()
                    raise ValueError(f"Charger meter entity {charger['kwh_meter_entity_id']} is not available (or its unit is no energy), cannot start charging session")
                session["charging_type"] = charging_type
                session["guest"] = bool(charging_data.get("guest"))
                session["start"] = start
                session["start_charger_meter"] = start_charger_meter

                if db and len(db) > 1:
                    last_key = self.last_metered_key()
                    last_data = db[last_key]
                    if "end_charger_meter" in last_data and last_data["end_charger_meter"] is None:
                        _LOGGER.warning("Missing end charger meter from last session, using charger meter value at start of current session")
                    elif "end_charger_meter" in last_data and last_data["end_charger_meter"] is not None:
                        chain = self.charger_meter_chain(last_key, last_data)  # the new meter's reading after a change of the kWh meter
                        if chain is None:
                            _LOGGER.info("The charger's kWh meter changed and its first reading is not there yet: the session counts from it")
                        elif start_charger_meter < chain:
                            _LOGGER.warning("Start charger meter %s is less than end charger meter from last session %s", start_charger_meter, chain)
                        else:
                            session["start_charger_meter"] = chain
                            _LOGGER.info("Using end charger meter from last session %s", session["start_charger_meter"])
                    else:
                        _LOGGER.warning("Missing end charger meter from last session, cannot use it for start of current session")
                # what a charger test charged is not counted into this session either (unbooked.py)
                session["start_charger_meter"] = self.unbooked_session_start_meter(session["start_charger_meter"], start_charger_meter)

                session["emoji"] = f"{emoji_parse(charging_data)}"
                session["data"] = charging_data
                db[start] = {
                    "ended": ">",
                    "emoji": session["emoji"],
                    "percentage": round(charging_data.get("battery_level", 0.0), 1),
                    "kWh": round(charging_data.get("kWh", 0.0), 3),
                    "cost": round(charging_data.get("Cost") or 0.0, 3),  # (None: a chosen hour without a price, unpriced below)
                    "unit": 0.0 if charging_data.get("Price") is None else round(charging_data["Price"], 3),
                    **({"kWh_unpriced": round(charging_data.get("kWh", 0.0), 3)} if charging_data.get("Price") is None else {}),
                    "charging_session": session,
                    "start_charger_meter": start_charger_meter,
                    "end_charger_meter": start_charger_meter,
                    "charging_type": charging_type,
                    **({"guest": True} if charging_data.get("guest") else {}),
                }
                odometer_entity = self.config["ev_car"]["entity_ids"]["odometer_entity_id"]
                if odometer_entity:
                    odometer = self.get_state(odometer_entity, float_type=True, error_state=None)
                    if odometer:
                        db[start]["odometer"] = int(odometer)
                _LOGGER.info("Charging session started: %s %s", charging_type, session["emoji"])
                self.charging_power_to_emulated_battery_level()
                update_entity = True
            else:
                solar = f"{emoji_parse({'solar': True})}"
                updating = (
                    solar, f"{emoji_parse({'manual': True, 'solar': True})}", f"{emoji_parse({'manual': True})}",
                    f"{emoji_parse({'always': True, 'solar': True})}", f"{emoji_parse({'always': True})}",
                )
                for i, when in enumerate(sorted(db.keys(), reverse=True)):
                    if i > 3:
                        break
                    if db[when]["ended"] == ">" and db[when]["emoji"] in updating:
                        added_kwh, when = get_current_statistic()
                        self.charging_power_to_emulated_battery_level()
                        update_entity = True
                        _LOGGER.debug("Updating current charging session %s", when)
                        break

            if self.now().minute == 59 and self.charging_history_recalc_price():
                if self.charging_history_db:
                    # an entry the ledger has counted gets its price there too: only the difference to that count (an open
                    # session is counted when it ends; sessions that became one entry: merge_session_deviations)
                    last = max(self.charging_history_db)
                    if isinstance(self.charging_history_db[last].get("deviation"), dict):
                        self.record_session_deviation(last, self.charging_history_db[last])
                self.charging_power_to_emulated_battery_level()
                update_entity = True

            if update_entity:
                self.charging_history_combine_and_set()

            return {
                "added_kwh": added_kwh if added_kwh is not None else 0.0,
                "charging_type": charging_type,
                "charging_data": charging_data,
                "session_started": start if start is not None else False,
                "session_ended": charging_type != self.current_charging_session["charging_type"],
                "session_removed": added_kwh <= 0.1 if added_kwh is not None else False,
            }
        except Exception as err:  # noqa: BLE001
            message = f"Error in _charging_history CURRENT_CHARGING_SESSION: {self.current_charging_session} charging_data: {charging_data}, charging_type: {charging_type}, error: {err} {type(err)}"
            _LOGGER.error(message)
            self.persistent_notification(
                f"Charging history failed with\ncharging_data: {charging_data},\ncharging_type: {charging_type},\nerror: {err} {type(err)}",
                f"{self.title} error",
                f"{self.name}__charging_history_failed",
            )
            return None
