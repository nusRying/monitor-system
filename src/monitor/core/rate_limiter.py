"""Per-provider rate limiters with exponential back-off.

Each provider gets a small ``RateLimiter`` that the engine consults before
issuing a request. On HTTP 429 the limiter is put into back-off until the
``retry_after`` hint (or an exponential schedule) expires; while backed
off, *every* call for that provider short-circuits to ``RateLimitedError``
without hitting the network. This keeps the engine polling every other
provider even when one is throttled.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from monitor.core.logging import get_logger

if TYPE_CHECKING:
    from monitor.providers.base import RateLimitedError

LOG = get_logger(__name__)


@dataclass
class _LimiterState:
    cooldown_until: float = 0.0
    consecutive_failures: int = 0
    last_failure_at: Optional[float] = None


class RateLimiter:
    """Token-bucket-ish limiter with exponential back-off on 429/5xx."""

    BACKOFF_BASE_SECONDS = 1.0
    BACKOFF_CAP_SECONDS = 300.0

    def __init__(self, *, min_interval_seconds: float = 0.05) -> None:
        self._lock = threading.Lock()
        self._states: Dict[str, _LimiterState] = {}
        self._last_call: Dict[str, float] = {}
        self.min_interval = float(min_interval_seconds)

    def gate(self, key: str) -> None:
        """Block until the provider is allowed to make a request.

        Behaviour:
          - If a back-off window is active for ``key``, raise
            :class:`RateLimitedError` immediately so the caller can skip
            this symbol and move on. The caller can re-enter ``gate()``
            later when the back-off has expired.
          - Otherwise, sleep just long enough to satisfy the minimum
            inter-call interval and return.
        """
        with self._lock:
            state = self._states.setdefault(key, _LimiterState())
            now = time.monotonic()
            if state.cooldown_until > now:
                wait = state.cooldown_until - now
                from monitor.providers.base import RateLimitedError

                raise RateLimitedError(
                    f"rate-limited provider='{key}' (retry in {wait:.1f}s)",
                    retry_after=wait,
                )
            last = self._last_call.get(key, 0.0)
            spacing = last + self.min_interval - now
            if spacing > 0:
                wait = spacing
            else:
                self._last_call[key] = now
                return

        # We hold no lock while sleeping so other threads can move on.
        time.sleep(wait)
        with self._lock:
            self._last_call[key] = time.monotonic()

    def report_success(self, key: str) -> None:
        with self._lock:
            state = self._states.setdefault(key, _LimiterState())
            state.cooldown_until = 0.0
            state.consecutive_failures = 0

    def report_rate_limited(self, key: str, retry_after: float | None = None) -> None:
        with self._lock:
            state = self._states.setdefault(key, _LimiterState())
            state.consecutive_failures += 1
            state.last_failure_at = time.monotonic()
            if retry_after is not None and retry_after > 0:
                wait = min(self.BACKOFF_CAP_SECONDS, float(retry_after))
            else:
                wait = min(
                    self.BACKOFF_CAP_SECONDS,
                    self.BACKOFF_BASE_SECONDS * (2 ** max(0, state.consecutive_failures - 1)),
                )
            state.cooldown_until = time.monotonic() + wait
            LOG.warning(
                "rate_limited provider=%s failures=%s cooldown=%.1fs",
                key,
                state.consecutive_failures,
                wait,
            )

    def report_failure(self, key: str) -> None:
        """Generic failure (5xx, schema error, transport error)."""
        with self._lock:
            state = self._states.setdefault(key, _LimiterState())
            state.consecutive_failures += 1
            state.last_failure_at = time.monotonic()
            # A modest back-off keeps us from hammering a broken endpoint.
            wait = min(60.0, self.BACKOFF_BASE_SECONDS * (2 ** max(0, state.consecutive_failures - 1)))
            state.cooldown_until = time.monotonic() + wait

    def snapshot(self) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        now = time.monotonic()
        with self._lock:
            for key, state in self._states.items():
                out[key] = {
                    "cooldown_remaining": max(0.0, state.cooldown_until - now),
                    "consecutive_failures": state.consecutive_failures,
                    "last_failure_at": (
                        datetime.fromtimestamp(state.last_failure_at, tz=timezone.utc).isoformat()
                        if state.last_failure_at is not None
                        else None
                    ),
                }
        return out
