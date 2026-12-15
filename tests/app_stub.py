"""A stand-in for EmberMenuBar: the real methods, run on a plain object with fake collaborators."""

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import Any

from ember_mug.consts import LiquidState
from ember_mug.consts import TemperatureUnit

from ember_mug_app.app import EmberMenuBar
from ember_mug_app.config import DEFAULT_CONFIG
from ember_mug_app.history import TemperatureHistory

METHODS = [
    "fmt_temp",
    "_preset_title",
    "_rule_title",
    "_battery_text",
    "_check_left_behind",
    "_check_charging_health",
    "_check_transitions",
    "_on_state_change",
    "_update_tracker",
    "_check_low_battery",
    "_record_sample",
    "_on_mug_data",
    "_status_snapshot",
    "_write_status_file",
    "_apply_saved_led",
    "_maybe_apply_schedule",
    "_run_pending_command",
    "_take_command",
    "_mug_ready",
    "_app_command",
    "_cmd_set_temp",
    "_cmd_led",
    "_cmd_refresh",
    "_cmd_dump_gatt",
    "_cmd_stats_resync",
    "handle_action_url",
    "_session",
    "_locate_mug",
    "_start_session",
    "_rename_pending",
    "_watch",
    "_after_full_refresh",
    "_report_changes",
    "_ble_main",
    "_sleep_or_reconnect",
    "_handoff_tick",
    "_connection_lost",
    "_retry_after",
    "_set_mug_clock",
    "_subscribe_statistics",
    "_on_statistics",
    "_sync_unit",
    "_write_target",
    "_write_led",
    "_write_name",
    "set_target_c",
    "heating_off",
    "set_led",
    "set_unit",
    "toggle_notify_perfect",
    "toggle_notify_left_behind",
    "toggle_notify_battery",
    "toggle_auto_schedule",
    "apply_schedule_now",
    "hand_off",
    "take_back",
    "reconnect",
    "toggle_handoff",
    "_require_connection",
    "_submit",
    "quit",
    "toggle_login_item",
    "open_drink_log",
    "open_config",
    "open_log",
    "rename_mug",
    "custom_temperature",
    "_current_target_text",
    "_probe",
    "_reload_popover_soon",
    "_probe_read",
    "_probe_set_clock",
    "_probe_register",
    "_dump_gatt",
    "_render",
    "_render_disconnected",
    "_render_title",
    "_render_readings",
    "_render_eta",
    "_render_led",
    "_render_info",
    "_refresh_settings_marks",
]

# Methods that tests of other methods replace with recorders, unless the test asks for the real one.
RECORDED = ("hand_off", "take_back", "set_target_c", "open_drink_log")  # see make_app(real=...)


class FakeMug:
    def __init__(self, target_temp: Any = 55.0, led: Any = (255, 255, 255)) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self._client: Any = None
        self.data = SimpleNamespace(
            target_temp=target_temp,
            led_colour=SimpleNamespace(red=led[0], green=led[1], blue=led[2]),
            temperature_unit=TemperatureUnit.FAHRENHEIT,
        )

    async def set_target_temp(self, c: Any) -> Any:
        self.calls.append(("set_target_temp", c))

    async def set_led_colour(self, colour: Any) -> Any:
        self.calls.append(("set_led_colour", (colour.red, colour.green, colour.blue)))

    async def update_all(self) -> Any:
        self.calls.append(("update_all",))
        return []

    async def set_name(self, name: str) -> Any:
        self.calls.append(("set_name", name))

    async def set_temperature_unit(self, unit: Any) -> Any:
        self.calls.append(("set_temperature_unit", unit))

    async def disconnect(self) -> Any:
        self.calls.append(("disconnect",))


def make_app(real: Any = (), **config_overrides: Any) -> Any:  # noqa: C901 - a builder of many small fakes
    class Stub:
        use_f = EmberMenuBar.use_f

        def __getattr__(self, name: str) -> Any:
            raise AttributeError(name)  # only reached for attributes that were never set

        def __setattr__(self, name: str, value: Any) -> None:
            object.__setattr__(self, name, value)

    for name in METHODS:
        setattr(Stub, name, getattr(EmberMenuBar, name))
    stub = Stub()
    stub.config = {**json.loads(json.dumps(DEFAULT_CONFIG)), **config_overrides}
    stub.history = TemperatureHistory(hours=12)
    stub.tracker = SimpleNamespace(
        calls=[],
        mark_empty=lambda ts: stub.tracker.calls.append(("empty", ts)),
        mark_pour=lambda ts: stub.tracker.calls.append(("pour", ts)),
        save_state=lambda: stub.tracker.calls.append(("save",)),
        daily_summary=lambda: {
            "date": "2026-12-15",
            "cups": 1,
            "consumed_ml": 100,
            "first_pour": "x",
            "last_pour": "y",
            "avg_time_to_target_s": None,
            "abandoned": 0,
            "in_progress": False,
        },
    )
    stub.data = None
    stub.mug = None
    stub.connected = False
    stub.status_text = "Connected"
    stub.eta_seconds = None
    stub.battery_temp_c = None
    stub.loop = None
    stub._popover = None
    stub._last_liquid_state = None
    stub._low_battery_notified = False
    stub._left_behind_since = None
    stub._left_behind_level = None
    stub._left_behind_notified = False
    stub._no_charge_notified = False
    stub.rendered = 0
    stub._render_later = lambda: setattr(stub, "rendered", stub.rendered + 1)
    stub.events = []
    recorders = {
        "hand_off": lambda s: stub.events.append(("hand_off", s)),
        "take_back": lambda: stub.events.append(("take_back",)),
        "set_target_c": lambda c: stub.events.append(("set_target_c", c)),
        "open_drink_log": lambda _: stub.events.append(("open_drink_log",)),
    }
    if "_read_battery_extras" in real:
        stub._read_battery_extras = EmberMenuBar._read_battery_extras.__get__(stub)
    for name, recorder in recorders.items():
        if name not in real:
            setattr(stub, name, recorder)
    stub._stop = threading.Event()
    stub._reconnect_requested = asyncio.Event()
    stub._seen_but_refused = False
    stub.paused_until = 0.0
    stub.pending_name = None
    stub.handoff_item = SimpleNamespace(title="Hand Off to Phone (30 min)")
    stub.preset_items = {}
    stub.schedule_rule_items = []
    if "_refresh_settings_marks" not in real:
        stub._refresh_settings_marks = lambda: None
    if "_render" not in real:
        stub._render = lambda: setattr(stub, "rendered", stub.rendered + 1)
    stub.alerts = []
    if "_read_battery_extras" not in real:
        stub._read_battery_extras = lambda: asyncio.sleep(0)
    return stub


def mug_data(
    state: Any = LiquidState.HEATING,
    level: Any = 20,
    current: Any = 50.0,
    target: Any = 60.0,
    percent: Any = 80.0,
    on_base: Any = False,
) -> Any:
    return SimpleNamespace(
        liquid_state=state,
        liquid_state_display=state.name.title(),
        liquid_level=level,
        current_temp=current,
        target_temp=target,
        battery=SimpleNamespace(percent=percent, on_charging_base=on_base) if percent is not None else None,
        name="Ember Ceramic Mug",
        model_info=SimpleNamespace(name="Ember Mug 2", model="CM19"),
        meta=SimpleNamespace(serial_number="SN1"),
        firmware=SimpleNamespace(version=500, hardware=10, bootloader=3),
        led_colour=SimpleNamespace(red=255, green=255, blue=255, as_hex=lambda: "#ffffff"),
        temperature_unit=SimpleNamespace(value="F"),
    )
