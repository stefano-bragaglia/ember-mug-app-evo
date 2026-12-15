import json
import time
from typing import Any

import pytest

from ember_mug_app import cli
from ember_mug_app import config

CONNECTED = {
    "connected": True,
    "status": "Connected",
    "unit": "F",
    "current_f": 131.4,
    "current_c": 55.2,
    "target_f": 140.0,
    "target_c": 60.0,
    "liquid_state_label": "Heating",
    "battery_percent": 78.0,
    "charging": False,
}


@pytest.fixture
def app_status(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Pretend the app is running; tests tweak the status dict they get back."""
    state = dict(CONNECTED, updated_ts=time.time())
    monkeypatch.setattr(cli, "read_status_file", lambda: state)
    return state


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Any:
    commands = []
    monkeypatch.setattr(cli, "write_command", commands.append)
    return commands


# ---- status --------------------------------------------------------------------------------------------------


def test_status_prints_json_and_exits_zero_when_connected(app_status: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--status"]) == 0
    assert json.loads(capsys.readouterr().out)["current_f"] == 131.4


def test_status_exits_one_when_the_mug_is_not_connected(app_status: Any, capsys: pytest.CaptureFixture[str]) -> None:
    app_status.update(connected=False, status="Mug not reachable")
    assert cli.main(["--status"]) == 1


def test_brief_status_line(app_status: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--status", "--brief"]) == 0
    assert capsys.readouterr().out.strip() == "131.4°F → 140°F · Heating · battery 78%"


def test_brief_status_in_celsius_with_eta_charging_and_trend(
    app_status: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    app_status.update(unit="C", eta_seconds=190, charging=True, battery_trend={"rate_per_hour": 12.0})
    cli.main(["--status", "--brief"])
    assert capsys.readouterr().out.strip() == "55.2°C → 60°C · Heating, ready in ~3 min · battery 78% (charging) +12%/h"


def test_brief_status_without_battery(app_status: Any, capsys: pytest.CaptureFixture[str]) -> None:
    app_status["battery_percent"] = None
    cli.main(["--status", "--brief"])
    assert capsys.readouterr().out.strip() == "131.4°F → 140°F · Heating"


def test_brief_status_when_disconnected(app_status: Any, capsys: pytest.CaptureFixture[str]) -> None:
    app_status.update(connected=False, status="Mug not reachable — retrying")
    assert cli.main(["--status", "--brief"]) == 1
    assert capsys.readouterr().out.strip() == "Mug: Mug not reachable — retrying"


def test_stale_status_warns(app_status: Any, capsys: pytest.CaptureFixture[str]) -> None:
    app_status["updated_ts"] = time.time() - 1200
    cli.main(["--status"])
    assert "20 min old" in capsys.readouterr().err


def test_commands_need_the_app_to_be_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "read_status_file", lambda: None)
    for flag in (["--refresh"], ["--handoff", "5"], ["--panel"], ["--set-temp", "140"]):
        assert cli.main(flag) == 2
    assert "not running" in capsys.readouterr().err


# ---- commands --------------------------------------------------------------------------------------------------


def test_handoff_sends_seconds(app_status: Any, sent: Any) -> None:
    assert cli.main(["--handoff", "20"]) == 0
    assert sent == [{"cmd": "handoff", "seconds": 1200}]


def test_handoff_works_even_when_the_mug_is_not_connected(app_status: Any, sent: Any) -> None:
    app_status["connected"] = False
    assert cli.main(["--handoff", "30"]) == 0
    assert sent == [{"cmd": "handoff", "seconds": 1800}]


def test_takeback_and_panel(app_status: Any, sent: Any) -> None:
    assert cli.main(["--takeback"]) == 0
    assert cli.main(["--panel"]) == 0
    assert sent == [{"cmd": "takeback"}, {"cmd": "panel"}]


def test_set_temp_uses_the_configured_unit_when_none_is_given(app_status: Any, sent: Any) -> None:
    config.save_config({"temperature_unit": "C"})
    cli.main(["--set-temp", "58"])
    assert sent == [{"cmd": "set_temp", "temp_c": 58.0}]


def test_heating_off(app_status: Any, sent: Any) -> None:
    assert cli.main(["--heating-off"]) == 0
    assert sent == [{"cmd": "set_temp", "temp_c": 0}]


def test_refresh_resync_and_dump_gatt(app_status: Any, sent: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--refresh", "--stats-resync", "--dump-gatt"]) == 0
    assert sent == [{"cmd": "refresh"}, {"cmd": "stats_resync"}, {"cmd": "dump_gatt"}]
    assert "gatt.json" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("text", "rgb"),
    [
        ("blue", [0, 0, 255]),
        ("RED", [255, 0, 0]),
        ("#ff8000", [255, 128, 0]),
        ("off", [255, 255, 255]),
        ("default", [255, 255, 255]),
    ],
)
def test_led_colours(app_status: Any, sent: Any, text: str, rgb: Any) -> None:
    assert cli.main(["--led", text]) == 0
    assert sent == [{"cmd": "led", "rgb": rgb}]


def test_commands_refuse_when_the_mug_is_not_connected(
    app_status: Any, sent: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    app_status.update(connected=False, status="asleep")
    for flag in (["--set-temp", "140"], ["--led", "red"], ["--refresh"], ["--heating-off"]):
        assert cli.main(flag) == 1
    assert sent == []
    assert "not connected" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("probe", "expected"),
    [
        ("set-clock", {"cmd": "probe", "op": "set_clock"}),
        ("read:fc54000e", {"cmd": "probe", "op": "read", "char": "fc54000e"}),
        ("reg:7", {"cmd": "probe", "op": "register", "addr": 7}),
    ],
)
def test_probe_commands(app_status: Any, sent: Any, probe: Any, expected: Any) -> None:
    assert cli.main(["--probe", probe]) == 0
    assert sent == [expected]


def test_unknown_probe_is_rejected(app_status: Any, sent: Any) -> None:
    assert cli.main(["--probe", "nonsense"]) == 2
    assert sent == []


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.main(["--version"])
    assert exit_.value.code == 0
    assert "Ember Mug" in capsys.readouterr().out


# ---- --stats and --drink-report ---------------------------------------------------------------------------------


def test_stats_without_a_capture(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--stats"]) == 1
    assert "No capture yet" in capsys.readouterr().out


def test_stats_with_an_empty_capture(capsys: pytest.CaptureFixture[str]) -> None:
    cli.STATS_CAPTURE_PATH.parent.mkdir(parents=True)
    cli.STATS_CAPTURE_PATH.write_text("")
    assert cli.main(["--stats"]) == 1
    assert "empty" in capsys.readouterr().out


def test_stats_summarises_the_capture(capsys: pytest.CaptureFixture[str]) -> None:
    cli.STATS_CAPTURE_PATH.parent.mkdir(parents=True)
    rows = [
        {
            "at": "2026-12-15T10:00:00",
            "len": 1,
            "hex": "05",
            "state": "HEATING",
            "current_c": 50.5,
            "level": 20,
            "battery": 80,
            "on_base": True,
        },
        {"at": "2026-12-15T10:00:05", "len": 5, "hex": "01 00 02 aa bb", "state": None, "current_c": None},
    ]
    cli.STATS_CAPTURE_PATH.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert cli.main(["--stats"]) == 0
    out = capsys.readouterr().out
    assert "2 packets captured since 2026-12-15T10:00:00" in out
    assert "Packet lengths: {1: 1, 5: 1}" in out
    assert "50.5" in out


def test_drink_report_writes_the_page_and_opens_it(spawned: list[list[str]]) -> None:
    assert cli.main(["--drink-report"]) == 0
    assert (cli.SUPPORT_DIR / "drink-log.html").read_text().rstrip().endswith("</html>")
    assert spawned == [["open", str(cli.SUPPORT_DIR / "drink-log.html")]]


def test_running_with_no_flags_starts_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    started = []
    from ember_mug_app import app

    monkeypatch.setattr(app, "run_app", lambda: started.append(True))
    assert cli.main([]) == 0
    assert started == [True]
