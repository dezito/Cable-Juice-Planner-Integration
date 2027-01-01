# 🔗 Fewer charging blocks

**Setting:** *Fewer charging blocks: the most it may cost extra per charge* (Configure → EV - battery page, one amount per car in your
own currency, 0 = off)

With prices per quarter of an hour the cheapest periods are often spread over the night, so the charger and the car start and stop
several times. With an amount here the plan collects the charging in fewer, longer blocks, as long as the plan costs at most that much more.
It is a limit for the plan: [the bill can end higher](#when-the-bill-ends-higher). With 0 (the default) the plan is as if the setting did not exist.

## What you see

Above the plan's table: "The charging is collected in longer blocks until the car drives next. New starts: 1 instead of 4. Extra cost
for the whole charge: 0.35 kr." The starts are those still to come. The extra cost is for the whole charge: what it has cost extra until
now and what the rest of the plan adds. The hours, the cost and the battery forecast are those of the collected plan.

## What the amount covers

- It is for **one charge**: from now until the plan expects the car to drive next, for work, a trip or the typical driving of a day without work.
  With no drive ahead it is a day. A car that stays plugged in after the planned departure is still on the same charge, until it is unplugged.
  What a charge has cost extra so far is remembered, also over a restart, so a plan that is made again every few minutes does not spend
  the amount again.
- Only what the moved charging costs is counted, against the plan without this setting. An expensive hour the plan needs for the daily
  minimum, or one you chose yourself, does not use the amount.
- The extra cost is the plan's own: the price of the grid power less the refund, with the charging loss at the power of each period.
- Among the plans that fit the amount the one with the fewest starts is used, and the cheapest of those. An amount that is too small
  for one start less changes nothing.
- With hourly prices there is less to gain: the cheapest hours are often next to each other already.

## When the bill ends higher

The amount covers what it costs to move the charging, not every krone on the bill. Some hours are charged only because they are cheap,
mostly with Foresighted AI charging. When such a charge has been moved ahead, the cheap hour can be planned once more. CJP then stops
moving more ahead, but a block that has begun is charged to its end, as a stop would cost a new start. The car then gets more than it
would have got, and that power is paid for besides the amount. It is in the battery for later.
CJP moves nothing more ahead until the next charge, so with a car that is always plugged in the plan can have more starts until it has been unplugged.

An example from simulated nights with Foresighted AI charging: with an amount of 1 kr one night in twelve cost 3.31 kr more, with 3.5 % more in
the battery. With 2 kr the dearest night cost 5.59 kr more, with 5.5 % more in the battery. In the nights where the car got the same, the
bill was at most about 0.10 kr over the amount.

## What it never changes

- **What the car needs for its departure.** That charge is moved, never made smaller. It is only put off while the battery holds the daily
  minimum and what is left of today's driving, and never into or within the hours that are kept free before the departure.
  Only what is charged beyond the need, because an hour is cheap, can end a few percent higher or lower than without the setting.
- **The main fuse and the other cars.** A period takes only what the plan has room for in it, and never less than the lowest current of the charger.
- **Sun.** Nothing is moved into an hour with forecast sun, or to before one, where it would take the sun's room.
  When new forecast sun comes while a block is charging and the block would take its room, the block ends after the price period that is going on.
- **Hours you decided on.** [Quiet hours](quiet-hours.md), hours you chose or kept free, and a [full charge](full-charge.md).
- **Forecast prices.** Charging is only moved between periods with a published price.
- **[Maximum kWh per charge](kwh-per-charge.md).** Another power can have another charging loss. A plan that would then need more kWh than
  the limit has left is not used.
- **A charge that is going on.** To go on costs no start, and it is not stopped for the sake of fewer blocks. A block this
  setting has begun is also charged to its end when the plan changes, as long as what is left of the amount covers moving it. The price
  period that is going on is always charged to its end, unless you choose to keep the hour free or the car needs no more.

## Which amount?

Start with the price of a kWh or less, and look at the line above the plan: it tells what was saved in starts and what it cost. When the
battery level or the prices change during the night, the plan is made again, so the number of starts can differ from the first plan's.

The charging method *Always charge* has no plan to collect.

---

See also: [How the planner works](../how-it-works.md) · [Quiet hours](quiet-hours.md)
