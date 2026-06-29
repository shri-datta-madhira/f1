"""Client-side rate limiting for the Jolpica API.

Jolpica enforces two unauthenticated limits (see the API reference):
1. BURST limit of 4 requests/second and 
2. SUSTAINED limit of 500 requests/hour. 
We pace ourselves under both with two token buckets so small jobs 
(reference catalogs, a single-season slice) run at full burst
speed while the long full-history backfill is held under the hourly
budget.

Important: these buckets are PROCESS-LOCAL. The server tracks its limit
across everything we send, including across our process restarts, so the
buckets alone cannot guarantee we never get a 429 (e.g. start backfill,
kill it, restart -> the new process's buckets are full again). The
client's 429 handling is the actual correctness backstop; these buckets
are the polite, fast first line that keeps us off the server's limit in
the common case.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable


class TokenBucket:
    """A single token bucket.

    Tokens refill continuously at ``refill_rate`` per second up to
    ``capacity``. ``acquire`` consumes one token, sleeping if none is
    available yet. The monotonic clock and sleep function are injectable
    so the algorithm can be tested deterministically without real time
    passing.
    """

    def __init__(
        self,
        capacity: float,
        refill_rate: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if capacity <= 0 or refill_rate <= 0:
            raise ValueError("capacity and refill_rate must be positive")
        self.capacity = float(capacity)
        self.refill_rate = float(refill_rate)
        self._tokens = float(capacity)
        self._monotonic = monotonic
        self._sleep = sleep
        self._last = monotonic()
        self._lock = threading.Lock()

    def _refill_locked(self) -> None:
        now = self._monotonic()
        elapsed = now - self._last
        if elapsed > 0:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_rate)
            self._last = now

    def acquire(self, tokens: float = 1.0) -> float:
        """Consume ``tokens``, sleeping if necessary. Returns seconds waited."""
        if tokens > self.capacity:
            raise ValueError("cannot acquire more tokens than capacity")
        with self._lock:
            self._refill_locked()
            if self._tokens >= tokens:
                self._tokens -= tokens
                return 0.0
            deficit = tokens - self._tokens
            wait = deficit / self.refill_rate
            self._sleep(wait)
            self._refill_locked()
            # We waited exactly long enough; consume and clamp float drift.
            self._tokens = max(0.0, self._tokens - tokens)
            return wait


class DualRateLimiter:
    """Enforces several buckets at once; a request needs all to permit.

    Acquiring sequentially is correct: a request cannot proceed until
    every bucket has granted a token, so the effective rate never exceeds
    the most restrictive bucket.
    """

    def __init__(self, *buckets: TokenBucket) -> None:
        if not buckets:
            raise ValueError("at least one bucket is required")
        self._buckets = buckets

    def acquire(self) -> float:
        total_wait = 0.0
        for bucket in self._buckets:
            total_wait += bucket.acquire(1.0)
        return total_wait