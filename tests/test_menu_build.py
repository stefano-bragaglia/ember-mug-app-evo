"""The real menu, built headlessly: its structure, defaults and post-launch setup."""

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from helpers import explode

from ember_mug_app import app
from ember_mug_app.config import LED_COLOURS

TOP_LEVEL = [
    "Status: Starting…",
    "Today: —",
    "Battery: --",
    "Liquid: --",
    "Current: --",
    "Target: --",
    "Ready in: --",
    "LED: --",
    "Set Temperature",
    "LED Colour",
    "Schedule",
    "Mug Info",
    "Drink Log…",
    "Units",
    "Notifications",
    "Start at Login",
    "Hand Off to Phone (30 min)",
    "Open Log",
    "Quit",
]


@pytest.fixture
def menu() -> Any:
    return app.EmberMenuBar()


def titles(menu_like: Any) -> Any:
    return [str(key) for key in menu_like if not str(key).startswith("Separator")]


def test_top_level_menu_is_exactly_what_the_ui_promises(menu: Any) -> None:
    assert titles(menu.menu) == TOP_LEVEL


def test_there_is_no_setup_or_reconnect_item(menu: Any) -> None:
    assert "Set Up Mug…" not in menu.menu and "Reconnect" not in menu.menu


def test_preset_items_show_the_configured_temperatures(menu: Any) -> None:
    assert titles(menu.menu["Set Temperature"]) == [
        "Cold (120°F)",
        "Warm (130°F)",
        "Hot (140°F)",
        "Very Hot (145°F)",
        "Custom…",
        "Heating Off",
    ]


def test_celsius_users_get_celsius_titles() -> None:
    c_menu = app.EmberMenuBar()
    c_menu.config["temperature_unit"] = "C"
    assert c_menu._preset_title("Hot", 140) == "Hot (60.0°C)"


def test_led_menu_has_one_item_per_colour(menu: Any) -> None:
    assert titles(menu.menu["LED Colour"]) == [label for label, _ in LED_COLOURS]
    assert set(menu.led_items) == {rgb for _, rgb in LED_COLOURS}


def test_schedule_menu_lists_the_rules_and_actions(menu: Any) -> None:
    entries = titles(menu.menu["Schedule"])
    assert entries[0].startswith("Morning: 05:00–11:00 → 140°F")
    assert "Apply automatically on refill" in entries and "Apply now" in entries


def test_units_and_notification_submenus(menu: Any) -> None:
    assert titles(menu.menu["Units"]) == ["Fahrenheit (°F)", "Celsius (°C)"]
    assert titles(menu.menu["Notifications"]) == ["When drink reaches target", "Low battery", "Drink left untouched"]


def test_mug_info_starts_empty(menu: Any) -> None:
    assert titles(menu.menu["Mug Info"])[0] == "Name: --"
    assert "Rename Mug…" in titles(menu.menu["Mug Info"])


def test_it_starts_disconnected_and_not_handed_off(menu: Any) -> None:
    assert menu.connected is False and menu.mug is None and menu.paused_until == 0.0
    assert menu.handoff_item.title == "Hand Off to Phone (30 min)"


def test_it_uses_the_configured_menu_icon_text() -> None:
    from ember_mug_app import config

    config.save_config({"menu_icon": "🫖"})
    assert app.EmberMenuBar().icon_text == "🫖"


# ---- after launch -----------------------------------------------------------------------------------------------


class Timer:
    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> Any:
        self.stopped = True


def fake_status_item() -> Any:
    calls: list[Any] = []
    button = SimpleNamespace(
        setImage_=lambda image: calls.append("image"),
        setImagePosition_=lambda position: calls.append(("position", position)),
        setTarget_=lambda target: calls.append("target"),
        setAction_=lambda action: calls.append(("action", action)),
        sendActionOn_=lambda mask: calls.append(("mask", mask)),
    )
    item = SimpleNamespace(button=lambda: button, setMenu_=lambda m: calls.append(("menu", m)))
    return item, calls


def test_after_launch_waits_until_the_status_item_exists(menu: Any) -> None:
    timer = Timer()
    menu._after_launch(timer)
    assert timer.stopped is False


def test_after_launch_installs_the_cup_icon(menu: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "HAVE_WEBKIT", False)
    item, calls = fake_status_item()
    menu._nsapp = SimpleNamespace(nsstatusitem=item)
    timer = Timer()
    menu._after_launch(timer)
    assert timer.stopped is True
    assert "image" in calls and ("position", 2) in calls
    assert menu.prefix == ""


def test_after_launch_keeps_a_text_icon_when_configured(menu: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "HAVE_WEBKIT", False)
    menu.icon_text = "🫖"
    item, calls = fake_status_item()
    menu._nsapp = SimpleNamespace(nsstatusitem=item)
    menu._after_launch(Timer())
    assert calls == []


def test_a_failing_symbol_icon_is_survivable(menu: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "HAVE_WEBKIT", False)
    monkeypatch.setattr(app, "NSImage", SimpleNamespace(imageWithSystemSymbolName_accessibilityDescription_=explode))
    item, _ = fake_status_item()
    menu._nsapp = SimpleNamespace(nsstatusitem=item)
    menu._after_launch(Timer())


def test_the_popover_replaces_the_plain_menu(menu: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    item, calls = fake_status_item()
    popover = object()
    monkeypatch.setattr(app, "HAVE_WEBKIT", True)
    monkeypatch.setattr(
        app, "PopoverController", SimpleNamespace(alloc=lambda: SimpleNamespace(initWithApp_=lambda a: popover))
    )
    menu._nsapp = SimpleNamespace(nsstatusitem=item)
    menu._after_launch(Timer())
    assert menu._popover is popover
    assert ("menu", None) in calls and ("action", "statusClicked:") in calls and ("mask", (1 << 2) | (1 << 4)) in calls


def test_a_failing_popover_falls_back_to_the_menu(
    menu: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    item, _ = fake_status_item()
    monkeypatch.setattr(app, "HAVE_WEBKIT", True)
    monkeypatch.setattr(app, "PopoverController", SimpleNamespace(alloc=explode))
    menu._nsapp = SimpleNamespace(nsstatusitem=item)
    with caplog.at_level(logging.ERROR, logger="ember-mug"):
        menu._after_launch(Timer())
    assert menu._popover is None
    assert "Popover setup failed" in caplog.text


# ---- run_app ---------------------------------------------------------------------------------------------------


def test_run_app_hides_the_dock_icon_and_runs_the_menu(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[Any] = []
    policy = SimpleNamespace(setActivationPolicy_=lambda p: events.append(("policy", p)))
    monkeypatch.setattr(app, "NSApplication", SimpleNamespace(sharedApplication=lambda: policy))
    monkeypatch.setattr(app, "setup_logging", lambda: events.append("logging"))
    monkeypatch.setattr(app.EmberMenuBar, "run", lambda self: events.append("run"))
    app.run_app()
    assert events == ["logging", ("policy", app.NSApplicationActivationPolicyAccessory), "run"]
