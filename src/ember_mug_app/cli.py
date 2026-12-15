"""Command line interface. GUI modules are imported lazily so that --status stays light."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from typing import Any

from . import __version__
from .config import APP_NAME
from .config import LED_BY_NAME
from .config import STATS_CAPTURE_PATH
from .config import SUPPORT_DIR
from .config import f_to_c
from .config import load_config
from .system import read_status_file
from .system import write_command


def show_stats_capture() -> int:
    """Print what we've captured from fc540013 so far, with the mug's state at each packet."""
    try:
        rows = [json.loads(line) for line in STATS_CAPTURE_PATH.read_text().splitlines() if line.strip()]
    except OSError:
        print(f"No capture yet ({STATS_CAPTURE_PATH}). Leave the app running while you use the mug.")
        return 1
    if not rows:
        print("Capture file is empty so far.")
        return 1
    print(f"{len(rows)} packets captured since {rows[0]['at']}\n")
    print(f"{'time':19} {'len':>3}  {'hex':<60} {'state':10} {'temp':>6} {'lvl':>3} {'bat':>4} base")
    for r in rows[-200:]:
        temp = f"{r['current_c']:.1f}" if r.get("current_c") is not None else "-"
        print(
            f"{r['at']:19} {r['len']:>3}  {r['hex']:<60} {r.get('state')!s:10} {temp:>6} {r.get('level')!s:>3} {r.get('battery')!s:>4} {r.get('on_base')}"
        )
    lengths: dict[int, int] = {}
    first_bytes: dict[str, int] = {}
    for r in rows:
        lengths[r["len"]] = lengths.get(r["len"], 0) + 1
        first_bytes[r["hex"][:2]] = first_bytes.get(r["hex"][:2], 0) + 1
    print(f"\nPacket lengths: {lengths}")
    print(f"First byte histogram: {first_bytes}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(description="Ember Mug menu bar app / CLI")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    parser.add_argument("--status", action="store_true", help="print the running app's latest status as JSON")
    parser.add_argument("--brief", action="store_true", help="with --status: one line of text instead of JSON")
    parser.add_argument(
        "--set-temp", metavar="TEMP", help="set target temperature (uses the app's unit, e.g. 140 or 140F / 60C)"
    )
    parser.add_argument("--heating-off", action="store_true", help="turn heating off (target 0)")
    parser.add_argument("--led", metavar="COLOUR", help="LED colour: a name (red, blue, white…) or #rrggbb")
    parser.add_argument("--refresh", action="store_true", help="ask the app to re-read everything now")
    parser.add_argument(
        "--panel", action="store_true", help="open the instrument panel (the popover) in the running app"
    )
    parser.add_argument(
        "--handoff",
        nargs="?",
        const=30,
        type=float,
        metavar="MINUTES",
        help="release the mug so your phone can connect (default 30 min)",
    )
    parser.add_argument("--takeback", action="store_true", help="end a hand-off and reconnect now")
    parser.add_argument(
        "--dump-gatt",
        action="store_true",
        help="read every Bluetooth characteristic on the mug into gatt.json (for the curious)",
    )
    parser.add_argument(
        "--stats", action="store_true", help="show the captured packets from the undocumented statistics characteristic"
    )
    parser.add_argument(
        "--stats-resync",
        action="store_true",
        help="unsubscribe/resubscribe to the statistics characteristic (triggers the mug's log flush)",
    )
    parser.add_argument("--probe", metavar="OP", help=argparse.SUPPRESS)  # research: set-clock | read:0006 | reg:N
    parser.add_argument(
        "--drink-report", action="store_true", help="decode the captured drink log into an HTML report and open it"
    )
    return parser


def _drink_report() -> int:
    """Write the drink-log page and open it."""
    from . import drinklog  # noqa: PLC0415 - loaded only for this command

    out = SUPPORT_DIR / "drink-log.html"
    rc = drinklog.main(["--html", str(out)] + ([] if load_config()["temperature_unit"] == "F" else ["--celsius"]))
    if rc == 0:
        subprocess.Popen(["open", str(out)])
    return rc


def _talks_to_the_app(args: argparse.Namespace) -> bool:
    """Return whether any option asks the running app to do something (otherwise the app itself starts)."""
    return any(
        [
            args.status,
            args.set_temp,
            args.heating_off,
            args.led,
            args.refresh,
            args.panel,
            args.handoff is not None,
            args.takeback,
            args.dump_gatt,
            args.stats_resync,
            args.probe,
        ]
    )


def _brief_status(status: dict[str, Any]) -> str:
    """Return the status as one line of text."""
    if not status.get("connected"):
        return f"Mug: {status.get('status', 'not connected')}"
    unit = status.get("unit", "F")
    cur = status["current_f"] if unit == "F" else status["current_c"]
    tgt = status["target_f"] if unit == "F" else status["target_c"]
    eta = f", ready in ~{round(status['eta_seconds'] / 60)} min" if status.get("eta_seconds") else ""
    charging = " (charging)" if status.get("charging") else ""
    battery = status.get("battery_percent")
    rate = (status.get("battery_trend") or {}).get("rate_per_hour")
    rate_text = f" {rate:+.0f}%/h" if rate else ""
    battery_text = f" · battery {battery:.0f}%{charging}{rate_text}" if battery is not None else ""
    return f"{cur:g}°{unit} → {tgt:g}°{unit} · {status.get('liquid_state_label')}{eta}{battery_text}"


# Each step handles one option. It returns an exit code to stop with, or `None` to carry on with the next option.


def _step_handoff(args: argparse.Namespace, _config: dict[str, Any]) -> int | None:
    if args.handoff is None:
        return None
    write_command({"cmd": "handoff", "seconds": args.handoff * 60})
    print(f"Handing the mug off to your phone for {args.handoff:g} min")
    return 0


def _step_takeback(args: argparse.Namespace, _config: dict[str, Any]) -> int | None:
    if not args.takeback:
        return None
    write_command({"cmd": "takeback"})
    print("Taking the mug back")
    return 0


def _step_panel(args: argparse.Namespace, _config: dict[str, Any]) -> int | None:
    if not args.panel:
        return None
    write_command({"cmd": "panel"})
    print("Opening the instrument panel")
    return 0


def _step_set_temp(args: argparse.Namespace, config: dict[str, Any]) -> int | None:
    if not args.set_temp:
        return None
    raw = args.set_temp.strip().upper().replace("°", "")
    unit = config["temperature_unit"]
    if raw.endswith(("F", "C")):
        unit, raw = raw[-1], raw[:-1]
    value = float(raw)
    temp_c = f_to_c(value) if unit == "F" else value
    write_command({"cmd": "set_temp", "temp_c": temp_c})
    print(f"Requested target {value:g}°{unit}")
    return None


def _step_heating_off(args: argparse.Namespace, _config: dict[str, Any]) -> int | None:
    if not args.heating_off:
        return None
    write_command({"cmd": "set_temp", "temp_c": 0})
    print("Requested heating off")
    return None


def _step_led(args: argparse.Namespace, _config: dict[str, Any]) -> int | None:
    if not args.led:
        return None
    raw = args.led.strip().lower()
    if raw in ("off", "default"):
        raw = "white"
    if raw.startswith("#") and len(raw) == 7:
        rgb = tuple(int(raw[i : i + 2], 16) for i in (1, 3, 5))
    elif raw in LED_BY_NAME:
        rgb = LED_BY_NAME[raw]
    else:
        print(f"Unknown colour {args.led!r}. Use one of {', '.join(LED_BY_NAME)} or #rrggbb.", file=sys.stderr)
        return 2
    write_command({"cmd": "led", "rgb": list(rgb)})
    print(f"Requested LED {raw}")
    return None


def _step_refresh(args: argparse.Namespace, _config: dict[str, Any]) -> int | None:
    if not args.refresh:
        return None
    write_command({"cmd": "refresh"})
    print("Requested refresh")
    return None


def _step_probe(args: argparse.Namespace, _config: dict[str, Any]) -> int | None:
    if not args.probe:
        return None
    op, _, arg = args.probe.partition(":")
    if op == "set-clock":
        write_command({"cmd": "probe", "op": "set_clock"})
    elif op == "read":
        write_command({"cmd": "probe", "op": "read", "char": arg})
    elif op == "reg":
        write_command({"cmd": "probe", "op": "register", "addr": int(arg)})
    else:
        print(f"unknown probe {args.probe}", file=sys.stderr)
        return 2
    print(f"Probe queued: {args.probe} (see the log)")
    return 0


def _step_stats_resync(args: argparse.Namespace, _config: dict[str, Any]) -> int | None:
    if not args.stats_resync:
        return None
    write_command({"cmd": "stats_resync"})
    print("Requested statistics re-subscribe")
    return None


def _step_dump_gatt(args: argparse.Namespace, _config: dict[str, Any]) -> int | None:
    if not args.dump_gatt:
        return None
    write_command({"cmd": "dump_gatt"})
    print(f"Requested GATT dump → {SUPPORT_DIR / 'gatt.json'} (takes a few seconds)")
    return None


_PHONE_STEPS = (_step_handoff, _step_takeback, _step_panel)
_MUG_STEPS = (
    _step_set_temp,
    _step_heating_off,
    _step_led,
    _step_refresh,
    _step_probe,
    _step_stats_resync,
    _step_dump_gatt,
)


def _run_steps(steps: tuple[Any, ...], args: argparse.Namespace, config: dict[str, Any]) -> int | None:
    """Run the steps in order; stop at the first one that gives an exit code."""
    for step in steps:
        rc = step(args, config)
        if rc is not None:
            return rc
    return None


def _warn_if_stale(status: dict[str, Any]) -> None:
    """Warn on stderr if the app has not updated its status for five minutes."""
    age = time.time() - float(status.get("updated_ts", 0))
    if age > 300:
        print(f"Warning: status is {age / 60:.0f} min old — is the app still running?", file=sys.stderr)


def _talk_to_the_app(args: argparse.Namespace) -> int:
    """Send the requested commands to the running app, or print its status."""
    status = read_status_file()
    if status is None:
        print("Ember Mug app is not running (no status file). Launch it first.", file=sys.stderr)
        return 2
    _warn_if_stale(status)

    if args.status:
        print(_brief_status(status) if args.brief else json.dumps(status, indent=2))
        return 0 if status.get("connected") else 1

    rc = _run_steps(_PHONE_STEPS, args, {})
    if rc is not None:
        return rc
    if not status.get("connected"):
        print(f"Mug is not connected right now ({status.get('status')}).", file=sys.stderr)
        return 1
    return _run_steps(_MUG_STEPS, args, load_config()) or 0


def main(argv: list[str] | None = None) -> int:
    """Run the command line (status, commands, diagnostics) or start the app; return the exit code."""
    args = _build_parser().parse_args(argv)
    if args.stats:
        return show_stats_capture()
    if args.drink_report:
        return _drink_report()
    if not _talks_to_the_app(args):
        from .app import run_app  # noqa: PLC0415 - keeps AppKit out of the plain CLI commands

        run_app()
        return 0
    return _talk_to_the_app(args)
