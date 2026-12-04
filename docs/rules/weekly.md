# 📅 Optimal weekly charging

**Select:** *Charging method* (`select.cjp_<prefix>_charging_method`) = *Optimal weekly charging* · **Number:** *Typical daily distance (Non-workday)* (default 50 km)

Without a fixed pattern – or on holiday – CJP keeps the car ready for a normal day and fills it up when the
power is cheapest during the week.

## How it plans

Two levels every day:

1. **The floor – always:** enough for the **typical daily distance** plus the **daily arrival battery level**,
   charged in the day's cheapest hours. With [*Driving on days off*](smart.md#days-without-work) turned off, a day without
   work has no distance, and its floor is the daily arrival level alone.
2. **The top – only when cheap:** the rest up to the **EV max recommended charging limit** (e.g. 90 %) is only
   charged in hours that are
   - among the **cheapest 30 %** of all the known hours of the week, and
   - not more than 10 % more expensive than the cheapest hour until the end of the next day, counted on the
     buy price less the *Refund* (below 0, the 10 % is counted upwards, towards 0). If tomorrow
     night is clearly cheaper, the car waits for it.

**Example:** typical daily distance 40 km ≈ 10 %, daily minimum 30 %. The car always has at least 40 %.
Wednesday night the price is among the week's cheapest, and Thursday is not cheaper: the car is charged to
90 % Wednesday night.

The known hours are the published prices, the price forecast, and the hours CJP fills from its own
[price database](../how-it-works.md#prices).

## Together with other rules

- **Work plan:** can be used together with optimal weekly charging: the work days are charged by the [work plan](workplan.md),
  and weekly charging also keeps the car above the daily minimum every night and fills it up in the week's cheapest hours.
  Without the work plan (on holiday, or no fixed pattern) it covers every day.
- **Cheap power:** with optimal weekly charging, the [cheap power](cheap-power.md) levels apply automatically.
- **Work and trips:** nothing is booked in the hours the car is at [work](workplan.md#while-the-car-is-at-work)
  according to the work plan, or on a [trip](trip.md).
- **Full charge:** a [full charge](full-charge.md) is planned the same way, in the cheap hours.
- The distance of a day without work can be [learned from the odometer](../learn-distance.md), per weekday.
