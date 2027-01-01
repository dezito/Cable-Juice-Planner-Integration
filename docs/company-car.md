# Company car: a monthly report of the charging at home

<!-- {% raw %} -->

**Setting:** *Company car: reimbursement per kWh* (Configure → EV - battery page, one amount per car, empty = off)

Use it when you drive a company car and are paid back for the charging at home at a fixed amount per kWh. Cable Juice Planner (CJP)
then makes a report per month: every charge at home, what it really cost, what you are paid back, and the difference.

Without an amount nothing is calculated, stored or shown, with [one exception you ask for yourself](#after-the-car-is-handed-back). Nothing is sent anywhere: the report is a file in your own Home Assistant.

- [Get the report](#get-the-report)
- [What is in the file](#what-is-in-the-file)
- [Which kWh count](#which-kwh-count)
- [Which month a charge belongs to](#which-month-a-charge-belongs-to)
- [When the amount changes](#when-the-amount-changes)
- [After the car is handed back](#after-the-car-is-handed-back)
- [Known limits](#known-limits)

## Get the report

The dashboard's overview shows this month and last month right below the charging history. The sensor
`sensor.cjp_<prefix>_company_car_report` is this month's reimbursement so far, and its attributes `this_month` and `last_month` hold the
same numbers.

The file is made in one of these ways. Only administrators can do it:

- the button **Export company car report (CSV)** at the bottom of the dashboard's **Settings** view or on the car's device: last month,
- **Settings → Devices & services → Cable Juice Planner → Configure → Company car report (CSV)**: a month you choose,
- the action `cable_juice_planner.export_company_car_report`, for example in an automation on the first of every month:

```yaml
triggers:
  - trigger: time
    at: "06:00:00"
conditions:
  - condition: template
    value_template: "{{ now().day == 1 }}"
actions:
  - action: cable_juice_planner.export_company_car_report
    data:
      config_entry_id: YOUR_CAR
    response_variable: report
```

`month` (for example `2026-12`) chooses another month. The response has the file's name and the sums.

A notification has the sums and a link to the file, as for [the charging history](history-csv.md#export): the link works for 24 hours, and
an automation gets the name of the file only. The file is in the folder `cable_juice_planner_history` in the configuration folder, where
the 5 newest reports of each month are kept.

## What is in the file

One row per charge, the oldest first, then a row with the totals. Below them are the car, the month and a few lines on how the numbers
are made. The file is written like the export of the charging history, so a spreadsheet can read it: English uses a comma between
the columns and `1.5`, every other language a semicolon and `1,5`. A text that a spreadsheet could take for a formula is made harmless.

| Column | What it is |
|---|---|
| Start, UTC offset, End | local time. The offset tells the two hours apart when the clock is set back |
| Energy (kWh) | what the charger delivered |
| Without a known price (kWh) | the part of the energy CJP knows no price for |
| Cost | the real cost of the energy that has a price, as in the charging history |
| Reimbursement per kWh | the amount of that month |
| Reimbursement | energy × amount |
| Difference | reimbursement less cost, for the energy that has a price |

**An empty cell means not known.** It is never written as 0.

## Which kWh count

- The energy is what the **charger delivered** at home, on its own kWh meter. The charging loss is in it, so a little less reached the
  battery.
- The cost is the one in the charging history. Energy from solar and the home battery counts there with the value CJP gives it, not as free.
- **Energy without a known price** is in the energy and the reimbursement, but not in the cost and the difference. It is marked and never
  counted as free. Grid energy that was booked at exactly 0 counts as energy without a known price.
- Not in the report: charging away from home, a guest's car, other cars on the same charger (each car has its own report), and a charge
  that is going on.
- [Imported charges](history-csv.md) are in it, as they were imported.

## Which month a charge belongs to

A charge belongs to the month it **started** in, in local time. CJP books a charge at the end of every clock hour, so a charge that goes on
past midnight on the last day of the month is split there: each month gets its own kWh. The booking is done in the last minute of the hour,
so what the charger delivers in the rest of that minute is counted with the next month. An imported charge is not split.

When the clock is changed, a charge that goes on over that hour is one charge, with the energy and the cost it really had.

## When the amount changes

CJP keeps the amount per month:

- **The current month** uses the amount in the settings. A new amount counts for the whole month, also for the charges before it was changed.
- **A month that is over** keeps the amount it had. Changing the setting, or turning it off, never changes it.
- **A month CJP has no amount for**, for example from before you turned this on, has no reimbursement in the report. It is not guessed. Give
  the amount when you make the report (*Configure*, or `rate` in the action): it is then kept for that month. The same way corrects
  the amount of a month that is over.

## After the car is handed back

When the setting is empty, the button, the sensor and the card are gone, and the action without `rate` writes nothing, also for a month CJP
still knows the amount for. The action **with** `rate` still makes the report of a month that is over, and keeps that amount for the month.
That is for the last month, which is not over until the car is gone. Nothing else is calculated or stored because of it.

## Known limits

- Two amounts within one month are not possible. Change the amount when a new month begins.
- CJP stores the charges of a day as one entry after a week. With an amount set, the charges are kept next to it. A day that was stored as
  one entry while there was no amount has no single charges: it is one row, from the first start to the last end, and the file says so. Such
  a row is in the month it started in, also when its last charge went on past midnight.
- In such a day from before this report there can be energy that was booked at 0 because its price was not known. When the other charges of
  the day had a price, CJP cannot see it any more: that energy is then not marked as without a known price, and the cost is too low.
- Energy that CJP finds on the meter afterwards, for example after a restart, is booked as one charge with one start. It is not split at
  midnight.
- An old day with both public charging and charging at home, where the two cannot be told apart, is left out. The report says how many.
- How far back the report goes is how far back the charging history goes (*Configure → Advanced and databases*, 12 months unless you
  changed it).
- The report is based on the charger's own meter as Home Assistant reads it. Ask your employer whether it must be an approved meter.

<!-- {% endraw %} -->
