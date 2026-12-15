"""Builders for the mug's drink-log packets (see docs/statistics-stream.md)."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from typing import Any

from ember_mug_app.drinklog import LIVE_LATENCY_S
from ember_mug_app.drinklog import DrinkTracker

BASE = 1_800_000_000.0  # an arbitrary "now" for packet arrival times


def explode(*_args: Any, **_kwargs: Any) -> Any:
    """Stand in for something that fails, to test that its caller copes."""
    raise ZeroDivisionError


def i16(centi: int) -> bytes:
    return centi.to_bytes(2, "big")


def body(kind: int, sub: int, t: int, payload: bytes = b"") -> bytes:
    return bytes([0x00, kind, sub]) + t.to_bytes(4, "big") + b"\x00" + payload


def single(kind: int, sub: int, t: int, payload: bytes = b"") -> bytes:
    """One complete record in a single notification (type 0x01)."""
    b = body(kind, sub, t, payload)
    return bytes([0x01, 0x00, len(b)]) + b


def split(kind: int, sub: int, t: int, payload: bytes = b"") -> tuple[bytes, bytes]:
    """The same record split over a start (0x02) and an end (0x04) notification."""
    b = body(kind, sub, t, payload)
    half = len(b) // 2
    return bytes([0x02, 0x00, half]) + b[:half], bytes([0x04, 0x00, len(b) - half]) + b[half:]


def state(sub: int, t: int) -> bytes:
    return single(0x05, sub, t)


def sample(level: int, temp_c: float, t: int) -> bytes:
    return single(0x10, 0, t, bytes([level]) + i16(round(temp_c * 100)))


def target(temp_c: float, t: int, kind: int = 0x07) -> bytes:
    return single(kind, 0, t, i16(round(temp_c * 100)))


END_OF_BATCH = bytes([0x05])


def feed_all(tracker: DrinkTracker, packets: Any, start: Any = BASE, gap: Any = 60.0) -> Any:
    """Feed notifications one `gap` apart (so none count as a backlog burst); returns the last arrival time."""
    at = start
    for raw in packets:
        tracker.feed_packet(raw, at)
        at += gap
    return at - gap


def feed_live(tracker: DrinkTracker, pour_ts: Any, events: Any) -> Any:
    """Feed (packet, t) pairs as the mug sends them live: each arrives LIVE_LATENCY_S after the event it describes."""
    for raw, t in events:
        tracker.feed_packet(raw, pour_ts + t + LIVE_LATENCY_S)


def a_cup(tracker: DrinkTracker, pour_ts: Any = BASE, end_level: Any = 5) -> Any:
    """A pour, ten-minute samples and reaching target. Returns the time the last record arrived."""
    feed_live(
        tracker,
        pour_ts,
        [
            (state(2, 5), 5),
            (target(60.0, 8), 8),
            (sample(25, 55.0, 600), 600),
            (sample(end_level, 45.0, 1200), 1200),
            (state(6, 1250), 1250),
        ],
    )
    return pour_ts + 1250 + LIVE_LATENCY_S


def noon(days_ago: Any = 0) -> Any:
    return (datetime.now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)).timestamp()


def pour_cup(tracker: DrinkTracker, at: Any, end_level: Any = 3, start_level: Any = 25) -> Any:
    tracker.mark_pour(at)
    feed_live(
        tracker,
        at,
        [
            (state(2, 5), 5),
            (state(6, 500), 500),
            (sample(start_level, 55.0, 600), 600),
            (sample(end_level, 45.0, 1200), 1200),
        ],
    )
    tracker.mark_empty(at + 2000)
