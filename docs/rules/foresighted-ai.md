# 🧠 Foresighted AI charging

**Select:** *Charging method* (`select.cjp_<prefix>_charging_method`) = *Foresighted AI charging* (the default)

Foresighted AI charging is the default way CJP plans: it charges what the car is **expected to need**, in the cheapest
hours, and looks several days ahead to find them.

## What it does

The need comes from the rules you have switched on: the [work plan](workplan.md) (km, departure and homecoming per
workday), a [trip](trip.md), [cheap power](cheap-power.md), [solar surplus](solar.md) and the recommended
[full charge](full-charge.md), plus [manual and forced charging](manual-forced.md). The plan then places the charging in the
cheapest hours before each departure, using the price forecast beyond the published prices.

On a day without work it also charges enough for the **typical daily distance** (*Typical daily distance (Non-workday)*)
plus the daily minimum battery level, in the cheapest hours, **also with no other rule on**. With *Driving on days off*
(`switch.cjp_<prefix>_offday_driving`, on by default) turned off, no driving is counted on those days: Foresighted AI
charging then plans nothing for a day off, and with no other rule on, nothing is charged at all. With
[Learn driving distance](../learn-distance.md) on, the learned distance of that weekday is used when it is higher than
the entered one.
To charge nothing, choose the charging method *Do not charge*. [Smart](smart.md) and
[Optimal weekly charging](weekly.md) are rules of their own.

The driving of a day off is counted from 06:00. Until then the whole day's distance is still to come, so the plan made after
midnight charges for the same as the one of the evening before. From 06:00 it falls evenly to half at noon, and from there
evenly to nothing at midnight.

When the car's level covers what is left of today's driving, today's charging for the typical distance may wait for the
cheaper hours of the night (until 06:00, or before an earlier departure tomorrow), also when the level is below the daily
minimum until then. [Forced charging](manual-forced.md) is the rule that keeps the minimum. Just after midnight, with a level
that does not cover the day's driving, the hours before 06:00 are used first.

## Always charge and Do not charge

With these two methods the plan books **no hours**, sends no notification about a departure and shows no comparison.

- **Always charge:** a plugged in car charges at once at full current, to the max recommended level. It gives no current
  once the car is there, or when the charger still says it is done after current has been offered for a while, and starts
  again after the level has fallen 2 %, a raised limit or a new plug-in. A planned
  [trip](trip.md) that needs more raises the level shortly before its departure: the time the extra takes at full power
  plus *Charging done before departure*. [Load balancing](../load-balancing.md) still limits the current.
- **Do not charge:** nothing is charged, whatever rule is on, also not solar surplus or a planned trip. This is the way to
  **turn all charging off**. Manual charging still works. If the calculation of the plan itself fails, CJP still charges at
  the maximum, as it does with every method.

## What "AI" means here

**AI** is the name of this method: it means **price forecasts and statistics from your own data**. CJP learns your car's
real consumption per kilometre, your driving and your prices from the history it keeps in Home Assistant. It is **not a
language model**, and **nothing is sent out** of your Home Assistant. This is about the charging method only. The optional
[conversation agent tools](../ai-lookup.md) are a separate feature: a conversation agent that you connect may be a language model,
and what it receives from them is described there.

## Choose a method

| Method | Charges | Work plan |
|---|---|---|
| Foresighted AI charging | what the rules need, in the cheapest hours before each departure | can be used |
| [Smart](smart.md) | to the max recommended level before the next departure, in the cheapest hours | can be used (its departure on work days, 07:00 on days without work) |
| [Optimal weekly charging](weekly.md) | the daily need every day, the rest in the week's cheapest hours | can be used (the work days follow it) |
| Always charge | at full current as soon as the car is plugged in, to the max recommended level, whatever the price | not used |
| Do not charge | nothing; only [manual charging](manual-forced.md) and the charging loss measurement still charge | not used |

Every method drives the **typical daily distance** (*Typical daily distance (Non-workday)*) on the days without work or a
trip (unless *Driving on days off* is turned off), so what has to be charged before the next departure takes it into account, and every method counts the solar
forecast when [Solar surplus charging](solar.md) is on.

Choose it on the dashboard under **Settings → Charging method**; its *Read more* explains each method.

## The comparison under the departure plan

The *departure plan* on the dashboard ends with a section that shows what the **other** method would plan: *Smart* and
*Optimal weekly charging* are compared with Foresighted AI charging, Foresighted AI charging with *Smart*. It is a
**shadow run** of the planner: the same prices, battery level, forecasts and settings, but with the other method. Nothing
is published or changed by it.

It shows, for both plans, the kWh bought from the grid and the price (also per kWh), the difference (the estimate minus
the plan now), and lists the charging of the other plan: hours that run on are one row, as in the charging overview, and
where rows are joined, every hour is folded under the total. Read it as an **estimate**:

- It covers **grid purchases only**: solar and the home battery are not in it.
- The two plans can charge **different amounts** (Smart fills to the max every day, Foresighted AI charging only charges
  what is needed), so compare the price per kWh, not only the total.
- An **empty plan** is not always a saving. Solar surplus charging, forced charging below the daily target, manual
  charging and *Calculate charging loss* buy no hours in advance: they act while charging. If the other method's plan is
  empty and one of them is on, or no rule that plans is on (work plan, trip, typical daily distance, cheap power, full
  charge, Smart or Optimal weekly charging), the section says that no estimate can be shown.
- 🔮 marks an hour priced by the price provider's **forecast**, and 🗄️ an hour priced from CJP's own **price history**
  (the hours without a published price). ❓ marks an hour whose price has no known source. The estimate changes when the real prices arrive.
- It is shown whenever either plan charges, with or without a work plan, except when the plan in use is empty while one of
  the rules that only act while charging is on. If the other plan cannot be made, the section is left out and the real
  plan is not affected.
