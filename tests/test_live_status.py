"""The live notification of the charging (engine/control/live_status.py, option notify_live_status, coordinator.py): on by
default (user decision), started once, updated in place for a new kind of rule, target, departure or 5 points of level, removed when the charging is done,
the cable is unplugged or the option is turned off, and only ever sent to the Companion App services."""
from __future__ import annotations

import datetime

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.coordinator import CJPCoordinator
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.control.live_status import LIVE_TAG_MAX, live_tag, rule_kind

from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, snapshot

START = datetime.datetime.combine(DAY, datetime.time(11, 0))
CLEAR = "clear_notification"


class Phone:
    """An engine with the live status on, a car at `level` towards `target`, and the plug status and the rule to set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, on: bool = True) -> None:
        self.engine = CJPEngine(const.build_config({**OPTIONS, "notify_live_status": on}), "cjp_test", TEXTS)
        self.state = {"level": 40.0, "target": 80.0}
        self.engine.charger_plugged = True
        self.engine.last_charging_rule_text = "☀️Charging on solar power (3680 W)"
        monkeypatch.setattr(self.engine, "battery_level", lambda real=False, unknown=0.0: self.state["level"])
        monkeypatch.setattr(self.engine, "get_max_recommended_charge_limit_battery_level", lambda: self.state["target"])
        self.sent: list[dict] = []
        self.minute = 0
        self.status = PLUGGED_IN["status"]

    def run(self, **changes) -> list[dict]:
        """One plan later: the changes are applied first (level / target / plugged / rule / option). Gives what was sent."""
        for key, value in changes.items():
            if key == "plugged":
                self.engine.charger_plugged = value
            elif key == "rule":
                self.engine.last_charging_rule_text = value
            elif key == "on":
                self.engine.config["notification"]["notify_live_status"] = value
            elif key == "status":
                self.status = value
            else:
                self.state[key] = value
        self.minute += 5
        snap = snapshot(START + datetime.timedelta(minutes=self.minute), **{**PLUGGED_IN, "status": self.status})
        result = self.engine.run_job(snap, self.engine.notify_live_status)
        assert result.error is None, result.error
        self.sent += result.live_updates
        return result.live_updates


@pytest.fixture
def phone(monkeypatch: pytest.MonkeyPatch) -> Phone:
    return Phone(monkeypatch)


def test_the_option_is_in_the_setup_and_on_by_default() -> None:
    assert const.default_options()["notify_live_status"] is True
    assert const.build_config(const.default_options())["notification"]["notify_live_status"] is True
    assert "notify_live_status" in const.FLOW_STEPS["notifications"]


def test_nothing_is_sent_with_the_option_off(monkeypatch: pytest.MonkeyPatch) -> None:
    off = Phone(monkeypatch, on=False)
    assert off.run() == [] and off.run(level=60.0) == []


def test_it_starts_when_the_car_is_plugged_in_with_the_rule_the_level_and_the_target(phone: Phone) -> None:
    [start] = phone.run()
    assert start["title"] == f"{phone.engine.title}: lader"  # (the test texts are Danish)
    assert start["message"] == "☀️Charging on solar power (3680 W)\n40 % → mål 80 %"  # (the test texts are Danish)
    assert start["data"] == {"tag": "cjp_cjp_test_charge", "live_update": True, "progress": 40, "progress_max": 80, "critical_text": "40 %"}
    assert phone.engine.live_active


def test_a_change_of_a_number_in_the_rule_or_a_few_points_of_level_sends_nothing(phone: Phone) -> None:
    phone.run()
    assert phone.run(rule="☀️Charging on solar power (4140 W)") == []  # the power is no new rule
    assert phone.run(level=44.0) == []  # under 5 points since the last one sent
    assert phone.run(level=44.9) == []


def test_a_new_kind_of_rule_a_new_target_or_five_points_of_level_updates_in_place(phone: Phone) -> None:
    phone.run()
    [rule] = phone.run(rule="⏳Waiting for the cheap hour")
    assert rule["data"]["tag"] == "cjp_cjp_test_charge" and rule["message"].startswith("⏳Waiting for the cheap hour")
    [target] = phone.run(target=90.0)
    assert target["data"]["progress_max"] == 90
    [level] = phone.run(level=46.0)
    assert level["data"]["progress"] == 46
    assert phone.run(level=50.0) == []  # 4 points since 46
    assert len(phone.run(level=51.0)) == 1


def test_it_is_removed_when_the_cable_is_unplugged_and_starts_again_at_the_next_plug_in(phone: Phone) -> None:
    phone.run()
    [gone] = phone.run(plugged=False)
    assert gone == {"message": CLEAR, "data": {"tag": "cjp_cjp_test_charge"}}  # no title: the app would show it as a banner
    assert not phone.engine.live_active and phone.run() == []  # unplugged: nothing to show
    [again] = phone.run(plugged=True)
    assert again["data"]["live_update"] is True


def test_it_is_removed_when_the_charging_is_done_and_not_started_again_before_the_next_plug_in(phone: Phone) -> None:
    phone.run()
    [gone] = phone.run(level=80.0)
    assert gone["message"] == CLEAR
    assert phone.run(level=60.0) == [] and phone.run(rule="⏳Waiting for the cheap hour") == []  # done: no new one
    phone.run(plugged=False)
    assert len(phone.run(plugged=True)) == 1


def test_it_is_done_when_the_charger_says_completed_whatever_the_level(phone: Phone) -> None:
    phone.run()
    [gone] = phone.run(status="completed", level=60.0)  # the car's own limit is under the target: it never reaches it
    assert gone["message"] == CLEAR and phone.engine.live_done
    assert phone.run(status="charging") == []


def test_a_level_at_the_target_is_not_done_while_it_still_charges_and_the_bar_ends_at_the_level(phone: Phone) -> None:
    phone.run()
    [update] = phone.run(status="charging", level=85.0)  # always charge, a trip or a measurement charges above the max recommended
    assert update["data"]["progress"] == 85 and update["data"]["progress_max"] == 85
    assert update["message"].endswith("\n85 %") and "mål" not in update["message"]  # the level is not the target
    assert phone.engine.live_active and not phone.engine.live_done


def test_a_level_at_the_target_is_not_done_when_a_trip_charges_above_it(phone: Phone) -> None:
    phone.engine.charging_plan = {0: {"trip": True, "trip_battery_level_above_max": 10.0}}
    phone.run()
    assert len(phone.run(level=80.0)) == 1  # an update (the level moved), not the end
    assert phone.engine.live_active and not phone.engine.live_done
    phone.engine.charging_plan = {0: {"trip": False}}
    [gone] = phone.run(level=80.5)
    assert gone["message"] == CLEAR and phone.engine.live_done


def test_a_car_that_is_not_home_is_not_shown(phone: Phone, monkeypatch: pytest.MonkeyPatch) -> None:
    phone.run()
    monkeypatch.setattr(phone.engine, "is_ev_home", lambda: False)  # a guest car on the charger
    [gone] = phone.run()
    assert gone["message"] == CLEAR and not phone.engine.live_done
    assert phone.run(level=70.0) == []


def test_a_guest_on_the_charger_of_a_car_that_is_home_is_not_shown(phone: Phone, monkeypatch: pytest.MonkeyPatch) -> None:
    """2.0 knows the guest (chosen on the charger): the own car is home and the charger is plugged in, but it is not its charge."""
    phone.run()
    assert phone.engine.is_ev_home()
    monkeypatch.setattr(phone.engine, "charger_guest", lambda: True)
    [gone] = phone.run()
    assert gone["message"] == CLEAR and not phone.engine.live_done
    assert phone.run(level=70.0) == []
    monkeypatch.setattr(phone.engine, "charger_guest", lambda: False)  # the guest is gone: the own car's charge shows again
    assert len(phone.run(level=71.0)) == 1


def test_a_car_without_its_integration_and_without_an_entered_level_has_no_progress_bar(phone: Phone, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(phone.engine, "ev_configured", False)
    [start] = phone.run(level=0.0)  # the virtual car counts from 0 % when no level was entered
    assert "progress" not in start["data"] and start["message"] == "☀️Charging on solar power (3680 W)"


def test_an_unplug_between_two_plans_lets_the_next_plug_in_start_again(phone: Phone) -> None:
    phone.run()
    phone.run(level=80.0)
    assert phone.engine.live_done
    phone.engine.run_job(snapshot(START, **PLUGGED_IN), lambda: phone.engine.track_charger_plugged("unplugged"))
    assert not phone.engine.live_done
    phone.engine.charger_plugged = True  # plugged in again before the next plan: the plan never saw it unplugged
    assert len(phone.run(level=40.0)) == 1


def test_the_level_lines_come_from_the_texts_of_every_language(phone: Phone) -> None:
    from custom_components.cable_juice_planner.utils.formatting import load_texts

    words = {"da": "lader", "de": "lädt", "en": "charging", "en-GB": "charging", "pl": "ładowanie", "uk": "заряджання",
             "nl": "laden", "sv": "laddar", "nb": "lader", "fr": "recharge en cours", "fi": "latautuu", "es": "cargando", "it": "ricarica in corso"}
    departures = {
        "da": "Afgang {date} kl. {time}", "de": "Abfahrt am {date} um {time}", "en": "Departure {date} at {time}",
        "en-GB": "Departure {date} at {time}", "pl": "Odjazd {date} o {time}", "uk": "Виїзд {date} о {time}",
        "nl": "Vertrek {date} om {time}", "sv": "Avresa {date} kl. {time}", "nb": "Avreise {date} kl. {time}", "fr": "Départ {date} à {time}",
        "fi": "Lähtö {date} kello {time}", "es": "Salida {date} a las {time}", "it": "Partenza {date} alle {time}",
    }
    goals = {
        "da": "mål", "de": "Ziel", "en": "target", "en-GB": "target", "pl": "cel", "uk": "ціль",
        "nl": "doel", "sv": "mål", "nb": "mål", "fr": "objectif", "fi": "tavoite", "es": "objetivo", "it": "obiettivo",
    }
    for language, goal in goals.items():
        texts = load_texts(language)
        assert texts["ui.live_status.title"] == f"{{title}}: {words[language]}", language
        assert texts["ui.live_status.departure"] == departures[language], language
        assert texts["ui.live_status.levels"] == f"{{level}} % → {goal} {{target}} %", language
        assert texts["ui.live_status.level"] == "{level} %", language
    phone.engine.texts = load_texts("da")
    [start] = phone.run()
    assert start["message"].endswith("\n40 % → mål 80 %")
    [level_only] = phone.run(target=None, level=50.0)
    assert level_only["message"].endswith("\n50 %")


def _at(days: int, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime.combine(DAY + datetime.timedelta(days=days), datetime.time(hour, minute))


def test_the_next_departure_with_its_date_and_time_is_the_last_line(phone: Phone) -> None:
    # work_goto is when the car must be ready to drive; the departure as set (work_departure) is what the user knows
    phone.engine.charging_plan = {0: {"workday": True, "work_goto": _at(1, 6, 40), "work_departure": _at(1, 7, 0)}}
    [start] = phone.run()
    assert start["message"] == f"☀️Charging on solar power (3680 W)\n40 % → mål 80 %\nAfgang {_at(1, 7).strftime('%d/%m')} kl. 07:00"
    assert start["data"]["critical_text"] == "40 %"  # the big number stays the level


def test_the_departure_shows_without_a_level_and_a_trip_counts_too(phone: Phone) -> None:
    phone.engine.charging_plan = {0: {"trip": True, "trip_goto": _at(3, 8, 30)}}
    [start] = phone.run(level=None)
    assert start["message"].endswith(f"(3680 W)\nAfgang {_at(3, 8, 30).strftime('%d/%m')} kl. 08:30")


def test_the_earliest_departure_after_now_is_shown_and_a_departure_that_has_passed_is_not(phone: Phone) -> None:
    phone.engine.charging_plan = {
        0: {"workday": True, "work_goto": _at(0, 8), "work_departure": _at(0, 8)},  # 11:00 now: gone
        1: {"workday": True, "work_goto": _at(2, 7), "work_departure": _at(2, 7)},
        2: {"trip": True, "trip_goto": _at(1, 18)},
    }
    [start] = phone.run()
    assert start["message"].endswith(f"Afgang {_at(1, 18).strftime('%d/%m')} kl. 18:00")


def test_a_new_departure_updates_the_notification_in_place_and_none_leaves_the_line_out(phone: Phone) -> None:
    phone.engine.charging_plan = {0: {"workday": True, "work_goto": _at(1, 7), "work_departure": _at(1, 7)}}
    phone.run()
    assert phone.run() == []  # the same departure: nothing new
    phone.engine.charging_plan = {0: {"workday": True, "work_goto": _at(1, 9), "work_departure": _at(1, 9)}}
    [moved] = phone.run()
    assert moved["data"]["tag"] == "cjp_cjp_test_charge" and moved["message"].endswith("kl. 09:00")
    phone.engine.charging_plan = {}
    [none] = phone.run()
    assert "Afgang" not in none["message"]


def test_a_departure_that_passes_gives_one_update_to_the_next_one_or_to_none(phone: Phone) -> None:
    phone.engine.charging_plan = {
        0: {"workday": True, "work_goto": _at(0, 11, 7), "work_departure": _at(0, 11, 7)},  # the plan runs 11:05, 11:10, 11:15
        1: {"trip": True, "trip_goto": _at(1, 18)},
    }
    [start] = phone.run()
    assert "kl. 11:07" in start["message"]
    [passed] = phone.run()
    assert passed["message"].endswith(f"Afgang {_at(1, 18).strftime('%d/%m')} kl. 18:00")
    assert phone.run() == []
    phone.engine.charging_plan = {0: {"workday": True, "work_goto": _at(0, 11, 22), "work_departure": _at(0, 11, 22)}}
    [again] = phone.run()  # 11:20: a new departure
    assert "kl. 11:22" in again["message"]
    [last] = phone.run()  # 11:25: the only departure has passed
    assert "Afgang" not in last["message"] and phone.run() == []


def test_no_departure_is_shown_when_the_plan_is_off(phone: Phone, monkeypatch: pytest.MonkeyPatch) -> None:
    phone.engine.charging_plan = {0: {"workday": True, "work_goto": _at(1, 7), "work_departure": _at(1, 7)}}
    monkeypatch.setattr(phone.engine, "plan_disabled", lambda: True)  # Always charge / Do not charge
    [start] = phone.run()
    assert "Afgang" not in start["message"]


def test_a_minus_sign_in_a_price_is_no_new_kind_of_rule() -> None:
    assert rule_kind("Charging at -0.12 kr") == rule_kind("Charging at 0.12 kr")


def test_a_plug_status_that_is_not_known_changes_nothing(phone: Phone) -> None:
    phone.run()
    assert phone.run(plugged=None) == [] and phone.engine.live_active
    assert phone.run(plugged=True, level=41.0) == []  # the same one goes on


def test_an_unknown_level_or_target_gives_no_progress_bar_never_a_zero(phone: Phone) -> None:
    [no_level] = phone.run(level=None)
    assert "progress" not in no_level["data"] and "progress_max" not in no_level["data"] and "critical_text" not in no_level["data"]
    assert no_level["message"] == "☀️Charging on solar power (3680 W)"
    [level_only] = phone.run(target=None, level=50.0)  # the level arrives, the target is not known
    assert "progress" not in level_only["data"] and level_only["data"]["critical_text"] == "50 %"
    assert level_only["message"].endswith("\n50 %")


def test_turning_the_option_off_removes_it(phone: Phone) -> None:
    phone.run()
    [gone] = phone.run(on=False)
    assert gone["message"] == CLEAR and phone.run() == []


def test_what_is_on_the_phone_is_kept_over_a_restart_so_it_can_still_be_removed(monkeypatch: pytest.MonkeyPatch, phone: Phone) -> None:
    phone.run()
    saved = phone.engine.live_status_runtime()
    assert saved == {"active": True, "done": False}
    restarted = Phone(monkeypatch, on=False)  # the option was turned off, which reloads the integration
    restarted.engine.live_status_restore(saved)
    [gone] = restarted.run()
    assert gone["message"] == CLEAR
    for broken in (None, "x", {}, {"active": "yes", "done": 1}):
        fresh = Phone(monkeypatch)
        fresh.engine.live_status_restore(broken)
        assert (fresh.engine.live_active, fresh.engine.live_done) == (False, False)


def test_after_a_restart_with_one_on_the_phone_the_first_plan_sends_it_again(monkeypatch: pytest.MonkeyPatch, phone: Phone) -> None:
    phone.run()
    restarted = Phone(monkeypatch)
    restarted.engine.live_status_restore(phone.engine.live_status_runtime())
    [again] = restarted.run()
    assert again["data"]["live_update"] is True


def test_a_shadow_engine_sends_nothing(phone: Phone) -> None:
    phone.engine.is_shadow = True
    assert phone.run() == []


def test_the_tag_has_only_the_characters_the_app_allows_and_at_most_64() -> None:
    assert live_tag("cjp_my car.2") == "cjp_cjp_my_car_2_charge"
    assert len(live_tag("x" * 200)) == LIVE_TAG_MAX
    assert all(char.isalnum() or char in "_-" for char in live_tag("æøå é/ü"))


def test_the_kind_of_rule_leaves_out_its_numbers() -> None:
    assert rule_kind("☀️Charging (3680 W, 16.5 A, 02:30)") == rule_kind("☀️Charging (4140 W, 6 A, 04:00)") != rule_kind("⏳Waiting")


# --- the services it goes to ----------------------------------------------------------------------------------------------


@pytest.fixture
async def coordinator(hass: HomeAssistant):
    calls: list[tuple[str, dict]] = []
    for name in ("mobile_app_phone", "mobile_app_tablet", "notify", "telegram", "send_message"):
        async def handler(call, name=name):
            calls.append((name, dict(call.data)))
        hass.services.async_register("notify", name, handler)
    entry = MockConfigEntry(domain=const.DOMAIN, options={})
    entry.add_to_hass(hass)
    holder = CJPCoordinator.__new__(CJPCoordinator)
    holder.hass = hass
    holder.config = {"notify_list": []}
    return holder, calls


async def test_the_live_notification_goes_to_the_companion_app_services_only(coordinator, hass: HomeAssistant) -> None:
    holder, calls = coordinator
    update = {"message": CLEAR, "data": {"tag": "cjp_x_charge"}}
    await holder._async_live_update(update)
    await hass.async_block_till_done()
    assert sorted(name for name, _ in calls) == ["mobile_app_phone", "mobile_app_tablet"]  # not notify, telegram or send_message
    assert all(data["message"] == CLEAR for _, data in calls)


async def test_the_notify_list_picks_the_phones_and_a_service_that_does_not_exist_is_skipped(coordinator, hass: HomeAssistant) -> None:
    holder, calls = coordinator
    holder.config = {"notify_list": ["notify.mobile_app_tablet", "notify.telegram", "notify.mobile_app_gone"]}
    await holder._async_live_update({"message": CLEAR, "data": {"tag": "cjp_x_charge"}})
    await hass.async_block_till_done()
    assert [name for name, _ in calls] == ["mobile_app_tablet"]
