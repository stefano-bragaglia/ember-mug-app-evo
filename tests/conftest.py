import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ember_mug_app import app
from ember_mug_app import cli
from ember_mug_app import config
from ember_mug_app import drinklog
from ember_mug_app import find_mug
from ember_mug_app import history
from ember_mug_app import system

MODULES = (config, drinklog, history, system, cli, app, find_mug)


@pytest.fixture(autouse=True)
def isolated_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Keep every test away from the real user files: all path constants point into tmp_path."""
    support = tmp_path / "support"  # not created: code under test must create it itself
    paths = {
        "SUPPORT_DIR": support,
        "LOG_DIR": tmp_path / "logs",
        "LOG_PATH": tmp_path / "logs" / "ember-mug.log",
        "CONFIG_PATH": support / "config.json",
        "LEGACY_CONFIG_PATH": tmp_path / "config.json",
        "STATUS_PATH": support / "status.json",
        "COMMAND_PATH": support / "command.json",
        "HISTORY_PATH": support / "history.jsonl",
        "STATS_CAPTURE_PATH": support / "stats-capture.jsonl",
        "CAPTURE_PATH": support / "stats-capture.jsonl",
        "DRINKS_PATH": support / "drinks.jsonl",
        "CURRENT_PATH": support / "current-drink.json",
        "DAILY_PATH": support / "daily.json",
        "LAUNCH_AGENT_PATH": tmp_path / "LaunchAgents" / "mug.plist",
    }
    for module in MODULES:
        for name, value in paths.items():
            if hasattr(module, name):
                monkeypatch.setattr(module, name, value)


@pytest.fixture(autouse=True)
def no_real_processes(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A test that would start launchctl, osascript or `open` for real fails instead. Use `spawned` to record them."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"test tried to start a real process: {args!r}")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Record the commands the code under test would run, instead of running them."""
    commands: list[list[str]] = []

    def record(cmd: str, *args: Any, **kwargs: Any) -> Any:
        commands.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "Popen", record)
    monkeypatch.setattr(subprocess, "run", record)
    return commands


@pytest.fixture
def tracker(tmp_path: Path) -> Any:
    return drinklog.DrinkTracker()  # picks up the redirected paths


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A controllable replacement for `time.time()` inside the history and app modules."""
    state = SimpleNamespace(now=1_800_000_000.0)
    fake = SimpleNamespace(time=lambda: state.now, monotonic=lambda: state.now)
    monkeypatch.setattr(history, "time", fake)
    monkeypatch.setattr(app, "time", fake)
    return state


@pytest.fixture(autouse=True)
def no_real_bluetooth(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Building the menu must not start the Bluetooth thread: that would scan for (and touch) a real mug."""
    monkeypatch.setattr(app.EmberMenuBar, "_run_ble_thread", lambda self: None)
