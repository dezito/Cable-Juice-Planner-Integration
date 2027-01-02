"""Load balancing: the current that the cars leave for the home battery."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.const import CONF_DEFAULT_CHARGER
from custom_components.cable_juice_planner.const import DOMAIN
from custom_components.cable_juice_planner.site import CJPSite

from .conftest import make_site_entry
from .site_helpers import POWER_A, POWER_B, STATUS_A, STATUS_B, W, WATT_16A, _make_stale, _power_site, _powered, _ramped, _result, _wish

# --------------------------------------------------------------------------- #
# The home battery's share of the phases (BattMind's main fuse protection)
# --------------------------------------------------------------------------- #

WATT_8A = str(3 * 8 * 230)


async def _battery_site(hass: HomeAssistant, house: float = 5, **site_options):
    phases = {f"phase_l{i}_entity_id": f"sensor.grid_l{i}" for i in (1, 2, 3)}
    for entity_id in phases.values():
        hass.states.async_set(entity_id, str(house), {"unit_of_measurement": "A"})
    return await _power_site(hass, **phases, **site_options)


async def test_home_battery_first_may_take_what_the_cars_draw(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    assert "home_battery_priority" not in site.config  # BattMind's main fuse has it and passes it in
    assert site.home_battery_share() == [0.0, 0.0, 0.0]  # the default: battery first
    assert site.home_battery_share("not a priority") == [0.0, 0.0, 0.0]  # an unknown one: the default
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx([16.0, 16.0, 16.0])
    # at most what the car was given: CJP can't limit a draw above it
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16]))
    assert site.home_battery_share() == pytest.approx([8.0, 8.0, 8.0])
    # a car that charges without having been given current (without a rule, by itself) gives nothing
    site.update_from_result(cars["a"], _wish([0, 0, 0], [0, 0, 0]))
    assert site.home_battery_share() == [0.0, 0.0, 0.0]
    # a draw that is not known now gives the battery nothing (no stale reading)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    _ramped(site, "a")  # past the ramp-up: the first minutes of a raise keep the not yet drawn current free, see below
    _make_stale(hass, POWER_A)
    assert site.home_battery_share() == [0.0, 0.0, 0.0]
    await site.async_stop()


async def test_home_battery_first_leaves_the_current_a_car_was_just_given_and_does_not_draw_yet(hass: HomeAssistant) -> None:
    """A car that was just given 16 A and has not started to draw: a battery that starts now would take current the car draws
    a minute later, and the phase would go above the fuse less the margin. During the ramp-up the not yet drawn part is kept
    free; the battery still takes what the car draws."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    assert site.home_battery_share() == pytest.approx([-16.0, -16.0, -16.0])  # nothing drawn yet
    hass.states.async_set(POWER_A, WATT_8A, W)
    # the 8 A it does not draw yet are kept free (not offset by the 8 A it draws: BattMind's start only sees a phase below 0)
    assert site.home_battery_share() == pytest.approx([-8.0, -8.0, -8.0])
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx([16.0, 16.0, 16.0])  # all drawn: nothing left to keep free
    # a reading that is not known now keeps all of it free, like a car ahead of the battery
    _make_stale(hass, POWER_A)
    assert site.home_battery_share() == pytest.approx([-16.0, -16.0, -16.0])
    # past the ramp-up a car that draws less than it was given for good (tapering, full) holds nothing back
    hass.states.async_set(POWER_A, WATT_8A, W)
    _ramped(site, "a")
    assert site.home_battery_share() == pytest.approx([8.0, 8.0, 8.0])
    # a new raise (a higher request) opens the ramp-up again: 8 A drawn of the 16 A it is given now
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16]))
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    assert site.home_battery_share() == pytest.approx([-8.0, -8.0, -8.0])
    # a car ahead of the battery (cars first) is not changed by it
    assert site.home_battery_share("cars_first") == pytest.approx([-8.0, -8.0, -8.0])
    await site.async_stop()


async def test_what_one_car_draws_does_not_cancel_the_current_another_car_was_just_given(hass: HomeAssistant) -> None:
    """BattMind sees the sum per phase: the 16 A car a draws must not hide that car b was just given 8 A it does not draw yet
    (the incident: a charging car, a car that starts and the battery's start in the same minute)."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    _ramped(site, "a")
    assert site.home_battery_share() == pytest.approx([16.0, 16.0, 16.0])  # a alone: the battery may take it
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))
    hass.states.async_set(POWER_B, "0", W)
    assert site.home_battery_share() == pytest.approx([-8.0, -8.0, -8.0])  # not +8: b's 8 A are kept free
    _ramped(site, "b")
    assert site.home_battery_share() == pytest.approx([16.0, 16.0, 16.0])  # b past its ramp-up draws nothing for good
    await site.async_stop()


async def test_a_charger_a_little_under_its_setpoint_does_not_hide_what_the_cars_draw(hass: HomeAssistant) -> None:
    """A charger draws 15.8 A of the 16 A it was given: 0.2 A kept free is the charger's tolerance, not a reservation, so the
    battery still gets what the cars draw (a charging battery would else be cut instead of the car limited)."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16], urgent=True))
    hass.states.async_set(POWER_A, str(3 * 158 * 23), W)  # 15.8 A, just raised
    assert site.home_battery_share() == pytest.approx([15.6, 15.6, 15.6])
    _ramped(site, "a")
    assert site.home_battery_share() == pytest.approx([15.8, 15.8, 15.8])
    # an urgent car that draws 15.8 of its wish of 16 A: the other car's draw (8 A) is not hidden by its 0.2 A either
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))
    _ramped(site, "b")
    hass.states.async_set(POWER_B, WATT_8A, W)
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([7.8, 7.8, 7.8])
    # more than the tolerance is a reservation: the other car's 8 A do not cancel it
    hass.states.async_set(POWER_A, str(3 * 150 * 23), W)  # 15 A of 16 A
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([-1.0, -1.0, -1.0])
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()
    await site.async_stop()


async def test_two_cars_in_their_ramp_up_keep_what_they_do_not_draw_yet_free(hass: HomeAssistant) -> None:
    """The midnight case: both cars were given current within the ramp-up, one draws all of it and the other nothing yet. The
    sum of the draws and the reservations is +8 A, but the battery must see a phase below 0."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    hass.states.async_set(POWER_B, "0", W)
    assert site.home_battery_share() == pytest.approx([-8.0, -8.0, -8.0])
    # urgent cars first: the urgent car b keeps what it asks for, the draw of the other car does not cancel it
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8], urgent=True))
    _ramped(site, "a")
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([-8.0, -8.0, -8.0])
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()
    await site.async_stop()


async def test_a_power_sensor_two_cars_share_gives_the_battery_nothing(hass: HomeAssistant) -> None:
    """One reading shows both cars: it can't be split, so a car behind gives nothing and a car ahead keeps all it wants."""
    site, cars = await _battery_site(hass)
    _powered(cars["b"], POWER_A, STATUS_B)
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    # just given the current: not known how much of it each draws, so it all stays free for the ramp-up (8 A each)
    assert site.home_battery_share() == pytest.approx([-16.0, -16.0, -16.0])
    _ramped(site, "a")
    _ramped(site, "b")
    assert site.home_battery_share() == [0.0, 0.0, 0.0]
    assert site.home_battery_share("cars_first") == pytest.approx([-16.0, -16.0, -16.0])
    await site.async_stop()


async def test_cars_first_keeps_room_for_what_a_car_wants_and_does_not_draw_yet(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_8A, W)
    assert site.home_battery_share("cars_first") == pytest.approx([-8.0, -8.0, -8.0])
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share("cars_first") == pytest.approx([0.0, 0.0, 0.0])
    # without a fresh reading the whole wish stays free
    _make_stale(hass, POWER_A)
    assert site.home_battery_share("cars_first") == pytest.approx([-16.0, -16.0, -16.0])
    # a car that stopped wants nothing
    site.update_from_result(cars["a"], _wish([0, 0, 0], [0, 0, 0]))
    assert site.home_battery_share("cars_first") == [0.0, 0.0, 0.0]
    await site.async_stop()


async def test_a_result_without_a_wish_counts_its_request(hass: HomeAssistant) -> None:
    """A car that has not published its wish yet (e.g. right after an update) keeps what it was given free."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _result([10, 10, 10]))
    assert site.home_battery_share("cars_first") == pytest.approx([-10.0, -10.0, -10.0])
    site.unregister("a")
    assert "a" not in site.wishes and site.home_battery_share("cars_first") == [0.0, 0.0, 0.0]
    await site.async_stop()


async def test_urgent_cars_first_puts_only_urgent_cars_ahead_of_the_battery(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16], urgent=True))
    site.update_from_result(cars["b"], _wish([8, 8, 8], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_8A, W)
    hass.states.async_set(POWER_B, WATT_8A, W)
    # a (urgent) keeps its 8 A more free; what b (behind the battery) draws does not cancel it: BattMind's start sees a phase below 0
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([-8.0, -8.0, -8.0])
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16], urgent=False))
    for cancel in site._pending.values():
        cancel()
    site._pending.clear()
    assert site.home_battery_share("urgent_cars_first") == pytest.approx([16.0, 16.0, 16.0])
    await site.async_stop()


async def test_a_car_outside_the_phase_meter_counts_what_the_sensors_never_saw(hass: HomeAssistant) -> None:
    """BattMind's room from the phase sensors already holds an outside car's current: behind the battery it gives nothing
    more, and what it draws above what it was given (which CJP can't limit) is taken off; ahead of it, all it wants is kept."""
    site, cars = await _battery_site(hass)
    cars["a"].site_in_phase_meter = False
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    _ramped(site, "a")
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx([0.0, 0.0, 0.0])
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    # 48 A on the sensor less 10 % of the 24 A given (the voltage) spread over 3 phases is 15.2 A, less the 8 A given
    assert site.home_battery_share() == pytest.approx([-7.2, -7.2, -7.2])
    site.update_from_result(cars["a"], _wish([8, 8, 8], [16, 16, 16]))
    hass.states.async_set(POWER_A, "0", W)
    assert site.home_battery_share("cars_first") == pytest.approx([-16.0, -16.0, -16.0])
    await site.async_stop()


async def test_the_home_battery_share_needs_the_meter(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([16, 16, 16], [16, 16, 16]))
    hass.states.async_set(POWER_A, WATT_16A, W)
    _make_stale(hass, "sensor.grid_l2")
    assert site.home_battery_share() is None
    await site.async_stop()


async def test_the_wishes_survive_a_reload_of_the_site(hass: HomeAssistant) -> None:
    """A reload (e.g. a change of BattMind's main fuse) keeps what the cars wanted until they are calculated again."""
    site, cars = await _battery_site(hass)
    site.update_from_result(cars["a"], _wish([0, 0, 0], [16, 16, 16]))
    await site.async_stop()
    again = CJPSite(hass, make_site_entry(**{**site.config}))
    for car in cars.values():
        again.register(car)
    assert again.wishes["a"] == [16.0, 16.0, 16.0]
    assert again.home_battery_share("cars_first") == pytest.approx([-16.0, -16.0, -16.0])
    await again.async_stop()
    hass.data.get(DOMAIN, {}).pop("site_handover", None)


@pytest.mark.parametrize(
    ("in_meter", "mixed", "battery_first", "cars_first"),
    [
        # the charger's sensor shows the car on it: behind the battery a gives the 8 A it was given of its 16 A, ahead of it
        # a draws more than it wishes for, so nothing more is kept free
        (True, False, [8.0, 8.0, 8.0], [0.0, 0.0, 0.0]),
        # its cars charge on different phases: the car chosen may not be the one plugged in (a 1-phase car's 16 A spread
        # over a's 3 phases is room on two phases nobody frees), so nothing given, all a wants kept free
        (True, True, [0.0, 0.0, 0.0], [-8.0, -8.0, -8.0]),
        # outside the meter the charger's draw is taken off once (48 A less 10 % of the 24 A given over 3 phases is 15.2 A):
        # behind what it draws above the 8 A a was given, ahead all of it
        (False, False, [-7.2, -7.2, -7.2], [-15.2, -15.2, -15.2]),
    ],
)
async def test_the_cars_of_a_shared_charger_count_once_for_the_home_battery(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, in_meter: bool, mixed: bool, battery_first: list, cars_first: list
) -> None:
    """a is on the charger, b is away from it (it asks for nothing and wishes for nothing): the charger counts once."""
    site, cars = await _battery_site(hass)
    _powered(cars["b"], POWER_A, STATUS_A)  # one charger: one power sensor
    monkeypatch.setattr(site, "_charger_group", lambda car: "shared")
    monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"]])
    monkeypatch.setattr(site, "_mixed_phases", lambda car: mixed)
    for car in cars.values():
        car.site_in_phase_meter = in_meter
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    site.update_from_result(cars["b"], _wish([0, 0, 0], [0, 0, 0]))
    _ramped(site, "a")
    hass.states.async_set(STATUS_A, "charging")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx(battery_first)
    assert site.home_battery_share("cars_first") == pytest.approx(cars_first)
    await site.async_stop()


async def test_only_the_car_on_a_shared_charger_gives_its_draw_to_the_home_battery(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Right after the car on the charger changed, the other may still have what it was given: the charger's draw is
    given once, by the car that stands for it."""
    site, cars = await _battery_site(hass)
    _powered(cars["b"], POWER_A, STATUS_A)
    monkeypatch.setattr(site, "_charger_group", lambda car: "shared")
    monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"]])
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    site.update_from_result(cars["b"], _wish([8, 8, 8], [8, 8, 8]))  # not calculated since a came on the charger
    _ramped(site, "a")
    _ramped(site, "b")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx([8.0, 8.0, 8.0])
    await site.async_stop()


@pytest.mark.parametrize(
    ("phases", "mixed"),
    [
        ([3, 3], False),
        ([3, None], False),  # not set: the default 3 phases
        ([3, 1], True),  # e.g. a 1-phase car that can use the charger and is on another one now
        ([3, "x"], True),  # can't be read: not sure
    ],
)
async def test_the_cars_that_can_use_a_charger_tell_whether_its_phases_are_sure(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, phases: list, mixed: bool
) -> None:
    site, cars = await _battery_site(hass)
    candidates = [SimpleNamespace(options={} if value is None else {"charging_phases": value}) for value in phases]
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.current_charger_id", lambda entry: "charger_x")
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.candidate_cars", lambda _hass, charger_id: candidates)
    cars["a"].entry.data = {}
    assert site._candidates_mixed(cars["a"]) is mixed
    # a car without a charger: nothing to compare
    monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.current_charger_id", lambda entry: None)
    assert site._candidates_mixed(cars["a"]) is False
    await site.async_stop()


@pytest.mark.parametrize("case", ["guest", "meter_disagrees", "other_charger", "candidate_elsewhere"])
async def test_a_charger_whose_phases_are_not_sure_gives_the_home_battery_nothing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """a gets 8 A and its charger's sensor shows 16 A a phase: where it may be another car or another phase, nothing."""
    site, cars = await _battery_site(hass)
    _powered(cars["b"], POWER_A, STATUS_A)
    if case == "other_charger":
        # b is on another charger that has the same sensor (it shows both); a's charger is shared with a car not here
        monkeypatch.setattr(site, "_charger_group", lambda car: "shared" if car is cars["a"] else "other")
        monkeypatch.setattr(site, "_group_members", lambda car: [car])
        monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"], cars["b"]])
    else:
        monkeypatch.setattr(site, "_charger_group", lambda car: "shared")
        monkeypatch.setattr(site, "_counted_members", lambda: [cars["a"]])
    if case == "guest":
        # a guest's car charges as a, on phases nobody knows
        cars["a"].entry.data = {}
        monkeypatch.setattr("custom_components.cable_juice_planner.charger_unit.charger_guest", lambda _hass, entry: entry.entry_id == "a")
    if case == "meter_disagrees":
        cars["b"].site_in_phase_meter = False  # the cars of the charger do not agree whether the phase sensors measure it
    if case == "candidate_elsewhere":
        # a car with other phases that can use the charger is on another one now: it may be the one plugged in here
        monkeypatch.setattr(site, "_candidates_mixed", lambda car: True)
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    site.update_from_result(cars["b"], _wish([0, 0, 0], [0, 0, 0]))
    _ramped(site, "a")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == [0.0, 0.0, 0.0]
    await site.async_stop()


@pytest.mark.parametrize(
    ("charger_data", "car_data", "share"),
    [
        # a guest's car is plugged in on a's own charger (not shared) and charges as a: its phases are not known
        ({const.CONF_GUEST: True, const.CONF_ACTIVE_CAR: "a"}, None, [0.0, 0.0, 0.0]),
        # no guest: a counts with what its charger's sensor shows, at most the 8 A it was given
        ({}, None, [8.0, 8.0, 8.0]),
        # the guest charges as another car: a is on its charger itself
        ({const.CONF_GUEST: True, const.CONF_ACTIVE_CAR: "other"}, None, [8.0, 8.0, 8.0]),
        # a car without a charger: nothing to ask, no error
        ({const.CONF_GUEST: True, const.CONF_ACTIVE_CAR: "a"}, {}, [8.0, 8.0, 8.0]),
    ],
)
async def test_a_guest_on_a_cars_own_charger_gives_the_home_battery_nothing(
    hass: HomeAssistant, charger_data: dict, car_data: dict | None, share: list
) -> None:
    """With Home Assistant's real config entries: the charger entry says a guest's car is plugged in."""
    site, cars = await _battery_site(hass)
    charger = MockConfigEntry(domain=DOMAIN, data=charger_data, entry_id="charger_a")
    charger.add_to_hass(hass)
    # the car's entry is not added: no other car can use its charger, which is not shared
    cars["a"].entry = MockConfigEntry(
        domain=DOMAIN, entry_id="a", data={CONF_DEFAULT_CHARGER: "charger_a"} if car_data is None else car_data
    )
    site.update_from_result(cars["a"], _wish([8, 8, 8], [8, 8, 8]))
    _ramped(site, "a")
    hass.states.async_set(POWER_A, WATT_16A, W)
    assert site.home_battery_share() == pytest.approx(share)
    await site.async_stop()


async def test_the_home_battery_share_follows_the_charger_phase_order(hass: HomeAssistant) -> None:
    site, cars = await _battery_site(hass)
    cars["a"].site_phase_order = "L2-L3-L1"
    cars["a"].config["charger"]["charging_phases"] = 1
    site.update_from_result(cars["a"], _wish([16, 0, 0], [16, 0, 0]))
    hass.states.async_set(POWER_A, str(16 * 230), W)
    assert site.home_battery_share() == pytest.approx([0.0, 16.0, 0.0])
    await site.async_stop()
