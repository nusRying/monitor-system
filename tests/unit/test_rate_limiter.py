"""Tests for the rate limiter."""

from __future__ import annotations

import time

import pytest

from monitor.core.rate_limiter import RateLimiter
from monitor.providers.base import RateLimitedError


def test_min_interval_spacing():
    rl = RateLimiter(min_interval_seconds=0.05)
    t0 = time.monotonic()
    rl.gate("yahoo")
    rl.gate("yahoo")
    elapsed = time.monotonic() - t0
    # Allow a small tolerance for clock resolution.
    assert elapsed >= 0.045


def test_rate_limit_short_circuits():
    rl = RateLimiter(min_interval_seconds=0.0)
    rl.report_rate_limited("yahoo", retry_after=0.05)
    t0 = time.monotonic()
    with pytest.raises(RateLimitedError):
        rl.gate("yahoo")
    assert time.monotonic() - t0 < 0.03  # did not sleep the whole back-off


def test_long_backoff_returns_error_immediately():
    rl = RateLimiter(min_interval_seconds=0.0)
    rl.report_rate_limited("coingecko", retry_after=120)
    t0 = time.monotonic()
    with pytest.raises(RateLimitedError) as exc:
        rl.gate("coingecko")
    assert time.monotonic() - t0 < 0.5
    assert exc.value.retry_after >= 30  # surface as error, not sleep


def test_exponential_backoff_on_failures():
    rl = RateLimiter(min_interval_seconds=0.0)
    rl.report_failure("yahoo")
    rl.report_failure("yahoo")
    rl.report_failure("yahoo")
    snap = rl.snapshot()
    assert snap["yahoo"]["consecutive_failures"] == 3
    assert snap["yahoo"]["cooldown_remaining"] > 0


def test_success_clears_backoff():
    rl = RateLimiter(min_interval_seconds=0.0)
    rl.report_rate_limited("yahoo", retry_after=10)
    rl.report_success("yahoo")
    snap = rl.snapshot()
    assert snap["yahoo"]["cooldown_remaining"] == 0
    assert snap["yahoo"]["consecutive_failures"] == 0
