"""macOS login item, and the status/command files that connect the CLI to the running app."""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import BUNDLE_ID
from .config import COMMAND_PATH
from .config import LAUNCH_AGENT_PATH
from .config import LOG_DIR
from .config import STATUS_PATH
from .config import SUPPORT_DIR
from .config import log


def notify(title: str, message: str) -> None:
    """Post a macOS notification without needing a signed bundle."""
    script = 'display notification "{}" with title "{}"'.format(message.replace('"', '\\"'), title.replace('"', '\\"'))
    try:
        subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        log.warning("Notification failed: %s", e)


def launcher_command() -> list[str]:
    """Return the command that launches the app, for the login item."""
    launcher = os.environ.get("EMBER_MUG_LAUNCHER")
    if launcher and Path(launcher).exists():
        return [launcher]
    return [sys.executable, "-m", "ember_mug_app"]


def login_item_installed() -> bool:
    """Return whether the login item is installed."""
    return LAUNCH_AGENT_PATH.exists()


def set_login_item(*, enabled: bool) -> None:
    """Install or remove the login item and load or unload it."""
    uid = os.getuid()
    if enabled:
        LAUNCH_AGENT_PATH.parent.mkdir(parents=True, exist_ok=True)
        plist = {
            "Label": BUNDLE_ID,
            "ProgramArguments": launcher_command(),
            "RunAtLoad": True,
            "KeepAlive": False,
            "AbandonProcessGroup": True,
            "ProcessType": "Interactive",
            "StandardOutPath": str(LOG_DIR / "launchagent.log"),
            "StandardErrorPath": str(LOG_DIR / "launchagent.log"),
        }
        with LAUNCH_AGENT_PATH.open("wb") as f:
            plistlib.dump(plist, f)
        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(LAUNCH_AGENT_PATH)], check=False)
        log.info("Installed login item %s", LAUNCH_AGENT_PATH)
    else:
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{BUNDLE_ID}"], check=False)
        with contextlib.suppress(FileNotFoundError):
            LAUNCH_AGENT_PATH.unlink()
        log.info("Removed login item")


def read_status_file() -> dict[str, Any] | None:
    """Read the status the running app last wrote, or `None` if there is none."""
    try:
        with STATUS_PATH.open() as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def write_command(command: dict[str, Any]) -> None:
    """Hand a command to the running app by writing the command file."""
    SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = COMMAND_PATH.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump(command, f)
    tmp.replace(COMMAND_PATH)
