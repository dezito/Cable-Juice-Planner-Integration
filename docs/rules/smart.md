# 🎯 Smart

**Select:** *Charging method* (`select.cjp_<prefix>_charging_method`) = *Smart* · **Number:** *Typical daily distance (Non-workday)* (default 50 km, for the days without work)

Smart fills the battery to the **max recommended charging limit** before the next departure, in the cheapest hours there are
before it. It is the way most smart chargers work, and the way to choose when you simply want the car full in the
morning at the lowest price.

## How it plans

1. **The next departure** is
   - on a work day: the work plan's departure ([Work plan charging](workplan.md) decides which days are work days),
   - on a day without work (every day with the work plan off): **07:00**,
   - or the departure of a planned [trip](trip.md), when it is earlier. The 07:00 is a time to be ready by, not a departure you set: CJP sends no notification about it
     (the *not ready* and *plug in* notifications come only from a work plan departure or a trip). The 07:00 counts only
     while there is time to charge before it: a car plugged in later (06:10 with *Charging done before departure* at 2 hours)
     is planned for the next departure instead of charging at once.
2. **The need** is the max recommended level minus the battery level the plan expects at that departure (after the charging
   already booked), but at least what a planned trip needs.
3. **The hours** are the cheapest ones with a price between the previous departure (or now) and the departure. The last hour
   ends *Charging done before departure* hours before the departure (default 2 hours, under **Configure** on the
   integration), also before 07:00. Nothing is booked in the hours the car is at [work](workplan.md#while-the-car-is-at-work)
   or on a [trip](trip.md).
4. The same is done for the next departure after that, up to 8 days ahead. The car's charge limit is set to the max
   recommended level.

**Example:** 21:30, the battery is at 40 %, the max recommended level is 90 % and the buffer is 2 hours. Tonight is
expensive, the night after midnight is cheap. Smart books the cheapest hours between now and 05:00 (07:00 minus the
buffer) until the plan reaches 90 % at 07:00. Next morning the car is driven, and the evening before the next 07:00 is
planned the same way.

## Prices

Smart uses the plan's own prices: the published prices, then the **price forecast** of your price provider, then CJP's
[price database](../how-it-works.md#prices). Tomorrow's prices are published about 13:00; until then the hours of tomorrow
are planned on the provider's forecast, and the plan is calculated again when the real prices arrive. An hour that has no price at all is **never planned**: no price is invented.

## Days without work

On a day without work (and every day without a work plan) the drive is the **typical daily distance**, in every charging
method. Smart and [Foresighted AI](foresighted-ai.md) count only what is left of today's: all of it until 06:00, half at
noon and nothing at midnight. Weekly charging counts the whole of today. The battery graph draws the driving from 06:00 in
every method. On a workday the work plan's own distance is used instead, and the drive is counted
only once. A day that is wholly inside a [trip](trip.md) is not driven the typical distance.

**Switch:** *Driving on days off* (`switch.cjp_<prefix>_offday_driving`, on by default). Turned off, the plan counts no
driving on the days without work, in every charging method; without a work plan that is every day. The days are still
days off for the method: Smart charges to max before 07:00, and [weekly charging](weekly.md) charges its top when cheap.
*Typical daily distance* is then not used at all, neither for the car's charge limit nor for a work day with 0 km
entered: such a day then has only the learned distance of its weekday, and 0 km without one (the plan warns about it).
Trips and work days with a distance entered are unchanged.

## Together with other rules

- **Work plan:** can be used together with Smart. On a work day the departure is the work plan's (not 07:00), or an earlier trip. Smart charges to the
  **max every night**, so the work plan's low arrival reserve no longer sets the level: the car is fuller, and the
  charging costs more energy than the work plan alone.
- **Solar surplus charging:** the day's solar forecast still counts, so on sunny days Smart only charges what the sun is not
  expected to cover.
- **Trip:** the target is at least what the trip needs.
- **Cheap power, full charge, manual and forced charging:** work as before.
- **Optimal weekly charging:** is another method. Only one method is chosen at a time.

## The comparison under the departure plan

With Smart chosen, the departure plan on the dashboard also shows what **Foresighted AI charging** would plan from the
same prices, battery level and forecasts: kWh and price for both, and the difference. See
[Foresighted AI charging](foresighted-ai.md#the-comparison-under-the-departure-plan).

> [!NOTE]
> *Smart* in the What-if analysis (*CJP against Smart and Always charge*) is a simplified replay of this charging method over
> the recorded connections, not what Smart would have done: it knows every price of a connection in advance (hindsight),
> keeps no time in reserve before the departure (*Charging done before departure*), uses the grid only and, where no planned
> departure is known, uses the real unplug. All of these make it look cheaper than the method itself. The CJP column is what
> CJP actually charged.
