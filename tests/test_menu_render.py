"""What the menu bar and the menu show for each mug state: the exact strings."""

from types import SimpleNamespace
from typing import Any

import pytest
from app_stub import make_app
from app_stub import mug_data
from ember_mug.consts import LiquidState

from ember_mug_app import app
from ember_mug_app.config import LED_COLOURS

ITEMS = [
    "status_item",
    "today_item",
    "battery_item",
    "liquid_item",
    "current_item",
    "target_item",
    "eta_item",
    "led_item",
    "info_name_item",
    "info_model_item",
    "info_serial_item",
    "info_firmware_item",
    "info_address_item",
    "info_unit_item",
    "info_battery_temp_item",
    "unit_f_item",
    "unit_c_item",
    "notify_perfect_item",
    "notify_battery_item",
    "notify_left_behind_item",
    "auto_schedule_item",
    "login_item",
]


def menu_app(**config: Any) -> Any:
    a = make_app(real=("_render", "_refresh_settings_marks"), **config)
    for name in ITEMS:
        setattr(a, name, SimpleNamespace(title="", state=0))
    a.led_items = {rgb: SimpleNamespace(state=0) for _, rgb in LED_COLOURS}
    a.schedule_rule_items = [SimpleNamespace(state=0) for _ in a.config["schedule"]]
    a.title = ""
    a.prefix = ""
    a.tracker.today_line = lambda use_f: "Today: no cups yet"
    a.tracker.daily_summary = lambda: {"cups": 0}
    a._popover = None
    a.connected = True
    a.status_text = "Connected"
    return a


def shown(a: Any, **data: Any) -> Any:
    a.data = mug_data(**data)
    a._render()
    return a


# ---- the menu bar title --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "unit", "current", "title"),
    [
        (LiquidState.HEATING, "F", 55.0, "131°F ▲"),
        (LiquidState.COOLING, "F", 55.0, "131°F ▼"),
        (LiquidState.TARGET_TEMPERATURE, "F", 60.0, "140°F ✓"),
        (LiquidState.HEATING, "C", 55.25, "55.2°C ▲"),
        (LiquidState.COLD_NO_TEMP_CONTROL, "F", 20.0, "68°F"),
        (LiquidState.EMPTY, "F", 20.0, "Empty"),
        (LiquidState.STANDBY, "F", 20.0, "Empty"),
        (LiquidState.FILLING, "F", 20.0, "Filling"),
    ],
)
def test_title_per_state(state: Any, unit: Any, current: Any, title: Any) -> None:
    a = shown(menu_app(temperature_unit=unit), state=state, current=current)
    assert a.title == title


def test_the_title_uses_the_configured_prefix() -> None:
    a = menu_app()
    a.prefix = "🫖 "
    shown(a, state=LiquidState.HEATING, current=55.0)
    assert a.title == "🫖 131°F ▲"


def test_disconnected_titles(clock: SimpleNamespace) -> None:
    a = menu_app()
    a.connected, a.status_text = False, "Searching for mug…"
    a._render()
    assert a.title == "…"
    assert a.status_item.title == "Status: Searching for mug…"
    assert a.eta_item.title == "Ready in: --"
    a.status_text = "Mug not reachable — retrying in 5s"
    a._render()
    assert a.title == "--"
    a.paused_until = clock.now + 600
    a._render()
    assert a.title == "on phone"


def test_no_data_yet_counts_as_disconnected() -> None:
    a = menu_app()
    a.data = None
    a._render()
    assert a.title == "--"


# ---- the menu lines --------------------------------------------------------------------------------------------


def test_status_and_model_line() -> None:
    a = shown(menu_app(), state=LiquidState.HEATING)
    assert a.status_item.title == "Status: Connected · Ember Mug 2"


def test_liquid_line_includes_how_full() -> None:
    a = shown(menu_app(), state=LiquidState.HEATING, level=20)
    assert a.liquid_item.title == "Liquid: Heating · 67% full"


def test_liquid_line_for_an_empty_mug_has_no_percentage() -> None:
    a = shown(menu_app(), state=LiquidState.EMPTY, level=0)
    assert a.liquid_item.title == "Liquid: Empty"


def test_full_level_is_capped() -> None:
    a = shown(menu_app(), state=LiquidState.HEATING, level=36)
    assert a.liquid_item.title.endswith("100% full")


def test_current_and_target_lines() -> None:
    a = shown(menu_app(), current=55.25, target=60.0)
    assert a.current_item.title == "Current: 131.4°F"
    assert a.target_item.title == "Target: 140°F"


def test_heating_off_is_shown_as_such() -> None:
    a = shown(menu_app(), target=0)
    assert a.target_item.title == "Target: Heating off"


@pytest.mark.parametrize(
    ("state", "eta", "text"),
    [
        (LiquidState.HEATING, 100, "Ready in: ~2 min"),
        (LiquidState.HEATING, 10, "Ready in: ~1 min"),
        (LiquidState.HEATING, None, "Ready in: estimating…"),
        (LiquidState.TARGET_TEMPERATURE, None, "Ready in: now ✓"),
        (LiquidState.COOLING, 100, "Ready in: --"),
        (LiquidState.EMPTY, None, "Ready in: --"),
    ],
)
def test_ready_in_line(state: Any, eta: Any, text: str) -> None:
    a = menu_app()
    a.eta_seconds = eta
    shown(a, state=state)
    assert a.eta_item.title == text


def test_led_line_and_marks() -> None:
    a = shown(menu_app())
    assert a.led_item.title == "LED: #ffffff"
    assert a.led_items[(255, 255, 255)].state == 1
    assert sum(item.state for item in a.led_items.values()) == 1


def test_battery_line_comes_from_the_battery_text() -> None:
    a = shown(menu_app(), percent=64.0, on_base=True)
    assert a.battery_item.title.startswith("Battery: 64% ⚡ charging")


def test_mug_info_lines() -> None:
    a = shown(menu_app(mug_address="AA:BB"))
    assert a.info_name_item.title == "Name: Ember Ceramic Mug"
    assert a.info_model_item.title == "Model: Ember Mug 2"
    assert a.info_serial_item.title == "Serial: SN1"
    assert a.info_firmware_item.title == "Firmware: 500 (hw 10, boot 3)"
    assert a.info_address_item.title == "Address: AA:BB"
    assert a.info_unit_item.title == "Mug display unit: F"


def test_battery_temperature_line() -> None:
    a = menu_app()
    shown(a)
    assert a.info_battery_temp_item.title == "Battery temperature: --"
    a.battery_temp_c = 24.5
    a._render()
    assert a.info_battery_temp_item.title == "Battery temperature: 76.1°F"


def test_the_active_schedule_rule_is_marked() -> None:
    rules = [
        {"label": "Never", "start": "00:00", "end": "00:00", "temp_f": 130},
        {"label": "Always", "start": "00:00", "end": "23:59", "temp_f": 140},
    ]
    a = menu_app(schedule=rules)
    a.schedule_rule_items = [SimpleNamespace(state=0) for _ in rules]
    shown(a)
    assert [item.state for item in a.schedule_rule_items] == [0, 1]


def test_today_line_is_shown() -> None:
    a = shown(menu_app())
    assert a.today_item.title == "Today: no cups yet"


def test_a_broken_drink_tracker_does_not_break_the_menu() -> None:
    a = menu_app()

    def boom(use_f: bool) -> Any:
        raise ValueError("bad drink file")

    a.tracker.today_line = boom
    shown(a, state=LiquidState.HEATING, current=55.0)
    assert a.title == "131°F ▲"


def test_render_writes_the_status_file_and_refreshes_the_popover() -> None:
    a = menu_app()
    refreshed = []
    a._popover = SimpleNamespace(maybe_refresh=lambda: refreshed.append(True))
    shown(a)
    assert app.STATUS_PATH.exists()
    assert refreshed == [True]


# ---- the settings marks ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("unit", "f", "c"), [("F", 1, 0), ("C", 0, 1)])
def test_unit_marks(monkeypatch: pytest.MonkeyPatch, unit: Any, f: Any, c: Any) -> None:
    monkeypatch.setattr(app, "login_item_installed", lambda: False)
    a = menu_app(temperature_unit=unit)
    a._refresh_settings_marks()
    assert (a.unit_f_item.state, a.unit_c_item.state) == (f, c)


def test_notification_schedule_and_login_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "login_item_installed", lambda: True)
    a = menu_app(notify_on_perfect=False, notify_low_battery=True, notify_left_behind=False, auto_schedule=True)
    a._refresh_settings_marks()
    assert a.notify_perfect_item.state == 0
    assert a.notify_battery_item.state == 1
    assert a.notify_left_behind_item.state == 0
    assert a.auto_schedule_item.state == 1
    assert a.login_item.state == 1
