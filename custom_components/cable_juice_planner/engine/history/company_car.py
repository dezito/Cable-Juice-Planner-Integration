"""The monthly report of a company car whose charging at home is reimbursed per kWh (docs/company-car.md).

Made from the charging history, only with a rate (the option ``company_car_rate``, 0 = off: nothing is calculated, stored or shown).

- The energy is ``kWh`` of an entry: what the charger's own meter counted, so with the charging loss, and not what reached the battery.
- A charge belongs to the month it started in, in local time, like the monthly sums of the history. CJP ends every session at the end
  of the clock hour (hour_end), so a charge that goes on over midnight is split there: each month gets its own kWh. hour_end runs at
  minute 59, and a session that begins again before the hour is over has all the energy of the next hour: it counts from that hour
  (booked_start()). Energy booked afterwards (unbooked.py) is one entry with one start, and is not split.
- Not in it: a guest's car, charging away from home, and a charge that is going on. Another car on a shared charger has its own history.
- kWh without a known price are in the energy and the reimbursement, never in the cost, and the difference leaves them out: they are
  not free.
- A rate is kept per month (``RATES_KEY`` in the analysis database). The current month follows the option; a month that is over keeps
  the rate it had, and only a rate the user gives for that month changes it. A month without one has no reimbursement, never a guess.
- The entries of a day are merged when they are a week old (combine.py). With a rate the charges they were are kept next to the sum
  (``CHARGES_KEY``), and only used while they still add up to it.
- Every amount is rounded for its charge, and a total is the sum of the charges: the lines of the file always add up.
"""
from __future__ import annotations

import datetime
import logging
import math
import re
from typing import Any

from ...utils.helpers import days_between
from ...utils.history_csv import end_time
from ..whatif.recorded import MIN_BOOKED_GRID_KWH
from .imported import is_public_only
from .wh_repair import public_not_apart

_LOGGER = logging.getLogger(__name__)

RATES_KEY = "company_car_rates"  # analysis_db: {"YYYY-MM": rate}
CHARGES_KEY = "home_charges"  # an entry of the history: the charges at home a merged day was
MONTH_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
JOIN_SECONDS = 300  # a session that starts within this of the end of the one before goes on from it (hour_end: minute 59 to 00)
SAME_KWH = SAME_COST = 0.03  # the charges of a day are rounded each on their own


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _amount(value: Any) -> float:
    return float(value) if _finite(value) else 0.0


def company_car_rate(config: dict) -> float:
    """What a kWh charged at home is reimbursed with; 0.0 without one (off)."""
    value = ((config or {}).get("ev_car") or {}).get("company_car_rate")
    return float(value) if _finite(value) and value > 0.0 else 0.0


def month_of(moment: datetime.datetime) -> str:
    return f"{moment.year:04d}-{moment.month:02d}"


def month_before(month: str) -> str:
    year, number = int(month[:4]), int(month[5:])
    return f"{year - 1:04d}-12" if number == 1 else f"{year:04d}-{number - 1:02d}"


def clean_rates(stored: Any) -> dict[str, float]:
    """The stored rates; anything that is not one is dropped."""
    if not isinstance(stored, dict):
        return {}
    return {
        month: float(rate) for month, rate in stored.items()
        if isinstance(month, str) and MONTH_RE.fullmatch(month) and _finite(rate) and rate > 0.0
    }


def booked_start(start: datetime.datetime, end: datetime.datetime | None, tz: datetime.tzinfo | None) -> datetime.datetime:
    """When an entry counts from: the hour that follows, for a session that began in the last minute of an hour and went on into the next
    (hour_end had ended the one before already). So the first hour of a month is never in the month before."""
    start = start.replace(tzinfo=None)
    next_hour = start.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
    if start.minute != 59 or end is None or end <= next_hour:
        return start
    # (02:00 does not exist in the night the clock is set forward: 03:00)
    return next_hour if tz is None else datetime.datetime.fromtimestamp(next_hour.replace(tzinfo=tz).timestamp(), tz).replace(tzinfo=None)


def home_charge(start: datetime.datetime, entry: dict, tz: datetime.tzinfo | None) -> dict | None:
    """What an entry charged at home as {"start", "end", "kwh", "cost", "unpriced"}; None when nothing was. cost: of the kWh that have a
    price, None when none has. An entry whose public part is not known (public_not_apart()) must not be given."""
    if entry.get("guest") or entry.get("ended") == ">" or is_public_only(entry):
        return None
    public = max(_amount(entry.get("kWh_from_public")), 0.0)
    kwh = round(_amount(entry.get("kWh")) - public, 3)
    if kwh <= 0.001:
        return None
    unpriced, cost = _amount(entry.get("kWh_unpriced")), entry.get("cost")
    if public > 0.0 and _finite(cost):
        if _amount(entry.get("public_cost")) != 0.0:
            cost -= entry["public_cost"]
        elif unpriced >= public - 1e-9:
            unpriced -= public  # the public charge is the part without a price
        else:
            cost = None  # a public charge was paid for, and how much of the cost that was is not known
    local = max(_amount(entry.get("kWh_from_local_energy")), 0.0)
    if "end" not in entry and _finite(cost) and abs(cost) < 1e-9 and kwh - local - unpriced > MIN_BOOKED_GRID_KWH:
        cost = None  # energy from the grid booked at 0 is a missing price (an imported charge says so when it was free)
    unpriced = round(min(max(unpriced, 0.0), kwh), 3)
    if not _finite(cost) or kwh - unpriced <= 1e-9:
        cost, unpriced = None, kwh
    end = end_time(start, entry, tz)
    return {
        "start": start.replace(tzinfo=None) if "end" in entry else booked_start(start, end, tz),  # (an imported charge starts when it says)
        "end": end, "kwh": kwh, "cost": None if cost is None else round(cost, 3), "unpriced": unpriced,
    }


def _local(moment: Any) -> bool:
    return isinstance(moment, datetime.datetime) and moment.tzinfo is None


def _valid_charge(charge: Any) -> bool:
    """Every key is there, and the times are local ones without a time zone, as home_charge() makes them."""
    return (
        isinstance(charge, dict) and {"start", "end", "kwh", "cost", "unpriced"} <= charge.keys()
        and _local(charge["start"]) and (charge["end"] is None or _local(charge["end"]))
        and _finite(charge["kwh"]) and charge["kwh"] > 0.0 and _finite(charge["unpriced"]) and (charge["cost"] is None or _finite(charge["cost"]))
    )


def _sums(charges: list[dict]) -> dict:
    """{"kwh", "unpriced", "cost"}; cost is None when no kWh has a price."""
    kwh, unpriced = (round(sum(charge[key] for charge in charges), 3) for key in ("kwh", "unpriced"))
    costs = [charge["cost"] for charge in charges if charge["cost"] is not None]
    return {"kwh": kwh, "unpriced": unpriced, "cost": round(sum(costs), 3) if costs else None if charges else 0.0}


def kept_charges(entry: dict, whole: dict) -> list[dict] | None:
    """The charges a merged day was; None when they are not known, or no longer add up to the entry (it was corrected later)."""
    charges = entry.get(CHARGES_KEY)
    if not isinstance(charges, list) or not charges or not all(_valid_charge(charge) for charge in charges):
        return None
    sums = _sums(charges)
    if abs(sums["kwh"] - whole["kwh"]) > SAME_KWH or abs((sums["cost"] or 0.0) - (whole["cost"] or 0.0)) > SAME_COST or sums["unpriced"] < whole["unpriced"] - SAME_KWH:
        return None
    return [dict(charge) for charge in charges]


def amounts(charge: dict, rate: float | None) -> dict:
    """{"reimbursement", "difference"} of a charge. The difference is the reimbursement less the cost, of the kWh that have a price only:
    the others cost something too. None when the rate, or every price, is not known."""
    if rate is None:
        return {"reimbursement": None, "difference": None}
    priced = charge["kwh"] - charge["unpriced"]
    return {
        "reimbursement": round(charge["kwh"] * rate, 3),
        "difference": None if charge["cost"] is None else round(round(priced * rate, 3) - charge["cost"], 3),
    }


def _total(lines: list[dict], key: str) -> float | None:
    """The sum of the amounts as the lines show them; None when no line has one."""
    values = [line[key] for line in lines if line[key] is not None]
    return round(sum(values), 3) if values else None if lines else 0.0


class CompanyCar:
    """The report of a month, the rates of the months, and the sensor with this month and the one before."""

    _company_car_month: str | None = None  # the month the sensor shows

    def company_car_rates(self) -> dict[str, float]:
        return self.analysis_db.get(RATES_KEY) or {}

    def _store_company_car_rates(self, rates: dict[str, float]) -> None:
        if rates:
            self.analysis_db[RATES_KEY] = dict(sorted(rates.items()))
        else:
            self.analysis_db.pop(RATES_KEY, None)
        self.mark_dirty("analysis")

    def note_company_car_rate(self) -> None:
        """Keep the rate of the current month. Without the option this month has none; the months that are over are never changed."""
        rates, month, rate = self.company_car_rates(), month_of(self.now()), company_car_rate(self.config)
        if rate and rates.get(month) != rate:
            self._store_company_car_rates({**rates, month: rate})
        elif not rate and month in rates:
            self._store_company_car_rates({key: value for key, value in rates.items() if key != month})

    def company_car_rate_of(self, month: str) -> float | None:
        """The rate of a month, None when none is known."""
        if month == month_of(self.now()):
            return company_car_rate(self.config) or None
        return self.company_car_rates().get(month)

    # the charges ---------------------------------------------------------- #

    def charges_of_merged(self, parts: list[tuple[datetime.datetime, dict]]) -> list[dict] | None:
        """combine.py: what to keep of the entries that become one. None: nothing (off, a guest's, or a part that can't be told apart).
        It is called while the history is rebuilt, so it never raises: a failure costs the charges of that day, not the history."""
        try:
            return self._charges_of_merged(parts)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("The charges of a merged day are not kept for the company car report", exc_info=True)
            return None

    def _charges_of_merged(self, parts: list[tuple[datetime.datetime, dict]]) -> list[dict] | None:
        if len(parts) == 1:
            return parts[0][1].get(CHARGES_KEY)
        if not company_car_rate(self.config) or any(entry.get("guest") or public_not_apart(entry) for _start, entry in parts):
            return None
        charges: list[dict] = []
        for start, entry in parts:
            whole = home_charge(start, entry, self._snap.tz)
            if whole is None:
                continue
            charges += kept_charges(entry, whole) or [self._mark_several(whole)]
        return self._joined(charges) or None

    def _mark_several(self, charge: dict) -> dict:
        """A session ends with its clock hour (and begins in it, booked_start()), so an entry that goes on into another can be a merged day:
        several charges, not known which."""
        start, end = charge["start"], charge["end"]
        if end is None or end > start.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1):
            charge["several"] = True
        return charge

    def _joined(self, charges: list[dict]) -> list[dict]:
        """The sessions that go on from each other as one charge. Both by the clock and by the time that passed: an hour is skipped or
        comes twice when the clock is changed. Never over the end of a month: the energy after it is the next month's."""
        joined: list[dict] = []
        for charge in sorted(charges, key=lambda item: item["start"]):
            last = joined[-1] if joined else None
            if (
                last is not None and month_of(last["start"]) == month_of(charge["start"]) and not last.get("several") and not charge.get("several") and last["end"] is not None and charge["end"] is not None
                and min((charge["start"] - last["end"]).total_seconds(), self._economy_ts(charge["start"]) - self._economy_ts(last["end"])) <= JOIN_SECONDS
            ):
                joined[-1] = {"start": last["start"], "end": max(last["end"], charge["end"]), **_sums([last, charge])}
            else:
                joined.append(charge)
        return joined

    def _home_charges(self, month: str) -> tuple[list[dict], int]:
        """The charges at home of a month, the oldest first, and the number of entries left out because their public part is not known."""
        now, tz, left_out, charges, imported = self.now(), self._snap.tz, 0, [], []
        for start, entry in self.charging_history_db.items():
            # (an entry of the last day of the month before can hold the first hours of this one: booked_start())
            if not isinstance(start, datetime.datetime) or not isinstance(entry, dict) or month_of(start) not in (month, month_before(month)) or entry.get("guest"):
                continue
            if public_not_apart(entry):
                left_out += month_of(booked_start(start, end_time(start, entry, tz), tz)) == month
                continue
            if days_between(start, now) > 7 and not self._could_end_the_same_day(start, entry):
                entry = {**entry, "ended": ""}  # (the end that is stored can't be right, see imported.py)
            if (whole := home_charge(start, entry, tz)) is not None:
                charges += [charge for charge in kept_charges(entry, whole) or [self._mark_several(whole)] if month_of(charge["start"]) == month]
        for start, entry in self.imported_history().items():
            if month_of(start) == month and (whole := home_charge(start, entry, self._snap.tz)) is not None:
                imported.append(whole)  # each is a charge of its own, never joined
        return sorted([*self._joined(charges), *imported], key=lambda charge: charge["start"]), left_out

    # the report ----------------------------------------------------------- #

    def _company_car_sums(self, month: str) -> tuple[dict, list[dict]]:
        """The sums of a month, and its lines: every charge with its amounts. The sums are those of the lines."""
        charges, left_out = self._home_charges(month)
        rate, sums = self.company_car_rate_of(month), _sums(charges)
        lines = [{**charge, **amounts(charge, rate)} for charge in charges]
        return {
            "month": month, "charges": len(lines), "kwh": sums["kwh"], "kwh_without_price": sums["unpriced"], "cost": sums["cost"], "rate": rate,
            **{key: None if rate is None else _total(lines, key) for key in ("reimbursement", "difference")}, "left_out": left_out,
        }, lines

    def company_car_report(self, month: str, rate: float | None = None) -> dict:
        """The report of a month: its sums and "lines", every charge with its amounts. rate: what a month that is over was reimbursed with,
        kept for it from now on."""
        if rate is not None:
            if month >= month_of(self.now()):
                raise ValueError("Only a month that is over can be given a rate")
            if not _finite(rate) or rate <= 0.0:
                raise ValueError("The rate must be a number above 0")
            if self.company_car_rates().get(month) != float(rate) and self._home_charges(month)[0]:  # (a month without a charge has no report)
                self._store_company_car_rates({**self.company_car_rates(), month: float(rate)})
                self.publish_company_car()
        sums, lines = self._company_car_sums(month)
        return {**sums, "unfinished": month == month_of(self.now()), "several": any(line.get("several") for line in lines), "lines": lines}

    def publish_company_car(self) -> None:
        """The sensor: this month's reimbursement, with this month and the one before in the attributes. Nothing before start_company_car():
        the rates are loaded after the history."""
        if self._company_car_month is None or not company_car_rate(self.config):
            return
        month = month_of(self.now())
        this_month, last_month = self._company_car_sums(month)[0], self._company_car_sums(month_before(month))[0]
        self.set_state("company_car_report", this_month["reimbursement"])
        self.set_attr("company_car_report", "this_month", this_month)
        self.set_attr("company_car_report", "last_month", last_month)

    def start_company_car(self) -> None:
        """At the start, when the analysis database is loaded, and at the first cron of a month: the month gets the rate of now, and the
        ones before keep the one they had."""
        self._company_car_month = month_of(self.now())
        self.note_company_car_rate()
        self.publish_company_car()

    def company_car_new_month(self) -> None:
        """Every cron."""
        if self._company_car_month != month_of(self.now()):
            self.start_company_car()
