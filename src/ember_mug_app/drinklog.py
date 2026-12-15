#!/usr/bin/env python3
"""Decode the Ember mug's on-device drink log, track drinks live, and render the drink-log page.

The log is the statistics characteristic fc540013; drinks are tracked inside the menu bar app.

    python -m ember_mug_app.drinklog                  # summary of drinks.jsonl (+ the drink in progress)
    python -m ember_mug_app.drinklog --json           # same, machine-readable
    python -m ember_mug_app.drinklog --html out.html  # the drink-log page
    python -m ember_mug_app.drinklog --from-capture   # ignore drinks.jsonl; rebuild everything from the raw capture

Two data sources feed each drink:
  * the mug's own log (pour, targets, set-downs, a level/temperature sample every 10 min,
    a battery snapshot) — survives the Mac being away, arrives as a backlog on connect;
  * the app's own readings (history.jsonl) — second-level detail while connected.
Format reference: docs/statistics-stream.md. No GUI dependencies.
"""

from __future__ import annotations

import argparse
import contextlib
import html
import json
import math
import sys
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar

from .config import HISTORY_PATH
from .config import STATS_CAPTURE_PATH as CAPTURE_PATH
from .config import SUPPORT_DIR
from .config import c_to_f

if TYPE_CHECKING:
    from collections.abc import Callable

DRINKS_PATH = SUPPORT_DIR / "drinks.jsonl"
CURRENT_PATH = SUPPORT_DIR / "current-drink.json"
DAILY_PATH = SUPPORT_DIR / "daily.json"

LIQUID_STATES = {
    0: "Standby",
    1: "Empty",
    2: "Filling",
    3: "Cold",
    4: "Cooling",
    5: "Heating",
    6: "At target",
    7: "Warm",
}
LIVE_LATENCY_S = 15  # live records arrive ~15-20 s after the event they describe
EPOCH_MIN = 1_000_000_000  # a record t above this is an absolute Unix time: the mug has been given a clock (fc540006)
NULL16 = 0x7FFF
MUG_CAPACITY_ML = 295  # 10 oz Mug 2; level is 0-30
CUP_MIN_LEVEL = 8  # below ~25 % full it was a rinse, not a drink
KIND_NAMES = {
    0x05: "state change",
    0x07: "target set by app",
    0x0F: "heater engaged",
    0x10: "10-min sample",
    0x15: "snapshot",
}


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


def _i16(p: bytes, i: int) -> int | None:
    """Read a big-endian 16-bit value at `i`, or `None` if it is missing or the mug's 'no value' marker."""
    if len(p) < i + 2:
        return None
    v = int.from_bytes(p[i : i + 2], "big")
    return None if v in (NULL16, 0xFFFF) else v


def _hundredths(p: bytes, i: int) -> float | None:
    """Read a 16-bit value at `i` stored in hundredths of a degree, as degrees."""
    v = _i16(p, i)
    return v / 100 if v is not None else None


def _decode_state(_p: bytes, sub: int) -> dict[str, Any]:
    return {"state": LIQUID_STATES.get(sub, str(sub))}


def _decode_target(p: bytes, _sub: int) -> dict[str, Any]:
    return {"target_c": _hundredths(p, 0)}


def _decode_sample(p: bytes, _sub: int) -> dict[str, Any]:
    return {"level": p[0] if p else None, "temp_c": _hundredths(p, 1)}


def _decode_snapshot(p: bytes, _sub: int) -> dict[str, Any]:
    return {
        "a_raw": int.from_bytes(p[2:4], "big") if len(p) >= 4 else None,
        "b_c": _hundredths(p, 4),
        "tail_hex": p[8:].hex(" ") if len(p) > 8 else "",
    }


def _decode_unknown(p: bytes, _sub: int) -> dict[str, Any]:
    return {"hex": p.hex(" ")}


_DECODERS = {
    0x05: _decode_state,
    0x07: _decode_target,
    0x0F: _decode_target,
    0x10: _decode_sample,
    0x15: _decode_snapshot,
}

_DESCRIBERS: dict[int, Callable[[dict[str, Any], Callable[[float | None], str]], str]] = {
    0x05: lambda f, _temp: f"state → {f['state']}",
    0x07: lambda f, temp: f"app set target {temp(f['target_c'])}",
    0x0F: lambda f, temp: f"heater engaged, target {temp(f['target_c'])}",
    0x10: lambda f, temp: f"sample: level {f['level']}/30, {temp(f['temp_c'])}",
    0x15: lambda f, _temp: f"snapshot: A={f['a_raw']}, B={f['b_c']} °C, tail {f['tail_hex']}",
}


@dataclass
class Record:
    """One record decoded from the mug's statistics stream."""

    kind: int
    sub: int
    t: int
    payload: bytes
    arrived: float
    burst: bool = False  # part of a backlog flush rather than a live event
    raw_packets: list[str] = field(default_factory=list)
    t_abs: int | None = (
        None  # the mug's own Unix timestamp for this record, when it has a clock; t is then relative to the drink
    )

    @property
    def name(self) -> str:
        """Return the readable name of the record kind."""
        return KIND_NAMES.get(self.kind, f"kind 0x{self.kind:02x}")

    def fields(self) -> dict[str, Any]:
        """Decode the payload into named fields according to the record kind."""
        return _DECODERS.get(self.kind, _decode_unknown)(self.payload, self.sub)

    def describe(self, temp: Callable[[float | None], str]) -> str:
        """Return a one-line description of the record, with temperatures in the user's unit."""
        f = self.fields()
        describer = _DESCRIBERS.get(self.kind)
        return describer(f, temp) if describer else f"unknown {f}"

    def to_json(self) -> dict[str, Any]:
        """Return the record as a JSON-ready dict."""
        return {
            "kind": self.kind,
            "sub": self.sub,
            "t": self.t,
            "t_abs": self.t_abs,
            "payload": self.payload.hex(),
            "arrived": self.arrived,
            "burst": self.burst,
            "raw": self.raw_packets,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Record:
        """Rebuild a record from `to_json` output."""
        return cls(
            d["kind"],
            d["sub"],
            d["t"],
            bytes.fromhex(d["payload"]),
            d["arrived"],
            d.get("burst", False),
            d.get("raw", []),
            d.get("t_abs"),
        )


class Reassembler:
    """Feed raw notifications one at a time; get complete records back."""

    def __init__(self) -> None:
        self.pending: tuple[bytes, float, list[str]] | None = None

    def feed(self, raw: bytes, arrived: float, *, burst: bool) -> list[Record]:
        """Feed one notification packet and return the records it completed."""
        if not raw or raw == b"\x05":  # nothing, or the end of a batch
            return []
        handler = self._FRAMED.get(raw[0]) if len(raw) >= 3 else None
        records = handler(self, raw, arrived, burst=burst) if handler else None
        if records is not None:
            return records
        return [Record(kind=-1, sub=0, t=0, payload=raw, arrived=arrived, burst=burst, raw_packets=[raw.hex(" ")])]

    def _single(self, raw: bytes, arrived: float, *, burst: bool) -> list[Record]:
        """Handle a packet that holds a whole record."""
        return [self._make(raw[3 : 3 + raw[2]], arrived, [raw.hex(" ")], burst=burst)]

    def _first_part(self, raw: bytes, arrived: float, *, burst: bool) -> list[Record]:  # noqa: ARG002
        """Handle the first half of a record split over two packets."""
        self.pending = (raw[3 : 3 + raw[2]], arrived, [raw.hex(" ")])
        return []

    def _last_part(self, raw: bytes, _arrived: float, *, burst: bool) -> list[Record] | None:
        """Handle the second half of a split record; `None` if there was no first half."""
        if self.pending is None:
            return None
        body = self.pending[0] + raw[3 : 3 + raw[2]]
        rec = self._make(body, self.pending[1], [*self.pending[2], raw.hex(" ")], burst=burst)
        self.pending = None
        return [rec]

    _FRAMED: ClassVar[dict[int, Callable[..., list[Record] | None]]] = {1: _single, 2: _first_part, 4: _last_part}

    @staticmethod
    def _make(body: bytes, arrived: float, packets: list[str], *, burst: bool) -> Record:
        if len(body) < 8 or body[0] != 0x00:
            return Record(kind=-1, sub=0, t=0, payload=body, arrived=arrived, burst=burst, raw_packets=packets)
        return Record(
            kind=body[1],
            sub=body[2],
            t=int.from_bytes(body[3:7], "big"),
            payload=body[8:],
            arrived=arrived,
            burst=burst,
            raw_packets=packets,
        )


def reassemble_rows(rows: list[dict[str, Any]]) -> list[Record]:
    """Rebuild the records from the raw packets of a capture."""
    arrivals = [r["ts"] for r in rows]

    def is_burst(i: int) -> bool:
        return sum(1 for ts in arrivals if abs(ts - arrivals[i]) <= 3) >= 4

    ra = Reassembler()
    out: list[Record] = []
    for i, row in enumerate(rows):
        out += ra.feed(bytes.fromhex(row["hex"].replace(" ", "")), row["ts"], burst=is_burst(i))
    return out


# --------------------------------------------------------------------------- #
# Drinks
# --------------------------------------------------------------------------- #


def starts_new_drink(r: Record, last_t: int) -> bool:
    """Return whether a 'filling' state record starts a drink.

    Without a clock the mug's counter restarts at each pour
    (so t < 60, or t running backwards, means a new drink); with a clock every t is absolute.
    """
    if r.t > EPOCH_MIN:
        return r.kind == 0x05 and r.sub == 2
    return (r.kind == 0x05 and r.sub == 2 and r.t < 60) or (0 <= last_t < EPOCH_MIN and r.t < last_t - 30)


def _pour_span(s: dict[str, Any]) -> str | None:
    """Return 'HH:MM' of the first pour, or 'HH:MM–HH:MM' if the last one was at a different time."""
    if not s.get("first_pour"):
        return None
    span = s["first_pour"][11:16]
    if s.get("last_pour") and s["last_pour"] != s["first_pour"]:
        span += f"–{s['last_pour'][11:16]}"
    return span


@dataclass
class Drink:
    """One drink: the records between a pour and the mug being emptied, anchored to a real time."""

    records: list[Record] = field(default_factory=list)
    t0: float | None = None  # epoch of the pour
    anchor_source: str = (
        "none"  # "app" (saw the pour), "clock" (the mug's own timestamps), "live" (record latency), "none"
    )
    clock_base: int | None = None  # mug-clock epoch that this drink's relative t values count from
    ended_at: float | None = None
    end_reason: str = ""
    finished: bool = False

    # ---- building ----
    def add(self, r: Record) -> None:
        """Add a record, converting the mug's absolute clock to time since the pour."""
        if r.t > EPOCH_MIN and r.t_abs is None:
            if self.clock_base is None:
                # first stamped record: the pour itself, unless the clock was set mid-drink, in which case keep t continuous
                self.clock_base = r.t if not self.records else r.t - (self.last_t + LIVE_LATENCY_S)
            r.t_abs, r.t = r.t, r.t - self.clock_base
        self.records.append(r)

    def reanchor(self, arrivals: list[float]) -> None:
        """Classify records as backlog-flush vs live from packet timing, then anchor t0 from a live one.

        Done lazily because the first packets of a flush look 'live' until the rest arrive.
        """
        if self.anchor_source == "app":
            return
        for r in self.records:
            r.burst = sum(1 for ts in arrivals if abs(ts - r.arrived) <= 3) >= 4
        if self.clock_base is not None:
            self.t0, self.anchor_source = float(self.clock_base), "clock"
            return
        live = [r for r in self.records if not r.burst and r.kind >= 0]
        if live:
            self.t0 = min(r.arrived - r.t - LIVE_LATENCY_S for r in live)
            self.anchor_source = "live"
        else:
            self.t0, self.anchor_source = None, "none"

    @property
    def last_t(self) -> int:
        """Return the time of the last record, or -1 if there is none."""
        return max((r.t for r in self.records), default=-1)

    @property
    def id(self) -> str:
        """Return a stable id: the pour time, or the first arrival if the pour was not seen."""
        if self.t0:
            return datetime.fromtimestamp(self.t0).strftime("%Y%m%d-%H%M%S")
        first = min((r.arrived for r in self.records), default=0)
        return "unanchored-" + datetime.fromtimestamp(first).strftime("%Y%m%d-%H%M%S")

    # ---- metrics ----
    def mug_samples(self) -> list[tuple[int, int | None, float | None]]:
        """Return the mug's level and temperature samples as (time, level, temperature)."""
        return [(r.t, r.fields()["level"], r.fields()["temp_c"]) for r in self.records if r.kind == 0x10]

    def target_series(self) -> list[tuple[int, float]]:
        """Return the target temperature changes as (time, target) pairs."""
        out: list[tuple[int, float]] = []
        for r in sorted(self.records, key=lambda r: r.t):
            if r.kind in (0x07, 0x0F):
                tc = r.fields().get("target_c")
                if tc:
                    out.append((r.t, tc))
        return out

    @staticmethod
    def _levels(
        levels_app: list[tuple[float, int]], mug: list[tuple[int, int | None, float | None]]
    ) -> tuple[int | None, int | None]:
        """Return the (start, end) liquid level: the app's readings first, else the mug's 10-minute samples."""
        if levels_app:
            early = [lv for t, lv in levels_app if t <= 600]
            return (max(early) if early else levels_app[0][1]), levels_app[-1][1]
        if mug:
            return mug[0][1], mug[-1][1]
        return None, None

    def _time_to_target(self, app: list[dict[str, Any]]) -> int | None:
        """Return the seconds until the drink reached its target: the app's state stream, else the mug's record."""
        t0 = self.t0
        if t0 is not None:
            for h in app:
                if h.get("state") == "TARGET_TEMPERATURE" and h["ts"] > t0 + 30:
                    return int(h["ts"] - t0)
        return next((r.t for r in self.records if r.kind == 0x05 and r.sub == 6), None)

    def to_row(self, history: list[dict[str, Any]], now: float | None = None) -> dict[str, Any]:
        """Summarise the drink as a row of the drink log."""
        now = now or datetime.now().timestamp()
        end = self.ended_at or ((self.t0 + self.last_t) if (self.finished and self.t0) else now)
        duration = int(max(self.last_t, (end - self.t0) if self.t0 else 0))
        app = [h for h in history if self.t0 and self.t0 - 60 <= h["ts"] <= end] if self.t0 else []
        levels_app = [(h["ts"] - self.t0, h["level"]) for h in app if h.get("level") is not None]
        temps_app = [(h["ts"] - self.t0, h["current_c"], h.get("target_c")) for h in app if h.get("current_c")]
        mug = self.mug_samples()

        start_level, end_level = self._levels(levels_app, mug)
        consumed_ml = (
            round((start_level - end_level) / 30 * MUG_CAPACITY_ML)
            if start_level is not None and end_level is not None and start_level >= end_level
            else None
        )

        reached = self._time_to_target(app)

        targets = self.target_series()
        first_target = targets[0][1] if targets else None
        last_temp = temps_app[-1][1] if temps_app else (mug[-1][2] if mug else None)
        snap = next((r.fields() for r in self.records if r.kind == 0x15), None)
        is_cup = start_level is not None and start_level >= CUP_MIN_LEVEL
        abandoned = self.finished and end_level is not None and end_level >= CUP_MIN_LEVEL
        return {
            "id": self.id,
            "poured_at": datetime.fromtimestamp(self.t0).isoformat(timespec="seconds") if self.t0 else None,
            "poured_ts": self.t0,
            "anchor": self.anchor_source,
            "ended_at": datetime.fromtimestamp(self.ended_at).isoformat(timespec="seconds") if self.ended_at else None,
            "end_reason": self.end_reason,
            "in_progress": not self.finished,
            "duration_s": duration,
            "first_target_c": first_target,
            "targets_set": [
                (t, tc) for t, tc in ((r.t, r.fields().get("target_c")) for r in self.records if r.kind == 0x07)
            ],
            "set_downs": sum(1 for r in self.records if r.kind == 0x0F),
            "reached_target_after_s": reached,
            "start_level": start_level,
            "end_level": end_level,
            "consumed_ml": consumed_ml,
            "last_temp_c": last_temp,
            "is_cup": is_cup,
            "abandoned": abandoned,
            "snapshot": {"a": snap.get("a_raw"), "b_c": snap.get("b_c")} if snap else None,
            "mug_samples": mug,
            "app_temps": [(round(t), c, tg) for t, c, tg in temps_app][-720:],
            "app_levels": [(round(t), lv) for t, lv in levels_app][-720:],
            "target_series": targets,
            "records": [r.to_json() for r in self.records],
        }


class DrinkTracker:
    """Holds the drink in progress, finalises drinks to drinks.jsonl, writes daily.json."""

    def __init__(
        self,
        drinks_path: Path | None = None,
        current_path: Path | None = None,
        daily_path: Path | None = None,
        history_path: Path | None = None,
    ) -> None:
        # Resolved here, not in the signature, so the module-level paths can be redirected (tests do).
        self.drinks_path = drinks_path or DRINKS_PATH
        self.current_path = current_path or CURRENT_PATH
        self.daily_path = daily_path or DAILY_PATH
        self.history_path = history_path or HISTORY_PATH
        self.reassembler = Reassembler()
        self.current: Drink | None = None
        self.rows: list[dict[str, Any]] = self._load_rows()
        self.arrivals: list[float] = []  # packet arrival times (recent), to tell a backlog flush from a live record

    # ---- persistence ----
    def _load_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        try:
            with self.drinks_path.open() as f:
                rows.extend(json.loads(line) for line in f if line.strip())
        except OSError:
            pass
        return rows

    def load_history(self) -> list[dict[str, Any]]:
        """Load the app's temperature history from disk."""
        out: list[dict[str, Any]] = []
        try:
            with self.history_path.open() as f:
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            pass
        return out

    def _append_row(self, row: dict[str, Any]) -> None:
        self.rows = [r for r in self.rows if r["id"] != row["id"]] + [row]
        self.drinks_path.parent.mkdir(parents=True, exist_ok=True)
        with self.drinks_path.open("w") as f:
            f.writelines(json.dumps(r) + "\n" for r in self.rows)

    def save_state(self) -> None:
        """Write the in-progress drink and the daily summary (cheap; called after every change)."""
        self.drinks_path.parent.mkdir(parents=True, exist_ok=True)
        history = self.load_history()
        if self.current:
            self.current.reanchor(self.arrivals)
        if self.current and (self.current.records or self.current.t0):
            with self.current_path.open("w") as f:
                json.dump(self.current.to_row(history), f)
        else:
            with contextlib.suppress(OSError):
                self.current_path.unlink()
        with self.daily_path.open("w") as f:
            json.dump(self.daily_summary(history=history), f, indent=2)

    # ---- events from the app ----
    def feed_packet(self, raw: bytes, arrived: float) -> list[Record]:
        """Feed one raw packet from the mug and ingest the records it completes."""
        self.arrivals = [t for t in self.arrivals if arrived - t <= 600] + [arrived]
        records = self.reassembler.feed(raw, arrived, burst=False)
        for r in records:
            self._ingest(r)
        if records:
            self.save_state()
        return records

    def _ingest(self, r: Record) -> None:
        if r.kind < 0:
            return
        if self.current is None:
            self.current = Drink()
        elif self.current.records and starts_new_drink(r, self.current.last_t):
            # A backlog can carry several finished drinks; a live "filling" record means a fresh pour.
            # (A drink with no records yet is the app's own placeholder from mark_pour: the record belongs to it.)
            self.finalize("next pour", None)
            self.current = Drink()
        self.current.add(r)

    def mark_pour(self, ts: float) -> None:
        """Record that the app saw the mug go Empty → Filling/Heating: the most trustworthy pour timestamp."""
        if self.current and self.current.records and self.current.ended_at is None:
            # If the current drink is young (< 3 min by its own clock) it IS this pour; otherwise a new one begins.
            young = self.current.last_t < 180 and (self.current.t0 is None or abs(self.current.t0 - ts) < 180)
            if not young:
                self.finalize("next pour", ts)
                self.current = Drink()
        elif self.current is None:
            self.current = Drink()
        self.current.t0 = ts
        self.current.anchor_source = "app"
        self.save_state()

    def mark_empty(self, ts: float) -> None:
        """Close the current drink because the mug was emptied."""
        if self.current and (self.current.records or self.current.t0):
            self.finalize("emptied", ts)
            self.current = None
            self.save_state()

    def finalize(self, reason: str, ended_at: float | None) -> None:
        """Close the current drink for the given reason."""
        if not self.current or not (self.current.records or self.current.t0):
            return
        self.current.reanchor(self.arrivals)
        self.current.finished = True
        self.current.ended_at = ended_at  # None = unknown (backlog drink); to_row uses the mug's own clock then
        self.current.end_reason = reason
        self._append_row(self.current.to_row(self.load_history()))

    # ---- summaries ----
    def all_rows(self, history: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Return every drink as a row, including the one in progress."""
        rows = list(self.rows)
        if self.current:
            self.current.reanchor(self.arrivals)
        if self.current and (self.current.records or self.current.t0):
            rows.append(self.current.to_row(history if history is not None else self.load_history()))
        return sorted(rows, key=lambda r: r.get("poured_ts") or 0)

    def daily_summary(
        self,
        day: datetime | None = None,
        history: list[dict[str, Any]] | None = None,
        rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Summarise the cups, volume and times for a day (today by default)."""
        day = day or datetime.now()
        start = day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        end = start + 86400
        rows = [
            r
            for r in (rows if rows is not None else self.all_rows(history))
            if r.get("poured_ts") and start <= r["poured_ts"] < end
        ]
        cups = [r for r in rows if r["is_cup"]]
        ml = sum(r["consumed_ml"] or 0 for r in cups)
        finished = [r for r in cups if not r["in_progress"]]
        return {
            "date": day.strftime("%Y-%m-%d"),
            "cups": len(cups),
            "consumed_ml": ml,
            "first_pour": min((r["poured_at"] for r in cups), default=None),
            "last_pour": max((r["poured_at"] for r in cups), default=None),
            "avg_duration_s": round(sum(r["duration_s"] for r in finished) / len(finished)) if finished else None,
            "avg_time_to_target_s": round(
                sum(r["reached_target_after_s"] for r in finished if r["reached_target_after_s"])
                / max(1, sum(1 for r in finished if r["reached_target_after_s"]))
            )
            if any(r["reached_target_after_s"] for r in finished)
            else None,
            "abandoned": sum(1 for r in cups if r["abandoned"]),
            "in_progress": any(r["in_progress"] for r in cups),
            "drinks": [
                {
                    k: r[k]
                    for k in (
                        "id",
                        "poured_at",
                        "duration_s",
                        "consumed_ml",
                        "reached_target_after_s",
                        "abandoned",
                        "in_progress",
                    )
                }
                for r in cups
            ],
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }

    def today_line(self, *, use_f: bool = True) -> str:
        """Return the one-line summary shown at the top of the menu."""
        s = self.daily_summary()
        if not s["cups"]:
            return "Today: no cups yet"
        parts = [f"Today: {s['cups']} cup{'s' if s['cups'] != 1 else ''}"]
        if s["consumed_ml"]:
            parts.append(f"{s['consumed_ml']} ml" if not use_f else f"{s['consumed_ml'] / 29.57:.0f} oz")
        if s["last_pour"]:
            parts.append(f"poured {s['last_pour'][11:16]}")
        return " · ".join(parts)

    def day_line(self, summary: dict[str, Any], label: str, *, use_f: bool = True) -> str:
        """One sentence for a briefing: 'Yesterday: 3 cups · 41 oz · 07:12–15:40 · ~22 min to target · 1 left to go cold'."""
        s = summary
        if not s["cups"]:
            return f"{label}: no cups"
        volume = None
        if s["consumed_ml"]:
            volume = f"{s['consumed_ml']} ml" if not use_f else f"{s['consumed_ml'] / 29.57:.0f} oz"
        parts = [
            f"{label}: {s['cups']} cup{'s' if s['cups'] != 1 else ''}",
            volume,
            _pour_span(s),
            f"~{fmt_dur(s['avg_time_to_target_s'])} to target" if s["avg_time_to_target_s"] else None,
            f"{s['abandoned']} left to go cold" if s["abandoned"] else None,
            "one in progress" if s["in_progress"] else None,
        ]
        return " · ".join(p for p in parts if p is not None)

    def briefing(self, *, use_f: bool = True, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Yesterday and today, as data and as lines, for morning summaries and scripts."""
        rows = rows if rows is not None else self.all_rows()
        today = self.daily_summary(rows=rows)
        yesterday = self.daily_summary(day=datetime.now() - timedelta(days=1), rows=rows)
        week_rows = [
            r
            for r in rows
            if r["is_cup"] and r.get("poured_ts") and r["poured_ts"] >= datetime.now().timestamp() - 7 * 86400
        ]
        return {
            "today": today,
            "yesterday": yesterday,
            "today_line": self.day_line(today, "Today", use_f=use_f),
            "yesterday_line": self.day_line(yesterday, "Yesterday", use_f=use_f),
            "week_cups": len(week_rows),
            "week_ml": sum(r["consumed_ml"] or 0 for r in week_rows),
        }


def drinks_from_capture(rows: list[dict[str, Any]], history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rebuild every drink from the raw capture (validation path; ignores drinks.jsonl)."""
    tracker = DrinkTracker(drinks_path=Path("/dev/null"), current_path=Path("/dev/null"), daily_path=Path("/dev/null"))
    tracker.rows = []
    tracker.save_state = lambda: None  # type: ignore[method-assign]
    tracker._append_row = tracker.rows.append  # type: ignore[method-assign]  # noqa: SLF001
    tracker.load_history = lambda: history  # type: ignore[method-assign]
    tracker.arrivals = [r["ts"] for r in rows]
    for r in reassemble_rows(rows):
        tracker._ingest(r)  # noqa: SLF001
    if tracker.current:
        tracker.current.reanchor(tracker.arrivals)
    return tracker.all_rows(history)


INSTRUMENT_CSS = r""":root { color-scheme: dark;
  --bg: #101211; --panel: #171a18; --panel-2: #1d211e; --line: #2a2f2b; --line-2: #363c37;
  --ink: #e9ece8; --ink-2: #a7ada6; --ink-3: #9aa199;  /* ink-3 >= 5:1 on every surface (labels, ticks, units) */
  --s1: #3987e5; --s2: #d95926; --s3: #199e70; --amber: #e0a92a; --live: #2fd27a;
  --mono: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, monospace;
  --sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", Inter, system-ui, sans-serif; }
* { box-sizing: border-box; }
html { background: var(--bg); }
body { margin: 0; padding: 0 0 80px; color: var(--ink); font: 13px/1.5 var(--sans);
  background: radial-gradient(1200px 500px at 50% -10%, #1b201d 0%, var(--bg) 60%); }
main { max-width: 1200px; margin: 0 auto; padding: 0 24px; }
.rl { display: block; font: 500 11px/1.2 var(--mono); letter-spacing: .14em; text-transform: uppercase; color: var(--ink-3); }
:focus-visible { outline: 2px solid var(--amber); outline-offset: 2px; border-radius: 4px; }
.rv, .tv, .g-value { font-family: var(--mono); font-variant-numeric: tabular-nums; }
.u { color: var(--ink-3); font-size: .7em; letter-spacing: .04em; }
.dim { color: var(--ink-3); } .mono { font-family: var(--mono); } .small { font-size: 11px; }
/* masthead */
.mast { display: flex; align-items: baseline; justify-content: space-between; flex-wrap: wrap; gap: 8px 24px; padding: 26px 0 18px; border-bottom: 1px solid var(--line); margin-bottom: 20px; }
.mast h1 { margin: 0; font: 600 13px/1 var(--mono); letter-spacing: .28em; text-transform: uppercase; color: var(--ink); }
.mast h1 b { color: var(--amber); font-weight: 600; }
.mast .meta { font: 11px/1.4 var(--mono); color: var(--ink-3); letter-spacing: .04em; }
.mast .meta i { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--ink-3); margin-inline-end: 6px; vertical-align: 1px; }
.mast .meta i.live { background: var(--live); box-shadow: 0 0 8px var(--live); }
/* hero */
.hero { display: grid; grid-template-columns: auto 1fr; gap: 12px 32px; align-items: center; background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 18px 26px; margin-bottom: 14px;
  box-shadow: inset 0 1px 0 #ffffff08, 0 20px 40px -30px #000; }
.hero-gauges { display: flex; gap: 8px; }
.gauge { width: 180px; height: 168px; }
.g-track { fill: none; stroke: var(--line-2); stroke-width: 8; stroke-linecap: round; }
.g-fill { fill: none; stroke: var(--s1); stroke-width: 8; stroke-linecap: round; filter: drop-shadow(0 0 6px #3987e577); }
.g-dot { fill: var(--ink); stroke: var(--panel); stroke-width: 2; }
.g-target { stroke: var(--s2); stroke-width: 3; stroke-linecap: round; }
.g-value { font-size: 30px; font-weight: 600; fill: var(--ink); letter-spacing: -.02em; }
.g-unit { font: 500 11px var(--mono); fill: var(--ink-3); letter-spacing: .12em; }
.g-label { font: 500 11px var(--mono); fill: var(--ink-3); letter-spacing: .14em; text-transform: uppercase; }
.hero-readouts { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 14px 20px; }
.readout .rv { display: block; font-size: 22px; font-weight: 600; letter-spacing: -.01em; margin-top: 3px; }
.readouts .readout .rv { font-size: 17px; }
.state { color: var(--ink-2); font-size: 14px !important; letter-spacing: .12em; } .state.live { color: var(--live); text-shadow: 0 0 10px #2fd27a66; }
/* tiles */
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-bottom: 22px; }
.tile { background: var(--panel-2); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px 10px; }
.tile .tv { display: block; font-size: 24px; font-weight: 600; margin-top: 4px; letter-spacing: -.02em; }
/* panels */
.panel { background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 18px 22px 16px; margin-bottom: 14px; box-shadow: inset 0 1px 0 #ffffff08; }
.panel-h { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 12px 28px; margin-bottom: 14px; align-items: flex-start; }
.readouts { display: flex; flex-wrap: wrap; gap: 10px 26px; }
.panel-title h2 { margin: 3px 0 6px; font: 600 18px/1.2 var(--mono); letter-spacing: -.01em; }
.tag { display: inline-block; font: 500 11px/1 var(--mono); letter-spacing: .12em; text-transform: uppercase; padding: 4px 8px; border-radius: 4px; border: 1px solid var(--line-2); color: var(--ink-2); margin-inline-end: 6px; }
.tag.live { color: var(--live); border-color: #2fd27a55; background: #2fd27a12; } .tag.dimtag { color: var(--ink-3); }
.tag-mini { font: 500 11px var(--mono); letter-spacing: .12em; color: var(--live); margin-inline-start: 6px; }
.charts { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 18px; }
figure { margin: 0; background: #0f1210; border: 1px solid var(--line); border-radius: 10px; padding: 10px 10px 4px; }
figcaption { font: 500 11px var(--mono); letter-spacing: .12em; text-transform: uppercase; color: var(--ink-3); margin: 0 0 6px; margin-inline-start: 4px; }
.chart { width: 100%; height: auto; display: block; }
.grid { stroke: var(--line); stroke-width: 1; }
.tick { font: 11px var(--mono); fill: var(--ink-3); }
.series-1 { fill: none; stroke: var(--s1); stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; filter: drop-shadow(0 0 4px #3987e566); }
.series-2 { fill: none; stroke: var(--s2); stroke-width: 2; stroke-linejoin: round; }
.series-3 { fill: none; stroke: var(--s3); stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; filter: drop-shadow(0 0 4px #199e7066); }
.dashed { stroke-dasharray: 5 4; }
.dot-1 { fill: var(--s1); stroke: #0f1210; stroke-width: 2; } .dot-3 { fill: var(--s3); stroke: #0f1210; stroke-width: 2; }
.key { display: inline-block; width: 16px; height: 0; border-top: 2px solid; vertical-align: middle; margin: 0 6px 0 2px; }
.key-1 { border-color: var(--s1); } .key-2 { border-color: var(--s2); margin-inline-start: 12px; } .key-3 { border-color: var(--s3); } .key.dashed { border-top-style: dashed; }
details { margin-top: 12px; } summary { cursor: pointer; font: 500 11px var(--mono); letter-spacing: .14em; text-transform: uppercase; color: var(--ink-3); }
summary:hover { color: var(--ink-2); }
.tablewrap { overflow-x: auto; margin-top: 10px; border: 1px solid var(--line); border-radius: 8px; background: #0f1210; }
table { border-collapse: collapse; width: 100%; font: 12px/1.4 var(--mono); }
th { text-align: start; color: var(--ink-3); font-weight: 500; font-size: 11px; letter-spacing: .12em; text-transform: uppercase; padding: 8px 10px; border-bottom: 1px solid var(--line); }
td { padding: 5px 10px; border-bottom: 1px solid #1c201d; vertical-align: top; white-space: nowrap; }
tr:nth-child(even) td { background: #ffffff04; }
td.num { font-variant-numeric: tabular-nums; }
td.hex { color: #6d8f75; font-size: 11px; }
td.k07 { color: var(--amber); } td.k05 { color: var(--ink); } td.k0f { color: var(--ink-2); } td.k10 { color: var(--s1); } td.k15 { color: #c9a0dc; }
.foot { margin-top: 30px; font: 12px/1.6 var(--mono); color: var(--ink-3); letter-spacing: .04em; }
"""

# --------------------------------------------------------------------------- #
# HTML report
# --------------------------------------------------------------------------- #


def _temp(c: float | None, d: int = 0, *, use_f: bool) -> str:
    """Format a temperature in the display unit (whole °F, or °C to one decimal), or a dash."""
    if c is None:
        return "—"
    return f"{c_to_f(c):.{d}f}°F" if use_f else f"{c:.1f}°C"


def _conv(c: float, *, use_f: bool) -> float:
    return c_to_f(c) if use_f else c


def _num(v: object, suffix: str = "") -> str:
    return f'{v}<span class="u">{suffix}</span>' if v not in (None, "—") else '<span class="dim">—</span>'


def fmt_dur(s: float | None) -> str:
    """Format a duration in seconds, or a dash if unknown."""
    if s is None:
        return "—"
    h, m = divmod(int(s) // 60, 60)
    return f"{h}h {m:02d}m" if h else f"{m} min"


class _Chart:
    """The geometry of a line chart: where a time and a value land in the picture."""

    LEFT, RIGHT, TOP, BOTTOM = 48, 16, 12, 28

    def __init__(self, width: int, height: int, lo: float, hi: float, span: int) -> None:
        self.width, self.height, self.lo, self.hi, self.span = width, height, lo, hi, span

    def px(self, t: float) -> float:
        """Return the x position of a time."""
        return self.LEFT + min(t, self.span) / self.span * (self.width - self.LEFT - self.RIGHT)

    def py(self, v: float) -> float:
        """Return the y position of a value."""
        return self.height - self.BOTTOM - (v - self.lo) / (self.hi - self.lo) * (self.height - self.TOP - self.BOTTOM)

    def axes(self, unit_fmt: Callable[[float], str]) -> list[str]:
        """Return the grid lines with their value labels, and the time labels."""
        parts: list[str] = []
        for i in range(4):
            v = self.lo + (self.hi - self.lo) * i / 3
            y = self.py(v)
            parts.append(
                f'<line x1="{self.LEFT}" x2="{self.width - self.RIGHT}" y1="{y:.1f}" y2="{y:.1f}" class="grid"/>'
            )
            parts.append(
                f'<text x="{self.LEFT - 6}" y="{y + 4:.1f}" text-anchor="end" class="tick">{unit_fmt(v)}</text>'
            )
        for i in range(5):
            t = self.span * i / 4
            parts.append(
                f'<text x="{self.px(t):.1f}" y="{self.height - 8}" text-anchor="middle" class="tick">{int(t // 60)}m</text>'
            )
        return parts

    def path(self, points: list[tuple[float, float]], css: str) -> str:
        """Return a polyline through the points."""
        d = " ".join(f"{'M' if i == 0 else 'L'}{self.px(t):.1f},{self.py(v):.1f}" for i, (t, v) in enumerate(points))
        return f'<path d="{d}" class="{css}"/>'

    def dots(self, points: list[tuple[float, float]], cls: str, unit_fmt: Callable[[float], str]) -> list[str]:
        """Return a dot with a tooltip for each point."""
        return [
            f'<circle cx="{self.px(t):.1f}" cy="{self.py(v):.1f}" r="4" class="dot-{cls}"><title>{fmt_dur(int(t))}: {unit_fmt(v)}</title></circle>'
            for t, v in points
        ]


def _chart_range(
    points: list[tuple[float, float]], secondary: list[tuple[float, float]], y_min: float | None, y_max: float | None
) -> tuple[float, float]:
    """Return the value range of a chart: the given limits, else the data with some padding (at least 1 wide)."""
    all_y = [y for _, y in points] + [y for _, y in secondary]
    pad = 1 if points else 5
    lo = y_min if y_min is not None else min(all_y) - pad
    hi = y_max if y_max is not None else max(all_y) + pad
    return (lo, lo + 1) if hi - lo < 1 else (lo, hi)


def svg_line_chart(
    points: list[tuple[float, float]],
    secondary: list[tuple[float, float]],
    y_label: str,
    unit_fmt: Callable[[float], str],
    *,
    width: int = 560,
    height: int = 180,
    y_min: float | None = None,
    y_max: float | None = None,
    duration: int = 1,
    dots: bool = True,
    cls: str = "1",
    aria: str | None = None,
) -> str:
    """Draw a line chart as inline SVG."""
    if not points and not secondary:
        return '<p class="muted">no samples</p>'
    lo, hi = _chart_range(points, secondary, y_min, y_max)
    chart = _Chart(width, height, lo, hi, max(duration, 60))
    parts = [
        f'<svg viewBox="0 0 {width} {height}" class="chart" role="img" aria-label="{html.escape(aria or y_label)}">'
    ]
    parts += chart.axes(unit_fmt)
    if secondary:
        parts.append(chart.path(secondary, "series-2 dashed"))
    if points:
        parts.append(chart.path(points, f"series-{cls}"))
        parts += chart.dots(points, cls, unit_fmt) if dots else []
    parts.append("</svg>")
    return "".join(parts)


def step_series(targets: list[tuple[int, float]], duration: int) -> list[tuple[float, float]]:
    """Turn target changes into a step series ending at the end of the drink."""
    out: list[tuple[float, float]] = []
    for t, v in targets:
        if out:
            out.append((t, out[-1][1]))
        out.append((t, v))
    if out:
        out.append((duration, out[-1][1]))
    return out


class _Gauge:
    """The geometry of a 270° gauge: angles run clockwise from +x, sweeping through the bottom."""

    CX, CY, R = 90, 92, 70
    A0, A1 = 135, 405

    def __init__(self, lo: float, hi: float) -> None:
        self.lo, self.hi = lo, hi

    def pt(self, angle: float, radius: float) -> tuple[float, float]:
        """Return the point at `angle` degrees and `radius` from the centre."""
        rad = math.radians(angle)
        return self.CX + radius * math.cos(rad), self.CY + radius * math.sin(rad)

    def arc(self, from_deg: float, to_deg: float, radius: float) -> str:
        """Return the SVG path of an arc between two angles."""
        x0, y0 = self.pt(from_deg, radius)
        x1, y1 = self.pt(to_deg, radius)
        large = 1 if to_deg - from_deg > 180 else 0
        return f"M{x0:.1f},{y0:.1f} A{radius},{radius} 0 {large} 1 {x1:.1f},{y1:.1f}"

    def ang(self, v: float) -> float:
        """Return the angle of a value, clamped to the gauge's range."""
        v = max(self.lo, min(self.hi, v))
        return self.A0 + (v - self.lo) / (self.hi - self.lo) * (self.A1 - self.A0)

    def fill(self, current: float) -> str:
        """Return the filled arc and the dot at the current value."""
        x, y = self.pt(self.ang(current), self.R)
        return (
            f'<path d="{self.arc(self.A0, self.ang(current), self.R)}" class="g-fill"/>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" class="g-dot"/>'
        )

    def tick(self, target: float) -> str:
        """Return the tick that marks the target."""
        x0, y0 = self.pt(self.ang(target), self.R - 11)
        x1, y1 = self.pt(self.ang(target), self.R + 11)
        return f'<line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" y2="{y1:.1f}" class="g-target"/>'


def svg_gauge(
    current: float | None,
    target: float | None,
    *,
    lo: float,
    hi: float,
    label: str,
    unit: str,
    aria: str | None = None,
) -> str:
    """270° arc gauge: current value as the filled arc, target as a tick."""
    g = _Gauge(lo, hi)
    cx, cy = g.CX, g.CY
    value = f"{current:.0f}" if current is not None else "—"
    return "".join(
        [
            f'<svg viewBox="0 0 180 168" class="gauge" role="img" aria-label="{html.escape(aria or label)}">',
            f'<path d="{g.arc(g.A0, g.A1, g.R)}" class="g-track"/>',
            g.fill(current) if current is not None else "",
            g.tick(target) if target is not None else "",
            f'<text x="{cx}" y="{cy + 4}" text-anchor="middle" class="g-value">{value}</text>',
            f'<text x="{cx}" y="{cy + 22}" text-anchor="middle" class="g-unit">{unit}</text>',
            f'<text x="{cx}" y="{cy + 66}" text-anchor="middle" class="g-label">{html.escape(label)}</text>',
            "</svg>",
        ]
    )


def _report_hero(latest: dict[str, Any], *, unit: str, conv: Callable[[float], float], num: Callable[..., str]) -> str:
    """Return the instrument cluster for the drink in progress (or the last one)."""
    cur_c = latest["last_temp_c"]
    tgt_c = latest["first_target_c"]
    if latest["target_series"]:
        tgt_c = latest["target_series"][-1][1]
    lo_c, hi_c = (20, 70)
    g_temp = svg_gauge(
        conv(cur_c) if cur_c is not None else None,
        conv(tgt_c) if tgt_c else None,
        lo=conv(lo_c),
        hi=conv(hi_c),
        label="drink temperature",
        unit=unit,
    )
    lvl = latest["end_level"]
    g_level = svg_gauge(lvl / 30 * 100 if lvl is not None else None, None, lo=0, hi=100, label="liquid level", unit="%")
    poured = datetime.fromisoformat(latest["poured_at"]).strftime("%H:%M") if latest["poured_at"] else "—"
    state = (
        "IN PROGRESS"
        if latest["in_progress"]
        else ("ABANDONED" if latest["abandoned"] else (latest["end_reason"] or "finished").upper())
    )
    return f"""
    <section class="hero">
      <div class="hero-gauges">{g_temp}{g_level}</div>
      <div class="hero-readouts">
        <div class="readout"><span class="rl">{"poured" if latest["in_progress"] else "last poured"}</span><span class="rv">{poured}</span></div>
        <div class="readout"><span class="rl">elapsed</span><span class="rv">{fmt_dur(latest["duration_s"])}</span></div>
        <div class="readout"><span class="rl">ready after</span><span class="rv">{fmt_dur(latest["reached_target_after_s"])}</span></div>
        <div class="readout"><span class="rl">set-downs</span><span class="rv">{latest["set_downs"]}</span></div>
        <div class="readout"><span class="rl">consumed</span><span class="rv">{num(latest["consumed_ml"], " ml")}</span></div>
        <div class="readout"><span class="rl">state</span><span class="rv state {"live" if latest["in_progress"] else ""}">{state}</span></div>
      </div>
    </section>"""


def _report_card(r: dict[str, Any], *, use_f: bool, unit: str) -> str:
    """Return the panel for one drink: readouts, charts and the tape of mug records."""
    temp = partial(_temp, use_f=use_f)
    conv = partial(_conv, use_f=use_f)
    num = _num
    duration = max(r["duration_s"], 60)
    temps = [(t, conv(c)) for t, c, _ in r["app_temps"]] or [
        (t, conv(c)) for t, _, c in r["mug_samples"] if c is not None
    ]
    fine = bool(r["app_temps"])
    levels = [(t, lv / 30 * 100) for t, lv in r["app_levels"]] or [
        (t, lv / 30 * 100) for t, lv, _ in r["mug_samples"] if lv is not None
    ]
    targets = [(t, conv(v)) for t, v in step_series(r["target_series"], duration)]
    poured = (
        datetime.fromisoformat(r["poured_at"]).strftime("%a %-d %b · %H:%M") if r["poured_at"] else "unanchored backlog"
    )
    state = "in progress" if r["in_progress"] else ("abandoned" if r["abandoned"] else r["end_reason"] or "finished")
    tags = f'<span class="tag {"live" if r["in_progress"] else ""}">{state}</span>'
    if not r["is_cup"]:
        tags += '<span class="tag dimtag">not a cup</span>'
    tags += f'<span class="tag dimtag">{r["anchor"]}-anchored</span>'
    snap = r.get("snapshot")
    snap_text = (
        f"POUR SNAPSHOT  A={snap['a']}  B={snap['b_c']}°C   (battery % / battery temp, unconfirmed)" if snap else ""
    )
    records = [Record.from_json(x) for x in r["records"]]
    t0 = r.get("poured_ts")
    tape = "".join(
        f"<tr><td class='num'>{fmt_dur(x.t)}</td><td class='num dim'>{datetime.fromtimestamp(t0 + x.t).strftime('%H:%M:%S') if t0 else '—'}</td>"
        f"<td class='k{x.kind:02x}'>{html.escape(x.describe(temp))}{'' if x.burst else ' <span class=tag-mini>LIVE</span>'}</td><td class='hex'>{html.escape(' · '.join(x.raw_packets))}</td></tr>"
        for x in sorted(records, key=lambda x: x.t)
    )
    return f"""
    <section class="panel">
      <header class="panel-h">
        <div class="panel-title"><span class="rl">drink</span><h2>{poured}</h2>{tags}</div>
        <div class="readouts">
          <div class="readout"><span class="rl">target</span><span class="rv">{temp(r["first_target_c"])}</span></div>
          <div class="readout"><span class="rl">ready after</span><span class="rv">{fmt_dur(r["reached_target_after_s"])}</span></div>
          <div class="readout"><span class="rl">duration</span><span class="rv">{fmt_dur(r["duration_s"])}</span></div>
          <div class="readout"><span class="rl">set-downs</span><span class="rv">{r["set_downs"]}</span></div>
          <div class="readout"><span class="rl">level</span><span class="rv">{r["start_level"] if r["start_level"] is not None else "—"}<span class="u"> → </span>{r["end_level"] if r["end_level"] is not None else "—"}</span></div>
          <div class="readout"><span class="rl">consumed</span><span class="rv">{num(r["consumed_ml"], " ml")}</span></div>
        </div>
      </header>
      <div class="charts">
        <figure>
          <figcaption><span class="key key-1"></span>drink temperature <span class="key key-2 dashed"></span>target{' <span class="dim">· app readings</span>' if fine else ' <span class="dim">· mug samples</span>'}</figcaption>
          {svg_line_chart(temps, targets, "temperature", lambda v: f"{v:.0f}{unit}", duration=duration, dots=not fine)}
        </figure>
        <figure>
          <figcaption><span class="key key-3"></span>liquid level</figcaption>
          {svg_line_chart(levels, [], "liquid level", lambda v: f"{v:.0f}%", y_min=0, y_max=100, duration=duration, dots=not fine, cls="3")}
        </figure>
      </div>
      {f'<p class="mono dim small">{html.escape(snap_text)}</p>' if snap_text else ""}
      <details><summary>tape · {len(records)} mug records</summary>
        <div class="tablewrap"><table><thead><tr><th>t+</th><th>clock</th><th>record</th><th>bytes</th></tr></thead><tbody>{tape}</tbody></table></div>
      </details>
    </section>"""


def _mug_line(mug: dict[str, Any] | None) -> str:
    """Return the mug's name, model, firmware and serial on one line."""
    if not mug:
        return ""
    return " · ".join(
        str(v)
        for v in (
            mug.get("name"),
            mug.get("model"),
            f"fw {mug.get('firmware')}" if mug.get("firmware") else None,
            mug.get("serial"),
        )
        if v
    )


def render_html(
    rows: list[dict[str, Any]],
    daily: dict[str, Any],
    *,
    use_f: bool = True,
    capture_packets: int = 0,
    mug: dict[str, Any] | None = None,
) -> str:
    """Render the full drink-log page."""
    unit = "°F" if use_f else "°C"
    conv = partial(_conv, use_f=use_f)
    num = _num

    cups = [r for r in rows if r["is_cup"]]
    live = next((r for r in reversed(rows) if r["in_progress"]), None)
    latest = live or (rows[-1] if rows else None)

    # ---- hero: the drink in progress (or the last one) as an instrument cluster ----
    hero = (
        _report_hero(latest, unit=unit, conv=conv, num=num)
        if latest
        else '<section class="hero"><p class="dim">No drinks logged yet. Pour something.</p></section>'
    )

    tiles = f"""
    <section class="tiles">
      <div class="tile"><span class="rl">cups today</span><span class="tv">{daily["cups"]}</span></div>
      <div class="tile"><span class="rl">consumed today</span><span class="tv">{num(daily["consumed_ml"] or 0, " ml")}</span></div>
      <div class="tile"><span class="rl">avg time to target</span><span class="tv">{fmt_dur(daily["avg_time_to_target_s"])}</span></div>
      <div class="tile"><span class="rl">avg drink</span><span class="tv">{fmt_dur(daily["avg_duration_s"])}</span></div>
      <div class="tile"><span class="rl">abandoned</span><span class="tv">{daily["abandoned"]}</span></div>
      <div class="tile"><span class="rl">log entries</span><span class="tv">{len(cups)}<span class="u"> cups / {len(rows)}</span></span></div>
    </section>"""

    cards = [_report_card(r, use_f=use_f, unit=unit) for r in reversed(rows)]

    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    mug_line = _mug_line(mug)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ember Drink Log</title>
<style>
{INSTRUMENT_CSS}</style>
</head>
<body>
<main>
  <header class="mast">
    <h1><b>Ember</b> · Drink Log</h1>
    <div class="meta">{"<i></i>LIVE · " if live else ""}{html.escape(mug_line) + " · " if mug_line else ""}{daily["date"]} · generated {generated}{f" · {capture_packets} packets" if capture_packets else ""}</div>
  </header>
  {hero}
  {tiles}
  {"".join(cards)}
  <p class="foot">Sources: the mug's own log (statistics characteristic fc540013, decoded in docs/statistics-stream.md) and the app's readings. Consumption assumes 30 level units = {MUG_CAPACITY_ML} ml; entries below {CUP_MIN_LEVEL}/30 at the pour are not counted as cups.</p>
</main>
</body>
</html>
"""


PANEL_CSS = r"""
body { padding: 0 0 14px; background: #101211; font-size: 12px; }
main { padding: 0 16px; max-width: none; }
.mast { padding: 14px 0 10px; margin-bottom: 12px; }
.mast h1 { font-size: 11px; letter-spacing: .24em; }
.mast .meta { font-size: 11px; }
.hero { grid-template-columns: 1fr; gap: 8px; padding: 12px 14px 8px; border-radius: 18px; }
.hero-gauges { justify-content: space-between; }
.gauge { width: 150px; height: 140px; }
.g-value { font-size: 26px; }
.hero-readouts { grid-template-columns: repeat(3, 1fr); gap: 10px 14px; margin-top: 4px; }
.readout .rv { font-size: 18px; }
.note { margin: 2px 0 4px; font: 11px/1.4 var(--mono); color: var(--ink-3); letter-spacing: .04em; }
.tiles { grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 12px; }
.tile { padding: 9px 11px 7px; border-radius: 10px; display: flex; flex-direction: column; }
.tile .rl { letter-spacing: .1em; } .tile .tv { margin-top: auto; }
.tile .tv { font-size: 19px; }
.panel { padding: 12px 14px 10px; margin-bottom: 12px; border-radius: 18px; }
.panel-title { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }
.panel-title h2 { font-size: 14px; }
.charts { grid-template-columns: 1fr; gap: 10px; }
figure { padding: 8px 8px 2px; border-radius: 6px; }
.tablewrap { border-radius: 6px; }
/* actions: presets + heating off, as real buttons */
.actions { display: grid; grid-template-columns: repeat(auto-fit, minmax(84px, 1fr)); gap: 6px; margin: 0 0 12px; }
.actions button { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; min-height: 44px; padding: 8px 6px; cursor: pointer;
  font: 500 12px/1 var(--mono); letter-spacing: .06em; color: var(--ink); background: var(--panel-2); border: 1px solid var(--line-2); border-radius: 8px;
  transition-property: color, border-color, background-color, scale; transition-duration: 150ms; transition-timing-function: ease-out; }
.actions button .rl { font-size: 10.5px; color: var(--ink-3); }
.actions button:hover { border-color: var(--ink-3); }
.actions button:active { scale: .96; }
.actions button[aria-pressed="true"] { color: var(--amber); border-color: #e0a92a88; background: #e0a92a14; }
.actions button[aria-pressed="true"] .rl { color: var(--amber); }
.actions button[aria-pressed="true"]::after { content: "current"; font: 500 9.5px/1 var(--mono); letter-spacing: .12em; text-transform: uppercase; color: var(--amber); }
.more { font: 500 11px/1.2 var(--mono); letter-spacing: .1em; text-transform: uppercase; color: var(--amber); text-decoration: none; white-space: nowrap; }
.more:hover { text-decoration: underline; text-underline-offset: 3px; }
.recent { width: 100%; }
.recent td, .recent th { padding: 6px 8px; }
.recent td:first-child { color: var(--ink); }
.recent td.empty { white-space: normal; color: var(--ink-2); padding: 10px 8px; }
.yday { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; padding: 10px 14px; }
.yday .yv { font: 500 12px/1.3 var(--mono); color: var(--ink-2); font-variant-numeric: tabular-nums; text-align: end; }
.foot { margin-top: 10px; font-size: 11px; }
.foot a { color: var(--ink-2); }
@media (prefers-reduced-motion: reduce) { .actions button { transition: none; } .actions button:active { scale: 1; } }
"""


def _hm(iso: str | None, fmt: str = "%H:%M") -> str:
    """Format an ISO timestamp, or a dash if there is none."""
    return datetime.fromisoformat(iso).strftime(fmt) if iso else "—"


def _panel_readings(
    status: dict[str, Any], latest: dict[str, Any] | None, *, connected: bool
) -> tuple[float | None, float | None, float | None]:
    """Return the current temperature, target and level for the gauges.

    They come from the live status when connected, else from the last drink.
    """
    cur_c = status.get("current_c") if connected else (latest["last_temp_c"] if latest else None)
    tgt_c = (
        (status.get("target_c") or None)
        if connected
        else (latest["target_series"][-1][1] if latest and latest["target_series"] else None)
    )
    lvl_pct = (
        status.get("liquid_level_percent")
        if connected
        else ((latest["end_level"] or 0) / 30 * 100 if latest and latest["end_level"] is not None else None)
    )
    return cur_c, tgt_c, lvl_pct


def _panel_gauges(
    cur_c: float | None,
    tgt_c: float | None,
    lvl_pct: float | None,
    batt: float | None,
    *,
    connected: bool,
    charging: bool,
    use_f: bool,
) -> tuple[str, str, str]:
    """Return the temperature, level and battery gauges of the panel."""
    unit = "°F" if use_f else "°C"
    temp = partial(_temp, use_f=use_f)
    conv = partial(_conv, use_f=use_f)
    drink_label = "drink" if connected else "last drink"
    g_temp = svg_gauge(
        conv(cur_c) if cur_c is not None else None,
        conv(tgt_c) if tgt_c else None,
        lo=conv(20),
        hi=conv(70),
        label=drink_label,
        unit=unit,
        aria=f"{drink_label} temperature {temp(cur_c)}" + (f", target {temp(tgt_c)}" if tgt_c else ", heating off"),
    )
    g_level = svg_gauge(
        lvl_pct,
        None,
        lo=0,
        hi=100,
        label="level",
        unit="%",
        aria=f"level {lvl_pct:.0f}%" if lvl_pct is not None else "level unknown",
    )
    batt_label = "charging" if (connected and charging) else "battery"
    g_batt = svg_gauge(
        batt,
        None,
        lo=0,
        hi=100,
        label=batt_label,
        unit="%",
        aria=f"{batt_label} {batt:.0f}%" if batt is not None else "battery unknown",
    )

    return g_temp, g_level, g_batt


def _panel_actions(presets_f: dict[str, int] | None, tgt_c: float | None, *, connected: bool, use_f: bool) -> str:
    """Return the preset buttons and the heating-off button."""
    # presets are stored in °F; show them in the panel's unit and mark the one that matches the current target
    presets = presets_f or {}
    target_f = round(c_to_f(tgt_c)) if (connected and tgt_c) else None

    def button(href: str, label: str, value: str, *, pressed: bool = False) -> str:
        return (
            f'<button type="button" data-href="{href}" aria-pressed="{"true" if pressed else "false"}">'
            f'<span class="rl">{html.escape(label)}</span><span>{value}</span></button>'
        )

    actions = "".join(
        button(
            f"embermug://set-temp/{v}", k, f"{v}°F" if use_f else f"{(v - 32) * 5 / 9:.0f}°C", pressed=(target_f == v)
        )
        for k, v in presets.items()
    )
    actions += button("embermug://heating-off", "Heating", "off", pressed=(connected and not tgt_c))
    return f'<section class="actions" aria-label="Set temperature">{actions}</section>'


def _panel_chart(latest: dict[str, Any] | None, *, use_f: bool) -> str:
    """Return the temperature chart of the current (or last) drink."""
    unit = "°F" if use_f else "°C"
    temp = partial(_temp, use_f=use_f)
    conv = partial(_conv, use_f=use_f)
    chart = ""
    if latest:
        duration = max(latest["duration_s"], 60)
        temps = [(t, conv(c)) for t, c, _ in latest["app_temps"]] or [
            (t, conv(c)) for t, _, c in latest["mug_samples"] if c is not None
        ]
        fine = bool(latest["app_temps"])
        targets = [(t, conv(v)) for t, v in step_series(latest["target_series"], duration)]
        which = "current drink" if latest["in_progress"] else "last drink"
        chart = f"""
    <section class="panel" aria-label="{which} temperature">
      <div class="panel-title"><span class="rl">{which}</span></div>
      <div class="charts"><figure>
        <figcaption><span class="key key-1"></span>temperature <span class="key key-2 dashed"></span>target</figcaption>
        {
            svg_line_chart(
                temps,
                targets,
                "temperature",
                lambda v: f"{v:.0f}{unit}",
                width=480,
                height=150,
                duration=duration,
                dots=not fine,
                aria=f"{which}: temperature over {fmt_dur(duration)}, {len(temps)} readings, now {temp(latest['last_temp_c'])}",
            )
        }
      </figure></div>
    </section>"""

    return chart


def _panel_recent(rows: list[dict[str, Any]]) -> str:
    """Return the table of the most recent cups."""
    recent_rows = "".join(
        f"<tr><td class='num'>{_hm(r['poured_at'], '%a %H:%M')}</td>"
        f"<td class='num'>{fmt_dur(r['duration_s'])}</td><td class='num'>{r['consumed_ml'] if r['consumed_ml'] is not None else '—'} ml</td>"
        f"<td class='num'>{fmt_dur(r['reached_target_after_s'])}</td><td class='dim'>{'in progress' if r['in_progress'] else ('abandoned' if r['abandoned'] else 'done')}</td></tr>"
        for r in [x for x in reversed(rows) if x["is_cup"]][:6]
    )
    empty = (
        "<tr><td class='empty' colspan='5'>No cups yet. Pour a drink and it shows up here within a minute.</td></tr>"
    )
    return f"""
    <section class="panel" aria-label="Recent cups">
      <div class="panel-title"><span class="rl">recent cups</span><a class="more" href="embermug://open-log">Open full log ↗</a></div>
      <div class="tablewrap"><table class="recent"><thead><tr><th>poured</th><th>lasted</th><th>drank</th><th>ready</th><th>status</th></tr></thead><tbody>{recent_rows or empty}</tbody></table></div>
    </section>"""


def _panel_yesterday(yesterday: dict[str, Any] | None, *, use_f: bool) -> str:
    """Return the one-line summary of yesterday, or nothing if there were no cups."""
    if not (yesterday and yesterday.get("cups")):
        return ""
    ml = yesterday["consumed_ml"]
    bits = [
        f"{yesterday['cups']} cup{'s' if yesterday['cups'] != 1 else ''}",
        (f"{ml} ml" if not use_f else f"{ml / 29.57:.0f} oz") if ml else None,
        _pour_span(yesterday),
        f"{yesterday['abandoned']} went cold" if yesterday.get("abandoned") else None,
    ]
    return (
        '<section class="panel yday" aria-label="Yesterday"><span class="rl">yesterday</span><span class="yv">'
        + html.escape(" · ".join(b for b in bits if b))
        + "</span></section>"
    )


def render_panel_html(
    rows: list[dict[str, Any]],
    daily: dict[str, Any],
    status: dict[str, Any],
    *,
    use_f: bool = True,
    presets_f: dict[str, int] | None = None,
    yesterday: dict[str, Any] | None = None,
) -> str:
    """Compact instrument panel for the menu-bar popover. Actions navigate to embermug:// URLs the app intercepts."""
    temp = partial(_temp, use_f=use_f)
    num = _num

    connected = bool(status.get("connected"))
    live = next((r for r in reversed(rows) if r["in_progress"]), None)
    latest = live or (rows[-1] if rows else None)

    cur_c, tgt_c, lvl_pct = _panel_readings(status, latest, connected=connected)
    batt = status.get("battery_percent")
    g_temp, g_level, g_batt = _panel_gauges(
        cur_c, tgt_c, lvl_pct, batt, connected=connected, charging=bool(status.get("charging")), use_f=use_f
    )
    state = status.get("liquid_state_label") if connected else (status.get("status") or "not connected")
    eta = status.get("eta_seconds")
    note = ""
    if not connected and latest:
        note = f'<p class="note">Mug not connected. Showing the last readings (drink poured {_hm(latest["poured_at"], "%a %H:%M")}).</p>'
    readouts = f"""
      <div class="hero-readouts">
        <div class="readout"><span class="rl">state</span><span class="rv state {"live" if connected else ""}">{html.escape(str(state).upper())}</span></div>
        <div class="readout"><span class="rl">target</span><span class="rv">{temp(tgt_c) if tgt_c else '<span class="dim">off</span>'}</span></div>
        <div class="readout"><span class="rl">ready in</span><span class="rv">{("~" + fmt_dur(eta)) if eta else ("now" if state == "Perfect" else "—")}</span></div>
        <div class="readout"><span class="rl">poured</span><span class="rv">{_hm(latest["poured_at"]) if latest else "—"}</span></div>
        <div class="readout"><span class="rl">elapsed</span><span class="rv">{fmt_dur(latest["duration_s"]) if latest else "—"}</span></div>
        <div class="readout"><span class="rl">consumed</span><span class="rv">{num(latest["consumed_ml"] if latest else None, " ml")}</span></div>
      </div>"""
    hero = f'<section class="hero" aria-label="Mug status"><div class="hero-gauges">{g_temp}{g_level}{g_batt}</div>{note}{readouts}</section>'

    tiles = f"""
    <section class="tiles" aria-label="Today">
      <div class="tile"><span class="rl">cups today</span><span class="tv">{daily["cups"]}</span></div>
      <div class="tile"><span class="rl">drank today</span><span class="tv">{num(daily["consumed_ml"] or 0, " ml")}</span></div>
      <div class="tile"><span class="rl">avg to target</span><span class="tv">{fmt_dur(daily["avg_time_to_target_s"])}</span></div>
      <div class="tile"><span class="rl">avg drink</span><span class="tv">{fmt_dur(daily["avg_duration_s"])}</span></div>
    </section>"""

    actions = _panel_actions(presets_f, tgt_c, connected=connected, use_f=use_f)

    chart = _panel_chart(latest, use_f=use_f)

    recent = _panel_recent(rows)

    yday = _panel_yesterday(yesterday, use_f=use_f)
    name = status.get("name")
    mug_line = " · ".join(
        str(v) for v in (name if name and str(name).strip().upper() != "EMBER" else None, status.get("model")) if v
    )
    meta = (
        f'<i class="{"live" if connected else ""}" aria-hidden="true"></i>{"connected" if connected else "not connected"}'
        + (f" · {html.escape(mug_line)}" if mug_line else "")
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Ember</title>
<style>{INSTRUMENT_CSS}{PANEL_CSS}</style></head>
<body><main>
  <header class="mast"><h1><b>Ember</b> · Mug</h1><div class="meta" role="status">{meta}</div></header>
  {hero}
  {tiles}
  {actions}
  {chart}
  {recent}
  {yday}
  <p class="foot">Control-click or right-click the menu bar icon for settings.</p>
</main>
<script>
document.addEventListener("click", function (e) {{
  var b = e.target.closest("button[data-href]");
  if (b) {{ e.preventDefault(); var a = document.createElement("a"); a.href = b.getAttribute("data-href"); document.body.appendChild(a); a.click(); a.remove(); }}
}});
</script>
</body></html>
"""


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse the drink-log command line."""
    parser = argparse.ArgumentParser(description="Ember drink log")
    parser.add_argument("--json", action="store_true", help="print drinks as JSON")
    parser.add_argument("--html", metavar="FILE", help="write the drink-log page")
    parser.add_argument("--celsius", action="store_true", help="report in °C instead of °F")
    parser.add_argument(
        "--briefing",
        action="store_true",
        help="print yesterday's and today's one-line summaries (add --json for the data)",
    )
    parser.add_argument(
        "--from-capture", action="store_true", help="rebuild from the raw capture instead of drinks.jsonl"
    )
    parser.add_argument("--capture", default=str(CAPTURE_PATH))
    return parser.parse_args(argv)


def _load_rows(
    tracker: DrinkTracker, history: list[dict[str, Any]], args: argparse.Namespace
) -> tuple[list[dict[str, Any]], int] | None:
    """Return the drinks and the number of capture packets they came from, or `None` if the capture is unreadable."""
    if args.from_capture:
        try:
            with Path(args.capture).open() as f:
                cap_rows = [json.loads(line) for line in f if line.strip()]
        except OSError as e:
            print(f"Cannot read capture: {e}", file=sys.stderr)
            return None
        return drinks_from_capture(cap_rows, history), len(cap_rows)
    rows = tracker.all_rows(history)
    try:
        with CURRENT_PATH.open() as f:
            cur = json.load(f)
        if not any(r["id"] == cur["id"] for r in rows):
            rows.append(cur)
    except (OSError, json.JSONDecodeError):
        pass
    return rows, 0


def _print_briefing(tracker: DrinkTracker, rows: list[dict[str, Any]], args: argparse.Namespace) -> None:
    """Print yesterday's and today's summaries, as lines or as JSON."""
    b = tracker.briefing(use_f=not args.celsius, rows=rows)
    if args.json:
        print(json.dumps(b, indent=2, default=str))
    else:
        print(b["yesterday_line"])
        print(b["today_line"])


def _write_page(rows: list[dict[str, Any]], daily: dict[str, Any], packets: int, args: argparse.Namespace) -> None:
    """Write the drink-log page, naming the mug if the app has written its status."""
    mug = None
    try:
        with (SUPPORT_DIR / "status.json").open() as f:
            st = json.load(f)
        mug = {k: st.get(k) for k in ("name", "model", "firmware", "serial")}
    except (OSError, json.JSONDecodeError):
        pass
    Path(args.html).parent.mkdir(parents=True, exist_ok=True)
    Path(args.html).write_text(render_html(rows, daily, use_f=not args.celsius, capture_packets=packets, mug=mug))
    print(f"Wrote {args.html} ({len(rows)} drinks)")


def _print_json(rows: list[dict[str, Any]], daily: dict[str, Any]) -> None:
    """Print the daily summary and the drinks (without their bulky detail) as JSON."""
    drinks = [{k: v for k, v in r.items() if k not in ("records", "app_temps", "app_levels")} for r in rows]
    print(json.dumps({"daily": daily, "drinks": drinks}, indent=2, default=str))


def _print_summary(tracker: DrinkTracker, rows: list[dict[str, Any]], args: argparse.Namespace) -> None:
    """Print today's line and one line per drink."""
    print(tracker.today_line(use_f=not args.celsius))
    for r in rows:
        print(
            f"  {r['poured_at'] or r['id']:>20}  {fmt_dur(r['duration_s']):>8}  level {r['start_level']}→{r['end_level']}  {r['consumed_ml'] or '—'} ml  ready {fmt_dur(r['reached_target_after_s'])}  {'cup' if r['is_cup'] else 'rinse'}{' · in progress' if r['in_progress'] else ''}"
        )


def main(argv: list[str]) -> int:
    """Run the drink-log command line; return the exit code."""
    args = _parse_args(argv)
    tracker = DrinkTracker()
    history = tracker.load_history()
    loaded = _load_rows(tracker, history, args)
    if loaded is None:
        return 2
    rows, packets = loaded
    daily = tracker.daily_summary(history=history, rows=rows)

    if args.briefing:
        _print_briefing(tracker, rows, args)
    elif args.html:
        _write_page(rows, daily, packets, args)
    elif args.json:
        _print_json(rows, daily)
    else:
        _print_summary(tracker, rows, args)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
