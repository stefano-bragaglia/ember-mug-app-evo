"""Temperature and battery history."""

from __future__ import annotations

import json
import time
from collections import deque
from typing import TYPE_CHECKING
from typing import Any

from .config import HISTORY_PATH
from .config import SUPPORT_DIR

if TYPE_CHECKING:
    from collections.abc import Iterator


class TemperatureHistory:
    """Rolling in-memory samples plus an append-only JSONL log on disk."""

    def __init__(self, hours: float) -> None:
        self.window = hours * 3600
        self.samples: deque[tuple[float, float, float | None, str]] = deque()  # (ts, current_c, target_c, state)
        self.battery: deque[tuple[float, float, bool]] = deque()  # (ts, percent, on_base)
        self._last_logged: tuple[float, float | None, str, float | None, bool, int | None] | None = None
        self._load()

    def _load(self) -> None:
        cutoff = time.time() - self.window
        for row in self._saved_rows():
            if row.get("ts", 0) >= cutoff:
                self._remember(row)

    @staticmethod
    def _saved_rows() -> Iterator[dict[str, Any]]:
        """Yield the rows of the log on disk, skipping damaged lines; stop quietly if it can't be read."""
        try:
            with HISTORY_PATH.open() as f:
                for line in f:
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            return

    def _remember(self, row: dict[str, Any]) -> None:
        """Put one saved row into the in-memory samples."""
        self.samples.append((row["ts"], row["current_c"], row.get("target_c"), row.get("state", "")))
        if row.get("battery") is not None:
            self.battery.append((row["ts"], row["battery"], bool(row.get("on_base"))))

    def add(
        self,
        current_c: float,
        target_c: float | None,
        state: str,
        *,
        battery: float | None = None,
        on_base: bool = False,
        level: int | None = None,
    ) -> None:
        """Record one sample, skipping it if nothing changed within the last minute."""
        now = time.time()
        key = (round(current_c, 1), round(target_c, 1) if target_c else None, state, battery, on_base, level)
        # Log at most once a minute unless something changed.
        if self._last_logged == key and self.samples and now - self.samples[-1][0] < 60:
            return
        self._last_logged = key
        self.samples.append((now, current_c, target_c, state))
        if battery is not None:
            self.battery.append((now, battery, on_base))
        self._trim(now - self.window)
        self._append_to_log(
            {
                "ts": now,
                "current_c": current_c,
                "target_c": target_c,
                "state": state,
                "battery": battery,
                "on_base": on_base,
                "level": level,
            }
        )

    def _trim(self, cutoff: float) -> None:
        """Drop the samples older than the window."""
        while self.samples and self.samples[0][0] < cutoff:
            self.samples.popleft()
        while self.battery and self.battery[0][0] < cutoff:
            self.battery.popleft()

    @staticmethod
    def _append_to_log(record: dict[str, Any]) -> None:
        """Append one sample to the log on disk; the in-memory history still works if the disk doesn't."""
        try:
            SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
            with HISTORY_PATH.open("a") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            pass

    def battery_trend(self) -> dict[str, Any] | None:
        """Charge/drain rate (%/hour) over the current uninterrupted on-base or off-base stretch."""
        if len(self.battery) < 2:
            return None
        now = time.time()
        _latest_ts, latest_pct, on_base = self.battery[-1]
        # Walk back from the newest sample until the on-base state flips.
        contiguous: list[tuple[float, float]] = []
        for ts, pct, base in reversed(self.battery):
            if base != on_base:
                break
            contiguous.append((ts, pct))
        if len(contiguous) < 2:
            return {"on_base": on_base, "minutes": 0.0, "rate_per_hour": None, "delta": 0.0}
        first_ts, first_pct = contiguous[-1]
        minutes = (now - first_ts) / 60
        delta = latest_pct - first_pct
        rate = delta / (minutes / 60) if minutes >= 5 else None
        return {"on_base": on_base, "minutes": minutes, "rate_per_hour": rate, "delta": delta}

    def eta_seconds(self, current_c: float, target_c: float) -> float | None:
        """Estimate seconds until target using the heating rate over the last few minutes."""
        now = time.time()
        recent = [(ts, temp) for ts, temp, _, _ in self.samples if now - ts <= 240]
        if len(recent) < 3 or recent[-1][0] - recent[0][0] < 30:
            return None
        n = len(recent)
        mean_t = sum(ts for ts, _ in recent) / n
        mean_v = sum(v for _, v in recent) / n
        var = sum((ts - mean_t) ** 2 for ts, _ in recent)
        if var == 0:
            return None
        slope = sum((ts - mean_t) * (v - mean_v) for ts, v in recent) / var  # °C per second
        remaining = target_c - current_c
        if remaining <= 0 or slope <= 0.002:
            return None
        return remaining / slope
