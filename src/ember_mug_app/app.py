"""The menu bar app."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
import threading
import time
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

import rumps
from AppKit import NSApplication
from AppKit import NSApplicationActivationPolicyAccessory
from AppKit import NSImage
from bleak import BleakAdapter
from bleak import BleakError
from ember_mug.consts import LiquidState
from ember_mug.consts import MugCharacteristic
from ember_mug.consts import TemperatureUnit
from ember_mug.data import BatteryInfo
from ember_mug.data import Colour
from ember_mug.data import ModelInfo
from ember_mug.data import MugData
from ember_mug.mug import EmberMug
from ember_mug.scanner import find_device
from ember_mug.utils import get_model_info_from_advertiser_data
from ember_mug.utils import guess_model_from_name
from PyObjCTools import AppHelper

from . import __version__
from . import drinklog
from .config import APP_NAME
from .config import COMMAND_PATH
from .config import CONFIG_PATH
from .config import LED_COLOURS
from .config import LOG_PATH
from .config import MAX_TEMP_C
from .config import MAX_TEMP_F
from .config import MIN_TEMP_C
from .config import MIN_TEMP_F
from .config import STATS_CAPTURE_PATH
from .config import STATUS_PATH
from .config import SUPPORT_DIR
from .config import c_to_f
from .config import f_to_c
from .config import load_config
from .config import log
from .config import save_config
from .config import schedule_rule_for
from .config import setup_logging
from .history import TemperatureHistory
from .system import login_item_installed
from .system import notify
from .system import set_login_item
from .views import HAVE_WEBKIT
from .views import PopoverController

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Coroutine
    from concurrent.futures import Future

    from bleak.backends.device import BLEDevice

EMBER_SERVICE_UUID = "fc543622-236c-4c94-8fa9-944a3e5353fa"
MUG_UUID = "fc54{}-236c-4c94-8fa9-944a3e5353fa"  # the mug's characteristics share this pattern


async def _find_connected_mug(address: str) -> BLEDevice | None:
    """Return the Ember mug if macOS already holds a connection to it (it then doesn't advertise)."""
    try:
        adapter = await BleakAdapter.get()
        devices = await adapter.get_connected_devices([EMBER_SERVICE_UUID])
    except Exception as e:  # noqa: BLE001
        log.debug("Could not list connected devices: %s", e)
        return None
    for d in devices:
        if not address or d.address == address:
            return d
    return devices[0] if devices else None


def _json_safe(value: object) -> object:
    """Make a GATT dump writable as JSON: bytes become hex, errors become their message."""
    if isinstance(value, (bytes, bytearray)):
        return {"hex": bytes(value).hex(" "), "len": len(value)}
    if isinstance(value, Exception):
        return {"error": str(value)}
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


_TREND_ARROWS: dict[LiquidState | None, str] = {
    LiquidState.HEATING: " ▲",
    LiquidState.COOLING: " ▼",
    LiquidState.TARGET_TEMPERATURE: " ✓",
}


def _charging_note(trend: dict[str, Any] | None) -> str:
    """Return the charge rate, or a warning if the mug has been on the coaster for a while without gaining."""
    if not (trend and trend["on_base"] and trend["minutes"] >= 5):
        return ""
    if trend["rate_per_hour"] and trend["rate_per_hour"] > 0:
        return f" · +{trend['rate_per_hour']:.0f}%/h"
    if trend["minutes"] >= 15:
        return f" · no gain in {trend['minutes']:.0f} min ⚠︎"
    return ""


def _drain_note(percent: float, trend: dict[str, Any] | None) -> str:
    """Return the drain rate and the time left, while the mug is off the coaster and losing charge."""
    if not (trend and not trend["on_base"] and trend["rate_per_hour"] and trend["rate_per_hour"] < 0):
        return ""
    hours_left = percent / -trend["rate_per_hour"]
    return f" · {trend['rate_per_hour']:.0f}%/h (~{hours_left:.1f} h left)"


class EmberMenuBar(rumps.App):
    """The menu-bar app: the status icon, its menu and panel, and the Bluetooth session with the mug."""

    def __init__(self) -> None:
        self.config = load_config()
        self.icon_text = self.config["menu_icon"].strip()
        self.prefix = f"{self.icon_text} " if self.icon_text else "Ember "
        super().__init__(APP_NAME, title=f"{self.prefix}…", quit_button=None)

        self._init_state()
        self._create_items()
        self.menu = [
            self.status_item,
            self.today_item,
            rumps.separator,
            self.battery_item,
            self.liquid_item,
            self.current_item,
            self.target_item,
            self.eta_item,
            self.led_item,
            rumps.separator,
            ["Set Temperature", self._temperature_menu()],
            ["LED Colour", self._led_menu()],
            ["Schedule", self._schedule_menu()],
            ["Mug Info", self._info_menu()],
            rumps.MenuItem("Drink Log…", callback=self.open_drink_log),
            rumps.separator,
            ["Units", [self.unit_f_item, self.unit_c_item]],
            ["Notifications", [self.notify_perfect_item, self.notify_battery_item, self.notify_left_behind_item]],
            self.login_item,
            rumps.separator,
            self.handoff_item,
            rumps.MenuItem("Open Log", callback=self.open_log),
            rumps.MenuItem("Quit", callback=self.quit, key="q"),
        ]
        self._refresh_settings_marks()
        self._render()

        self._startup_timer = rumps.Timer(self._after_launch, 0.5)
        self._startup_timer.start()
        threading.Thread(target=self._run_ble_thread, name="ble", daemon=True).start()

    def _init_state(self) -> None:
        """Set the app's state to its starting values."""
        self.loop: asyncio.AbstractEventLoop | None = None
        self.mug: EmberMug | None = None
        self.data: MugData | None = None
        self.connected = False
        self.status_text = "Starting…"
        self.paused_until: float = 0.0  # "hand off to phone" — don't reconnect until then
        self._seen_but_refused = False
        self.battery_temp_c: float | None = None
        self.pending_name: str | None = None
        self._reconnect_requested = asyncio.Event()
        self._stop = threading.Event()
        self._last_liquid_state: LiquidState | None = None
        self._low_battery_notified = False
        self._left_behind_since: float | None = None  # when the drink was last seen dropping
        self._left_behind_level: int | None = None
        self._left_behind_notified = False
        self.history = TemperatureHistory(float(self.config["history_hours"]))
        self.tracker = drinklog.DrinkTracker()
        self.eta_seconds: float | None = None
        self._popover: Any | None = None

    def _create_items(self) -> None:
        """Create the menu items that are updated while the app runs."""
        self.status_item = rumps.MenuItem("Status: Starting…")
        self.today_item = rumps.MenuItem("Today: —")
        self.battery_item = rumps.MenuItem("Battery: --")
        self.liquid_item = rumps.MenuItem("Liquid: --")
        self.current_item = rumps.MenuItem("Current: --")
        self.target_item = rumps.MenuItem("Target: --")
        self.eta_item = rumps.MenuItem("Ready in: --")
        self.led_item = rumps.MenuItem("LED: --")

        self.unit_f_item = rumps.MenuItem("Fahrenheit (°F)", callback=self._make_unit_cb("F"))
        self.unit_c_item = rumps.MenuItem("Celsius (°C)", callback=self._make_unit_cb("C"))
        self.notify_perfect_item = rumps.MenuItem("When drink reaches target", callback=self.toggle_notify_perfect)
        self.notify_battery_item = rumps.MenuItem("Low battery", callback=self.toggle_notify_battery)
        self.notify_left_behind_item = rumps.MenuItem("Drink left untouched", callback=self.toggle_notify_left_behind)
        self.login_item = rumps.MenuItem("Start at Login", callback=self.toggle_login_item)
        self.handoff_item = rumps.MenuItem("Hand Off to Phone (30 min)", callback=self.toggle_handoff)

    def _temperature_menu(self) -> list[Any]:
        """Build the Set Temperature submenu: the presets, a custom value and heating off."""
        self.preset_items: dict[str, rumps.MenuItem] = {}
        temp_menu = []
        for label, temp_f in self.config["presets_f"].items():
            item = rumps.MenuItem(self._preset_title(label, temp_f), callback=self._make_preset_cb(temp_f))
            self.preset_items[label] = item
            temp_menu.append(item)
        temp_menu += [
            rumps.separator,
            rumps.MenuItem("Custom…", callback=self.custom_temperature),
            rumps.MenuItem("Heating Off", callback=self.heating_off),
        ]
        return temp_menu

    def _led_menu(self) -> list[Any]:
        """Build the LED Colour submenu."""
        self.led_items: dict[tuple[int, int, int], rumps.MenuItem] = {}
        led_menu = []
        for label, rgb in LED_COLOURS:
            item = rumps.MenuItem(label, callback=self._make_led_cb(rgb))
            self.led_items[rgb] = item
            led_menu.append(item)
        return led_menu

    def _info_menu(self) -> list[Any]:
        """Build the Mug Info submenu, which also holds the rename item."""
        self.info_name_item = rumps.MenuItem("Name: --")
        self.info_model_item = rumps.MenuItem("Model: --")
        self.info_serial_item = rumps.MenuItem("Serial: --")
        self.info_firmware_item = rumps.MenuItem("Firmware: --")
        self.info_address_item = rumps.MenuItem("Address: --")
        self.info_unit_item = rumps.MenuItem("Mug display unit: --")
        self.info_battery_temp_item = rumps.MenuItem("Battery temperature: --")
        return [
            self.info_name_item,
            self.info_model_item,
            self.info_serial_item,
            self.info_firmware_item,
            self.info_address_item,
            self.info_unit_item,
            self.info_battery_temp_item,
            rumps.separator,
            rumps.MenuItem("Rename Mug…", callback=self.rename_mug),
        ]

    def _schedule_menu(self) -> list[Any]:
        """Build the Schedule submenu: one line per rule, and the actions."""
        self.schedule_rule_items: list[rumps.MenuItem] = []
        schedule_menu = []
        for rule in self.config["schedule"]:
            item = rumps.MenuItem(self._rule_title(rule))
            self.schedule_rule_items.append(item)
            schedule_menu.append(item)
        self.auto_schedule_item = rumps.MenuItem("Apply automatically on refill", callback=self.toggle_auto_schedule)
        schedule_menu += [
            rumps.separator,
            self.auto_schedule_item,
            rumps.MenuItem("Apply now", callback=self.apply_schedule_now),
            rumps.MenuItem("Edit schedule (config.json)…", callback=self.open_config),
        ]
        return schedule_menu

    # ------------------------------------------------------------- startup --

    def _after_launch(self, timer: rumps.Timer) -> None:
        """Run once the NSApplication loop is up and install the icon."""
        nsapp = getattr(self, "_nsapp", None)
        item = getattr(nsapp, "nsstatusitem", None)
        if item is None:
            return
        timer.stop()
        if not self.icon_text:
            self._install_symbol_icon(item)
        if HAVE_WEBKIT:
            self._install_popover(item)

    def _install_symbol_icon(self, item: Any) -> None:  # noqa: ANN401 - an NSStatusItem
        """Show the cup symbol in the menu bar instead of the text title."""
        try:
            image = NSImage.imageWithSystemSymbolName_accessibilityDescription_("cup.and.saucer.fill", APP_NAME)
            if image is not None:
                image.setTemplate_(True)
                button = item.button()
                button.setImage_(image)
                button.setImagePosition_(2)  # NSImageLeft
                self.prefix = ""
                self._render()
        except Exception as e:  # noqa: BLE001
            log.debug("Could not install symbol icon: %s", e)

    def _install_popover(self, item: Any) -> None:  # noqa: ANN401 - an NSStatusItem
        """Make a left click open the panel and a right click open the menu."""
        try:
            self._popover = PopoverController.alloc().initWithApp_(self)
            item.setMenu_(None)
            button = item.button()
            button.setTarget_(self._popover)
            button.setAction_("statusClicked:")
            button.sendActionOn_((1 << 2) | (1 << 4))  # left mouse up | right mouse up
            log.info("Popover ready: left-click for the panel, right-click for the menu")
        except Exception:  # noqa: BLE001
            log.exception("Popover setup failed; using the plain menu")
            self._popover = None

    def show_menu(self) -> None:
        """Pop the classic menu open from the status item (right-click or ctrl-click on the icon)."""
        item = self._nsapp.nsstatusitem
        item.setMenu_(self._menu._menu)  # noqa: SLF001 - rumps keeps the NSMenu private
        item.button().performClick_(None)
        AppHelper.callAfter(lambda: item.setMenu_(None))

    def panel_html(self) -> str:
        """Render the panel page shown in the popover from the current drinks and mug state."""
        rows = self.tracker.all_rows()
        yesterday = self.tracker.daily_summary(day=datetime.now() - timedelta(days=1), rows=rows)
        return drinklog.render_panel_html(
            rows,
            self.tracker.daily_summary(rows=rows),
            self._status_snapshot(),
            use_f=self.use_f,
            presets_f=self.config["presets_f"],
            yesterday=yesterday,
        )

    def handle_action_url(self, url: str) -> None:
        """Run an `embermug://` action raised by a button in the panel."""
        path = url[len("embermug://") :].strip("/")
        log.info("Panel action: %s", path)
        if path.startswith("set-temp/"):
            with contextlib.suppress(ValueError):
                self.set_target_c(f_to_c(float(path.split("/", 1)[1])))
        elif path == "heating-off":
            self.set_target_c(0)
        elif path == "open-log":
            self.open_drink_log(None)
        self._reload_popover_soon()

    # --------------------------------------------------------------- units --

    @property
    def use_f(self) -> bool:
        """Return whether temperatures are shown in Fahrenheit."""
        return self.config["temperature_unit"] == "F"

    def fmt_temp(self, temp_c: float, decimals: int = 0) -> str:
        """Format a Celsius temperature in the user's unit."""
        if self.use_f:
            return f"{c_to_f(temp_c):.{decimals}f}°F"
        return f"{temp_c:.{max(decimals, 1)}f}°C"

    def _preset_title(self, label: str, temp_f: int) -> str:
        return f"{label} ({self.fmt_temp(f_to_c(temp_f))})"

    def _rule_title(self, rule: dict[str, Any]) -> str:
        return f"{rule.get('label', 'Rule')}: {rule.get('start', '?')}–{rule.get('end', '?')} → {self.fmt_temp(f_to_c(float(rule.get('temp_f', 0))))}"

    # ----------------------------------------------------------- callbacks --

    def _make_preset_cb(self, temp_f: int) -> Callable[[object], None]:
        return lambda _: self.set_target_c(f_to_c(temp_f))

    def _reload_popover_soon(self) -> None:
        """Reload the panel in two seconds, once the command it was sent from has taken effect."""
        popover = self._popover
        if popover is None:
            return

        def reload_once(t: rumps.Timer) -> None:
            t.stop()
            popover.reload()

        rumps.Timer(reload_once, 2.0).start()

    def _make_unit_cb(self, unit: str) -> Callable[[object], None]:
        return lambda _: self.set_unit(unit)

    def _make_led_cb(self, rgb: tuple[int, int, int]) -> Callable[[object], None]:
        return lambda _: self.set_led(rgb)

    def custom_temperature(self, _: object) -> None:
        """Ask for a custom target temperature and apply it."""
        if not self._require_connection():
            return
        unit = "°F" if self.use_f else "°C"
        lo, hi = (MIN_TEMP_F, MAX_TEMP_F) if self.use_f else (MIN_TEMP_C, MAX_TEMP_C)
        response = rumps.Window(
            f"Target temperature ({lo:g}–{hi:g}{unit}):",
            "Set Custom Temperature",
            default_text=self._current_target_text(),
            ok="Set",
            cancel="Cancel",
            dimensions=(300, 24),
        ).run()
        if not response.clicked:
            return
        try:
            value = float(response.text.strip().rstrip("°FCfc "))
        except ValueError:
            rumps.alert("Invalid Input", "Enter a number.")
            return
        temp_c = f_to_c(value) if self.use_f else value
        if not (MIN_TEMP_C - 0.2 <= temp_c <= MAX_TEMP_C + 0.2):
            rumps.alert("Out of Range", f"Ember mugs heat between {lo:g} and {hi:g}{unit}.")
            return
        self.set_target_c(temp_c)

    def _current_target_text(self) -> str:
        """Return the mug's current target in the user's unit, to prefill the custom-temperature box."""
        if not (self.data and self.data.target_temp):
            return ""
        return f"{c_to_f(self.data.target_temp):.0f}" if self.use_f else f"{self.data.target_temp:.1f}"

    def heating_off(self, _: object) -> None:
        """Turn the heating off (target 0)."""
        if self._require_connection():
            self.set_target_c(0)

    def set_target_c(self, temp_c: float) -> None:
        """Send a new target temperature (in Celsius, clamped to the mug's range) to the mug."""
        if not self._require_connection():
            return
        if temp_c != 0:
            temp_c = max(MIN_TEMP_C, min(MAX_TEMP_C, temp_c))
        self._submit(self._write_target(temp_c))

    async def _write_target(self, temp_c: float) -> None:
        assert self.mug is not None
        await self.mug.set_target_temp(temp_c)
        log.info("Target set to %.1fC", temp_c)
        self._render_later()

    def set_led(self, rgb: tuple[int, int, int]) -> None:
        """Set the mug's LED colour and remember it (white means 'unset')."""
        if not self._require_connection():
            return
        self.config["led_colour"] = None if rgb == (255, 255, 255) else list(rgb)
        save_config(self.config)
        self._submit(self._write_led(rgb))

    async def _write_led(self, rgb: tuple[int, int, int]) -> None:
        assert self.mug is not None
        await self.mug.set_led_colour(Colour(*rgb))
        log.info("LED set to %s", rgb)
        self._render_later()

    def set_unit(self, unit: str, *, render: bool = True) -> None:
        """Switch between Fahrenheit and Celsius and relabel every menu title that shows a temperature."""
        self.config["temperature_unit"] = unit
        save_config(self.config)
        for label, item in self.preset_items.items():
            item.title = self._preset_title(label, self.config["presets_f"][label])
        for item, rule in zip(self.schedule_rule_items, self.config["schedule"], strict=True):
            item.title = self._rule_title(rule)
        self._refresh_settings_marks()
        if self.connected and self.config["sync_unit_to_mug"]:
            self._submit(self._sync_unit())
        if render:
            self._render()

    async def _sync_unit(self) -> None:
        if self.mug is None:
            return
        desired = TemperatureUnit.FAHRENHEIT if self.use_f else TemperatureUnit.CELSIUS
        if self.mug.data.temperature_unit != desired:
            await self.mug.set_temperature_unit(desired)
            log.info("Mug display unit set to %s", desired.value)
            self._render_later()

    def rename_mug(self, _: object) -> None:
        """Ask for a new name and write it to the mug."""
        if not self._require_connection():
            return
        current = self.data.name if self.data else ""
        response = rumps.Window(
            "New name (up to 16 characters):",
            "Rename Mug",
            default_text=current,
            ok="Rename",
            cancel="Cancel",
            dimensions=(300, 24),
        ).run()
        if response.clicked and response.text.strip():
            self._submit(self._write_name(response.text.strip()))

    async def _write_name(self, name: str) -> None:
        assert self.mug is not None
        await self.mug.set_name(name)
        log.info("Mug renamed to %r", name)
        self._render_later()

    def toggle_notify_perfect(self, _: object) -> None:
        """Toggle the 'drink reached its target' notification."""
        self.config["notify_on_perfect"] = not self.config["notify_on_perfect"]
        save_config(self.config)
        self._refresh_settings_marks()

    def toggle_notify_left_behind(self, _: object) -> None:
        """Toggle the 'drink left untouched' notification."""
        self.config["notify_left_behind"] = not self.config.get("notify_left_behind", True)
        save_config(self.config)
        self._refresh_settings_marks()

    def toggle_notify_battery(self, _: object) -> None:
        """Toggle the low-battery notification."""
        self.config["notify_low_battery"] = not self.config["notify_low_battery"]
        save_config(self.config)
        self._refresh_settings_marks()

    def toggle_auto_schedule(self, _: object) -> None:
        """Toggle applying the schedule automatically when the mug is refilled."""
        self.config["auto_schedule"] = not self.config["auto_schedule"]
        save_config(self.config)
        self._refresh_settings_marks()

    def apply_schedule_now(self, _: object) -> None:
        """Apply the schedule rule that covers the current time."""
        rule = schedule_rule_for(self.config)
        if rule is None:
            rumps.alert("Schedule", "No schedule rule covers the current time.")
            return
        self.set_target_c(f_to_c(float(rule["temp_f"])))

    def toggle_login_item(self, _: object) -> None:
        """Install or remove the login item."""
        try:
            set_login_item(enabled=not login_item_installed())
        except Exception as e:  # noqa: BLE001
            rumps.alert("Start at Login", f"Couldn't update the login item:\n{e}")
        self._refresh_settings_marks()

    def open_drink_log(self, _: object) -> None:
        """Write the drink-log page and open it in the browser."""
        out = SUPPORT_DIR / "drink-log.html"
        try:
            rows = self.tracker.all_rows()
            snap = self._status_snapshot()
            mug = {k: snap.get(k) for k in ("name", "model", "firmware", "serial")}
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(drinklog.render_html(rows, self.tracker.daily_summary(rows=rows), use_f=self.use_f, mug=mug))
            subprocess.Popen(["open", str(out)])
        except Exception as e:  # noqa: BLE001
            log.exception("drink log failed")
            rumps.alert("Drink Log", f"Couldn't build the page:\n{e}")

    def open_config(self, _: object) -> None:
        """Open the config file in the default text editor, creating it first if needed."""
        if not CONFIG_PATH.exists():
            save_config(self.config)
        subprocess.Popen(["open", "-t", str(CONFIG_PATH)])

    def toggle_handoff(self, _: object) -> None:
        """Hand the mug off to the phone for 30 minutes, or take it back if already handed off."""
        if self.paused_until > time.time():
            self.take_back()
        else:
            self.hand_off(30 * 60)

    def hand_off(self, seconds: float) -> None:
        """Drop the connection and stay off the mug so the phone's Ember app can take it."""
        self.paused_until = time.time() + seconds
        self.status_text = f"Handed off to phone until {datetime.fromtimestamp(self.paused_until):%H:%M}"
        self.handoff_item.title = "Take Mug Back Now"
        log.info("Hand-off: pausing until %s", datetime.fromtimestamp(self.paused_until).isoformat(timespec="minutes"))
        self._render()
        if self.loop:
            self.loop.call_soon_threadsafe(self._reconnect_requested.set)

    def take_back(self) -> None:
        """End a hand-off and reconnect to the mug."""
        self.paused_until = 0.0
        self.handoff_item.title = "Hand Off to Phone (30 min)"
        self.reconnect(None)

    def reconnect(self, _: object) -> None:
        """Drop the current connection and connect again."""
        self.paused_until = 0.0
        self.handoff_item.title = "Hand Off to Phone (30 min)"
        self.status_text = "Reconnecting…"
        self._render()
        if self.loop:
            self.loop.call_soon_threadsafe(self._reconnect_requested.set)

    def open_log(self, _: object) -> None:
        """Open the log file in Console."""
        subprocess.Popen(["open", "-a", "Console", str(LOG_PATH)])

    def quit(self, _: object = None) -> None:
        """Disconnect from the mug and quit the app."""
        self._stop.set()
        if self.loop and self.mug:
            future = asyncio.run_coroutine_threadsafe(self.mug.disconnect(), self.loop)
            with contextlib.suppress(Exception):
                future.result(timeout=3)
        with contextlib.suppress(OSError):
            STATUS_PATH.unlink()
        rumps.quit_application()

    def _require_connection(self) -> bool:
        if self.connected and self.mug is not None:
            return True
        rumps.alert(
            "Not Connected", "The mug isn't connected yet. Wake it (lift it or put it on the coaster) and try again."
        )
        return False

    def _submit(self, coro: Coroutine[Any, Any, object]) -> None:
        if not self.loop:
            return

        def done(fut: Future[object]) -> None:
            try:
                fut.result()
            except Exception as e:  # noqa: BLE001
                log.error("Command failed: %s", e)
                AppHelper.callAfter(rumps.alert, "Mug Error", str(e))

        asyncio.run_coroutine_threadsafe(coro, self.loop).add_done_callback(done)

    # ----------------------------------------------------------------- BLE --

    def _run_ble_thread(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._ble_main())
        finally:
            self.loop.close()

    async def _ble_main(self) -> None:
        backoff = 5
        while not self._stop.is_set():
            self._reconnect_requested.clear()
            if self.paused_until > time.time():
                await self._handoff_tick()
                continue
            try:
                await self._session()
                backoff = 5
            except (BleakError, TimeoutError, OSError) as e:
                backoff, status = self._connection_lost(e, backoff)
                backoff = await self._retry_after(status, backoff)
            except Exception:  # noqa: BLE001
                self.connected = False
                log.exception("Unexpected BLE error")
                backoff = await self._retry_after("Error — see log", backoff)

    async def _handoff_tick(self) -> None:
        """While the mug is handed off to the phone: serve commands, and take it back when the time is up."""
        await self._run_pending_command()
        await self._sleep_or_reconnect(min(5, self.paused_until - time.time()))
        if self.paused_until and self.paused_until <= time.time():
            AppHelper.callAfter(self.take_back)

    def _connection_lost(self, error: Exception, backoff: int) -> tuple[int, str]:
        """Note a lost connection; return the wait before retrying and the status to show."""
        self.connected = False
        reason = str(error).strip() or error.__class__.__name__
        log.warning("Connection lost: %s", reason)
        if self._seen_but_refused:
            # The mug is advertising but won't let us in: something else (the phone) holds it.
            backoff = min(backoff, 20)
            return backoff, f"Mug is connected to another device (your phone?) — retrying in {backoff}s"
        return backoff, f"Mug not reachable — retrying in {backoff}s"

    async def _retry_after(self, status: str, backoff: int) -> int:
        """Show the status, wait (or until a reconnect is asked for), and return the next, longer wait."""
        self.status_text = status
        self._render_later()
        await self._sleep_or_reconnect(backoff)
        return min(backoff * 2, 60)

    async def _sleep_or_reconnect(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._reconnect_requested.wait(), timeout=seconds)

    async def _session(self) -> None:
        address = self.config["mug_address"]
        timeout = int(self.config["scan_timeout_seconds"])

        self.status_text = "Searching for mug…"
        self._seen_but_refused = False
        self._render_later()
        device, model_info = await self._locate_mug(address, timeout)
        mug = EmberMug(device, model_info, use_metric=True)
        mug.register_callback(self._on_mug_data)
        self.mug = mug
        self.data = mug.data
        log.info("Found %s (%s) at %s", device.name, model_info.name, device.address)

        self.status_text = "Connecting…"
        self._seen_but_refused = True  # cleared once the connection succeeds
        self._render_later()
        async with mug.connection():
            self._seen_but_refused = False
            self.connected = True
            self.status_text = "Connected"
            log.info("Connected")
            await self._start_session(mug)
            await self._watch(mug)

        self.connected = False
        self.mug = None
        log.info("Session ended")
        self._render_later()

    async def _locate_mug(self, address: str, scan_seconds: int) -> tuple[BLEDevice, ModelInfo]:
        """Find the mug, by scanning or among the devices macOS already holds; remember its address."""
        device, adv = await find_device(mac=address or None, timeout=scan_seconds)
        if device is None and address:
            log.info("Address %s not seen; scanning for any Ember device", address)
            device, adv = await find_device(timeout=scan_seconds)
        if device is None or adv is None:
            # Once paired, macOS keeps its own connection to the mug and the mug stops advertising,
            # so a scan can't see it. Ask CoreBluetooth for devices that are already connected.
            device = await _find_connected_mug(address)
            if device is None:
                raise BleakError("mug not found (asleep, out of range, or connected to your phone)")
            model_info = ModelInfo(guess_model_from_name(device.name))
            log.info("Mug is already connected to this Mac; attaching to it")
        else:
            model_info = get_model_info_from_advertiser_data(adv)
        if device.address != address:
            log.info("Saving mug address %s", device.address)
            self.config["mug_address"] = device.address
            save_config(self.config)
        return device, model_info

    async def _start_session(self, mug: EmberMug) -> None:
        """Read everything from a freshly connected mug and bring it in line with the app's settings."""
        try:
            mug.data.update_info(meta=await mug.get_meta(), firmware=await mug.get_firmware())
        except Exception as e:  # noqa: BLE001
            log.debug("Could not read mug info (non-fatal): %s", e)
        try:
            # The first encrypted read (the library reads the UDSK and DSK here) makes macOS start pairing and
            # show its "Connection Request" dialog. Don't skip it, or the mug is never paired and only
            # reconnects while in pairing mode. See README, "Pairing on macOS".
            await mug.update_initial()
        except Exception as e:  # noqa: BLE001
            log.debug("update_initial failed (non-fatal): %s", e)
        await mug.update_all()
        await self._read_battery_extras()
        await self._subscribe_statistics(mug)
        await self._set_mug_clock(mug)
        self._last_liquid_state = mug.data.liquid_state
        await self._apply_saved_led()
        if self.config["sync_unit_to_mug"]:
            await self._sync_unit()
        await self._rename_pending(mug)
        self._record_sample()
        self._render_later()

    async def _rename_pending(self, mug: EmberMug) -> None:
        """Write the name the user asked for while the mug was out of reach."""
        if not self.pending_name:
            return
        try:
            await mug.set_name(self.pending_name)
            log.info("Mug renamed to %r", self.pending_name)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not rename mug: %s", e)
        self.pending_name = None

    async def _watch(self, mug: EmberMug) -> None:
        """Keep the session alive: serve commands, poll for changes, and refresh everything now and then."""
        full_every = float(self.config["full_refresh_seconds"])
        last_full = time.monotonic()
        while not self._stop.is_set() and not self._reconnect_requested.is_set():
            await asyncio.sleep(1)
            client = getattr(mug, "_client", None)
            if client is None or not client.is_connected:
                raise BleakError("disconnected")
            await self._run_pending_command()
            changes = await mug.update_queued_attributes()
            if time.monotonic() - last_full >= full_every:
                changes += await mug.update_all()
                await self._read_battery_extras()
                last_full = time.monotonic()
                await self._after_full_refresh()
            if changes:
                self._report_changes(changes)

    async def _after_full_refresh(self) -> None:
        """Re-apply the saved LED colour, record a sample and save the drink tracker."""
        await self._apply_saved_led()
        self._record_sample()
        try:
            self.tracker.save_state()
        except Exception:  # noqa: BLE001
            log.exception("drink tracker save failed")

    def _report_changes(self, changes: list[Any]) -> None:
        """Log what changed on the mug, record a sample and redraw."""
        for change in changes:
            log.info("%s", change)
        self._record_sample()
        self._render_later()

    async def _set_mug_clock(self, mug: EmberMug) -> None:
        """Give the mug the time, as the Ember app does on every connect.

        The characteristic fc540006 holds a uint32 LE Unix time and an int8 UTC offset in hours. Reading the characteristic only returns what was written, but once set, the mug's
        on-device drink log stamps every record with absolute time instead of seconds-since-pour (see
        docs/statistics-stream.md).
        """
        client = getattr(mug, "_client", None)
        if client is None or not client.is_connected:
            return
        try:
            now = int(time.time())
            offset_h = round((datetime.now().astimezone().utcoffset() or timedelta(0)).total_seconds() / 3600)
            payload = now.to_bytes(4, "little") + (offset_h & 0xFF).to_bytes(1, "big")
            await client.write_gatt_char(str(MugCharacteristic.DATE_TIME_AND_ZONE.uuid), payload, response=True)
            log.info("Set mug clock to %d (UTC%+d)", now, offset_h)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not set the mug clock: %s", e)

    async def _subscribe_statistics(self, mug: EmberMug) -> None:
        """Listen to the undocumented 'statistics' characteristic (fc540013).

        Every packet is logged alongside what the mug was doing, so the format can be worked out offline.
        """
        client = getattr(mug, "_client", None)
        if client is None or not client.is_connected:
            return
        try:
            await client.start_notify(str(MugCharacteristic.STATISTICS.uuid), self._on_statistics)
            log.info("Subscribed to statistics stream (fc540013); capturing to %s", STATS_CAPTURE_PATH.name)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not subscribe to statistics: %s", e)

    def _on_statistics(self, _characteristic: object, data: bytearray) -> None:
        raw = bytes(data)
        d = self.data
        row = {
            "ts": time.time(),
            "at": datetime.now().isoformat(timespec="seconds"),
            "len": len(raw),
            "hex": raw.hex(" "),
            "state": d.liquid_state.name if d and d.liquid_state is not None else None,
            "current_c": round(d.current_temp, 2) if d else None,
            "target_c": round(d.target_temp, 2) if d else None,
            "level": d.liquid_level if d else None,
            "battery": d.battery.percent if d and d.battery else None,
            "on_base": d.battery.on_charging_base if d and d.battery else None,
            "battery_temp_c": self.battery_temp_c,
        }
        log.info("Statistics packet (%d bytes): %s", len(raw), row["hex"])
        try:
            SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
            with STATS_CAPTURE_PATH.open("a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass
        try:
            for rec in self.tracker.feed_packet(raw, row["ts"]):
                log.info("Drink log: t=%ss %s", rec.t, rec.describe(lambda c: f"{c}C" if c is not None else "—"))
        except Exception:  # noqa: BLE001
            log.exception("drink tracker failed on packet")
        self._render_later()

    async def _read_battery_extras(self) -> None:
        """Read the battery temperature, which python-ember-mug does not decode.

        The battery characteristic carries 5 bytes and the library decodes only the first two.
        Bytes 2-3 are the battery temperature (x0.01 °C, little-endian) per orlopau's reverse engineering.
        """
        client = getattr(self.mug, "_client", None)
        if client is None or not client.is_connected:
            return
        try:
            raw = bytes(await client.read_gatt_char(str(MugCharacteristic.BATTERY.uuid)))
        except Exception as e:  # noqa: BLE001
            log.debug("battery raw read failed: %s", e)
            return
        if len(raw) >= 4:
            temp = int.from_bytes(raw[2:4], "little") / 100
            self.battery_temp_c = temp if 0 < temp < 100 else None
        log.debug("battery raw: %s", raw.hex(" "))

    async def _probe(self, command: dict[str, Any]) -> None:
        """Research helpers (--probe): raw reads, the clock write, and the control register. Logged, not shown."""
        client = getattr(self.mug, "_client", None)
        if client is None or not client.is_connected:
            log.warning("probe: not connected")
            return
        op = command.get("op")
        handlers: dict[str | None, Any] = {
            "read": self._probe_read,
            "set_clock": self._probe_set_clock,
            "register": self._probe_register,
        }
        handler = handlers.get(op)
        if handler is None:
            log.warning("probe: unknown op %s", op)
            return
        await handler(client, command)

    async def _probe_read(self, client: Any, command: dict[str, Any]) -> None:  # noqa: ANN401 - a bleak client
        """Read one characteristic and log its bytes."""
        raw = bytes(await client.read_gatt_char(MUG_UUID.format(command["char"])))
        log.info("probe read %s: %s (%d bytes)", command["char"], raw.hex(" "), len(raw))

    async def _probe_set_clock(self, client: Any, command: dict[str, Any]) -> None:  # noqa: ANN401, ARG002 - a bleak client
        """Write the clock characteristic and log it before and after."""
        now = int(time.time())
        offset_h = round((datetime.now().astimezone().utcoffset() or timedelta(0)).total_seconds() / 3600)
        payload = now.to_bytes(4, "little") + (offset_h & 0xFF).to_bytes(1, "big")
        before = bytes(await client.read_gatt_char(MUG_UUID.format("0006")))
        await client.write_gatt_char(MUG_UUID.format("0006"), payload, response=True)
        after = bytes(await client.read_gatt_char(MUG_UUID.format("0006")))
        log.info(
            "probe set_clock: wrote %s (t=%d, tz=%+d) — before %s, after %s",
            payload.hex(" "),
            now,
            offset_h,
            before.hex(" "),
            after.hex(" "),
        )

    async def _probe_register(self, client: Any, command: dict[str, Any]) -> None:  # noqa: ANN401 - a bleak client
        """Select a control register, read its data, and put the previous selection back."""
        addr = int(command["addr"])
        addr_uuid, data_uuid = MUG_UUID.format("0010"), MUG_UUID.format("0011")
        before = bytes(await client.read_gatt_char(addr_uuid))
        await client.write_gatt_char(addr_uuid, bytes([addr]), response=True)
        sel = bytes(await client.read_gatt_char(addr_uuid))
        try:
            data = bytes(await client.read_gatt_char(data_uuid))
            log.info(
                "probe register %d: address reads %s, data %s (%d bytes)", addr, sel.hex(" "), data.hex(" "), len(data)
            )
        except Exception as e:  # noqa: BLE001
            log.info("probe register %d: address reads %s, data read failed: %s", addr, sel.hex(" "), e)
        await client.write_gatt_char(addr_uuid, before, response=True)

    async def _dump_gatt(self) -> None:
        """Read every service/characteristic/descriptor on the mug and save it as JSON."""
        if self.mug is None:
            return
        services = await self.mug.discover_services()

        SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
        with (SUPPORT_DIR / "gatt.json").open("w") as f:
            json.dump(
                {"dumped_at": datetime.now().isoformat(timespec="seconds"), "services": _json_safe(services)},
                f,
                indent=2,
            )
        log.info("GATT dump written to %s", SUPPORT_DIR / "gatt.json")

    async def _apply_saved_led(self) -> None:
        wanted = self.config.get("led_colour")
        if not wanted or self.mug is None:
            return
        colour = Colour(*wanted)
        current = self.mug.data.led_colour
        if (current.red, current.green, current.blue) != (colour.red, colour.green, colour.blue):
            try:
                await self.mug.set_led_colour(colour)
                log.info("Re-applied LED colour %s", wanted)
            except Exception as e:  # noqa: BLE001
                log.warning("Could not re-apply LED colour: %s", e)

    async def _maybe_apply_schedule(self, reason: str) -> None:
        if not self.config["auto_schedule"] or self.mug is None:
            return
        rule = schedule_rule_for(self.config)
        if rule is None:
            return
        target_c = max(MIN_TEMP_C, min(MAX_TEMP_C, f_to_c(float(rule["temp_f"]))))
        if abs(self.mug.data.target_temp - target_c) > 0.3:
            await self.mug.set_target_temp(target_c)
            log.info("Schedule (%s): applied %s → %.1fC", reason, rule.get("label"), target_c)

    async def _run_pending_command(self) -> None:
        """Execute a command written by the CLI (--set-temp etc.)."""
        command = self._take_command()
        if not command:
            return
        cmd = command.get("cmd")
        if self._app_command(cmd, command) or not self._mug_ready(cmd):
            return
        handlers: dict[str | None, Any] = {
            "set_temp": self._cmd_set_temp,
            "led": self._cmd_led,
            "refresh": self._cmd_refresh,
            "dump_gatt": self._cmd_dump_gatt,
            "probe": self._probe,
            "stats_resync": self._cmd_stats_resync,
        }
        handler = handlers.get(cmd)
        try:
            if handler is not None:
                await handler(command)
        except Exception as e:  # noqa: BLE001
            log.error("CLI command failed: %s", e)
        self._render_later()

    def _mug_ready(self, cmd: str | None) -> bool:
        """Return whether the mug is connected; log that the command is ignored if not."""
        if self.mug is None or not self.connected:
            log.warning("Ignoring %s: mug not connected", cmd)
            return False
        return True

    def _take_command(self) -> dict[str, Any] | None:
        """Read the command file and delete it; `None` if there is none or it is unreadable."""
        if not COMMAND_PATH.exists():
            return None
        try:
            with COMMAND_PATH.open() as f:
                command = json.load(f)
        except (OSError, json.JSONDecodeError):
            command = None
        with contextlib.suppress(OSError):
            COMMAND_PATH.unlink()
        if command:
            log.info("CLI command: %s", command)
        return command

    def _app_command(self, cmd: str | None, command: dict[str, Any]) -> bool:
        """Run a command that needs no mug (hand off, take back, panel); return whether it was one."""
        if cmd == "handoff":
            AppHelper.callAfter(self.hand_off, float(command.get("seconds", 1800)))
        elif cmd == "takeback":
            AppHelper.callAfter(self.take_back)
        elif cmd == "panel":
            if self._popover is not None:
                AppHelper.callAfter(self._popover.toggle)
        else:
            return False
        return True

    async def _cmd_set_temp(self, command: dict[str, Any]) -> None:
        """Set the target temperature."""
        assert self.mug is not None  # the caller has checked the mug is connected
        temp_c = float(command["temp_c"])
        if temp_c != 0:
            temp_c = max(MIN_TEMP_C, min(MAX_TEMP_C, temp_c))
        await self.mug.set_target_temp(temp_c)

    async def _cmd_led(self, command: dict[str, Any]) -> None:
        """Set the LED colour and remember it."""
        assert self.mug is not None  # the caller has checked the mug is connected
        rgb = tuple(int(v) for v in command["rgb"])
        self.config["led_colour"] = None if rgb == (255, 255, 255) else list(rgb)
        save_config(self.config)
        await self.mug.set_led_colour(Colour(*rgb))

    async def _cmd_refresh(self, _command: dict[str, Any]) -> None:
        """Read everything from the mug again."""
        assert self.mug is not None  # the caller has checked the mug is connected
        await self.mug.update_all()
        await self._read_battery_extras()

    async def _cmd_dump_gatt(self, _command: dict[str, Any]) -> None:
        """Dump the mug's GATT tree."""
        await self._dump_gatt()

    async def _cmd_stats_resync(self, _command: dict[str, Any]) -> None:
        """Subscribe to the statistics stream again, to get the mug to resend its backlog."""
        client = getattr(self.mug, "_client", None)
        if client is None:
            return
        uuid = str(MugCharacteristic.STATISTICS.uuid)
        try:
            await client.stop_notify(uuid)
        except Exception as e:  # noqa: BLE001
            log.debug("stop_notify: %s", e)
        await asyncio.sleep(1)
        await client.start_notify(uuid, self._on_statistics)
        log.info("Re-subscribed to statistics stream")

    def _on_mug_data(self, data: MugData) -> None:
        self.data = data
        self._check_transitions(data)
        self._record_sample()
        self._render_later()

    def _record_sample(self) -> None:
        data = self.data
        if not data or not self.connected:
            return
        state = data.liquid_state.name if data.liquid_state is not None else ""
        self.history.add(
            data.current_temp,
            data.target_temp or None,
            state,
            battery=data.battery.percent if data.battery else None,
            on_base=bool(data.battery and data.battery.on_charging_base),
            level=data.liquid_level,
        )
        self._check_charging_health()
        self._check_left_behind(data)
        if data.liquid_state == LiquidState.HEATING and data.target_temp:
            self.eta_seconds = self.history.eta_seconds(data.current_temp, data.target_temp)
        else:
            self.eta_seconds = None

    def _check_left_behind(self, data: MugData) -> None:
        """Nudge when a full, at-target mug goes untouched.

        That is: the level has not dropped for N minutes while ready. Reset when the level falls (you drank), the mug is emptied, or it leaves the target.
        """
        if not self.config.get("notify_left_behind", True):
            return
        level = data.liquid_level
        at_target = data.liquid_state == LiquidState.TARGET_TEMPERATURE
        full_enough = level is not None and level >= drinklog.CUP_MIN_LEVEL
        if not (at_target and full_enough):
            self._left_behind_since = None
            self._left_behind_level = None
            self._left_behind_notified = False
            return
        now_ts = time.time()
        if self._left_behind_level is None or level < self._left_behind_level:
            # first reading at target, or the level just dropped (a sip): (re)start the clock
            self._left_behind_level = level
            self._left_behind_since = now_ts
            self._left_behind_notified = False
            return
        mins = int(self.config.get("notify_left_behind_min", 20))
        if not self._left_behind_notified and self._left_behind_since and now_ts - self._left_behind_since >= mins * 60:
            notify(APP_NAME, f"Your coffee's getting lonely — it's been ready and untouched for {mins} min.")
            self._left_behind_notified = True

    def _check_charging_health(self) -> None:
        """Warn once if the mug has sat on the coaster for a while without gaining charge."""
        trend = self.history.battery_trend()
        if not trend or not trend["on_base"]:
            self._no_charge_notified = False
            return
        if trend["minutes"] >= 20 and trend["delta"] <= 0 and not getattr(self, "_no_charge_notified", False):
            notify(
                APP_NAME,
                f"On the coaster {trend['minutes']:.0f} min with no charge gained — check the coaster is plugged in and the mug is seated.",
            )
            self._no_charge_notified = True

    def _battery_text(self, data: MugData) -> str:
        if not data.battery:
            return "Battery: --"
        text = f"Battery: {data.battery.percent:.0f}%"
        trend = self.history.battery_trend()
        if data.battery.on_charging_base:
            return text + " ⚡ charging" + _charging_note(trend)
        return text + _drain_note(data.battery.percent, trend)

    def _check_transitions(self, data: MugData) -> None:
        state = data.liquid_state
        previous = self._last_liquid_state
        if state is not None and state != previous:
            self._on_state_change(data, state, previous)
            self._last_liquid_state = state
        self._check_low_battery(data.battery)

    def _on_state_change(self, data: MugData, state: LiquidState, previous: LiquidState | None) -> None:
        """React to the liquid state changing: track the drink, say when it is ready, apply the schedule on a refill."""
        self._update_tracker(state, previous)
        if (
            self.config["notify_on_perfect"]
            and state == LiquidState.TARGET_TEMPERATURE
            and previous in (LiquidState.HEATING, LiquidState.COOLING)
        ):
            notify(APP_NAME, f"Your drink is ready — {self.fmt_temp(data.current_temp)}")
        # Only a true empty -> filled transition counts; STANDBY is a transient the mug reports mid-drink.
        refilled = previous == LiquidState.EMPTY and state not in (LiquidState.EMPTY, LiquidState.STANDBY)
        if refilled and self.loop:
            asyncio.run_coroutine_threadsafe(self._maybe_apply_schedule("refill"), self.loop)

    def _update_tracker(self, state: LiquidState, previous: LiquidState | None) -> None:
        """Tell the drink tracker when the mug was emptied or a pour began."""
        now_ts = time.time()
        try:
            if state == LiquidState.EMPTY:
                self.tracker.mark_empty(now_ts)
            elif previous == LiquidState.EMPTY and state != LiquidState.STANDBY:
                self.tracker.mark_pour(now_ts)
        except Exception:  # noqa: BLE001
            log.exception("drink tracker failed on state change")

    def _check_low_battery(self, battery: BatteryInfo | None) -> None:
        """Warn once when the battery is low and the mug is off the coaster; re-arm once it has recovered."""
        if battery is None or not self.config["notify_low_battery"]:
            return
        low = float(self.config["low_battery_percent"])
        if battery.percent <= low and not battery.on_charging_base:
            if not self._low_battery_notified:
                notify(APP_NAME, f"Mug battery is at {battery.percent:.0f}% — put it on the coaster")
                self._low_battery_notified = True
        elif battery.on_charging_base or battery.percent > low + 5:
            self._low_battery_notified = False

    # ------------------------------------------------------------ rendering --

    def _render_later(self) -> None:
        AppHelper.callAfter(self._render)

    def _status_snapshot(self) -> dict[str, Any]:
        data = self.data
        snap: dict[str, Any] = {
            "connected": self.connected,
            "status": self.status_text,
            "address": self.config["mug_address"],
            "unit": self.config["temperature_unit"],
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "updated_ts": time.time(),
        }
        with contextlib.suppress(Exception):
            daily = self.tracker.daily_summary()
            snap["today"] = {
                k: daily[k]
                for k in (
                    "date",
                    "cups",
                    "consumed_ml",
                    "first_pour",
                    "last_pour",
                    "avg_time_to_target_s",
                    "abandoned",
                    "in_progress",
                )
            }
        if data and self.connected:
            snap.update(
                {
                    "name": data.name,
                    "model": data.model_info.name if data.model_info else None,
                    "serial": data.meta.serial_number if data.meta else None,
                    "firmware": data.firmware.version if data.firmware else None,
                    "battery_percent": data.battery.percent if data.battery else None,
                    "charging": data.battery.on_charging_base if data.battery else None,
                    "liquid_state": data.liquid_state.name.lower() if data.liquid_state is not None else None,
                    "liquid_state_label": data.liquid_state_display,
                    "liquid_level_percent": round(min(100, data.liquid_level / 30 * 100)),
                    "current_c": round(data.current_temp, 2),
                    "current_f": round(c_to_f(data.current_temp), 1),
                    "target_c": round(data.target_temp, 2) if data.target_temp else 0,
                    "target_f": round(c_to_f(data.target_temp), 1) if data.target_temp else 0,
                    "led": data.led_colour.as_hex(),
                    "eta_seconds": round(self.eta_seconds) if self.eta_seconds else None,
                    "battery_trend": self.history.battery_trend(),
                    "battery_temp_c": self.battery_temp_c,
                    "mug_display_unit": data.temperature_unit.value,
                }
            )
        return snap

    def _write_status_file(self) -> None:
        try:
            SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
            tmp = STATUS_PATH.with_suffix(".tmp")
            with tmp.open("w") as f:
                json.dump(self._status_snapshot(), f, indent=2)
            tmp.replace(STATUS_PATH)
        except OSError as e:
            log.debug("status.json write failed: %s", e)

    def _render(self) -> None:
        """Push current state into the menu. Main thread only."""
        data = self.data
        with contextlib.suppress(Exception):
            self.today_item.title = self.tracker.today_line(use_f=self.use_f)
        self._write_status_file()
        if self._popover is not None:
            self._popover.maybe_refresh()

        if not self.connected or data is None:
            self._render_disconnected()
            return
        self._render_title(data)
        self._render_readings(data)
        self._render_eta(data.liquid_state)
        self._render_led(data)
        self._render_info(data)
        active = schedule_rule_for(self.config)
        for item, rule in zip(self.schedule_rule_items, self.config["schedule"], strict=True):
            item.state = 1 if rule is active else 0

    def _render_disconnected(self) -> None:
        """Show that there is no mug: the title, the status line and an empty ETA."""
        p = self.prefix
        if self.paused_until > time.time():
            self.title = f"{p}on phone"
        else:
            self.title = f"{p}…" if "…" in self.status_text else f"{p}--"
        self.status_item.title = f"Status: {self.status_text}"
        self.eta_item.title = "Ready in: --"

    def _render_title(self, data: MugData) -> None:
        """Set the menu-bar title from the liquid state: empty, filling, or the temperature with a trend arrow."""
        p = self.prefix
        state = data.liquid_state
        if state in (LiquidState.EMPTY, LiquidState.STANDBY):
            self.title = f"{p}Empty"
        elif state == LiquidState.FILLING:
            self.title = f"{p}Filling"
        else:
            arrow = _TREND_ARROWS.get(state, "")
            self.title = f"{p}{self.fmt_temp(data.current_temp)}{arrow}"

    def _render_readings(self, data: MugData) -> None:
        """Fill in the status, battery, liquid, current and target lines."""
        state = data.liquid_state
        state_label = data.liquid_state_display if state is not None else "Unknown"
        model = ""
        if data.model_info and data.model_info.model:
            model = f" · {data.model_info.name}"
        self.status_item.title = f"Status: Connected{model}"
        self.battery_item.title = self._battery_text(data)

        level = ""
        if state not in (LiquidState.EMPTY, LiquidState.STANDBY, None) and data.liquid_level:
            level = f" · {min(100, data.liquid_level / 30 * 100):.0f}% full"
        self.liquid_item.title = f"Liquid: {state_label}{level}"
        self.current_item.title = f"Current: {self.fmt_temp(data.current_temp, 1)}"
        self.target_item.title = (
            f"Target: {self.fmt_temp(data.target_temp)}" if data.target_temp else "Target: Heating off"
        )

    def _render_eta(self, state: LiquidState | None) -> None:
        """Show how long until the drink is ready."""
        if state == LiquidState.HEATING:
            if self.eta_seconds:
                minutes = max(1, round(self.eta_seconds / 60))
                self.eta_item.title = f"Ready in: ~{minutes} min"
            else:
                self.eta_item.title = "Ready in: estimating…"
        elif state == LiquidState.TARGET_TEMPERATURE:
            self.eta_item.title = "Ready in: now ✓"
        else:
            self.eta_item.title = "Ready in: --"

    def _render_led(self, data: MugData) -> None:
        """Show the LED colour and tick it in the colour menu."""
        colour = data.led_colour
        self.led_item.title = f"LED: {colour.as_hex()}"
        current_rgb = (colour.red, colour.green, colour.blue)
        for rgb, item in self.led_items.items():
            item.state = 1 if rgb == current_rgb else 0

    def _render_info(self, data: MugData) -> None:
        """Fill in the Mug Info submenu."""
        self.info_name_item.title = f"Name: {data.name or '—'}"
        self.info_model_item.title = f"Model: {data.model_info.name if data.model_info else '—'}"
        self.info_serial_item.title = f"Serial: {data.meta.serial_number if data.meta else '—'}"
        if data.firmware:
            self.info_firmware_item.title = (
                f"Firmware: {data.firmware.version} (hw {data.firmware.hardware}, boot {data.firmware.bootloader})"
            )
        self.info_address_item.title = f"Address: {self.config['mug_address']}"
        self.info_unit_item.title = f"Mug display unit: {data.temperature_unit.value}"
        self.info_battery_temp_item.title = (
            f"Battery temperature: {self.fmt_temp(self.battery_temp_c, 1)}"
            if self.battery_temp_c
            else "Battery temperature: --"
        )

    def _refresh_settings_marks(self) -> None:
        self.unit_f_item.state = 1 if self.use_f else 0
        self.unit_c_item.state = 0 if self.use_f else 1
        self.notify_perfect_item.state = 1 if self.config["notify_on_perfect"] else 0
        self.notify_battery_item.state = 1 if self.config["notify_low_battery"] else 0
        self.notify_left_behind_item.state = 1 if self.config.get("notify_left_behind", True) else 0
        self.auto_schedule_item.state = 1 if self.config["auto_schedule"] else 0
        self.login_item.state = 1 if login_item_installed() else 0


def run_app() -> None:
    """Start the menu-bar app (no Dock icon) and run it until it quits."""
    setup_logging()
    log.info("Starting %s %s (python %s)", APP_NAME, __version__, sys.version.split()[0])
    # Menu-bar-only: no Dock icon. Done in code rather than via LSUIElement so it works whether
    # we're launched from the .app bundle, a LaunchAgent, or `python -m ember_mug_app`.
    # The bundle is deliberately not LSUIElement: macOS only shows its pairing "Connection Request" dialog to an
    # app registered as a regular app. Hiding the Dock icon here, at run time, is fine.
    NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    EmberMenuBar().run()
