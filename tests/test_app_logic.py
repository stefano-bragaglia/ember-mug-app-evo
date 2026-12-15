"""The app's own decisions, run on a stand-in object: no menu bar, no Bluetooth."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from app_stub import FakeMug
from app_stub import make_app
from app_stub import mug_data
from ember_mug.consts import LiquidState

from ember_mug_app import app
from ember_mug_app import config
from ember_mug_app.config import c_to_f
from ember_mug_app.config import f_to_c


@pytest.fixture
def notes(monkeypatch: pytest.MonkeyPatch) -> Any:
    sent = []
    monkeypatch.setattr(app, "notify", lambda title, msg: sent.append(msg))
    return sent


@pytest.fixture
def ui(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Make AppHelper.callAfter run immediately."""
    monkeypatch.setattr(app.AppHelper, "callAfter", lambda fn, *a: fn(*a))


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---- formatting ------------------------------------------------------------------------------------------------


def test_fmt_temp_in_fahrenheit() -> None:
    a = make_app(temperature_unit="F")
    assert a.fmt_temp(60.0) == "140°F"
    assert a.fmt_temp(60.0, 1) == "140.0°F"


def test_fmt_temp_in_celsius_always_shows_a_decimal() -> None:
    a = make_app(temperature_unit="C")
    assert a.fmt_temp(55.25) == "55.2°C"
    assert a.fmt_temp(55.25, 2) == "55.25°C"


def test_preset_and_rule_titles() -> None:
    a = make_app(temperature_unit="F")
    assert a._preset_title("Hot", 140) == "Hot (140°F)"
    rule = {"label": "Morning", "start": "05:00", "end": "11:00", "temp_f": 140}
    assert a._rule_title(rule) == "Morning: 05:00–11:00 → 140°F"
    assert a._rule_title({}) == "Rule: ?–? → 0°F"
    assert make_app(temperature_unit="C")._rule_title(rule) == "Morning: 05:00–11:00 → 60.0°C"


# ---- battery text ----------------------------------------------------------------------------------------------


def test_battery_text_without_a_battery() -> None:
    assert make_app()._battery_text(mug_data(percent=None)) == "Battery: --"


def test_battery_text_plain() -> None:
    assert make_app()._battery_text(mug_data(percent=80.4)) == "Battery: 80%"


def test_battery_text_while_charging(clock: SimpleNamespace) -> None:
    a = make_app()
    a.history.add(50.0, None, "COOLING", battery=50, on_base=True)
    clock.now += 1800
    a.history.add(50.1, None, "COOLING", battery=60, on_base=True)
    assert a._battery_text(mug_data(percent=60, on_base=True)) == "Battery: 60% ⚡ charging · +20%/h"


def test_battery_text_warns_when_charging_gains_nothing(clock: SimpleNamespace) -> None:
    a = make_app()
    a.history.add(50.0, None, "COOLING", battery=60, on_base=True)
    clock.now += 1200
    a.history.add(50.1, None, "COOLING", battery=60, on_base=True)
    assert "no gain in 20 min" in a._battery_text(mug_data(percent=60, on_base=True))


def test_battery_text_estimates_time_left_when_draining(clock: SimpleNamespace) -> None:
    a = make_app()
    a.history.add(50.0, None, "COOLING", battery=80, on_base=False)
    clock.now += 3600
    a.history.add(50.1, None, "COOLING", battery=70, on_base=False)
    assert a._battery_text(mug_data(percent=70)) == "Battery: 70% · -10%/h (~7.0 h left)"


# ---- notifications ---------------------------------------------------------------------------------------------


def test_drink_ready_notification(notes: Any) -> None:
    a = make_app(temperature_unit="F")
    a._last_liquid_state = LiquidState.HEATING
    a._check_transitions(mug_data(LiquidState.TARGET_TEMPERATURE, current=60.0))
    assert notes == ["Your drink is ready — 140°F"]


def test_drink_ready_notification_can_be_turned_off(notes: Any) -> None:
    a = make_app(notify_on_perfect=False)
    a._last_liquid_state = LiquidState.HEATING
    a._check_transitions(mug_data(LiquidState.TARGET_TEMPERATURE))
    assert notes == []


def test_no_ready_notification_when_arriving_at_target_from_elsewhere(notes: Any) -> None:
    a = make_app()
    a._last_liquid_state = LiquidState.STANDBY
    a._check_transitions(mug_data(LiquidState.TARGET_TEMPERATURE))
    assert notes == []


def test_emptying_and_pouring_are_passed_to_the_drink_tracker(notes: Any, clock: SimpleNamespace) -> None:
    a = make_app()
    a._last_liquid_state = LiquidState.HEATING
    a._check_transitions(mug_data(LiquidState.EMPTY))
    a._check_transitions(mug_data(LiquidState.FILLING))
    assert a.tracker.calls == [("empty", clock.now), ("pour", clock.now)]


def test_standby_after_empty_is_not_a_pour() -> None:
    a = make_app()
    a._last_liquid_state = LiquidState.EMPTY
    a._check_transitions(mug_data(LiquidState.STANDBY))
    assert a.tracker.calls == []


def test_an_unchanged_state_does_nothing(notes: Any) -> None:
    a = make_app()
    a._last_liquid_state = LiquidState.HEATING
    a._check_transitions(mug_data(LiquidState.HEATING))
    assert a.tracker.calls == [] and notes == []


def test_low_battery_is_reported_once_until_it_recovers(notes: Any) -> None:
    a = make_app(low_battery_percent=20)
    a._check_transitions(mug_data(percent=15))
    a._check_transitions(mug_data(percent=14))
    assert notes == ["Mug battery is at 15% — put it on the coaster"]
    a._check_transitions(mug_data(percent=10, on_base=True))  # charging resets it
    a._check_transitions(mug_data(percent=12))
    assert len(notes) == 2


def test_low_battery_notification_can_be_turned_off(notes: Any) -> None:
    a = make_app(notify_low_battery=False)
    a._check_transitions(mug_data(percent=5))
    assert notes == []


def test_battery_just_above_the_threshold_does_not_reset_the_flag(notes: Any) -> None:
    a = make_app(low_battery_percent=20)
    a._check_transitions(mug_data(percent=15))
    a._check_transitions(mug_data(percent=22))  # within the 5% hysteresis
    a._check_transitions(mug_data(percent=15))
    assert len(notes) == 1


# ---- left behind -----------------------------------------------------------------------------------------------


def test_a_full_untouched_mug_at_target_triggers_a_nudge(notes: Any, clock: SimpleNamespace) -> None:
    a = make_app(notify_left_behind_min=20)
    at_target = mug_data(LiquidState.TARGET_TEMPERATURE, level=25)
    a._check_left_behind(at_target)
    clock.now += 19 * 60
    a._check_left_behind(at_target)
    assert notes == []
    clock.now += 2 * 60
    a._check_left_behind(at_target)
    assert len(notes) == 1 and "20 min" in notes[0]
    clock.now += 3600
    a._check_left_behind(at_target)
    assert len(notes) == 1  # only once


def test_a_sip_restarts_the_clock(notes: Any, clock: SimpleNamespace) -> None:
    a = make_app(notify_left_behind_min=20)
    a._check_left_behind(mug_data(LiquidState.TARGET_TEMPERATURE, level=25))
    clock.now += 19 * 60
    a._check_left_behind(mug_data(LiquidState.TARGET_TEMPERATURE, level=24))  # the level dropped
    clock.now += 19 * 60
    a._check_left_behind(mug_data(LiquidState.TARGET_TEMPERATURE, level=24))
    assert notes == []


def test_leaving_target_resets_the_nudge(notes: Any, clock: SimpleNamespace) -> None:
    a = make_app(notify_left_behind_min=20)
    a._check_left_behind(mug_data(LiquidState.TARGET_TEMPERATURE, level=25))
    a._check_left_behind(mug_data(LiquidState.COOLING, level=25))
    assert a._left_behind_level is None
    clock.now += 3600
    a._check_left_behind(mug_data(LiquidState.TARGET_TEMPERATURE, level=25))
    assert notes == []


def test_a_nearly_empty_mug_is_never_nudged(notes: Any, clock: SimpleNamespace) -> None:
    a = make_app(notify_left_behind_min=1)
    low = mug_data(LiquidState.TARGET_TEMPERATURE, level=3)
    a._check_left_behind(low)
    clock.now += 600
    a._check_left_behind(low)
    assert notes == []


def test_left_behind_nudge_can_be_turned_off(notes: Any, clock: SimpleNamespace) -> None:
    a = make_app(notify_left_behind=False, notify_left_behind_min=1)
    d = mug_data(LiquidState.TARGET_TEMPERATURE, level=25)
    a._check_left_behind(d)
    clock.now += 600
    a._check_left_behind(d)
    assert notes == []


def test_charging_problem_is_reported_once(notes: Any, clock: SimpleNamespace) -> None:
    a = make_app()
    a.history.add(50.0, None, "COOLING", battery=60, on_base=True)
    clock.now += 25 * 60
    a.history.add(50.1, None, "COOLING", battery=60, on_base=True)
    a._check_charging_health()
    a._check_charging_health()
    assert len(notes) == 1 and "25 min with no charge" in notes[0]


def test_charging_that_works_is_not_reported(notes: Any, clock: SimpleNamespace) -> None:
    a = make_app()
    a.history.add(50.0, None, "COOLING", battery=60, on_base=True)
    clock.now += 25 * 60
    a.history.add(50.1, None, "COOLING", battery=70, on_base=True)
    a._check_charging_health()
    assert notes == []


# ---- recording samples ----------------------------------------------------------------------------------------


def test_samples_are_only_recorded_while_connected(clock: SimpleNamespace) -> None:
    a = make_app()
    a.data = mug_data()
    a._record_sample()
    assert not a.history.samples
    a.connected = True
    a._record_sample()
    assert len(a.history.samples) == 1


def test_eta_is_computed_only_while_heating(clock: SimpleNamespace) -> None:
    a = make_app()
    a.connected = True
    for i in range(14):
        a.data = mug_data(LiquidState.HEATING, current=40.0 + i, target=60.0)
        a._record_sample()
        clock.now += 10
    assert a.eta_seconds is not None and a.eta_seconds > 0
    a.data = mug_data(LiquidState.COOLING, current=55.0)
    a._record_sample()
    assert a.eta_seconds is None


def test_mug_data_updates_state_and_renders(notes: Any) -> None:
    a = make_app()
    d = mug_data()
    a._on_mug_data(d)
    assert a.data is d
    assert a.rendered == 1


# ---- the status file -------------------------------------------------------------------------------------------


def test_status_snapshot_when_not_connected() -> None:
    a = make_app(mug_address="AA:BB", temperature_unit="C")
    snap = a._status_snapshot()
    assert snap["connected"] is False
    assert snap["address"] == "AA:BB"
    assert snap["unit"] == "C"
    assert snap["today"]["cups"] == 1
    assert "current_c" not in snap


def test_status_snapshot_when_connected(clock: SimpleNamespace) -> None:
    a = make_app()
    a.connected = True
    a.data = mug_data(current=55.25, target=60.0, level=15, percent=78.0)
    a.eta_seconds = 123.4
    snap = a._status_snapshot()
    assert snap["name"] == "Ember Ceramic Mug"
    assert snap["model"] == "Ember Mug 2"
    assert snap["serial"] == "SN1"
    assert snap["firmware"] == 500
    assert snap["current_c"] == 55.25
    assert snap["current_f"] == round(c_to_f(55.25), 1)
    assert snap["target_f"] == 140.0
    assert snap["liquid_state"] == "heating"
    assert snap["liquid_level_percent"] == 50
    assert snap["eta_seconds"] == 123
    assert snap["battery_percent"] == 78.0
    assert snap["led"] == "#ffffff"


def test_status_snapshot_with_heating_off_reports_a_zero_target() -> None:
    a = make_app()
    a.connected = True
    a.data = mug_data(target=0)
    snap = a._status_snapshot()
    assert snap["target_c"] == 0 and snap["target_f"] == 0


def test_level_percent_is_capped_at_one_hundred() -> None:
    a = make_app()
    a.connected = True
    a.data = mug_data(level=40)
    assert a._status_snapshot()["liquid_level_percent"] == 100


def test_status_file_is_written_atomically() -> None:
    a = make_app()
    a._write_status_file()
    assert json.loads(app.STATUS_PATH.read_text())["connected"] is False
    assert not app.STATUS_PATH.with_suffix(".tmp").exists()


# ---- commands from the CLI ----------------------------------------------------------------------------------------


def command(payload: dict[str, Any]) -> Any:
    app.SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
    app.COMMAND_PATH.write_text(json.dumps(payload))


def test_no_command_file_is_a_no_op() -> None:
    run(make_app()._run_pending_command())


def test_command_file_is_consumed_even_when_unreadable() -> None:
    app.SUPPORT_DIR.mkdir(parents=True)
    app.COMMAND_PATH.write_text("{broken")
    run(make_app()._run_pending_command())
    assert not app.COMMAND_PATH.exists()


def test_handoff_takeback_need_no_connection(ui: Any) -> None:
    a = make_app()
    command({"cmd": "handoff", "seconds": 600})
    run(a._run_pending_command())
    command({"cmd": "takeback"})
    run(a._run_pending_command())
    assert a.events == [("hand_off", 600.0), ("take_back",)]


def test_panel_command_toggles_the_popover(ui: Any) -> None:
    a = make_app()
    toggled = []
    a._popover = SimpleNamespace(toggle=lambda: toggled.append(True))
    command({"cmd": "panel"})
    run(a._run_pending_command())
    assert toggled == [True]


def test_device_commands_are_ignored_when_not_connected() -> None:
    a = make_app()
    a.mug = FakeMug()
    command({"cmd": "set_temp", "temp_c": 55})
    run(a._run_pending_command())
    assert a.mug.calls == []
    assert not app.COMMAND_PATH.exists()


@pytest.mark.parametrize(
    ("asked", "sent"), [(55.0, 55.0), (10.0, config.MIN_TEMP_C), (90.0, config.MAX_TEMP_C), (0, 0.0)]
)
def test_set_temp_is_clamped_to_the_mugs_range_but_zero_means_off(asked: Any, sent: Any) -> None:
    a = make_app()
    a.mug, a.connected = FakeMug(), True
    command({"cmd": "set_temp", "temp_c": asked})
    run(a._run_pending_command())
    assert a.mug.calls == [("set_target_temp", sent)]


def test_led_command_sets_and_remembers_the_colour() -> None:
    a = make_app()
    a.mug, a.connected = FakeMug(), True
    command({"cmd": "led", "rgb": [0, 0, 255]})
    run(a._run_pending_command())
    assert a.mug.calls == [("set_led_colour", (0, 0, 255))]
    assert a.config["led_colour"] == [0, 0, 255]
    assert config.load_config()["led_colour"] == [0, 0, 255]


def test_default_white_led_forgets_the_saved_colour() -> None:
    a = make_app(led_colour=[0, 0, 255])
    a.mug, a.connected = FakeMug(), True
    command({"cmd": "led", "rgb": [255, 255, 255]})
    run(a._run_pending_command())
    assert a.config["led_colour"] is None


def test_refresh_command_reads_everything() -> None:
    a = make_app()
    a.mug, a.connected = FakeMug(), True
    command({"cmd": "refresh"})
    run(a._run_pending_command())
    assert a.mug.calls == [("update_all",)]


def test_a_failing_command_is_logged_not_raised() -> None:
    a = make_app()
    a.mug, a.connected = FakeMug(), True
    command({"cmd": "set_temp"})  # missing temp_c
    run(a._run_pending_command())
    assert a.rendered == 1


# ---- saved LED and schedule ------------------------------------------------------------------------------------


def test_saved_led_is_re_applied_when_the_mug_forgot_it() -> None:
    a = make_app(led_colour=[0, 255, 0])
    a.mug = FakeMug(led=(255, 255, 255))
    run(a._apply_saved_led())
    assert a.mug.calls == [("set_led_colour", (0, 255, 0))]


def test_saved_led_is_left_alone_when_it_already_matches() -> None:
    a = make_app(led_colour=[0, 255, 0])
    a.mug = FakeMug(led=(0, 255, 0))
    run(a._apply_saved_led())
    assert a.mug.calls == []


def test_no_saved_led_means_nothing_to_apply() -> None:
    a = make_app(led_colour=None)
    a.mug = FakeMug()
    run(a._apply_saved_led())
    assert a.mug.calls == []


def test_schedule_applies_the_rule_for_the_time_of_day(monkeypatch: pytest.MonkeyPatch) -> None:
    rule = {"label": "Morning", "start": "00:00", "end": "23:59", "temp_f": 140}
    a = make_app(auto_schedule=True, schedule=[rule])
    a.mug = FakeMug(target_temp=50.0)
    run(a._maybe_apply_schedule("refill"))
    [(name, target)] = a.mug.calls
    assert name == "set_target_temp"
    assert target == pytest.approx(f_to_c(140))


def test_schedule_does_nothing_when_the_target_already_matches() -> None:
    rule = {"label": "Morning", "start": "00:00", "end": "23:59", "temp_f": 140}
    a = make_app(auto_schedule=True, schedule=[rule])
    a.mug = FakeMug(target_temp=f_to_c(140))
    run(a._maybe_apply_schedule("refill"))
    assert a.mug.calls == []


def test_schedule_is_off_by_default() -> None:
    a = make_app(auto_schedule=False)
    a.mug = FakeMug()
    run(a._maybe_apply_schedule("refill"))
    assert a.mug.calls == []


def test_schedule_temperature_is_clamped() -> None:
    rule = {"label": "Hot", "start": "00:00", "end": "23:59", "temp_f": 200}
    a = make_app(auto_schedule=True, schedule=[rule])
    a.mug = FakeMug(target_temp=50.0)
    run(a._maybe_apply_schedule("refill"))
    assert a.mug.calls == [("set_target_temp", config.MAX_TEMP_C)]


# ---- actions from the panel --------------------------------------------------------------------------------------------


def test_panel_preset_link_sets_the_temperature() -> None:
    a = make_app()
    a.handle_action_url("embermug://set-temp/140")
    assert a.events == [("set_target_c", pytest.approx(f_to_c(140)))]


def test_panel_heating_off_link() -> None:
    a = make_app()
    a.handle_action_url("embermug://heating-off")
    assert a.events == [("set_target_c", 0)]


def test_panel_open_log_link() -> None:
    a = make_app()
    a.handle_action_url("embermug://open-log")
    assert a.events == [("open_drink_log",)]


def test_panel_ignores_a_bad_temperature_and_unknown_links() -> None:
    a = make_app()
    a.handle_action_url("embermug://set-temp/hot")
    a.handle_action_url("embermug://who-knows")
    assert a.events == []


# ---- finding a mug macOS already holds ---------------------------------------------------------------------------------


def fake_adapter(monkeypatch: pytest.MonkeyPatch, devices: Any = None, error: Any = None) -> Any:
    seen = {}

    class Adapter:
        async def get_connected_devices(self, uuids: Any) -> Any:
            seen["uuids"] = uuids
            if error:
                raise error
            return devices

    class Bleak:
        @staticmethod
        async def get() -> Any:
            return Adapter()

    monkeypatch.setattr(app, "BleakAdapter", Bleak)
    return seen


def device(address: str, name: str = "Ember Ceramic Mug") -> Any:
    return SimpleNamespace(address=address, name=name)


def test_connected_mug_is_found_by_address(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = fake_adapter(monkeypatch, [device("A"), device("B")])
    assert run(app._find_connected_mug("B")).address == "B"
    assert seen["uuids"] == [app.EMBER_SERVICE_UUID]


def test_any_connected_mug_is_used_when_no_address_is_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_adapter(monkeypatch, [device("A")])
    assert run(app._find_connected_mug("")).address == "A"


def test_a_different_connected_mug_is_used_when_the_saved_one_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_adapter(monkeypatch, [device("A")])
    assert run(app._find_connected_mug("Z")).address == "A"


def test_no_connected_mug(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_adapter(monkeypatch, [])
    assert run(app._find_connected_mug("A")) is None


def test_a_bluetooth_error_means_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_adapter(monkeypatch, error=RuntimeError("bluetooth off"))
    assert run(app._find_connected_mug("A")) is None


# ---- re-subscribing to the statistics stream --------------------------------------------------------------------------------


def test_stats_resync_restarts_the_notifications(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def quick(_seconds: Any = 0) -> Any:
        await real_sleep(0)

    monkeypatch.setattr(app.asyncio, "sleep", quick)
    a = make_app()
    events: list[Any] = []

    async def stop_notify(uuid: Any) -> Any:
        events.append(("stop", uuid))

    async def start_notify(uuid: Any, callback: Any) -> Any:
        events.append(("start", uuid, callback))

    a.mug, a.connected = FakeMug(), True
    a.mug._client = SimpleNamespace(is_connected=True, stop_notify=stop_notify, start_notify=start_notify)
    command({"cmd": "stats_resync"})
    run(a._run_pending_command())
    uuid = str(app.MugCharacteristic.STATISTICS.uuid)
    assert events == [("stop", uuid), ("start", uuid, a._on_statistics)]


def test_stats_resync_survives_a_failing_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def quick(_seconds: Any = 0) -> Any:
        await real_sleep(0)

    monkeypatch.setattr(app.asyncio, "sleep", quick)
    a = make_app()
    started = []

    async def stop_notify(uuid: Any) -> Any:
        raise OSError("not subscribed")

    async def start_notify(uuid: Any, callback: Any) -> Any:
        started.append(uuid)

    a.mug, a.connected = FakeMug(), True
    a.mug._client = SimpleNamespace(is_connected=True, stop_notify=stop_notify, start_notify=start_notify)
    command({"cmd": "stats_resync"})
    run(a._run_pending_command())
    assert len(started) == 1


def test_dump_gatt_and_probe_commands_are_dispatched() -> None:
    a = make_app()
    a.mug, a.connected = FakeMug(), True
    calls: list[Any] = []

    async def dump() -> Any:
        calls.append("dump")

    async def probe(cmd: dict[str, Any]) -> Any:
        calls.append(("probe", cmd["op"]))

    a._dump_gatt, a._probe = dump, probe
    command({"cmd": "dump_gatt"})
    run(a._run_pending_command())
    command({"cmd": "probe", "op": "read"})
    run(a._run_pending_command())
    assert calls == ["dump", ("probe", "read")]
