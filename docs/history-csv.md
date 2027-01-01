# The charging history as CSV

Cable Juice Planner (CJP) can write the charging history to a CSV file that a spreadsheet opens, and it can read older charges
from such a file: from its own export, from another integration, from a charger's app or from your own notes.

Each car has its own history. Only administrators can export and import.

- [Export](#export)
- [Import older charges](#import-older-charges)
- [The columns](#the-columns)
- [How to write the values](#how-to-write-the-values)
- [Examples to copy](#examples-to-copy)
- [Make a file from another system](#make-a-file-from-another-system)
- [What imported charges are part of](#what-imported-charges-are-part-of)
- [When something is wrong](#when-something-is-wrong)
- [Undo an import](#undo-an-import)

## Export

Use one of these:

- the button **Export history (CSV)** at the bottom of the dashboard's **Settings** view or on the car's device,
- **Settings → Devices & services → Cable Juice Planner → Configure → Charging history as CSV (export / import)** → *Export now*,
- the action `cable_juice_planner.export_history` under **Developer tools → Actions**.

A notification has a link to the file. The link works for 24 hours, for everyone who can see the notification. The file is
also in the folder `cable_juice_planner_history` in Home Assistant's configuration folder, where the 5 newest exports of each
car are kept. When an automation makes the export, the notification has only the name of the file and no link.

The file has one row per line in the charging history, the oldest first. It opens in a spreadsheet by a double click: English
uses a comma between the columns and `1.5`, every other language uses a semicolon and `1,5`.

Good to know:

- The rows are what CJP has stored. Charges older than a week are stored as one row per day (from the first start to the last end), so they are one row
  in the file too. When the last charge of such a day went on past midnight, *End* is the next day. For days stored by a version from before
  this export CJP can only see that when the energy can't have been charged by then: *End* is empty for those, and in rare cases a day too early. A company car has [a monthly report of its own](company-car.md). How far back the history goes is set under **Configure → Advanced and databases** (12 months unless you changed it).
- A charge that is going on is not in the file: it has no end and no final numbers yet.
- **An empty cell means not known.** It is never written as 0, and a 0 is a real 0.
- The numbers are the stored ones, also where they are wrong. If your charger's meter once was read in Wh as if it was kWh, those old
  charges are 1000 times too high in the file as well, until you have
  [corrected them](faq-troubleshooting.md#old-charges-are-1000-times-too-high).
- The amounts are in the currency of your price sensors, and the header names it. When the sensors don't say one, the header has no currency.
- The file is not anonymised: it shows when the car charged at home and away. It has no addresses, notes, names or entity names.

### Work with it in a spreadsheet

To add up the cost per month in Excel, LibreOffice or Google Sheets: select the table, choose **Insert → Pivot table**, use *Start*
(grouped by month) as rows and the sum of *Energy* and *Cost* as values. A guest's car is in the list, but not in CJP's monthly sums: leave out the rows with *Yes* in *Guest's car* to get
the numbers of the dashboard.

If everything ends up in one column, your spreadsheet uses another separator than the language of the dashboard. Use its import instead of a
double click (Excel: **Data → From Text/CSV**) and choose the separator there.

## Import older charges

You can only add charges from **before CJP began to count the charging at home**: the first charge it measured there. From then on CJP has counted everything the
charger's meter measured, so a charge added later would be counted twice. (A public charge that was missed can be added with
[the action for it](public-charging.md#adding-a-charge-yourself). An old public charge added that way doesn't move the limit.
A public charge CJP recorded itself does, when it was before the first one at home: CJP read your charger's meter then, and counts on from that reading.)

1. Make the file. The [columns](#the-columns) and two [examples](#examples-to-copy) are below. Only the start and the energy are required.
2. Give it a name with only the letters a-z, digits, dots, hyphens and underscores, ending in `.csv`, for example `old_history.csv`.
3. Put it in the folder `cable_juice_planner_history` in Home Assistant's configuration folder (the folder with
   `configuration.yaml`), for example with the *File editor* or *Samba share* app. Make the folder if it is not there. The file can be at most 5 MB
   and have 5000 charges.
4. Open **Settings → Devices & services → Cable Juice Planner → Configure → Charging history as CSV (export / import)** on the car and choose the file.
5. CJP checks the file and shows what it would do: how many charges can be added, which are skipped and why, and what is not
   known. **Nothing has been changed yet.**
6. **Look at the period, the total energy, the total cost and the average price.** 1000 times too much energy means that the file is in Wh, 100
   times too much money that it is in øre or cents, and a wrong period that the day and the month were read the wrong way round.
7. Press **Submit** to import. A backup is saved first. Only the file you saw the check of is imported: if it was changed meanwhile, it
   is checked again and you are asked again.

The same with the action `cable_juice_planner.import_history`: it only checks the file until you turn *Dry run* off.

```yaml
action: cable_juice_planner.import_history
data:
  config_entry_id: YOUR_CAR
  file: old_history.csv
  dry_run: true
```

The response has the result as `text` and as values, and a `file_hash`. Give that `file_hash` to the import (`dry_run: false`), and it stops if the
file was changed after the check. Without it the file is imported as it is.

The rules:

- **It only adds.** Nothing that is already in the history is changed or removed.
- A charge is skipped when there already is one that starts in the same minute, when it overlaps another imported charge or
  another row of the file, when it is 0 kWh, when it is older than the history that is kept, or when it is not from before CJP
  began to count. So the same file can be imported twice without doubling anything. A charge without an end must have started at least a day
  before that, because it can have gone on for hours.
- A charge is also skipped when it can be a public charge the history already has: CJP only knows one time of such a charge, not how long it took. That is a public charge
  on the same day, and any other charge within an hour of it.
- **All or nothing.** If one row is wrong, nothing is imported. The message names the line, the column and what was expected, for
  the first 10 errors.
- If the backup can't be saved, nothing is imported. If the charges can't be saved, the import is undone, and the message says so.

## The columns

The first line must have the names of the columns. Use the English name, the name in any other language CJP has, or the key in the second column, which
is the same in every language. Capital letters and the order don't matter. The unit in brackets is optional, but if it is there it must be the right one. Columns CJP doesn't know are not used, and
the result names them.

| Column | Key | Required | What it is | Example | When it is empty or missing |
|---|---|---|---|---|---|
| Start | `start` | **yes** | when the charge started, date and time | `2026-03-02 22:15` | error |
| UTC offset | `utc_offset` | only [in one hour a year](#the-hour-that-comes-twice) | the UTC offset of the start: `UTC+01:00` or `+01:00` | `UTC+01:00` | the offset of your time zone |
| End | `end` | no | when it ended, date and time | `2026-03-03 05:40` | only the start is shown |
| Energy (kWh) | `kwh` | **yes** | all energy of the charge, in kWh. At most 3 times the car's battery. The parts below must add up to it | `23.4` | error |
| From solar and home battery (kWh) | `own_energy_kwh` | no | the part from your own solar panels and home battery | `6.5` | the sum of the next two, else the energy that is not from the grid or a public charger; without any of them not known |
| Of which solar (kWh) | `solar_kwh` | no | the solar part of it | `5` | not known |
| Of which home battery (kWh) | `home_battery_kwh` | no | the home battery part of it | `1.5` | not known |
| From the grid (kWh) | `grid_kwh` | no | the part from the grid | `16.9` | worked out from the others when they are known |
| Public charging (kWh) | `public_kwh` | no | the part that was charged away from home | `0` | all of it when the charging type is public charging (0 is then an error), else 0 |
| Without a known price (kWh) | `unpriced_kwh` | no | the part that no price is known for | `0` | 0 when there is a cost or a price, else all of it |
| Cost | `cost` | no | what the charge cost, in the currency of your price sensors. Can be below 0 | `31.25` | worked out from the price, or the cost of public charging when all of the charge was public; without them not known |
| Price per kWh | `price` | no | the average price of the energy that has one | `1.335` | worked out from the cost |
| Cost of public charging | `public_cost` | only when a part of the charge was public | the part of the cost that was public charging | `0` | the whole cost for a public charge, else 0 |
| Battery level added (%) | `battery_percent` | no | how much the battery level rose, 0 to 300 (a day with several charges can be more than 100) | `28.5` | shown as – |
| Odometer (km) | `odometer` | no | the car's odometer at the charge, in the unit Home Assistant uses (km or mi). Not 0 | `15230` | left out of the distance and the price per km |
| Charging type | `type` | no | what kind of charge it was, see below | `Public charging` | no emoji |
| Guest's car | `guest` | no | *yes* when it was another car on your charger: in the list, but not in the sums | `no` | no |

**Charging type** is most useful for charges away from home: write `Public charging` (or `public_charging`). Other names CJP knows are for example `Manual charging`
(`manual`), `Trip charging / departure` (`trip`), `Smart charging` (`smart`) and `Charging from the electricity grid`
(`grid_charging`), as [the emoji description](emojis.md) shows them. Put ` + ` between two types. An unknown name is an error, so leave the cell empty when nothing fits.

**Cost and price:** give one of them, or both. If both are there, they must fit each other (energy × price = cost, apart from
rounding). The cost of public charging must fit too: it is the whole cost of a public charge, and nothing when no energy was public.
When only a part was public, it can be a little higher than *Cost*, because charging at home can have had a negative price.

**Currency:** nothing is converted, and a file never needs to name a currency. If the header has one in brackets, it must be the one of
your price sensors: `kr`, or the code (`DKK`, `SEK`, `NOK`). A sensor that only says `kr` fits every krone. Øre, cents and pence are always an error.

**The parts:** solar and home battery must add up to *From solar and home battery*, and that together with the grid and public charging must be the
energy of the charge. Differences up to 0.1 kWh are taken for rounding.

## How to write the values

| | Write | Not |
|---|---|---|
| Date and time | `2026-03-02 22:15`, `2026-03-02T22:15:00` | a date without a time |
| Date with `.` | `02.03.2026 22:15` is always 2 March: the day is first | the month first |
| Date with `-` or `/` | the year first, or only when a day after the 12th in the file shows which number is the day | `02-03-2026` or `02/03/2026` alone in a file |
| Numbers | `23.4` or `23,4` | `23.4 kWh`, `5 kr` |
| Thousands | `1234.5` | `1.234` or `1,234` where it could also be a decimal number |
| Energy | kWh | Wh or MWh |
| Money | kroner, euros, pounds ... | øre, cents, pence |

- **Separator:** a comma or a semicolon between the columns. A file with tabs between them is not read. The file's decimal sign is a point with commas and a comma with semicolons.
  The other sign is accepted where it can only be a decimal sign, such as `2.5` in a file with semicolons. An odometer of `15.230` or `15,230` is always an error, because it is hardly 15 km. With commas between the columns, put a number with a decimal comma in quotes: `"2,5"`.
- **Not known is an empty cell, not 0.** A cost of 0 means that the charge was free.
- **Quotes:** a text in quotes must have one at each end. A quote that is missing is an error, with the line where the text began.
- Save the file as *CSV UTF-8* if your spreadsheet offers it. Other files made by Excel are read too.
- **Time zone:** the times are the local times of your Home Assistant. A time with its own offset, such as `2026-03-02T21:15:00Z` or
  `2026-03-02T21:15:00+00:00`, is converted. If your export has times in UTC without saying so, add `Z` to them.

### The hour that comes twice

When daylight saving time ends, one hour comes twice (in most of Europe 02:00 to 03:00 on the last Sunday in October). A charge
that starts in that hour needs its **UTC offset**, or CJP can't know which of the two it was: in Denmark `UTC+02:00` for the
first (summer time) and `UTC+01:00` for the second. `+01:00` is read too, but some spreadsheets take it for a formula. At
all other times the cell can be empty.

CJP stores its own charges in local time without the offset, so it can't tell which of the two hours a charge of its own started in. The export
then writes both, `UTC+02:00/+01:00`, and the import reads that back as *one of the two, not known which*. Use it for your own rows too when you
don't know. The end has no offset.

In the spring one hour is skipped (02:00 to 03:00). A time in that hour doesn't exist and is an error.

## Examples to copy

The smallest file. The cost, the end and the rest are not known:

```csv
start,kwh
2026-03-02 22:15,23.4
2026-03-05 18:30,11.2
2026-03-09 07:05,30.8
```

A full file, with a charge at home from the grid, one with solar and home battery, a public charge, and one in the hour that
comes twice where the price is not known:

```csv
Start,UTC offset,End,Energy (kWh),From solar and home battery (kWh),Of which solar (kWh),Of which home battery (kWh),From the grid (kWh),Public charging (kWh),Without a known price (kWh),Cost,Price per kWh,Cost of public charging,Battery level added (%),Odometer (km),Charging type,Guest's car
2026-03-02 22:15,UTC+01:00,2026-03-03 05:40,23.4,0,0,0,23.4,0,0,31.239,1.335,0,28.5,15230,Charging from the electricity grid,No
2026-06-14 11:00,UTC+02:00,2026-06-14 15:20,12,10.5,9,1.5,1.5,0,0,6.6,0.55,0,14.6,18904,Solar charging / surplus production + Charging from home battery,No
2026-07-19 13:05,UTC+02:00,2026-07-19 13:40,38,0,0,0,0,38,0,171,4.5,171,46,21377,Public charging,No
2026-10-25 02:30,UTC+01:00,2026-10-25 04:10,9.8,,,,,0,9.8,,,,,24810,,No
```

## Make a file from another system

1. Export the charges from the other system, and open the file in a spreadsheet.
2. **Keep one row per charge.** If there is one row per quarter or hour, add the rows of the same charge up: the first start, the last
   end, and the sum of the energy and of the cost. One row per hour or per day also works. With one row per day, a public charge you forgot can't be
   added later inside the time that row covers. Count it in that day's row before you import: in the energy, the cost and the two columns for public charging.
3. **Rename the columns** to the names in [the table](#the-columns), for example *Session start* to `start` and *Total energy* to
   `kwh`. Columns you don't rename are not used.
4. **Check the units.** For energy in Wh, make a new column with `=B2/1000`. For a price in øre or cents, divide it by 100 in the same way.
5. **Check the times.** They must have both a date and a time. For separate columns, make one with
   `=TEXT(A2,"yyyy-mm-dd")&" "&TEXT(B2,"hh:mm")` (the letters in the quotes follow the spreadsheet's language).
6. Clear the cells with a 0 that only means that the system didn't know the value, such as a cost of 0 or an odometer of 0.
7. Save as *CSV UTF-8*, and let CJP [check the file](#import-older-charges).

## What imported charges are part of

Imported charges are shown in the charging history, and they count in its monthly sums and in the
[economy per month](dashboard-analysis.md#economy), with the comparison to a [fixed monthly charging
price](dashboard-analysis.md#fixed-monthly-charging-price) and what a [conversation agent](ai-lookup.md) says about the months. They are never merged into one row per day.

Import all charges of a month, or none of them: with only some, the month's price per distance and the comparison with a fixed price are too low.

They change nothing else. The price of the energy in the battery now, the charging loss, what CJP learns about your driving, the
comparisons with other ways to charge, the other What-if results and the charging plan only use what CJP recorded itself.

What you leave empty has these effects, and the check says how many charges it is about:

- **No cost:** the energy counts in the kWh, but not in the cost or the price per kWh. It is never counted as free.
- **No share of solar and home battery:** all of it counts as energy from the grid in the economy per month. In an export it is still empty.
- **No odometer:** the charge is left out of the distance and the price per distance in the charging history.

## When something is wrong

| The message says | What to do |
|---|---|
| *the column … is missing* | The first line must have the names of the columns. Rename the ones for the start and the energy to `start` and `kwh`. |
| *there are … cells, but … columns* | A number has a decimal comma in a file with commas between the columns. Put it in quotes, or save the file with semicolons. |
| *can be read in two ways* | `1.234` can be 1234 or a little more than 1. Remove the thousands separator. |
| *A number like … was expected* | Remove the unit from the cell, and look for errors of the spreadsheet such as `#REF!`. |
| *not clear which number is the day* | Write the date as `2026-03-02`. |
| *that hour is skipped* | The hour doesn't exist in your time zone. The times of the file are probably in UTC: add `Z` to them. |
| *the quotation marks do not match* | Look for a `"` without a partner in that line, or remove the column with the text. |
| *the column … has the wrong unit* (a cost) | The currency is not the one of your price sensors, or it is øre or cents. Divide by 100, or remove the brackets if it is only the name that is wrong. |
| *the parts do not fit* | The energy from solar, the home battery, the grid and public chargers must add up to the energy. Clear the ones you are not sure of. |
| *there is a cost of public charging, but none for the whole charge* | Fill in *Cost* too: only a part of that charge was public. |
| *comes twice* | Fill in *UTC offset* for that charge, see [the hour that comes twice](#the-hour-that-comes-twice). |
| *Is the number in Wh?* | Divide the energy by 1000. |
| *does not match the price per kWh* | One of them is without tax, or in øre or cents. Keep only the right one. |
| *It can't go back* (the odometer) | An odometer is too low or too high for its date. Correct it, or clear the cell. |
| *not from before Cable Juice Planner began to count the charging at home* | CJP already has the charging of that time. |
| *already has a public charge that day or at that time* | It can be the same charge. If it isn't, add it with [the action](public-charging.md#adding-a-charge-yourself). |
| *was changed after it was checked* | Check the file again, look at the result, and import that. |
| *could not be saved, so the import was undone* | The disk is probably full. The log of Home Assistant says why. |
| *older than the history that is kept* | Raise the number of months under **Configure → Advanced and databases**, and import again. |
| *Invalid file name* | Remove spaces and letters such as æ, ø and å from the name. |

## Undo an import

Before the charges are added, CJP saves a backup in `cable_juice_planner_backups`; the message names it, and its name ends in
`_before_history_import.json`. Choose it under **Configure → Backup (export / import)** to get the history back as it was.
The backup has all of the car's data and settings, so what CJP recorded or you changed after the import is undone too.
[More about backups](https://github.com/dezito/Cable-Juice-Planner-Integration/blob/main/README.md#backup-export-and-import-of-data)
