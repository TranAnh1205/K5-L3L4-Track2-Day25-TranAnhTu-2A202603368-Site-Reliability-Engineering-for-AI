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
    "fallback_model": "fallback-small",  # e.g. "fallback-small"; None = no fallback
    "max_attempts": 3,               # total tries per model (1 = no retry)
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 12,              # gateway concurrency cap (C)
    "tenant_rate_per_s": 11.0,        # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 12,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 1.0,         # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. Use full jitter for transient server errors. When a caller
    retries a rate limit, never retry before the provider's retry-after.
    """
    base_s = 0.05          # first retry waits up to 50 ms
    max_delay_s = 0.5      # never wait longer than this for one retry
    cap = base_s * (2 ** (attempt - 1))      # exponential ceiling
    delay = rng.uniform(0.0, cap)            # full jitter
    if retry_after_s is not None:
        return max(0.0, retry_after_s)
    return min(delay, max_delay_s)


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying?

    Retry transient server errors. A 429 asks us to reduce traffic and its
    retry-after is at least a second in this provider, beyond the TTFT SLO.
    Other 4xx require a change to the request or credentials.
    """
    return status in (500, 502, 503, 504)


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
        self.lock = threading.Lock()
        self.failures = 0          # consecutive failures while closed
        self.opened_at = 0.0       # when the breaker last opened
        self.probe_inflight = False  # a half-open probe is already running

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at >= self.reset_s:
                    self.state = "half-open"
                    self.probe_inflight = True   # this caller is the probe
                    return True
                return False
            # half-open: only one probe at a time
            if not self.probe_inflight:
                self.probe_inflight = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if self.state == "half-open":
                self.probe_inflight = False
                if success:
                    self.state = "closed"
                    self.failures = 0
                else:
                    self.state = "open"
                    self.opened_at = now()
                return
            if success:
                self.failures = 0
            else:
                self.failures += 1
                if self.state == "closed" and self.failures >= self.failure_threshold:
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
        self.lock = threading.Lock()
        self.tokens = float(burst)   # bucket starts full
        self.last = now()            # last refill time

    def allow(self) -> bool:
        with self.lock:
            t = now()
            elapsed = t - self.last
            self.last = t
            # refill at rate_per_s, never above burst
            self.tokens = min(float(self.burst), self.tokens + elapsed * self.rate_per_s)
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
    Shed when the gateway already holds more work than the provider can run
    (inflight >= max_inflight): extra requests would only queue behind busy
    decode slots and miss the SLO anyway. Also shed when recent p95 TTFT is
    already over the SLO, but only if some work is in flight, so the window
    can drain and recover instead of shedding forever on stale data."""
    if inflight >= CONFIG["max_inflight"]:
        return True
    if (recent_p95_ttft_ms is not None and recent_p95_ttft_ms > 800.0
            and inflight >= CONFIG["max_inflight"] // 2):
        return True
    return False


def now() -> float:
    return time.monotonic()
