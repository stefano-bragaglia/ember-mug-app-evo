import time
from typing import Any

import pytest

from ember_mug_app import cli


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Any:
    commands = []
    monkeypatch.setattr(cli, "write_command", commands.append)
    monkeypatch.setattr(cli, "read_status_file", lambda: {"connected": True, "updated_ts": time.time()})
    return commands


@pytest.mark.parametrize(("text", "celsius"), [("140", 60), ("60C", 60), ("140°F", 60)])
def test_set_temp_units(sent: Any, text: str, celsius: Any) -> None:
    assert cli.main(["--set-temp", text]) == 0
    assert sent == [{"cmd": "set_temp", "temp_c": pytest.approx(celsius)}]


def test_unknown_led_colour_is_rejected(sent: Any) -> None:
    assert cli.main(["--led", "mauve"]) == 2
    assert sent == []


def test_status_when_app_is_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "read_status_file", lambda: None)
    assert cli.main(["--status"]) == 2
