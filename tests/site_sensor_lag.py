"""A house with load balancing, one second at a time: the site (site/) and the engine's site_clamp are the real ones, the
time, the loads, the cars and the sensors are simulated. The phase sensors and the chargers' power sensors have their own
period and lag, as in a real house (tests/test_site_sensor_lag.py)."""
from __future__ import annotations

import datetime
import importlib
import pkgutil
import random
from types import SimpleNamespace

from homeassistant.core import HassJob, HomeAssistant

from custom_components.cable_juice_planner import const, site as site_package
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.site import CJPSite

from .conftest import make_site_entry

START = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
VOLT, FUSE, LIMIT = 230.0, 25.0, 24.0  # the main fuse, and the fuse less the margin
AMPS = {"unit_of_measurement": "A"}
WATTS = {"unit_of_measurement": "W"}
PHASES = [f"sensor.grid_l{i}" for i in (1, 2, 3)]
# every part of the site has the clock
SITE_MODULES = tuple(importlib.import_module(f"{site_package.__name__}.{part.name}") for part in pkgutil.iter_modules(site_package.__path__))


class Clock:
    """The time of the site: what it reads as now, and its timers."""

    def __init__(self) -> None:
        self.t = 0.0
        self.timers: list[list] = []

    def wall(self) -> datetime.datetime:
        return START + datetime.timedelta(seconds=self.t)

    def later(self, _hass, delay, action):
        return self._add(self.t + float(delay), action, None)

    def every(self, _hass, action, interval, **_kwargs):
        return self._add(self.t + interval.total_seconds(), action, interval.total_seconds())

    def _add(self, at: float, action, every: float | None):
        timer = [at, action.target if isinstance(action, HassJob) else action, every]
        self.timers.append(timer)
        return lambda: self.timers.remove(timer) if timer in self.timers else None

    def run_timers(self) -> None:
        for timer in [timer for timer in self.timers if timer[0] <= self.t]:
            if timer not in self.timers:
                continue  # cancelled by an earlier one
            if timer[2] is None:
                self.timers.remove(timer)
            else:
                timer[0] += timer[2]
            timer[1](self.wall())

    def patch(self, setattr_) -> None:
        names = {
            "dt_util": SimpleNamespace(utcnow=self.wall, now=self.wall),
            "time": SimpleNamespace(monotonic=lambda: 1000.0 + self.t),
            "async_call_later": self.later,
            "async_track_time_interval": self.every,
            "async_track_time_change": lambda *_args, **_kwargs: lambda: None,
        }
        for name, value in names.items():
            modules = [module for module in SITE_MODULES if hasattr(module, name)]
            assert modules, f"{name} is used nowhere in the site"
            for module in modules:
                setattr_(module, name, value)

    def report(self, hass: HomeAssistant, entity_id: str, value, attributes: dict | None = None, age: float = 0) -> None:
        """The entity reports value now (age: that many seconds ago)."""
        hass.states.async_set(entity_id, str(value), attributes, timestamp=self.wall().timestamp() - age)


class Sensor:
    """Shows what was so lag seconds ago, every period seconds (on_change: only a new value is reported)."""

    def __init__(self, hass, clock: Clock, entity_ids, unit: dict, period: int, lag: int, offset: int, on_change: bool) -> None:
        self.hass, self.clock, self.entity_ids, self.unit = hass, clock, entity_ids, unit
        self.period, self.lag, self.offset, self.on_change = period, lag, offset, on_change
        self.past: list[tuple] = []
        self.shown: tuple | None = None
        self.measured_at = 0.0

    def step(self, values: tuple) -> None:
        self.past.append(values)
        del self.past[: -(self.lag + 1)]
        if (int(self.clock.t) + self.offset) % self.period and self.shown is not None:
            return
        if self.on_change and self.past[0] == self.shown:
            return
        self.shown, self.measured_at = self.past[0], max(self.clock.t - self.lag, 0)
        for entity_id, value in zip(self.entity_ids, self.shown):
            self.clock.report(self.hass, entity_id, round(value, 1), self.unit)


class Car:
    """The car as the site sees its coordinator, with its engine's own site_clamp, its charger and what it really draws."""

    def __init__(self, house: House, name: str, priority: int, rng: random.Random, seconds: int) -> None:
        self.house, self.name, self.prefix, self.site_priority = house, name, name, priority
        self.entry = SimpleNamespace(entry_id=name)
        self.site_phase_order = "L1-L2-L3"
        self.attributes, self.signal = {}, f"lag_{name}"
        self.start = rng.randint(30, seconds // 2)
        self.phases = rng.choice([1, 3, 3])
        self.end = self.start + rng.randint(400, seconds)
        self.delay, self.ramp = rng.choice([2, 5, 10, 20, 40]), rng.choice([1.0, 4.0, 16.0])  # s to the first current, A/s
        self.most = rng.choice([16.0, 16.0, 10.0])
        self.late = rng.choice([0, 0, 0, 60, 200])  # a car that waits before it takes anything
        self.sensor = Sensor(
            house.hass, house.clock, [f"sensor.{name}_power"], WATTS,
            rng.choice([1, 2, 5, 10, 30]), rng.choice([0, 0, 2, 5]), rng.randint(0, 29), rng.random() < 0.3,
        )
        self.pauses: list[tuple[int, int]] = []  # the car stops and resumes by itself
        self.taper: tuple[int, int] | None = None  # it takes less and less from a second on, down to 5 A after so many
        self.status_lag = 0
        if house.hard:
            self._make_hard(random.Random(f"hard{house.seed}{name}"), rng_seconds=seconds)
        self.config = const.build_config({
            **const.default_options(), "charging_phases": float(self.phases), "charging_max_amp": 16.0, "power_voltage": VOLT,
            "charging_single_phase_min_amp": 6.0, "charging_single_phase_max_amp": 16.0, "charging_three_phase_min_amp": 6.0,
            "charger_power_entity_id": f"sensor.{name}_power", "status_entity_id": f"sensor.{name}_status",
        })
        self.engine = CJPEngine(self.config, f"lag_{name}", {})
        self.given = [0, 0, 0]  # the charger's phases
        self.amp_seconds = 0.0
        self.shown_status: list[str] = []
        self.changes: list[tuple] = []
        self.draw = [0.0, 0.0, 0.0]
        self.begins: float | None = None
        self.jobs: list[float] = []

    def _make_hard(self, rng: random.Random, rng_seconds: int) -> None:
        """A charger that reports as rarely as every 2 minutes, a car that pauses, resumes and tapers by itself, one phase or three."""
        self.sensor.period, self.status_lag = rng.choice([5, 10, 30, 60, 120]), rng.choice([0, 2, 5, 30])
        self.phases = rng.choice([1, 3]) if self.name == "b" else rng.choice([1, 3, 3])
        self.site_phase_order = rng.choice(["L1-L2-L3", "L2-L3-L1"])
        for _ in range(rng.choice([0, 1, 2])):
            begins = rng.randint(self.start, rng_seconds)
            self.pauses.append((begins, begins + rng.randint(30, 400)))
        if rng.random() < 0.4:
            self.taper = (rng.randint(self.start, rng_seconds), rng.randint(200, 900))

    def canonical_status(self, value):
        return value

    def job(self) -> None:
        self.jobs.append(self.house.clock.t + 1)

    async_site_recalculate = async_site_limit = job

    def calculate(self) -> None:
        now, site = self.house.clock.t, self.house.site
        due, self.jobs = [at for at in self.jobs if at <= now], [at for at in self.jobs if at > now]
        if not due:
            return
        wish = [16.0] * self.phases + [0] * (3 - self.phases) if self.start <= now < self.end else [0, 0, 0]
        self.engine._snap = SimpleNamespace(site=site.snapshot_for(self, self.house.clock.wall().replace(tzinfo=None)))
        given = [int(amps) for amps in self.engine.site_clamp(wish)]
        self.house.judge(self, given)
        if any(wish) and any(self.given) and not any(given):
            self.house.judge_stop(self)
        site.update_from_result(self, {"reservation": {}, "request": given, "wish": [int(amps) for amps in wish], "urgent": False})
        if given != self.given:
            self.given = given
            self.changes.append((now + self.house.follow, given))

    def status(self) -> str:
        """What the charger's status shows: status_lag seconds late."""
        self.shown_status.append("charging" if any(self.draw) else "ready_to_charge")
        del self.shown_status[: -(self.status_lag + 1)]
        return self.shown_status[0]

    def grid(self, amps: list) -> list[float]:
        """The charger's phases as grid phases."""
        return self.house.site.to_grid(self, amps)

    def drive(self) -> None:
        now = self.house.clock.t
        most = self.most
        if self.taper is not None and now > self.taper[0]:
            most = max(most - (most - 5.0) * (now - self.taper[0]) / self.taper[1], 5.0)
        if any(begins <= now < ends for begins, ends in self.pauses):
            most = 0.0
        aim = [min(float(amps), most) for amps in next((given for at, given in reversed(self.changes) if at <= now), [0, 0, 0])]
        if not any(aim):
            self.draw, self.begins = [0.0, 0.0, 0.0], None
            return
        if self.begins is None:
            self.begins = now + self.delay
        if now >= self.begins + self.late:
            self.draw = [min(amps + self.ramp, top) if top > amps else top for amps, top in zip(self.draw, aim)]
            self.amp_seconds += sum(self.draw)


class House:
    """One house by its seed: loads that come and go on each phase, 1 or 2 cars, and maybe a home battery."""

    def __init__(self, hass: HomeAssistant, clock: Clock, seed: int, cars: int, battery: bool, seconds: int = 3000, hard: bool = False) -> None:
        rng = random.Random(seed)
        self.hass, self.clock, self.seed, self.hard = hass, clock, seed, hard
        self.loads = _loads(random.Random(f"load{seed}"), seconds)
        self.site = CJPSite(hass, make_site_entry(
            fuse_l1=FUSE, fuse_l2=FUSE, fuse_l3=FUSE, margin=FUSE - LIMIT, **{f"phase_l{i}_entity_id": entity_id for i, entity_id in enumerate(PHASES, 1)}))
        self.meter = Sensor(hass, clock, PHASES, AMPS, rng.choice([1, 2, 5, 10, 15, 30]), rng.choice([0, 0, 2, 5, 10]), rng.randint(0, 29), False)
        self.follow = rng.choice([1, 2, 5])  # s before a charger obeys
        self.cars = [Car(self, name, priority, rng, seconds) for priority, name in enumerate("ab"[:cars], 1)]
        self.battery = Battery(random.Random(f"battery{seed}")) if battery else None
        self.past: list[list[float]] = []  # the house without the cars, each second
        self.most: list[float] = []  # the highest phase, each second
        self.needless: list[tuple] = []  # (second, car): stopped although there was room for its lowest current
        self.wrong: list[tuple] = []  # (second, car, grid phase, A given above the room there was)

    def judge(self, car: Car, given: list) -> None:
        """What the car was given above the room there was when the phase sensors measured (their lag is nobody's fault here), less
        what the cars ahead of it draw or are shown to draw. What it had already is not a new current."""
        house = self.past[int(self.meter.measured_at)]
        room = [LIMIT - amps for amps in house]
        for other in self.cars:
            if other.site_priority < car.site_priority:
                shown = other.sensor.shown[0] / VOLT / max(sum(1 for amps in other.given if amps), 1)
                room = [left - (max(amps, shown) if amps else 0.0) for left, amps in zip(room, other.grid(other.draw))]
        for phase, (new, had, left) in enumerate(zip(car.grid(given), car.grid(car.given), room)):
            if new > max(left, had, 0.0) + 0.5:
                self.wrong.append((self.clock.t, car.name, phase, round(new - max(left, had, 0.0), 1)))

    def judge_stop(self, car: Car) -> None:
        """A stop is needless when the charger's first phase had room for 6 A at that moment (1 A for the noise), beside the house and what
        the cars ahead really draw."""
        ahead = [other.grid(other.draw) for other in self.cars if other.site_priority < car.site_priority]
        room = [LIMIT - amps - sum(draw[phase] for draw in ahead) for phase, amps in enumerate(self.past[-1])]
        if self.site.to_charger(car, room)[0] >= 7:
            self.needless.append((self.clock.t, car.name))

    async def run(self, until: int) -> None:
        for car in self.cars:
            self.clock.report(self.hass, f"sensor.{car.name}_status", "ready_to_charge")
            self.site.register(car)
        for second in range(until):
            self.clock.t = float(second)
            for car in self.cars:
                car.drive()
            house = self.loads[second]
            if self.battery is not None:
                house = [a + b for a, b in zip(house, self.battery.step(second, house, self.meter.shown or (0.0, 0.0, 0.0)))]
            self.past.append(house)
            draws = [car.grid(car.draw) for car in self.cars]
            total = tuple(round(max(amps + sum(draw[i] for draw in draws), 0.0), 1) for i, amps in enumerate(house))
            self.most.append(max(total))
            self.meter.step(total)
            for car in self.cars:
                status = car.status()
                if second % 60 == 0 or self.hass.states.get(f"sensor.{car.name}_status").state != status:
                    self.clock.report(self.hass, f"sensor.{car.name}_status", status)
                car.sensor.step((sum(car.draw) * VOLT,))
            if second == 0:
                await self.site.async_start()
            self.clock.run_timers()
            for car in self.cars:
                if second % 300 == 0 or second in (car.start, car.end):
                    car.job()  # its own calculation every 5 minutes, and when its plan changes
            for car in self.cars:
                car.calculate()
        await self.site.async_stop()


def _loads(rng: random.Random, seconds: int) -> list[list[float]]:
    """A base load per phase and appliances of 4-12 A that come and go."""
    rows = []
    base = [rng.uniform(0.5, 5) for _ in range(3)]
    extra = [[0.0, 0] for _ in range(3)]
    noise = [0.0, 0.0, 0.0]
    for second in range(seconds):
        for phase in range(3):
            if extra[phase][1] <= second:
                on = rng.random() < 0.5
                extra[phase] = [rng.uniform(4, 12) if on else 0.0, second + rng.randint(40, 700)]
        if second % 7 == 0:
            noise = [rng.uniform(-0.3, 0.3) for _ in range(3)]
        rows.append([max(base[phase] + extra[phase][0] + noise[phase], 0.0) for phase in range(3)])
    return rows


class Battery:
    """A home battery that charges from the grid (within what the meter shows), covers the house or rests, at random."""

    def __init__(self, rng: random.Random) -> None:
        self.rng, self.mode, self.until, self.amps = rng, "rest", rng.randint(30, 400), 0.0

    def step(self, second: int, house: list[float], meter: tuple) -> list[float]:
        if second >= self.until:
            self.mode, self.until = self.rng.choice(["charge", "discharge", "rest"]), second + self.rng.randint(60, 600)
            self.amps = max(min(10.0, LIMIT - max(meter)), 0.0) if self.mode == "charge" else 0.0
        if self.mode == "charge" and max(meter) > LIMIT and second % 5 == 0:
            self.amps = max(self.amps - (max(meter) - LIMIT), 0.0)
        return [-min(amps, 8.0) for amps in house] if self.mode == "discharge" else [self.amps] * 3
