# 🔕 Quiet hours and chosen hours

Two ways to decide yourself when the car may charge from the grid. Both are off or empty until you use them, and the
plan is then exactly as without them.

- **Quiet hours:** the same hours every day in which nothing is charged from the grid.
- **Chosen hours:** single hours of the plan in which the car must charge, or must not.

## Quiet hours

**Settings → Quiet hours**

| Setting | Default | |
|---|---|---|
| *Quiet hours* (switch) | off | turns them on |
| *Quiet hours from* and *to* | 17:00 and 21:00 | local time; they can go past midnight |
| *Charge anyway when needed* (switch) | on | a departure may use as few of them as it takes |

17:00 to 21:00 is only a starting point, typically the expensive hours of the evening: set the hours you want yourself.

- **Whole hours.** The plan works in whole hours, because many prices are hourly. An hour the times only touch is quiet in full:
  from 17:30 to 19:10 is 17:00 to 20:00. The same time in both is no quiet hours, never the whole day.
- **The plan** uses the other hours. A charge that is running stops when the quiet hours begin and goes on when they are over,
  if it is still needed.
- **When a departure needs them.** If the car would not be ready for a departure in the [work plan](workplan.md) or for a
  [trip](trip.md), all the other hours before it are used first, and then as few quiet hours as possible, the cheapest first.
  The overview says how many. With *Charge anyway when needed* off they are kept, the overview says how much will be
  missing, and the departure notification (*the car will not be ready*) gives the reason, once per departure.
  A rest of less than 2 % of the battery opens no quiet hour, so the car can end just under its goal. So little is not counted as
  missing anywhere.
- **With a [maximum kWh per charge](kwh-per-charge.md)** what is left of it goes to the other hours first, also when the quiet ones are cheaper.
- **Nothing else opens them:** not the 07:00 of [Smart](smart.md) on a day without work, the typical daily distance, a cheap or negative
  price, a [full charge](full-charge.md) or the filling up.
- **Always charge** has no plan, so it cannot tell what a departure needs: it always waits until the quiet hours are over, and
  you are not told when that makes the car miss a departure. [Forced charging](manual-forced.md#-forced-charging-below-the-daily-battery-level)
  waits too.

### The sun in quiet hours

[Solar surplus charging](solar.md) goes on, without buying power for it. CJP takes the solar power that is left
after the house and the charging of the home battery, and gives the car the highest step it covers in full:

- no allowance of grid power, and not the closest step above
- no wait at the lowest step when the sun is gone, and no test for solar power the inverter holds back
- nothing from the home battery
- nothing at all when the house, the solar production or the charger has no fresh reading, or when the charger can only start and stop

The sun is measured over at least 5 minutes and the current is set once per calculation, so a cloud can still cost a little grid
power until the next one.

## Chosen hours

**Overview → Choose an hour**, below the manual charging

1. Choose the hour, and what is to happen in it.
2. Press *Use the choice for the hour*. The plan is worked out again at once.

| Choice | The hour |
|---|---|
| **Charge** | charges from the grid at the usual power, whatever the price |
| **Do not charge from the grid** | takes nothing from the grid, also when a departure needs it. The sun is used as in quiet hours |
| **Automatic** | the choice is taken away and the plan decides |

- **The rest of the plan follows.** What a chosen hour charges is not bought in another hour, and what a skipped hour would have
  given is moved to other hours. The cost of a chosen hour is its real price.
- **If a chosen hour gives nothing**, for example when the load balancing has no power left for the car, the plan charges in the hours
  that are left. When they are too few before the car is needed, it depends on the charging method:

  | Charging method | Before the car is needed |
  |---|---|
  | **Foresighted AI** and **Weekly**, a day without work or a trip | The typical daily distance is charged in other hours first, in the same cheap hours as without the choice, and the chosen hours fill up to the charge limit. The car can drive its day also when the chosen hours give nothing |
  | **Smart** | The plan counts on the chosen hours: the car can have less at 07:00 |
  | Every method, a **work or trip departure** | The plan counts on the chosen hours: the car can have less at the departure |

  Foresighted AI and Weekly cannot make up for it when there are no other hours between midnight and the driving, or when the
  [maximum kWh per charge](kwh-per-charge.md) has no room for more: the chosen hours get it first. For Smart and for a departure, leave
  some hours between the chosen hour and the time the car is needed.
- **An hour after the car has left** counts for nothing before that: not for the day's departure, and on a day without work not for
  what is charged in the night for the day's driving (or for Smart's 07:00). The plan charges for those as if it was not chosen.
  Before the car has left, the plan can therefore show a charge later the same day beside the chosen hour. The plan is worked out
  again all the time, and once the driving has started the chosen hour counts, so that charge is dropped when it is not needed.
- **Hours between work and a trip** the same day fill the room that the charge before work leaves. They never take the room it needs.
- **How far:** up to the max. recommended charge limit, or higher when the plan has a full charge or a trip in that hour. The plan
  counts on no more than that, so what a trip needs above the limit is charged beside the chosen hours.
- **It ends with its hour.** The choices are kept over a restart and a reload. Only hours with a price can be chosen, and the
  dashboard offers the next two days.
- **The overview shows** every chosen hour, and why when a chosen charge cannot be done: the charge limit is reached, the car is away
  or not plugged in, the [maximum kWh per charge](kwh-per-charge.md) is reached, there is no power left for it, or the charging method is
  *Do not charge*.
- **When a departure is missed** because of skipped hours, the departure notification says so, once.
- *Remove all chosen hours* takes them all away.
- **A price that disappears** after the hour was chosen: the hour is still charged, and its cost is shown as unknown (–), never as 0. The
  totals are of the kWh that have a price, and the others are told beside them. The estimate with the other charging method shows a
  difference in money only when the same number of kWh has no price in both plans.
- **When the clocks change** the hours are real hours. The hour that comes twice in the autumn can be chosen twice (the second is marked
  *(2)*), but the plan shows the two as one. In the action, a `start` without an offset is the first of the two; the second needs its
  offset, for example `"2026-10-25 02:00:00+01:00"`.

### The action

`cable_juice_planner.choose_hours` does the same for up to 24 hours in a row, for example in an automation:

```yaml
action: cable_juice_planner.choose_hours
data:
  start: "2026-10-24 18:00:00"   # local time, the minutes are ignored
  hours: 2                       # default 1
  choice: no_charge              # charge, no_charge or automatic
response_variable: chosen
```

With several cars it needs `config_entry_id`. `choice: automatic` without a `start` takes every choice away. The answer has
the hours that are chosen now (`choices`: `start`, `end`, `choice`, `result` and `text`). An hour that is over or has no price
is refused, and so is *Charge* with the charging method *Do not charge*. If the choice is saved but the plan cannot be calculated
after it, the action fails and says so. During a [test of the charger's automation](../charger-control.md#test-your-charger-automation) the choice is saved, and
the plan follows when the test ends.

## What decides

The first that applies decides, for the plan and for the charger alike:

1. The main fuse and the [load balancing](../load-balancing.md), the [fail-safe](../charger-control.md#fail-safe), the charge
   limits and the [maximum kWh per charge](kwh-per-charge.md)
2. [Manual charging](manual-forced.md#-manual-charging), and the [charging loss measurement](../charging-loss.md#one-time-measurement) you start yourself
3. A chosen hour
4. The quiet hours
5. The departures, then the price and the other rules

## Good to know

- Each car has its own quiet hours and chosen hours.
- A [guest's car](../charger-control.md#several-cars-on-one-charger) is charged with manual charging only, so neither applies to it.
- The [trial charge](../charger-control.md#finding-the-car-automatically) that finds out which car is plugged in is not made when one of the cars
  it may be has quiet hours or a skipped hour: you are asked instead.
- Preheating is not charging. A car that is plugged in can still take power from the grid for it in quiet hours.
- The fail-safes charge in every hour, also in quiet hours and hours you keep free: when the plan
  [cannot be made](../how-it-works.md#when-something-goes-wrong), when restarting a charger that does not follow has failed, and when the
  automation [gets no new plan](../charger-control.md#fail-safe).
- [What-if](../dashboard-analysis.md#what-if) compares what you really paid, with your quiet and chosen hours, with charging that has
  neither. The estimate under the departure plan has the same quiet and chosen hours as the plan.
