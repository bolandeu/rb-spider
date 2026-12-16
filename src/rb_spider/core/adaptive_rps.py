"""AIMD (Additive Increase / Multiplicative Decrease) adaptive RPS controller and live crawl telemetry."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_ADAPTIVE_MAX_RPS",
    "HARD_BACKOFF_STATUSES",
    "AdaptiveRpsController",
    "parse_retry_after",
    "read_telemetry",
    "telemetry_path",
    "write_telemetry",
]

DEFAULT_ADAPTIVE_MAX_RPS = 20.0
HARD_BACKOFF_STATUSES = frozenset({429, 502, 503, 504})


def parse_retry_after(header_value: str | None, *, default_s: float = 5.0, max_s: float = 120.0) -> float:
    """Parse HTTP Retry-After header (seconds) with safe bounds; falls back to `default_s`."""
    if not header_value:
        return default_s
    raw = header_value.strip()
    try:
        secs = float(raw)
        if math.isfinite(secs) and secs > 0:
            return min(max(1.0, secs), max_s)
    except ValueError:
        pass
    return default_s


def _percentile(values: list[int], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * pct) - 1))
    return float(ordered[idx])


class AdaptiveRpsController:
    """AIMD request rate controller that probes fast sites and backs off on TTFB spikes, timeouts, or 429/5xx.

    Rules per sliding window (`window_size` completed requests or `window_seconds` elapsed):
    - Additive increase (+20% or +1.0 RPS, whichever is larger, capped at `ceiling`):
      when 0 hard errors, 0 timeouts, p90(ttfb) < `target_ttfb_ms`, and `current_rps < ceiling`.
    - Soft decrease (×0.75, floored at `floor`):
      when p90(ttfb) > 2.5 × `target_ttfb_ms` or timeouts >= 2 in the window.
    - Hard reset (×0.5 + pause Retry-After or 5–15 s):
      immediately on any 429 / 502 / 503 / 504.
    """

    def __init__(
        self,
        *,
        min_rps: float = 1.0,
        start_rps: float = 4.0,
        max_rps: float | None = None,
        target_ttfb_ms: int = 1500,
        crawl_delay: float | None = None,
        window_size: int = 20,
        window_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._window_size = max(1, window_size)
        self._window_seconds = max(0.1, window_seconds)
        self.target_ttfb_ms = max(100, int(target_ttfb_ms))

        base_max = float(max_rps) if max_rps is not None else DEFAULT_ADAPTIVE_MAX_RPS
        if crawl_delay is not None and crawl_delay > 0:
            self.ceiling = min(base_max, 1.0 / float(crawl_delay))
        else:
            self.ceiling = base_max
        self.floor = min(float(min_rps), self.ceiling)
        self.current_rps = min(max(float(start_rps), self.floor), self.ceiling)

        self.backoff_events = 0
        self._consecutive_hard = 0
        self._paused_until = 0.0
        self._next_slot = 0.0
        self._lock: asyncio.Lock | None = None

        self._window_started = self._clock()
        self._ttfb_samples: list[int] = []
        self._window_timeouts = 0
        self._window_errors = 0
        self._window_count = 0

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def acquire(self) -> None:
        """Wait for any active backoff pause and pace the next outgoing request at `current_rps`."""
        async with self._get_lock():
            now = self._clock()
            if self._paused_until > now:
                await asyncio.sleep(self._paused_until - now)
                now = self._clock()
            interval = 1.0 / max(self.current_rps, 0.01)
            if self._next_slot > now:
                await asyncio.sleep(self._next_slot - now)
                now = self._clock()
            self._next_slot = now + interval

    def record_response(
        self,
        status_code: int,
        ttfb_ms: int,
        retry_after: str | None = None,
    ) -> float | None:
        """Record a completed HTTP response. Returns backoff pause in seconds on hard backoff (429/502/503/504)."""
        now = self._clock()
        if status_code in HARD_BACKOFF_STATUSES:
            self._consecutive_hard += 1
            self.backoff_events += 1
            self.current_rps = max(self.floor, round(self.current_rps * 0.5, 3))
            default_pause = min(15.0, 5.0 * min(3, self._consecutive_hard))
            pause_s = parse_retry_after(retry_after, default_s=default_pause)
            self._paused_until = max(self._paused_until, now + pause_s)
            self._reset_window(now)
            return pause_s

        self._consecutive_hard = 0
        self._window_count += 1
        if 200 <= status_code < 400:
            self._ttfb_samples.append(max(0, int(ttfb_ms)))
        elif status_code >= 500:
            self._window_errors += 1

        self._maybe_evaluate_window(now)
        return None

    def record_timeout(self) -> None:
        """Record a request timeout / no-response failure in the current window."""
        now = self._clock()
        self._window_count += 1
        self._window_timeouts += 1
        self._maybe_evaluate_window(now)

    def _maybe_evaluate_window(self, now: float) -> None:
        if self._window_count < self._window_size and (now - self._window_started) < self._window_seconds:
            return
        if self._window_count == 0:
            return

        p90 = _percentile(self._ttfb_samples, 0.90)
        soft_trigger = self._window_timeouts >= 2 or (p90 is not None and p90 > 2.5 * self.target_ttfb_ms)
        if soft_trigger:
            self.current_rps = max(self.floor, round(self.current_rps * 0.75, 3))
            self.backoff_events += 1
        elif (
            self._window_errors == 0
            and self._window_timeouts == 0
            and self.current_rps < self.ceiling
            and (p90 is None or p90 < self.target_ttfb_ms)
        ):
            step = max(1.0, self.current_rps * 0.20)
            self.current_rps = min(self.ceiling, round(self.current_rps + step, 3))

        self._reset_window(now)

    def _reset_window(self, now: float) -> None:
        self._window_started = now
        self._ttfb_samples.clear()
        self._window_timeouts = 0
        self._window_errors = 0
        self._window_count = 0

    def snapshot(self) -> dict[str, Any]:
        """Current telemetry payload for `spider status --json`."""
        return {
            "current_rps": round(self.current_rps, 2),
            "backoff_events": self.backoff_events,
            "min_rps": round(self.floor, 2),
            "max_rps": round(self.ceiling, 2),
        }


def telemetry_path(db_path: Path, crawl_id: int) -> Path:
    return db_path.parent / "telemetry" / f"crawl-{crawl_id}.json"


def write_telemetry(db_path: Path, crawl_id: int, payload: dict[str, Any]) -> None:
    """Atomically write live crawl RPS telemetry next to the spider DB (never raises)."""
    try:
        path = telemetry_path(db_path, crawl_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**payload, "updated_at": time.time()}), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def read_telemetry(db_path: Path, crawl_id: int) -> dict[str, Any] | None:
    """Read live or final crawl RPS telemetry if available, else None."""
    try:
        path = telemetry_path(db_path, crawl_id)
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
