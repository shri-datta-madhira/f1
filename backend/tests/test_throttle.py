"""Tests for client-side rate limiting (deterministic, no real sleeping)."""

from __future__ import annotations

from app.clients.throttle import DualRateLimiter, TokenBucket


class FakeClock:
    """Virtual clock: sleeping advances time instead of blocking."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _bucket(capacity: float, rate: float, clock: FakeClock) -> TokenBucket:
    return TokenBucket(capacity, rate, monotonic=clock.monotonic, sleep=clock.sleep)


def test_burst_then_throttle() -> None:
    clock = FakeClock()
    bucket = _bucket(4, 4.0, clock)  # 4 tokens, refill 4/s

    # Full bucket: first 4 acquisitions are free.
    assert [bucket.acquire() for _ in range(4)] == [0.0, 0.0, 0.0, 0.0]
    assert clock.now == 0.0

    # 5th must wait one refill interval (1 token / 4 per s = 0.25s).
    waited = bucket.acquire()
    assert abs(waited - 0.25) < 1e-9
    assert abs(clock.now - 0.25) < 1e-9


def test_sustained_rate_paces_after_capacity() -> None:
    clock = FakeClock()
    bucket = _bucket(3, 0.125, clock)  # 3 tokens, refill 1 per 8s

    for _ in range(3):
        assert bucket.acquire() == 0.0
    # Next acquire waits 8s for one token at 0.125/s.
    assert abs(bucket.acquire() - 8.0) < 1e-9


def test_refill_is_capped_at_capacity() -> None:
    clock = FakeClock()
    bucket = _bucket(4, 4.0, clock)
    bucket.acquire()  # tokens -> 3
    clock.now += 100  # plenty of time passes
    # Refill cannot exceed capacity, so only 4 free acquisitions, not 5.
    assert [bucket.acquire() for _ in range(4)] == [0.0, 0.0, 0.0, 0.0]
    assert bucket.acquire() > 0.0


def test_dual_limiter_respects_most_restrictive() -> None:
    clock = FakeClock()
    burst = _bucket(4, 4.0, clock)
    sustained = _bucket(2, 0.125, clock)  # drains after 2
    limiter = DualRateLimiter(burst, sustained)

    assert limiter.acquire() == 0.0
    assert limiter.acquire() == 0.0
    # Sustained bucket is now empty; third call waits ~8s on it.
    assert abs(limiter.acquire() - 8.0) < 1e-9