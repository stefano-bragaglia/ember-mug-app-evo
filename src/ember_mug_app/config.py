"""Paths, constants, user configuration and the small helpers shared by the app and the CLI."""

from __future__ import annotations

import json
import logging
import shutil
import sys
from datetime import datetime
from datetime import time as dtime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

APP_NAME = "Ember Mug"
BUNDLE_ID = "com.gwhillhouse.ember-mug"
LOG_DIR = Path.home() / "Library" / "Logs" / "EmberMug"
LOG_PATH = LOG_DIR / "ember-mug.log"
SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "EmberMug"
CONFIG_PATH = SUPPORT_DIR / "config.json"
# Where config.json lived up to 2.0: next to the script, in the root of the checkout.
LEGACY_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.json"
STATUS_PATH = SUPPORT_DIR / "status.json"
COMMAND_PATH = SUPPORT_DIR / "command.json"
HISTORY_PATH = SUPPORT_DIR / "history.jsonl"
STATS_CAPTURE_PATH = SUPPORT_DIR / "stats-capture.jsonl"  # raw fc540013 notifications, for reverse engineering
LAUNCH_AGENT_PATH = Path.home() / "Library" / "LaunchAgents" / f"{BUNDLE_ID}.plist"

# Ember's supported heating range (the mug clamps anything outside this).
MIN_TEMP_C, MAX_TEMP_C = 49.0, 63.0
MIN_TEMP_F, MAX_TEMP_F = 120, 145

DEFAULT_PRESETS_F = {"Cold": 120, "Warm": 130, "Hot": 140, "Very Hot": 145}
LEGACY_PRESET_KEYS = {"cold": "Cold", "warm": "Warm", "hot": "Hot", "very_hot": "Very Hot", "max": "Max"}

LED_COLOURS = [
    ("White (Default)", (255, 255, 255)),
    ("Red", (255, 0, 0)),
    ("Orange", (255, 100, 0)),
    ("Yellow", (255, 200, 0)),
    ("Green", (0, 255, 0)),
    ("Cyan", (0, 255, 255)),
    ("Blue", (0, 0, 255)),
    ("Purple", (128, 0, 255)),
    ("Pink", (255, 0, 128)),
]
LED_BY_NAME = {label.split(" ")[0].lower(): rgb for label, rgb in LED_COLOURS}

DEFAULT_CONFIG: dict[str, Any] = {
    "mug_address": "",
    "temperature_unit": "F",
    "menu_icon": "",  # "" = SF Symbol cup icon; set to text/emoji (e.g. "🫖") to use that instead
    "presets_f": DEFAULT_PRESETS_F,
    "full_refresh_seconds": 60,
    "scan_timeout_seconds": 15,
    "notify_on_perfect": True,
    "notify_low_battery": True,
    "low_battery_percent": 20,
    "notify_left_behind": True,  # nudge when a full mug sits at target, untouched, for notify_left_behind_min
    "notify_left_behind_min": 20,
    "led_colour": None,
    "sync_unit_to_mug": True,
    "auto_schedule": False,
    # Time-of-day targets, applied when the mug is refilled (empty -> filling/heating) if auto_schedule is on.
    "schedule": [
        {"label": "Morning", "start": "05:00", "end": "11:00", "temp_f": 140},
        {"label": "Afternoon", "start": "11:00", "end": "17:00", "temp_f": 135},
        {"label": "Evening", "start": "17:00", "end": "23:00", "temp_f": 130},
    ],
    "history_hours": 12,
}

log = logging.getLogger("ember-mug")


# --------------------------------------------------------------------------- #
# Config / logging / small helpers (no GUI imports here so --status stays light)
# --------------------------------------------------------------------------- #


def setup_logging() -> None:
    """Log to the rotating log file and to standard output."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3)
    handler.setFormatter(fmt)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    root.addHandler(stream)
    logging.getLogger("bleak_retry_connector").setLevel(logging.WARNING)


def migrate_legacy_config() -> None:
    """Copy a pre-2.1 config.json into Application Support, once."""
    if CONFIG_PATH.exists() or not LEGACY_CONFIG_PATH.is_file():
        return
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(LEGACY_CONFIG_PATH, CONFIG_PATH)
        log.info("Copied %s to %s", LEGACY_CONFIG_PATH, CONFIG_PATH)
    except OSError as e:
        log.warning("Could not migrate config.json: %s", e)


def _user_settings() -> dict[str, Any]:
    """Return the known settings from config.json in the current format; empty if it is missing or invalid."""
    if not CONFIG_PATH.exists():
        return {}
    try:
        with CONFIG_PATH.open() as f:
            user = json.load(f)
    except json.JSONDecodeError:
        log.exception("config.json is invalid JSON; using defaults")
        user: dict[str, Any] = {}
    settings = {k: v for k, v in user.items() if k in DEFAULT_CONFIG}
    if "default_temp_presets" in user and "presets_f" not in user:  # original config format
        settings["presets_f"] = {
            LEGACY_PRESET_KEYS.get(k, k.title()): v for k, v in user["default_temp_presets"].items()
        }
    return settings


def _clean_presets(raw: dict[str, Any] | None) -> dict[str, int]:
    """Return the presets as whole °F inside the mug's range, skipping any that are not numbers."""
    presets: dict[str, int] = {}
    for label, value in (raw or {}).items():
        try:
            presets[label] = max(MIN_TEMP_F, min(MAX_TEMP_F, int(value)))
        except (TypeError, ValueError):
            log.warning("Preset %r is not a number; skipping", label)
    return presets


def load_config() -> dict[str, Any]:
    """Load the config file over the defaults, ignoring unreadable or invalid values."""
    migrate_legacy_config()
    config = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    config.update(_user_settings())

    if config["mug_address"] in ("YOUR-MUG-MAC-ADDRESS-HERE", None):
        config["mug_address"] = ""
    config["presets_f"] = _clean_presets(config.get("presets_f")) or dict(DEFAULT_PRESETS_F)
    if config["temperature_unit"] not in ("F", "C"):
        config["temperature_unit"] = "F"
    if not isinstance(config.get("schedule"), list):
        config["schedule"] = []
    return config


def save_config(config: dict[str, Any]) -> None:
    """Write the config file."""
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with CONFIG_PATH.open("w") as f:
            json.dump(config, f, indent=2)
            f.write("\n")
    except OSError as e:
        log.warning("Could not save config.json: %s", e)


def c_to_f(temp_c: float) -> float:
    """Convert Celsius to Fahrenheit."""
    return temp_c * 9 / 5 + 32


def f_to_c(temp_f: float) -> float:
    """Convert Fahrenheit to Celsius."""
    return (temp_f - 32) * 5 / 9


def parse_hhmm(value: str) -> dtime | None:
    """Parse an `HH:MM` string, returning `None` if it is not a valid time."""
    try:
        hh, mm = value.split(":")
        return dtime(int(hh), int(mm))
    except (ValueError, AttributeError):
        return None


def schedule_rule_for(config: dict[str, Any], now: datetime | None = None) -> dict[str, Any] | None:
    """Return the schedule rule covering `now`, if any (rules may wrap past midnight)."""
    now = now or datetime.now()
    t = now.time()
    for rule in config.get("schedule", []):
        start, end = parse_hhmm(rule.get("start", "")), parse_hhmm(rule.get("end", ""))
        if not start or not end or "temp_f" not in rule:
            continue
        inside = start <= t < end if start <= end else (t >= start or t < end)
        if inside:
            return rule
    return None
