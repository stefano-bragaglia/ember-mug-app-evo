"""Menu actions: what happens when the user clicks something."""

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from app_stub import FakeMug
from app_stub import make_app
from app_stub import mug_data
from ember_mug.consts import TemperatureUnit
from helpers import explode

from ember_mug_app import app
from ember_mug_app import config
from ember_mug_app.config import f_to_c
from ember_mug_app.drinklog import DrinkTracker


@pytest.fixture(autouse=True)
def popups(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Record rumps alerts and prompts instead of showing them; make AppHelper.callAfter immediate."""
    seen = SimpleNamespace(alerts=[], quit=False, window_text=None, window_clicked=True, windows=[])
    monkeypatch.setattr(app.rumps, "alert", lambda *a, **k: seen.alerts.append(a))
    monkeypatch.setattr(app.rumps, "quit_application", lambda: setattr(seen, "quit", True))

    class Window:
        def __init__(self, message: Any, title: Any, default_text: Any = "", **kw: Any) -> None:
            seen.windows.append((message, title, default_text))

        def run(self) -> Any:
            return SimpleNamespace(clicked=seen.window_clicked, text=seen.window_text or "")

    monkeypatch.setattr(app.rumps, "Window", Window)
    monkeypatch.setattr(app.AppHelper, "callAfter", lambda fn, *a: fn(*a))
    return seen


def connected_app(**config_overrides: Any) -> Any:
    """An app with a connected fake mug whose coroutines run to completion immediately."""
    a = make_app(real=("set_target_c", "hand_off", "take_back", "open_drink_log"), **config_overrides)
    a.mug, a.connected = FakeMug(), True
    a.data = mug_data()
    a.submitted = []

    def submit(coro: Any) -> Any:
        a.submitted.append(coro.__qualname__)
        asyncio.run(coro)

    a._submit = submit
    return a


# ---- requiring a connection -----------------------------------------------------------------------------------


def test_actions_refuse_without_a_connection(popups: Any) -> None:
    a = make_app(real=("set_target_c",))
    for action in (
        lambda: a.set_target_c(55),
        lambda: a.heating_off(None),
        lambda: a.set_led((0, 0, 255)),
        lambda: a.rename_mug(None),
        lambda: a.custom_temperature(None),
    ):
        action()
    assert len(popups.alerts) == 5
    assert popups.alerts[0][0] == "Not Connected"


# ---- temperature -----------------------------------------------------------------------------------------------


def test_set_target_is_clamped_and_submitted() -> None:
    a = connected_app()
    a.set_target_c(90.0)
    a.set_target_c(10.0)
    assert a.mug.calls == [("set_target_temp", config.MAX_TEMP_C), ("set_target_temp", config.MIN_TEMP_C)]


def test_heating_off_sends_zero_not_the_minimum() -> None:
    a = connected_app()
    a.heating_off(None)
    assert a.mug.calls == [("set_target_temp", 0)]


# ---- LED -------------------------------------------------------------------------------------------------------


def test_set_led_remembers_the_colour() -> None:
    a = connected_app()
    a.set_led((0, 0, 255))
    assert a.config["led_colour"] == [0, 0, 255]
    assert config.load_config()["led_colour"] == [0, 0, 255]
    assert a.mug.calls == [("set_led_colour", (0, 0, 255))]


def test_default_white_clears_the_remembered_colour() -> None:
    a = connected_app(led_colour=[0, 0, 255])
    a.set_led((255, 255, 255))
    assert a.config["led_colour"] is None


# ---- units -----------------------------------------------------------------------------------------------------


def test_set_unit_saves_and_retitles_the_menu_and_syncs_the_mug() -> None:
    a = connected_app(temperature_unit="F")
    a.preset_items = {"Hot": SimpleNamespace(title=""), "Warm": SimpleNamespace(title="")}
    a.config["presets_f"] = {"Hot": 140, "Warm": 130}
    a.schedule_rule_items = [SimpleNamespace(title="") for _ in a.config["schedule"]]
    a.set_unit("C")
    assert config.load_config()["temperature_unit"] == "C"
    assert a.preset_items["Hot"].title == "Hot (60.0°C)"
    assert a.schedule_rule_items[0].title.startswith("Morning: 05:00–11:00 → 60.0°C")
    assert ("set_temperature_unit", TemperatureUnit.CELSIUS) in a.mug.calls
    assert a.rendered == 2  # once after the mug's unit changed, once for the menu


def test_set_unit_without_syncing_when_disabled_or_disconnected() -> None:
    a = connected_app(sync_unit_to_mug=False)
    a.schedule_rule_items = [SimpleNamespace(title="") for _ in a.config["schedule"]]
    a.set_unit("C")
    assert a.mug.calls == []
    b = connected_app()
    b.connected = False
    b.schedule_rule_items = [SimpleNamespace(title="") for _ in b.config["schedule"]]
    b.set_unit("C")
    assert b.mug.calls == []


def test_set_unit_can_skip_rendering() -> None:
    a = connected_app()
    a.schedule_rule_items = [SimpleNamespace(title="") for _ in a.config["schedule"]]
    a.set_unit("F", render=False)
    assert a.rendered == 0


def test_unit_sync_only_writes_when_the_mug_differs() -> None:
    a = connected_app(temperature_unit="F")
    a.mug.data.temperature_unit = TemperatureUnit.FAHRENHEIT
    asyncio.run(a._sync_unit())
    assert a.mug.calls == []
    a.config["temperature_unit"] = "C"
    asyncio.run(a._sync_unit())
    assert a.mug.calls == [("set_temperature_unit", TemperatureUnit.CELSIUS)]


def test_unit_sync_without_a_mug_does_nothing() -> None:
    a = make_app()
    asyncio.run(a._sync_unit())


# ---- toggles ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "key", "default"),
    [
        ("toggle_notify_perfect", "notify_on_perfect", True),
        ("toggle_notify_left_behind", "notify_left_behind", True),
        ("toggle_notify_battery", "notify_low_battery", True),
        ("toggle_auto_schedule", "auto_schedule", False),
    ],
)
def test_toggles_flip_and_persist(method: Any, key: Any, default: Any) -> None:
    a = make_app()
    getattr(a, method)(None)
    assert a.config[key] is (not default)
    assert config.load_config()[key] is (not default)
    getattr(a, method)(None)
    assert config.load_config()[key] is default


def test_login_item_toggle(monkeypatch: pytest.MonkeyPatch, popups: Any) -> None:
    calls = []
    installed = {"v": False}
    monkeypatch.setattr(app, "login_item_installed", lambda: installed["v"])
    monkeypatch.setattr(app, "set_login_item", lambda enabled: calls.append(enabled))  # noqa: PLW0108 - called with enabled=
    a = make_app()
    a.toggle_login_item(None)
    installed["v"] = True
    a.toggle_login_item(None)
    assert calls == [True, False]


def test_login_item_failure_is_shown(monkeypatch: pytest.MonkeyPatch, popups: Any) -> None:
    def boom(enabled: Any) -> Any:
        raise OSError("launchctl broke")

    monkeypatch.setattr(app, "login_item_installed", lambda: False)
    monkeypatch.setattr(app, "set_login_item", boom)
    make_app().toggle_login_item(None)
    assert "launchctl broke" in popups.alerts[0][1]


# ---- schedule --------------------------------------------------------------------------------------------------


def test_apply_schedule_now_uses_the_current_rule() -> None:
    rule = {"label": "Always", "start": "00:00", "end": "23:59", "temp_f": 135}
    a = connected_app(schedule=[rule])
    a.apply_schedule_now(None)
    [(name, temp)] = a.mug.calls
    assert name == "set_target_temp" and temp == pytest.approx(f_to_c(135))


def test_apply_schedule_now_tells_you_when_no_rule_applies(popups: Any) -> None:
    a = connected_app(schedule=[])
    a.apply_schedule_now(None)
    assert popups.alerts[0][0] == "Schedule"
    assert a.mug.calls == []


# ---- rename and custom temperature (they ask the user) -------------------------------------------------------------------


def test_rename_sends_the_trimmed_name(popups: Any) -> None:
    a = connected_app()
    popups.window_text = "  Morning  "
    a.rename_mug(None)
    assert ("set_name", "Morning") in a.mug.calls
    assert popups.windows[0][2] == "Ember Ceramic Mug"  # the current name is offered


def test_rename_cancelled_or_blank_does_nothing(popups: Any) -> None:
    a = connected_app()
    popups.window_clicked = False
    a.rename_mug(None)
    popups.window_clicked, popups.window_text = True, "   "
    a.rename_mug(None)
    assert a.mug.calls == []


@pytest.mark.parametrize(("typed", "sent_c"), [("140", f_to_c(140)), ("135°F", f_to_c(135)), ("130 f", f_to_c(130))])
def test_custom_temperature_in_fahrenheit(popups: Any, typed: Any, sent_c: Any) -> None:
    a = connected_app(temperature_unit="F")
    popups.window_text = typed
    a.custom_temperature(None)
    [(_, sent)] = a.mug.calls
    assert sent == pytest.approx(sent_c)


def test_custom_temperature_in_celsius(popups: Any) -> None:
    a = connected_app(temperature_unit="C")
    popups.window_text = "57.5"
    a.custom_temperature(None)
    assert a.mug.calls == [("set_target_temp", 57.5)]


def test_custom_temperature_rejects_text_and_out_of_range_values(popups: Any) -> None:
    a = connected_app(temperature_unit="F")
    popups.window_text = "hot"
    a.custom_temperature(None)
    popups.window_text = "200"
    a.custom_temperature(None)
    popups.window_text = "100"
    a.custom_temperature(None)
    assert [alert[0] for alert in popups.alerts] == ["Invalid Input", "Out of Range", "Out of Range"]
    assert a.mug.calls == []


def test_custom_temperature_offers_the_current_target(popups: Any) -> None:
    a = connected_app(temperature_unit="F")
    a.data = mug_data(target=60.0)
    popups.window_clicked = False
    a.custom_temperature(None)
    assert popups.windows[0][2] == "140"


# ---- hand-off and reconnect ------------------------------------------------------------------------------------


class FakeLoop:
    def __init__(self) -> None:
        self.scheduled = []

    def call_soon_threadsafe(self, fn: Any, *args: Any) -> Any:
        self.scheduled.append(fn)


def test_hand_off_pauses_and_wakes_the_loop(clock: SimpleNamespace) -> None:
    a = connected_app()
    a.loop = FakeLoop()
    a.hand_off(1800)
    assert a.paused_until == clock.now + 1800
    assert a.handoff_item.title == "Take Mug Back Now"
    assert a.status_text.startswith("Handed off to phone until")
    assert a.loop.scheduled == [a._reconnect_requested.set]


def test_take_back_resumes_immediately(clock: SimpleNamespace) -> None:
    a = connected_app()
    a.loop = FakeLoop()
    a.hand_off(1800)
    a.take_back()
    assert a.paused_until == 0.0
    assert a.handoff_item.title == "Hand Off to Phone (30 min)"
    assert a.status_text == "Reconnecting…"


def test_toggle_handoff_alternates(clock: SimpleNamespace) -> None:
    a = connected_app()
    a.loop = FakeLoop()
    a.toggle_handoff(None)
    assert a.paused_until > clock.now
    a.toggle_handoff(None)
    assert a.paused_until == 0.0


def test_reconnect_clears_a_pause(clock: SimpleNamespace) -> None:
    a = connected_app()
    a.paused_until = clock.now + 500
    a.reconnect(None)
    assert a.paused_until == 0.0 and a.status_text == "Reconnecting…"


# ---- quitting --------------------------------------------------------------------------------------------------


def test_quit_stops_the_loop_removes_the_status_file_and_quits(popups: Any) -> None:
    a = make_app()
    app.SUPPORT_DIR.mkdir(parents=True)
    app.STATUS_PATH.write_text("{}")
    a.quit()
    assert a._stop.is_set()
    assert not app.STATUS_PATH.exists()
    assert popups.quit is True


def test_quit_disconnects_the_mug_first(popups: Any) -> None:
    a = make_app()
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    a.loop, a.mug = loop, FakeMug()
    try:
        a.quit()
        assert ("disconnect",) in a.mug.calls
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


# ---- submitting work to the BLE loop ---------------------------------------------------------------------------------


def test_submit_without_a_loop_is_a_no_op() -> None:
    a = make_app()

    async def work() -> Any:
        raise AssertionError("must not run")

    coro = work()
    a._submit(coro)
    coro.close()


def test_submit_runs_on_the_loop_and_reports_failures(popups: Any) -> None:
    a = make_app()
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    a.loop = loop
    done = threading.Event()

    async def fails() -> Any:
        try:
            raise RuntimeError("write failed")
        finally:
            loop.call_later(0.05, done.set)

    try:
        a._submit(fails())
        assert done.wait(2)
        thread.join(0.2)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()
    assert any("write failed" in str(alert) for alert in popups.alerts)


# ---- files and windows -----------------------------------------------------------------------------------------


def test_open_drink_log_writes_the_page_and_opens_it(tracker: DrinkTracker, spawned: list[list[str]]) -> None:
    a = make_app(real=("open_drink_log",))
    a.tracker = tracker
    a.open_drink_log(None)
    page = app.SUPPORT_DIR / "drink-log.html"
    assert page.read_text().rstrip().endswith("</html>")
    assert spawned == [["open", str(page)]]


def test_open_drink_log_reports_failure(popups: Any, spawned: list[list[str]]) -> None:
    a = make_app(real=("open_drink_log",))
    a.tracker = SimpleNamespace(all_rows=explode)
    a.open_drink_log(None)
    assert popups.alerts[0][0] == "Drink Log"
    assert spawned == []


def test_open_config_creates_the_file_first(spawned: list[list[str]]) -> None:
    a = make_app()
    a.open_config(None)
    assert json.loads(app.CONFIG_PATH.read_text())["temperature_unit"] == "F"
    assert spawned == [["open", "-t", str(app.CONFIG_PATH)]]


def test_open_log_opens_console(spawned: list[list[str]]) -> None:
    make_app().open_log(None)
    assert spawned == [["open", "-a", "Console", str(app.LOG_PATH)]]
