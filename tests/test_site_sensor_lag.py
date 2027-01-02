"""Load balancing with phase sensors: the chargers' power sensors and the phase sensors report at different times.

What a car draws is taken off the phase sensors to get the house. A charger that shows its car's current before the phase
sensors do (or still shows it after they show it gone) makes the house look smaller than it is, and a car would be given
current that the main fuse does not have."""
from __future__ import annotations

import pytest

from homeassistant.core import HomeAssistant

from custom_components.cable_juice_planner.const import CONF_CIRCUITS
from custom_components.cable_juice_planner.site import HELD_CHECK_SECONDS, OVERLOAD_THROTTLE, RAMP_UP, SHOWN_SECONDS, STALE_SECONDS, CJPSite

from .conftest import make_site_entry
from .site_sensor_lag import AMPS, FUSE, PHASES, WATTS, Clock, House
from .site_helpers import POWER_A, POWER_B, STATUS_A, STATUS_B, FakeCar, _live_a, _live_b, _powered, _wish

FULL = [16, 16, 16]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    clock.patch(monkeypatch.setattr)
    return clock


class Home:
    """Fuse 25 A less 1 A margin (24 A), two 3-phase cars (a first), and sensors that report when the test says so."""

    def __init__(self, hass: HomeAssistant, clock: Clock, **options) -> None:
        self.hass, self.clock = hass, clock
        self.cars = {"a": _powered(FakeCar("a", 1), POWER_A, STATUS_A), "b": _powered(FakeCar("b", 2), POWER_B, STATUS_B)}
        self.options = options
        self.site = self.new_site()

    def new_site(self) -> CJPSite:
        site = CJPSite(self.hass, make_site_entry(
            fuse_l1=25, fuse_l2=25, fuse_l3=25, margin=1, **self.options, **{f"phase_l{i}_entity_id": entity_id for i, entity_id in enumerate(PHASES, 1)}))
        self.site = site
        return site

    def register(self) -> None:
        for car in self.cars.values():
            self.site.register(car)

    def meter(self, amps: float, age: float = 0) -> None:
        for entity_id in PHASES:
            self.clock.report(self.hass, entity_id, amps, AMPS, age)

    def charger(self, name: str, amps: float, age: float = 0, phases: int = 3) -> None:
        """The charger's power sensor and its status."""
        power, status = {"a": (POWER_A, STATUS_A), "b": (POWER_B, STATUS_B)}[name]
        self.clock.report(self.hass, power, amps * phases * 230, WATTS, age)
        self.clock.report(self.hass, status, "charging" if amps else "ready_to_charge")

    def at(self, second: float) -> None:
        self.clock.t = float(second)
        self.clock.run_timers()

    def give(self, name: str, request: list, wish: list | None = None) -> None:
        self.site.update_from_result(self.cars[name], _wish(request, wish or request))

    @property
    def live_a(self) -> list[float]:
        return _live_a(self.site, self.cars)

    @property
    def live_b(self) -> list[float]:
        return _live_b(self.site, self.cars)


@pytest.fixture
async def home(hass: HomeAssistant, clock: Clock):
    """Nothing is charging and every sensor has said so for a while."""
    home = Home(hass, clock)
    home.charger("a", 0)
    home.charger("b", 0)
    home.meter(3)
    home.register()
    assert home.live_a == [21.0] * 3
    home.at(100)
    home.charger("a", 0)
    home.charger("b", 0)
    home.meter(3)
    yield home
    await home.site.async_stop()


async def test_what_a_car_began_to_draw_is_not_taken_off_a_meter_that_does_not_show_it(home: Home) -> None:
    """The house uses 10 A and car a begins to charge: its charger shows 16 A before the phase sensors do. Car b must not be
    given the 8 A that a house of 0 A would leave: with a's 16 A and the house's 10 A nothing is left."""
    home.meter(10)
    home.give("a", FULL)
    home.at(105)
    home.charger("a", 16)
    assert home.live_b == [0.0] * 3
    # the meter shows both: still nothing
    home.at(126)
    home.meter(26)
    assert home.live_b == [0.0] * 3


async def test_a_raise_of_the_only_car_counts_the_house_the_meter_showed(home: Home) -> None:
    """14 A of house; the car was given 10 A and draws it, the meter is from before that. The house is not 4 A."""
    home.meter(14)
    home.give("a", [10] * 3, FULL)
    home.at(105)
    home.charger("a", 10)
    assert home.live_a == [10.0] * 3
    home.at(130)
    home.meter(24)
    assert home.live_a == [10.0] * 3


async def test_a_charger_that_still_shows_the_current_from_before_a_cut_gives_no_raise(home: Home) -> None:
    """The car charges 16 A beside 8 A of house, the house rises to 13 A and the car is cut to 11 A. The meter shows the cut
    before the charger's sensor does: the house is 13 A, not the 8 A that 24 - 16 A says."""
    home.give("a", FULL)
    home.charger("a", 16)
    home.at(200)
    home.meter(24)
    home.charger("a", 16)
    assert home.live_a == [16.0] * 3
    home.at(210)
    home.meter(29)
    assert home.live_a == [11.0] * 3
    home.give("a", [11] * 3, FULL)
    home.at(216)
    home.meter(24)
    assert home.live_a == [11.0] * 3
    home.at(219)
    home.charger("a", 11)  # the charger's sensor follows
    assert home.live_a == [11.0] * 3
    home.at(245)
    home.meter(24)
    assert home.live_a == [11.0] * 3


async def test_a_charger_that_does_not_follow_a_cut_is_believed_when_it_reports_again(home: Home) -> None:
    """It keeps drawing 16 A of the 11 A it was given: a reading taken well after the cut is no old one."""
    home.give("a", FULL)
    home.charger("a", 16)
    home.at(200)
    home.meter(24)
    home.charger("a", 16)
    assert home.live_a == [16.0] * 3
    home.give("a", [11] * 3, FULL)
    home.at(200 + SHOWN_SECONDS)
    home.charger("a", 16)
    home.meter(24)
    assert home.live_a == [11.0] * 3  # a raise waits for a meter reading that surely shows it
    home.at(200 + 2 * SHOWN_SECONDS)
    home.charger("a", 16)
    home.meter(24)
    assert home.live_a == [16.0] * 3  # the house is 8 A


async def test_a_charger_that_reports_every_two_minutes_gives_no_raise_after_a_cut(home: Home) -> None:
    """Cut from 16 to 11 A beside 13 A of house; the charger's reading of 16 A is from before the cut for up to two minutes. And the car
    is not calculated again and again meanwhile: nothing has changed."""
    home.give("a", FULL)
    home.charger("a", 16)
    home.at(200)
    home.charger("a", 16)
    home.at(210)
    home.meter(29)
    home.give("a", [11] * 3, FULL)
    before = home.cars["a"].recalculated
    for second in range(212, 319):
        home.at(second)
        home.meter(24)
        if second % 5 == 0:
            assert home.live_a == [11.0] * 3, second
            home.give("a", [11] * 3, FULL)
    assert home.cars["a"].recalculated == before
    home.at(320)
    home.charger("a", 11)
    for second in range(320, 360):
        home.at(second)
        home.meter(24)
    assert home.live_a == [11.0] * 3
    assert home.cars["a"].recalculated <= before + 1


async def test_current_a_car_has_is_only_cut_by_what_the_meter_shows(home: Home) -> None:
    """The meter's 20 A from before the car began may be all house: it takes nothing from the car, the next reading does."""
    home.give("a", FULL)
    home.meter(20)
    home.at(105)
    home.charger("a", 16)
    assert home.live_a == [16.0] * 3
    home.at(107)
    home.meter(36)
    assert home.live_a == [4.0] * 3


async def test_a_raise_that_was_held_back_comes_when_the_meter_surely_shows_the_draw(home: Home) -> None:
    """3 A of house: 5 A are left for b beside a's 16 A. It is not given them while a's draw may not be in the meter, and is
    calculated again as soon as it is, not first at its next run."""
    home.give("a", FULL)
    home.at(105)
    home.charger("a", 16)
    home.at(106)
    home.meter(19)
    assert home.live_b == [0.0] * 3
    home.give("b", [0, 0, 0], [8, 8, 8])
    before = home.cars["b"].recalculated
    for second in range(107, 105 + SHOWN_SECONDS):
        home.at(second)
        home.meter(19)
    assert home.live_b == [0.0] * 3
    assert home.cars["b"].recalculated == before + 1  # 15 s after a's own change, as before
    for second in range(105 + SHOWN_SECONDS, 105 + SHOWN_SECONDS + 4):
        home.meter(19)
        home.at(second)
    assert home.cars["b"].recalculated == before + 2
    assert home.live_b == [5.0] * 3
    # 5 A of the 8 A it wants is all there is: nothing more to wait for
    home.give("b", [5, 5, 5], [8, 8, 8])
    for second in range(130, 300):
        home.at(second)
    assert home.cars["b"].recalculated == before + 2


async def test_a_draw_that_swings_is_not_counted_twice_and_asks_for_no_calculations(home: Home) -> None:
    """Car a swings between 10 and 16 A every 15 s and the meter follows at once: b keeps the 5 A it has, a new current at a's
    peak waits, and nobody is calculated again and again. The raise comes when a draws the same for a while."""
    home.give("a", FULL)
    home.charger("a", 16)
    home.at(200)
    home.charger("a", 16)
    home.meter(19)
    assert home.live_b == [5.0] * 3
    home.give("b", [5, 5, 5], [8, 8, 8])

    def swing(turn: int) -> int:
        amps = 10 if turn % 2 else 16
        home.at(210 + turn * 15)
        home.charger("a", amps)
        home.meter(3 + amps)
        return amps

    for turn in range(10):
        amps = swing(turn)
        assert home.live_b == [24.0 - 3 - amps] * 3, turn
    before = home.cars["b"].recalculated
    home.give("b", [0, 0, 0])
    swing(10)
    assert home.live_b == [0.0] * 3
    home.give("b", [0, 0, 0], [8, 8, 8])
    for turn in range(11, 21):
        swing(turn)
    assert home.cars["b"].recalculated == before
    for second in range(511, 511 + SHOWN_SECONDS + HELD_CHECK_SECONDS + 1):
        home.at(second)
        home.meter(19)
    assert home.cars["b"].recalculated == before + 1
    assert home.live_b == [5.0] * 3


async def test_a_car_on_standby_holds_nothing_back(home: Home) -> None:
    """A charger that goes from 0 to 300 W on three phases (0.4 A) is no car that starts."""
    home.at(105)
    home.charger("a", 300 / 690)
    assert home.live_b == pytest.approx([21.0] * 3)
    assert not home.site._kept_back


async def test_a_draw_is_noted_when_the_charger_reports_it(hass: HomeAssistant, home: Home) -> None:
    """Between two calculations, not first at the next one: then the meter has shown it for long."""
    home.give("a", FULL)
    home.at(105)
    home.charger("a", 16)
    await hass.async_block_till_done()
    home.at(140)
    home.meter(19)
    assert home.live_b == [5.0] * 3


async def test_a_meter_that_only_reports_changes_is_waited_for_no_longer_than_it_counts(home: Home) -> None:
    """The reading of 19 A came 2 s after a's start and does not change: it may be from before, so b waits. After 5 minutes it is
    no reading any more, as before."""
    home.give("a", FULL)
    home.at(105)
    home.charger("a", 16)
    home.at(107)
    home.meter(19)
    assert home.live_b == [0.0] * 3
    home.at(107 + STALE_SECONDS + 1)
    home.charger("a", 16)
    assert not home.site._metered()
    # the house of the last reading: 3 A by both sensors, the draw the meter does not show taken into account
    assert home.live_b == [5.0] * 3


async def test_a_reload_knows_what_the_cars_drew(home: Home) -> None:
    """Changing a setting reloads load balancing: a car that has charged for long holds nothing back, one that just began does."""
    home.give("a", FULL)
    home.charger("a", 16)
    home.at(200)
    home.charger("a", 16)
    home.meter(19)
    assert home.live_b == [5.0] * 3
    await home.site.async_stop()
    home.new_site()
    home.register()
    assert home.live_b == [5.0] * 3
    # a new draw right before the reload
    home.give("a", [10] * 3)
    home.at(300)
    home.charger("a", 10)
    home.meter(13)
    home.give("a", FULL)
    home.at(310)
    home.charger("a", 16)
    home.meter(13)  # still without the last 6 A
    assert home.live_b == [5.0] * 3  # not the 8 A of an empty house
    await home.site.async_stop()
    home.new_site()
    home.register()
    assert home.live_b == [5.0] * 3


async def test_after_a_restart_a_charging_car_keeps_its_current(hass: HomeAssistant, clock: Clock) -> None:
    """Nothing is known of before the start. Car a draws 16 A beside 4 A of house: it keeps them, and b waits until the meter
    surely holds them."""
    home = Home(hass, clock)
    home.charger("a", 16)
    home.charger("b", 0)
    home.meter(20)
    home.register()
    assert home.live_a == [16.0] * 3
    assert home.live_b == [0.0] * 3
    home.at(SHOWN_SECONDS + 1)
    home.meter(20)
    assert home.live_a == [20.0] * 3
    assert home.live_b == [4.0] * 3
    await home.site.async_stop()


async def test_the_house_that_is_kept_for_a_meter_that_stops_is_the_real_one(home: Home) -> None:
    """The house shown (and kept when the phase sensors stop reporting) does not drop to 0 A because a car began."""
    home.meter(10)
    assert home.live_a == [14.0] * 3
    home.give("a", FULL)
    home.at(105)
    home.charger("a", 16)
    assert home.live_b == [0.0] * 3
    assert home.site.house_now == [10.0] * 3
    home.at(105 + STALE_SECONDS)
    home.charger("a", 16)
    assert not home.site._metered()
    assert home.site._house() == [10.0] * 3


async def test_the_other_car_stopping_does_not_hide_a_car_that_began(home: Home) -> None:
    """a stops its 16 A and b begins its 16 A at the same time: together they draw the same, but each phase reading has only one
    of them for sure."""
    home.give("a", FULL)
    home.charger("a", 16)
    home.at(200)
    home.charger("a", 16)
    home.meter(26)
    assert home.site._house() == [10.0] * 3
    home.give("a", [0, 0, 0])
    home.give("b", FULL)
    home.at(204)
    home.charger("a", 0)
    home.charger("b", 16)
    home.meter(10)  # a is gone, b is not there yet
    assert home.live_a == [14.0] * 3


async def test_a_car_that_stopped_by_itself_is_not_taken_off_the_meter(hass: HomeAssistant, home: Home) -> None:
    """a is full: its status and the meter (14 A of house) say so, its power sensor still shows 16 A. The house is not 0 A. The power
    sensor is believed again when it reports after that: a full car that heats itself draws current."""
    home.give("a", FULL)
    home.charger("a", 16)
    home.at(200)
    home.charger("a", 16)
    home.meter(30)
    assert home.site._house() == [14.0] * 3
    home.give("a", [10] * 3, FULL)
    home.at(230)
    home.charger("a", 10)
    home.at(300)
    home.clock.report(hass, STATUS_A, "completed")
    home.meter(14)
    assert home.live_a == [10.0] * 3  # not the 20 A of a house of 4 A
    home.give("a", [0, 0, 0], FULL)
    home.at(330)
    home.clock.report(hass, POWER_A, 3 * 10 * 230, WATTS)
    home.meter(24)
    assert home.live_a == [0.0] * 3  # not sure yet
    home.at(330 + SHOWN_SECONDS)
    home.meter(24)
    assert home.live_a == [10.0] * 3


async def test_a_car_given_current_again_right_after_a_cut_has_not_started_because_of_an_old_reading(home: Home) -> None:
    """b draws 16 A beside 8 A of house, the house rises to 14 A, b is stopped and given 16 A again 5 s later. Its charger reports every two
    minutes and still shows the 16 A from before: the phase sensors' 14 A are all house, and a gets 10 A, not 24 A."""
    home.give("b", FULL)
    home.charger("b", 16)
    home.at(200)
    home.charger("b", 16)
    home.meter(24)
    assert home.live_a == [16.0] * 3
    home.at(210)
    home.meter(30)
    home.give("b", [0, 0, 0], FULL)
    home.site._note_draws()
    home.at(215)
    home.meter(14)
    home.give("b", FULL)
    home.site._note_draws()
    for second in range(216, 320):
        home.at(second)
        home.meter(14)
        if second % 5 == 0:
            assert home.live_a == [10.0] * 3, second
    # its sensor reports again: it did not start
    home.charger("b", 0)
    assert home.live_a == [10.0] * 3


async def test_a_car_that_starts_right_after_it_was_plugged_in_is_seen(hass: HomeAssistant, home: Home) -> None:
    """Its status said ready 5 s before its charger showed 16 A: nothing was stopped, so that is a new reading and not an old one.
    The meter shows it well after, and b gets the 5 A that are left although a's sensor only reports changes."""
    home.give("a", FULL)
    home.clock.report(hass, STATUS_A, "disconnected")
    home.at(105)
    home.clock.report(hass, STATUS_A, "ready_to_charge")
    home.at(110)
    home.charger("a", 16)
    home.site._note_draws()
    home.at(140)
    home.meter(19)
    assert home.live_b == [5.0] * 3


async def test_a_car_that_starts_before_its_status_says_so_is_seen(hass: HomeAssistant, home: Home) -> None:
    """Its status still says ready for 5 s after its charger showed 16 A, and the draw is noted again meanwhile: still nothing was stopped."""
    home.give("a", FULL)
    home.site._note_draws()
    home.at(104)
    home.clock.report(hass, STATUS_A, "disconnected")
    home.at(105)
    home.clock.report(hass, STATUS_A, "ready_to_charge")
    home.at(110)
    home.clock.report(hass, POWER_A, 3 * 16 * 230, WATTS)
    home.site._note_draws()
    home.at(112)
    home.site._note_draws()
    home.at(115)
    home.clock.report(hass, STATUS_A, "charging")
    home.site._note_draws()
    home.at(140)
    home.meter(19)
    assert home.live_b == [5.0] * 3


async def test_a_status_that_stops_for_a_moment_does_not_make_an_old_reading_new(hass: HomeAssistant, home: Home) -> None:
    """b says that it is full, and that it charges again 5 s later, while its power sensor still shows the 16 A from before."""
    home.give("b", FULL)
    home.charger("b", 16)
    home.at(200)
    home.charger("b", 16)
    home.meter(30)
    home.site._note_draws()
    home.at(205)
    home.clock.report(hass, STATUS_B, "completed")
    home.site._note_draws()
    home.at(210)
    home.clock.report(hass, STATUS_B, "charging")
    home.site._note_draws()
    home.at(240)
    home.meter(14)
    assert home.live_a == [10.0] * 3  # the house is 14 A


async def test_a_cut_right_after_a_restart_is_a_cut(hass: HomeAssistant, clock: Clock) -> None:
    """The car was given nothing by this instance yet: what it drew is what it had."""
    home = Home(hass, clock)
    home.charger("a", 16)
    home.charger("b", 0)
    home.meter(24)
    home.register()
    home.site._note_draws()
    home.at(30)
    home.meter(29)
    assert home.live_a == [11.0] * 3
    home.give("a", [11] * 3, FULL)
    home.at(55)
    home.meter(24)  # the cut shows, the charger still says 16 A
    assert home.live_a == [11.0] * 3
    await home.site.async_stop()


async def test_a_cut_right_before_a_reload_is_still_a_cut(home: Home) -> None:
    home.give("a", FULL)
    home.charger("a", 16)
    home.at(200)
    home.charger("a", 16)
    home.at(210)
    home.meter(29)
    home.give("a", [11] * 3, FULL)
    await home.site.async_stop()
    home.new_site()
    home.register()
    for second in (240, 280):
        home.at(second)
        home.meter(24)
        assert home.live_a == [11.0] * 3, second


async def test_a_car_that_was_disabled_for_long_brings_no_old_notes(home: Home) -> None:
    """a charged when load balancing was reloaded without it, and comes back an hour later as it begins to charge again. What it was given
    counts as before, but not that it drew 16 A then: the phase sensors' 10 A are all house."""
    home.give("a", FULL)
    home.charger("a", 16)
    home.at(200)
    home.charger("a", 16)
    home.meter(26)
    assert home.live_b == [0.0] * 3
    await home.site.async_stop()
    home.new_site()
    home.site.register(home.cars["b"])
    home.at(200 + 3600)
    home.charger("a", 16)
    home.charger("b", 0)
    home.meter(10)  # does not show it yet
    home.site.register(home.cars["a"])
    entry_id = home.cars["a"].entry.entry_id
    assert home.site.requests[entry_id] == FULL and entry_id in home.site.wishes
    assert home.live_b == [0.0] * 3  # not 8 A


async def test_a_held_car_that_is_gone_is_not_calculated(home: Home) -> None:
    home.give("a", FULL)
    assert home.live_b == [5.0] * 3
    home.give("b", [5] * 3, FULL)
    assert home.site._held
    before = home.cars["b"].recalculated
    del home.site.members[home.cars["b"].entry.entry_id]
    _watch(home, 101, 230)
    assert not home.site._held and home.cars["b"].recalculated == before


async def test_the_plan_does_not_know_the_house_before_both_sensors_have_told_it(hass: HomeAssistant, clock: Clock) -> None:
    """After a start without a house forecast the first reading may all be house (20 A) or hold the car's 16 A. The plan counts the
    20 A, so what it lacks is missing data and not a real shortfall, until both sensors agree on the house."""
    home = Home(hass, clock)
    home.charger("a", 16)
    home.charger("b", 0)
    home.meter(20)
    home.register()
    first = home.site.snapshot_for(home.cars["a"], clock.wall().replace(tzinfo=None))
    assert first["house_unknown"] is True
    assert list(first["hour_capacity"].values())[1] == [4.0] * 3
    home.at(SHOWN_SECONDS + 1)
    home.meter(20)
    then = home.site.snapshot_for(home.cars["a"], clock.wall().replace(tzinfo=None))
    assert then["house_unknown"] is False
    assert list(then["hour_capacity"].values())[1] == [20.0] * 3
    await home.site.async_stop()


async def test_a_phase_that_reports_late_holds_back_by_itself(home: Home) -> None:
    """a began at 105 s. The meters of L1 and L2 surely show it, the one of L3 is from 110 s."""
    home.give("a", FULL)
    home.at(105)
    home.charger("a", 16)
    home.at(130)
    for entity_id in PHASES[:2]:
        home.clock.report(home.hass, entity_id, 19, AMPS)
    home.clock.report(home.hass, PHASES[2], 7, AMPS, age=20)
    assert home.live_b == [5.0, 5.0, 1.0]


async def test_a_charger_on_its_own_meter_holds_nothing_back(home: Home) -> None:
    """The phase sensors never show it: its draw is no part of the house, whenever it began."""
    home.cars["a"].site_in_phase_meter = False
    home.give("a", [10] * 3)
    home.at(105)
    home.charger("a", 10)
    assert home.live_b == [24.0 - 3 - 10] * 3
    assert not home.site._kept_back


async def test_another_car_on_a_shared_charger_keeps_what_the_charger_drew(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    """a and b share a charger, and its car changes from a to b while it draws 10 A: the meter has shown those 10 A for long, so
    nothing is held back; and a draw that begins after the change is."""
    site = home.site
    active = ["a"]
    monkeypatch.setattr(site, "_charger_group", lambda car: "shared")
    monkeypatch.setattr(site, "_counted_members", lambda: [home.cars[active[0]]])
    monkeypatch.setattr(site, "_unknown_phases", lambda car: False)
    home.cars["b"].config["charger"]["entity_ids"] = dict(home.cars["a"].config["charger"]["entity_ids"])
    home.give("a", [10] * 3)
    home.charger("a", 10)
    home.at(200)
    home.charger("a", 10)
    home.meter(13)
    assert home.live_a == [21.0] * 3
    active[0] = "b"
    home.give("a", [0, 0, 0])
    home.give("b", [10] * 3, FULL)
    assert home.live_b == [21.0] * 3
    home.at(210)
    home.charger("a", 16)
    home.meter(17)  # 7 A of house now, without the 6 A more that the charger shows
    assert home.live_b == [17.0] * 3  # not the 23 A of a house of 1 A


async def test_island_operation_does_not_ask_the_grid_meter(hass: HomeAssistant, clock: Clock) -> None:
    """Without the grid the meter shows nothing: the chargers' sensors count, and no draw waits to be shown."""
    home = Home(hass, clock, grid_available_entity_id="binary_sensor.grid", offgrid_limit=17)
    clock.report(hass, "binary_sensor.grid", "off")
    home.site._read_grid()
    home.charger("a", 0)
    home.charger("b", 0)
    home.meter(0)
    home.register()
    home.give("a", [10] * 3)
    home.at(5)
    home.charger("a", 10)
    assert home.site.islanded()
    assert home.live_b == [6.0] * 3  # 17 A less the margin, less a
    assert not home.site._kept_back
    await home.site.async_stop()


# --------------------------------------------------------------------------- #
# What a car ahead was just given counts as used for 2 minutes (user choice)
# --------------------------------------------------------------------------- #


def _watch(home: Home, first: int, last: int, meter: float = 3) -> None:
    """Every second from first to last: the meter reports, and the chargers every 30 s."""
    for second in range(first, last + 1):
        home.at(second)
        home.meter(meter)
        if second % 30 == 0:
            for entity_id in (POWER_A, POWER_B, STATUS_A, STATUS_B):
                state = home.hass.states.get(entity_id)
                home.clock.report(home.hass, entity_id, state.state, dict(state.attributes))


async def test_the_car_behind_waits_two_minutes_for_current_the_car_ahead_does_not_draw(home: Home) -> None:
    """a is given 16 A beside 3 A of house and draws nothing. b gets the 5 A left, and the rest 120 s later: calculated then,
    once, and not first at its next run."""
    home.give("a", FULL)
    assert home.live_b == [5.0] * 3
    home.give("b", [5] * 3, FULL)
    _watch(home, 101, 119 + 100)
    assert home.live_b == [5.0] * 3
    home.give("b", [5] * 3, FULL)
    before = home.cars["b"].recalculated
    _watch(home, 220, 222)
    assert home.cars["b"].recalculated == before + 1
    assert home.live_b == [21.0] * 3
    home.give("b", FULL)
    _watch(home, 223, 400)
    assert home.cars["b"].recalculated == before + 1


async def test_only_the_part_a_car_was_raised_by_waits(home: Home) -> None:
    """a draws 6 A of the 10 A it has had for long (4 A are b's) and is raised to 16 A: the 6 A more are kept for it."""
    home.give("a", [10] * 3)
    home.charger("a", 6)
    _watch(home, 101, 260, meter=9)
    assert home.live_b == [15.0] * 3
    home.give("a", FULL)
    assert home.live_b == [9.0] * 3
    home.charger("a", 16)  # it draws all of it: nothing to keep, and the usual room
    _watch(home, 261, 290, meter=19)
    assert home.live_b == [5.0] * 3


async def test_current_the_car_behind_has_is_not_cut_before_the_car_ahead_draws(home: Home) -> None:
    home.give("b", FULL)
    home.charger("b", 16)
    _watch(home, 101, 240, meter=19)
    home.give("a", FULL)
    assert home.live_b == [16.0] * 3
    home.at(245)
    home.charger("a", 16)
    home.meter(35)
    assert home.live_b == [5.0] * 3


@pytest.mark.parametrize(
    ("steps", "live", "later"),
    [
        ([6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16], [15, 20, 20, 20], 20),  # the sun rises: after 2 minutes only the last raise is kept
        ([10, 11] * 6, [11, 20, 21, 20], 21),  # clouds: only the ampere that comes and goes
        ([0, 16] * 6, [21, 5, 21, 5], 21),  # on and off
    ],
)
@pytest.mark.parametrize("status", ["ready_to_charge", "completed"])
async def test_a_car_given_the_same_again_and_again_does_not_hold_the_car_behind_for_ever(
    home: Home, steps: list, live: list, later: int, status: str
) -> None:
    """A new value every minute, and a draws none of it: what it was first given 5 minutes ago is b's. A current it was never
    given before is kept for its 2 minutes."""
    home.clock.report(home.hass, STATUS_A, status)
    second = 101
    for turn, amps in enumerate(steps):
        home.give("a", [amps] * 3)
        _watch(home, second, second + 59)
        second += 60
        if turn < 4:
            assert home.live_b == [live[turn]] * 3, turn
        elif turn >= 7:
            assert home.live_b == [later] * 3, turn
    # when it was left alone for a while, what it is given is new again
    home.give("a", [0] * 3)
    _watch(home, second, second + 2 * RAMP_UP)
    home.give("a", FULL)
    assert home.live_b == [5.0] * 3


async def test_a_late_raise_is_kept_as_long_as_the_first_one(home: Home) -> None:
    """a was first given current 290 s before it is raised to 16 A: those 8 A are kept for the whole 2 minutes, and no longer."""
    home.give("a", [6] * 3)
    _watch(home, 101, 250)
    home.give("a", [8] * 3)
    _watch(home, 251, 390)
    assert home.live_b == [21.0] * 3
    home.give("a", FULL)
    for last in (391 + 20, 391 + 60, 390 + RAMP_UP - 1):
        _watch(home, int(home.clock.t) + 1, last)
        assert home.live_b == [13.0] * 3, last
    _watch(home, int(home.clock.t) + 1, 390 + RAMP_UP + 1)
    assert home.live_b == [21.0] * 3


async def test_a_car_that_takes_what_it_is_given_keeps_every_raise(home: Home) -> None:
    """a follows the sun one ampere a minute: the last raise is kept for it also after more than 5 minutes."""
    second = 101
    for amps in range(6, 16):
        home.give("a", [amps] * 3)
        assert home.live_b == [21.0 - amps] * 3, amps
        home.charger("a", amps)
        _watch(home, second, second + 59, meter=3 + amps)
        second += 60


@pytest.mark.parametrize(
    ("status", "age", "live"),
    [("disconnected", 0, 21.0), ("disconnected", STALE_SECONDS + 1, 5.0), ("completed", 0, 5.0), ("off", 0, 5.0), ("awaiting_start", 0, 5.0),
     ("ready_to_charge", 0, 5.0), ("charging", 0, 5.0), ("something_else", 0, 5.0)],
)
async def test_only_a_charger_without_a_car_keeps_nothing(home: Home, status: str, age: float, live: float) -> None:
    """A full car starts again when its charge limit is raised, and "off" is a charger that its automation turns on."""
    home.at(500)
    home.meter(3)
    home.charger("a", 0)
    home.hass.states.async_remove(STATUS_A)
    home.clock.report(home.hass, STATUS_A, status, age=age)
    home.give("a", FULL)
    assert home.live_b == [live] * 3


async def test_a_full_car_that_is_given_nothing_keeps_nothing(home: Home) -> None:
    home.give("a", FULL)
    home.clock.report(home.hass, STATUS_A, "completed")
    assert home.live_b == [5.0] * 3
    home.give("a", [0, 0, 0])
    assert home.live_b == [21.0] * 3


async def test_the_other_cars_of_a_shared_charger_keep_nothing(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    """a is not the car on its charger: what it was given is not drawn there."""
    home.give("a", FULL)
    assert home.live_b == [5.0] * 3
    monkeypatch.setattr(home.site, "_counted_members", lambda: [home.cars["b"]])
    assert home.live_b == [21.0] * 3


async def test_an_urgent_car_keeps_what_it_was_just_given_from_the_others(home: Home) -> None:
    home.site.update_from_result(home.cars["b"], _wish(FULL, FULL, urgent=True))
    assert home.live_a == [5.0] * 3


async def test_a_car_on_its_own_meter_keeps_what_it_was_just_given(home: Home) -> None:
    home.cars["a"].site_in_phase_meter = False
    home.give("a", FULL)
    assert home.live_b == [5.0] * 3
    _watch(home, 101, 221)
    assert home.live_b == [21.0] * 3


async def test_a_reload_knows_what_was_just_given(home: Home) -> None:
    home.give("a", FULL)
    home.at(160)
    home.meter(3)
    await home.site.async_stop()
    home.new_site()
    home.register()
    assert home.live_b == [5.0] * 3
    _watch(home, 161, 221)
    assert home.live_b == [21.0] * 3


async def test_the_home_battery_keeps_its_own_rule(home: Home) -> None:
    """BattMind's share is not touched by what is kept for the cars behind."""
    home.give("a", FULL)
    assert home.live_b == [5.0] * 3
    assert home.site.home_battery_share("battery_first") == [-16.0] * 3
    home.site._given.clear()
    assert home.site.home_battery_share("battery_first") == [-16.0] * 3


# --------------------------------------------------------------------------- #
# Overload: the car that is limited has current on the phase that is above the limit
# --------------------------------------------------------------------------- #


def _limited(home: Home) -> tuple[int, int]:
    return tuple(getattr(car, "limited", 0) for car in home.cars.values())


@pytest.mark.parametrize(
    ("give_a", "give_b", "meter", "limited"),
    [
        (FULL, [16, 0, 0], (20, 28, 20), (1, 0)),  # b charges on L1 only: it can't help L2
        (FULL, [16, 0, 0], (28, 20, 20), (0, 1)),  # the last car on the phase, as always
        (FULL, [16, 0, 0], (28, 28, 20), (0, 1)),  # on one of them
        ([0, 16, 0], [16, 0, 0], (20, 20, 28), (0, 1)),  # none on L3 by what they were given (a wrong phase order?): the last car
        (FULL, [0, 0, 0], (28, 20, 20), (1, 0)),
    ],
)
async def test_an_overload_limits_a_car_with_current_on_that_phase(home: Home, give_a: list, give_b: list, meter: tuple, limited: tuple) -> None:
    home.give("a", give_a)
    home.give("b", give_b)
    for entity_id, amps in zip(PHASES, meter):
        home.clock.report(home.hass, entity_id, amps, AMPS)
    home.site._check_overload()
    assert _limited(home) == limited
    home.site._check_overload()  # throttled: neither the car again nor another one
    assert _limited(home) == limited
    home.clock.t += OVERLOAD_THROTTLE + 1
    home.site._check_overload()
    assert _limited(home) == tuple(2 * times for times in limited)


async def test_an_overload_limits_a_car_on_that_phase_in_island_operation(hass: HomeAssistant, clock: Clock) -> None:
    home = Home(hass, clock, grid_available_entity_id="binary_sensor.grid", offgrid_limit=17)
    clock.report(hass, "binary_sensor.grid", "off")
    home.site._read_grid()
    home.charger("a", 0)
    home.charger("b", 0)
    home.register()
    home.give("a", [0, 16, 0])
    home.give("b", [16, 0, 0])
    home.site._last_overload.clear()
    for car in home.cars.values():
        car.limited = 0
    home.site._limit_on_overload([10.0, 18.0, 0.0])
    assert _limited(home) == (1, 0)
    await home.site.async_stop()


async def test_an_overload_limits_a_car_on_that_phase_of_a_circuit(hass: HomeAssistant, clock: Clock) -> None:
    """Two chargers on one circuit: it changes nothing in which car can help."""
    home = Home(hass, clock, **{CONF_CIRCUITS: [["easee_a", "easee_b"]]})
    home.charger("a", 0)
    home.charger("b", 0)
    home.meter(3)
    home.register()
    home.site.devices.update({"a": {"easee_a"}, "b": {"easee_b"}})
    home.give("a", FULL)
    home.give("b", [8, 0, 0])
    home.site._limit_on_overload([20.0, 20.0, 28.0])
    assert _limited(home) == (1, 0)
    home.site._limit_on_overload([28.0, 20.0, 20.0])
    assert _limited(home) == (1, 1)
    await home.site.async_stop()


# --------------------------------------------------------------------------- #
# What the cars draw, for BattMind
# --------------------------------------------------------------------------- #


def _draws(home: Home) -> dict[str, list[float]]:
    """cars_draw() by the car's letter."""
    letters = {car.entry.entry_id: letter for letter, car in home.cars.items()}
    return {letters[entry_id]: draw for entry_id, draw in home.site.cars_draw().items()}


async def test_cars_draw_is_what_each_chargers_own_sensor_shows(home: Home) -> None:
    assert _draws(home) == {"a": [0.0] * 3, "b": [0.0] * 3}
    home.give("a", FULL)
    home.charger("a", 16)
    assert _draws(home)["a"] == pytest.approx([16.0] * 3) and _draws(home)["b"] == [0.0] * 3  # at once, whatever the phase sensors show
    home.cars["b"].config["charger"]["charging_phases"] = 1
    home.cars["b"].site_phase_order = "L2-L3-L1"
    home.give("b", [10, 0, 0])
    home.charger("b", 10, phases=1)
    assert _draws(home)["a"] == pytest.approx([16.0] * 3) and _draws(home)["b"] == pytest.approx([0.0, 10.0, 0.0])
    # a car on its own meter is not in the phase sensors
    home.cars["a"].site_in_phase_meter = False
    assert set(_draws(home)) == {"b"} and _draws(home)["b"] == pytest.approx([0.0, 10.0, 0.0])


@pytest.mark.parametrize("reading", ["stale", "unavailable", "energy", "none"])
async def test_cars_draw_leaves_out_a_car_that_may_charge_and_shows_no_draw(hass: HomeAssistant, home: Home, reading: str) -> None:
    home.give("a", FULL)
    if reading == "stale":
        home.at(110 + STALE_SECONDS)
        home.charger("b", 0)
    elif reading == "unavailable":
        home.clock.report(hass, POWER_A, "unavailable", WATTS)
    elif reading == "energy":
        home.clock.report(hass, POWER_A, 11040, {"unit_of_measurement": "Wh"})
    else:
        home.cars["a"].config["charger"]["entity_ids"].pop("charger_power_entity_id")
    home.clock.report(hass, STATUS_A, "charging")
    assert _draws(home) == {"b": [0.0] * 3}  # never 0 A for a
    # its status says for sure that it does not charge
    home.clock.report(hass, STATUS_A, "completed")
    assert _draws(home) == {"a": [0.0] * 3, "b": [0.0] * 3}


async def test_cars_draw_leaves_out_cars_whose_phases_are_not_sure_and_never_raises(home: Home, monkeypatch: pytest.MonkeyPatch) -> None:
    home.give("a", FULL)
    home.charger("a", 16)
    home.cars["b"].config["charger"]["entity_ids"]["charger_power_entity_id"] = POWER_A  # one sensor for two chargers
    assert _draws(home) == {}
    home.charger("a", 0.1)  # standby: nothing to be unsure of
    assert all(max(draw) <= 0.5 for draw in _draws(home).values()) and set(_draws(home)) == {"a", "b"}

    def broken() -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(home.site, "_counted_members", broken)
    assert home.site.cars_draw() is None


async def test_cars_draw_without_cars(hass: HomeAssistant, clock: Clock) -> None:
    home = Home(hass, clock)
    assert home.site.cars_draw() == {}
    await home.site.async_stop()


# --------------------------------------------------------------------------- #
# Simulated houses
# --------------------------------------------------------------------------- #

# cars, home battery, seed, seconds: a car was given 2.5-10.9 A too much shortly before the end of each
SEEDS = [
    (2, False, 90, 1320), (2, False, 81, 1260), (2, False, 118, 1600), (2, True, 26, 1200),  # current just given to the car ahead
    (1, False, 141, 660), (1, False, 353, 1560), (1, True, 372, 1260),
    (2, False, 50, 700), (2, False, 366, 740), (2, False, 349, 1200), (2, False, 298, 1250),
    (2, True, 50, 700), (2, True, 379, 860), (2, True, 75, 880),
]
# the same in the hard houses: chargers that report as rarely as every 2 minutes, cars that pause, resume and taper by themselves, one-phase
# cars beside three-phase ones
HARD_SEEDS = [(1, False, 40, 1200), (1, False, 52, 2580), (2, False, 23, 1760), (2, False, 52, 1200), (2, False, 14, 1290), (2, False, 11, 1010)]


@pytest.mark.parametrize(
    ("cars", "battery", "seed", "until", "hard"), [*((*house, False) for house in SEEDS), *((*house, True) for house in HARD_SEEDS)]
)
async def test_no_car_is_given_more_than_there_was_room_for(
    hass: HomeAssistant, clock: Clock, cars: int, battery: bool, seed: int, until: int, hard: bool
) -> None:
    """Sensors with periods of 1-30 s and lags of 0-10 s, chargers that obey after 1-5 s, cars that start after 2-240 s."""
    house = House(hass, clock, seed, cars, battery, hard=hard)
    await house.run(until)
    assert house.wrong == []
    assert all(car.changes for car in house.cars)  # and they did charge


async def test_an_overload_on_a_phase_the_last_car_does_not_use_is_short(hass: HomeAssistant, clock: Clock) -> None:
    """b charges on L1 only and L2 was above the main fuse for 237 s, until a's own calculation: b was limited again and again."""
    house = House(hass, clock, 159, 2, False)
    await house.run(1800)
    longest = spell = 0
    for amps in house.most:
        spell = spell + 1 if amps > FUSE + 0.5 else 0
        longest = max(longest, spell)
    assert 0 < longest <= 60
