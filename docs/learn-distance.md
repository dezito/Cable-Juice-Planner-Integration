# Learn driving distance

**Settings → Learning:** *Learn driving distance* (off by default) · needs an EV integration with an odometer

The switch controls whether learned distances are used; odometer-based suggestions are still
calculated and shown when it is off. With it on, *Work plan* uses the learned distance for a
weekday only while that work plan is active, and every charging method uses the learned distance
of the weekday on the days without work.

Instead of guessing the km per workday, CJP can learn them from the odometer.

## How it works

- The odometer is read every evening (23:59). A day's distance is the difference to the evening before.
- Evenings CJP did not read itself – Home Assistant was restarted or down, or CJP is newly installed – are
  filled in from Home Assistant's recorder at startup and every night: the odometer's daily **long-term
  statistics** (the last value of each day), or, for an odometer without `state_class`, the raw history
  (only as many days as the recorder keeps, 10 by default). So a new install starts with up to 8 weeks of
  days right away. CJP's own readings always win, and a day the odometer ended unavailable gets no reading.
- From the last **8 weeks** CJP suggests:

  | Number | Suggestion | Why |
  |---|---|---|
  | *km needed* per weekday (work plan, and the days without work) | the **median** of that weekday | one long trip doesn't move it |
  | *Typical daily distance* (fallback and charge limit) | the **75th percentile** of all days | a buffer above a normal day, where it is used |

- The suggestions are rounded up to 5 km and are always shown as the `learned_distance` attribute of the
  number entities – also with the switch off.
- With **Learn driving distance** on, the plan and the overview chart use the **higher** of the entered number
  and the suggestion once there are enough days:
  - **Work day:** the weekday's *km needed* against the median of that weekday (at least 3 of that weekday).
  - **Day without work** (every day without a work plan, and a work day with 0 km entered): *Typical daily
    distance* against the median of the **same weekday**, so a quiet Sunday is not planned like a work day.
    While the weekday has fewer than 3 days, the suggestion for *Typical daily distance* is used instead
    (at least 14 days).
  - Until there are enough days, the entered km are used.
- The car's charge limit is not tied to one day and uses *Typical daily distance* with its own suggestion.
- The median of a weekday has no buffer. A weekday driven less than half the time is learned as 0, and then only
  the entered *Typical daily distance* counts on it; enter a number there as the lowest you want planned.
- With [*Driving on days off*](rules/smart.md#days-without-work) turned off, days without work count no driving,
  learned or entered, and *Typical daily distance* is not used at all (not for the charge limit either). A work day with 0 km entered then has only its weekday's learned distance, else 0.
- The entered numbers are never changed, so a higher distance entered still counts, and the numbers are as you
  left them when the switch is turned off.
- *Analysis → Learned driving distance* on the dashboard shows the entered and the learned distance per
  weekday side by side, with the number of measured days – see [Dashboard](dashboard-analysis.md#learned-driving-distance).

<p align="center">
  <img src="images/learned-driving-distance.png" alt="Entered against learned driving distance per weekday" width="760">
</p>

**Example:** the last 8 Tuesdays were 42, 44, 43, 120, 41, 45, 44 and 43 km. The median is 43.5 km, so
the learned distance for Tuesday is 45 km – the 120 km trip doesn't count. With 30 km entered, the plan
uses 45 km; enter 150 km for a long Tuesday and the plan uses 150 km until you lower it again.

Extra driving in a week is covered by the daily arrival battery level.
