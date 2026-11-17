"""Sliding-window rate limiter honoring observed broker limits (S1 gate 8).

Defaults are conservative until the probe verifies real limits; the config
tables (order_calls_per_30s, quote_calls_per_30s) are the tuning surface.
"""

from __future__ import annotations

import threading
import time
from collections import deque


class RateLimiter:
    def __init__(self, limits: dict[str, tuple[int, float]] | None = None):
        # kind -> (max_calls, window_seconds)
        self._limits = limits or {
            "order": (10, 30.0),
            "quote": (30, 30.0),
            "kline": (30, 30.0),
        }
        self._calls: dict[str, deque[float]] = {k: deque() for k in self._limits}
        self._lock = threading.Lock()

    def acquire(self, kind: str, timeout: float = 60.0) -> None:
        if kind not in self._limits:
            return
        max_calls, window = self._limits[kind]
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                now = time.monotonic()
                calls = self._calls[kind]
                while calls and now - calls[0] >= window:
                    calls.popleft()
                if len(calls) < max_calls:
                    calls.append(now)
                    return
                wait = window - (now - calls[0])
            if time.monotonic() + wait > deadline:
                raise TimeoutError(f"rate limit wait exceeded for {kind!r}")
            time.sleep(min(wait, 0.25))


def rate_limiter_from_config(config) -> RateLimiter:
    """Build the limiter from broker.rate_limits. Kline reads get their own
    budget so a universe-wide bar sweep cannot starve quote/order calls."""
    window = 30.0
    limits = {
        "order": (int(config.get("broker.rate_limits.order_calls_per_30s", 10)), window),
        "quote": (int(config.get("broker.rate_limits.quote_calls_per_30s", 30)), window),
        "kline": (int(config.get("broker.rate_limits.kline_calls_per_30s", 30)), window),
    }
    return RateLimiter(limits)