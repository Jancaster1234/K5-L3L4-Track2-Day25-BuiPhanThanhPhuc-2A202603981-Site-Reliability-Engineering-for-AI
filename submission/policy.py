"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",
    "max_attempts": 2,               # total tries per model
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 10,              # six decode slots plus a short queue allowance
    "tenant_rate_per_s": 10.0,       # noisy capped at 10; shop's 5 + noisy's 10 ~= capacity
    "tenant_burst": 20,              # two seconds of allowance for short spikes
    "breaker_failure_threshold": 3,
    "breaker_reset_s": 1.0,
}

BACKOFF_BASE_S = 0.05
BACKOFF_CAP_S = 0.15
TTFT_WAIT_BUDGET_S = 0.15  # per wait; reserve room for retries on both models


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. TODO: exponential backoff with full jitter, honour retry-after,
    and cap the delay so a retry never blows the TTFT SLO on its own.
    """
    ceiling = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** max(0, attempt - 1)))
    delay = rng.uniform(0.0, ceiling)
    if retry_after_s is not None:
        # Respect the provider's minimum where the remaining TTFT budget permits.
        delay = max(delay, min(max(0.0, retry_after_s), TTFT_WAIT_BUDGET_S))
    return min(delay, TTFT_WAIT_BUDGET_S)


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying? TODO: decide and justify."""
    return status in {429, 503, 504}


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """TODO: closed -> open after N consecutive failures -> half-open after
    `reset_s` (let one probe through) -> closed on success / open on failure.
    The starter never opens, so every request keeps hammering a dead model."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = None
        self.probe_in_flight = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at < self.reset_s:
                    return False
                self.state = "half_open"
                self.probe_in_flight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                self.opened_at = None
                self.probe_in_flight = False
            elif self.state == "half_open":
                self.state = "open"
                self.opened_at = now()
                self.probe_in_flight = False
            elif self.state == "closed":
                self.failures += 1
                if self.failures >= self.failure_threshold:
                    self.state = "open"
                    self.opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. The starter allows everything.
    TODO: refill `rate_per_s` tokens per second up to `burst`; take one per
    request; must be thread-safe (the gateway is multi-threaded)."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.tokens = float(burst)
        self.last = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            current = now()
            elapsed = current - self.last
            self.tokens = min(float(self.burst), self.tokens + elapsed * self.rate_per_s)
            self.last = current
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway; `recent_p95_ttft_ms` =
    p95 TTFT of the last ~50 completed requests (None until enough data).
    TODO: shed on CONFIG["max_inflight"] and/or on latency."""
    if inflight >= CONFIG["max_inflight"]:
        return True
    return recent_p95_ttft_ms is not None and recent_p95_ttft_ms >= 800.0


def now() -> float:
    return time.monotonic()
