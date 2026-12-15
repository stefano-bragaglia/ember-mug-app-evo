import json
import plistlib
from pathlib import Path
from typing import Any

import pytest

from ember_mug_app import system
from ember_mug_app.config import BUNDLE_ID


def test_notify_runs_osascript_with_the_message(spawned: list[list[str]]) -> None:
    system.notify("Ember Mug", "Your drink is ready")
    [cmd] = spawned
    assert cmd[:2] == ["osascript", "-e"]
    assert 'display notification "Your drink is ready" with title "Ember Mug"' in cmd[2]


def test_notify_escapes_quotes(spawned: list[list[str]]) -> None:
    system.notify('A "title"', 'say "hi"')
    assert '\\"hi\\"' in spawned[0][2]
    assert '\\"title\\"' in spawned[0][2]


def test_notify_survives_a_missing_osascript(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def boom(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("osascript")

    monkeypatch.setattr(subprocess, "Popen", boom)
    system.notify("t", "m")  # must not raise


def test_launcher_command_prefers_the_native_launcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    launcher = tmp_path / "ember-launcher"
    launcher.write_text("")
    monkeypatch.setenv("EMBER_MUG_LAUNCHER", str(launcher))
    assert system.launcher_command() == [str(launcher)]


def test_launcher_command_falls_back_to_python_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("EMBER_MUG_LAUNCHER", str(tmp_path / "missing"))
    cmd = system.launcher_command()
    assert cmd[1:] == ["-m", "ember_mug_app"]
    monkeypatch.delenv("EMBER_MUG_LAUNCHER")
    assert system.launcher_command()[1:] == ["-m", "ember_mug_app"]


def test_login_item_install_writes_a_launch_agent_and_loads_it(
    spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EMBER_MUG_LAUNCHER", "/nonexistent")
    assert not system.login_item_installed()
    system.set_login_item(enabled=True)
    assert system.login_item_installed()
    plist = plistlib.loads(system.LAUNCH_AGENT_PATH.read_bytes())
    assert plist["Label"] == BUNDLE_ID
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] is False
    assert plist["ProgramArguments"][1:] == ["-m", "ember_mug_app"]
    [cmd] = spawned
    assert cmd[:2] == ["launchctl", "bootstrap"]
    assert cmd[3] == str(system.LAUNCH_AGENT_PATH)


def test_login_item_removal_unloads_and_deletes_the_agent(spawned: list[list[str]]) -> None:
    system.set_login_item(enabled=True)
    spawned.clear()
    system.set_login_item(enabled=False)
    assert not system.login_item_installed()
    [cmd] = spawned
    assert cmd[:2] == ["launchctl", "bootout"]
    assert cmd[2].endswith(BUNDLE_ID)


def test_removing_a_login_item_that_was_never_installed_is_fine(spawned: list[list[str]]) -> None:
    system.set_login_item(enabled=False)
    assert not system.login_item_installed()


def test_read_status_file_variants() -> None:
    assert system.read_status_file() is None  # missing
    system.SUPPORT_DIR.mkdir(parents=True)
    system.STATUS_PATH.write_text("{broken")
    assert system.read_status_file() is None  # invalid JSON
    system.STATUS_PATH.write_text(json.dumps({"connected": True}))
    assert system.read_status_file() == {"connected": True}


def test_write_command_creates_the_folder_and_replaces_atomically() -> None:
    system.write_command({"cmd": "refresh"})
    assert json.loads(system.COMMAND_PATH.read_text()) == {"cmd": "refresh"}
    system.write_command({"cmd": "led", "rgb": [1, 2, 3]})
    assert json.loads(system.COMMAND_PATH.read_text()) == {"cmd": "led", "rgb": [1, 2, 3]}
    assert not system.COMMAND_PATH.with_suffix(".tmp").exists()
