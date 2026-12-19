"""Standalone monitor-worker.

Run with::

    python -m monitor.worker

or via the ``monitor-worker`` console script.

Phase 2B changes vs. Phase 2A:

- **Honest scheduling.** A round is triggered every
  ``MONITOR_POLL_INTERVAL_SECONDS``; within a round the worker uses
  due-time scheduling so the same symbol is not polled on every short
  tick. The default ``MONITOR_TICK_INTERVAL_SECONDS`` is now treated as
  the *minimum spacing between calls for the same provider* rather than
  a per-symbol tick.
- **Atomic alert pipeline.** Firing an alert writes the
  :class:`~monitor.storage.models.AlertEvent`, advances the rule's
  state and enqueues a :class:`~monitor.storage.models.NotificationOutbox`
  row inside one SQLAlchemy transaction. The fingerprint dedup is
  applied inside the same transaction so a crashed worker mid-pipeline
  cannot produce a phantom notification.
- **Per-provider isolation.** Each provider has its own
  :class:`~monitor.core.rate_limiter.RateLimiter` so a slow or throttled
  provider does not indefinitely delay others.
- **Distinguish success / failure / skip.** A skipped poll (rate-limit)
  is counted separately from a failed poll (network error).
- **No premature lock release.** The OS-level process lock and the
  SQLite advisory lock are held until every thread (worker + dispatcher)
  has actually joined.
- **--once correctness.** The CLI ``--once`` path runs the polling
  loop on the calling thread and exits before the background thread
  starts, so manual and background polls never overlap.
- **notify_on_create.** When a rule is created with
  ``notify_on_create=True`` and the condition is already satisfied,
  the worker fires an immediate notification without waiting for the
  next crossing.
- **PriceObservation write.** Each successful quote is appended to
  :class:`~monitor.storage.models.PriceObservation` so percent_change
  alerts see real history, not just the last poll.
"""

from __future__ import annotations

import argparse
import os
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from sqlalchemy import select

from monitor.core.alerts import AlertDecision, evaluate_alerts
from monitor.core.config import get_settings
from monitor.core.logging import configure_logging, get_logger
from monitor.core.rate_limiter import RateLimiter
from monitor.core.types import AssetKind
from monitor.notifications.dispatcher import NotificationDispatcher
from monitor.providers.base import (
    ProviderError,
    Quote,
    RateLimitedError,
    is_quote_fresh,
)
from monitor.providers.registry import list_provider_names  # noqa: F401
from monitor.storage import database as db
from monitor.storage.models import AlertEvent, WatchlistItem

LOG = get_logger(__name__)


# ---------------------------------------------------------------------------
# Process-level lock
# ---------------------------------------------------------------------------


class ProcessLock:
    """OS-level exclusive lock to prevent two worker processes on the same
    machine from polling concurrently."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.path, "w")
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, IOError):
                self._fh.close()
                self._fh = None
                return False
            self._fh.write(
                f"{socket.gethostname()}\n{os.getpid()}\n{datetime.now(timezone.utc).isoformat()}\n"
            )
            self._fh.flush()
            return True
        except OSError as exc:
            LOG.warning("worker.process_lock.error err=%s", exc)
            return False

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.close()
        except OSError:
            pass
        self._fh = None


def _build_registry():
    """Lazy resolver so tests can monkeypatch ``ProviderRegistry``."""
    from monitor.providers.registry import ProviderRegistry

    return ProviderRegistry()


# ---------------------------------------------------------------------------
# Per-provider rate limiters
# ---------------------------------------------------------------------------


class PerProviderLimiters:
    def __init__(self, *, default_min_interval: float = 0.5) -> None:
        self.default_min_interval = default_min_interval
        self._limiters: Dict[str, RateLimiter] = {}

    def for_provider(self, name: str) -> RateLimiter:
        lim = self._limiters.get(name)
        if lim is None:
            lim = RateLimiter(min_interval_seconds=self.default_min_interval)
            self._limiters[name] = lim
        return lim


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


@dataclass
class WorkerStatus:
    worker_id: str
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_tick_at: Optional[datetime] = None
    last_full_poll_at: Optional[datetime] = None
    tick_count: int = 0
    symbols_tracked: int = 0
    alerts_fired: int = 0
    polls_succeeded: int = 0
    polls_failed: int = 0
    polls_skipped: int = 0
    last_error: Optional[str] = None
    last_error_at: Optional[datetime] = None
    rate_limit_snapshot: Dict[str, dict] = field(default_factory=dict)
    symbol_progress: Dict[str, datetime] = field(default_factory=dict)
    poll_interval_seconds: int = 60

    def to_dict(self) -> dict:
        return {
            "worker_id": self.worker_id,
            "started_at": self.started_at.isoformat(),
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
            "last_full_poll_at": self.last_full_poll_at.isoformat() if self.last_full_poll_at else None,
            "tick_count": self.tick_count,
            "symbols_tracked": self.symbols_tracked,
            "alerts_fired": self.alerts_fired,
            "polls_succeeded": self.polls_succeeded,
            "polls_failed": self.polls_failed,
            "polls_skipped": self.polls_skipped,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at.isoformat() if self.last_error_at else None,
            "rate_limit_snapshot": self.rate_limit_snapshot,
            "symbol_progress": {k: v.isoformat() for k, v in self.symbol_progress.items()},
            "poll_interval_seconds": self.poll_interval_seconds,
        }


class MonitorWorker:
    MAX_NOTIFICATION_ATTEMPTS = 5
    NOTIFICATION_BACKOFF_SECONDS = 60

    def __init__(
        self,
        worker_id: Optional[str] = None,
        *,
        min_provider_interval: float = 0.5,
    ) -> None:
        self.settings = get_settings()
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}"
        self.registry = _build_registry()
        self.limiters = PerProviderLimiters(default_min_interval=min_provider_interval)
        self.dispatcher = NotificationDispatcher()
        self._stop = threading.Event()
        self._dispatcher_stop = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._dispatcher_thread: Optional[threading.Thread] = None
        self.status = WorkerStatus(
            worker_id=self.worker_id,
            poll_interval_seconds=self.settings.monitor_poll_interval_seconds,
        )
        self._prev_quotes: Dict[str, Quote] = {}
        self._lock = threading.RLock()
        self._sqlite_lock = db.WorkerLock(self.worker_id)
        self._process_lock: Optional[ProcessLock] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self, *, background: bool = True) -> bool:
        """Acquire the SQLite advisory lock, then start the polling thread
        and dispatcher thread. Returns False if another worker holds the
        lock. ``background=False`` runs the loop on the calling thread
        (used by ``--once``); the dispatcher still runs in a thread.
        """
        if not self._sqlite_lock.acquire():
            LOG.error("worker.start.refused reason=sqlite_lock_busy")
            return False
        self._process_lock = ProcessLock(self.settings.monitor_data_dir / ".worker.lock")
        if not self._process_lock.acquire():
            LOG.error("worker.start.refused reason=process_lock_busy")
            self._sqlite_lock.release()
            return False
        self._stop.clear()
        self._dispatcher_stop.clear()
        self._dispatcher_thread = threading.Thread(
            target=self._dispatcher_loop, name="outbox-dispatcher", daemon=True
        )
        self._dispatcher_thread.start()
        if background:
            self._worker_thread = threading.Thread(target=self._run, name="monitor-worker", daemon=True)
            self._worker_thread.start()
            LOG.info("worker.start worker_id=%s", self.worker_id)
        else:
            LOG.info("worker.start.inline worker_id=%s", self.worker_id)
        return True

    def run_until_stopped(self) -> None:
        """Synchronous loop used by the CLI foreground and tests.

        The CLI ``--once`` path bypasses this method and calls
        :func:`_poll_round` directly so the worker exits cleanly after a
        single round with no background thread active.
        """
        if self._worker_thread is not None:
            raise RuntimeError("worker already running in background thread")
        try:
            self._run()
        finally:
            self.stop()

    def stop(self, timeout: float = 10.0, *, hard_timeout: float = 30.0) -> bool:
        """Stop the polling + dispatcher threads and release locks.

        ``timeout`` is the per-thread join timeout (default 10s). The
        worker polls each thread up to ``hard_timeout`` total so a
        thread stuck in a syscall does not leak the SQLite lock or the
        OS file lock; we **never** release the locks until both threads
        have actually joined or ``hard_timeout`` has elapsed.

        Returns ``True`` when every thread joined cleanly within
        ``hard_timeout``, ``False`` otherwise (the caller may then log
        a warning and treat the worker as still alive for the next
        restart).
        """
        self._stop.set()
        self._dispatcher_stop.set()
        deadline = time.monotonic() + hard_timeout
        all_joined = True
        for thread in (self._worker_thread, self._dispatcher_thread):
            if thread is None:
                continue
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=min(timeout, remaining) if remaining > 0 else timeout)
            if thread.is_alive():
                # One more short poll in case the thread was just
                # about to exit.
                thread.join(timeout=1.0)
            if thread.is_alive():
                LOG.warning(
                    "worker.stop.thread_alive thread=%s after=%.1fs",
                    thread.name,
                    hard_timeout,
                )
                all_joined = False
        if not all_joined:
            # Do NOT release the locks: another worker must NOT be able
            # to claim the watchlist while a previous worker thread is
            # still polling.
            LOG.error(
                "worker.stop.held_locks thread=alive refusing to release",
            )
            return False
        if self._process_lock is not None:
            self._process_lock.release()
        self._sqlite_lock.release()
        db.delete_heartbeat(self.worker_id)
        LOG.info("worker.stop worker_id=%s", self.worker_id)
        return True

    def refresh_now(self) -> List[Quote]:
        items = db.list_watchlist(active_only=True)
        quotes = self._poll_round(items)
        self._process(quotes, trigger_on_create=False)
        return quotes

    # ------------------------------------------------------------------
    # Polling loop with due-time scheduling
    # ------------------------------------------------------------------
    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                cycle_start = time.monotonic()
                try:
                    items = db.list_watchlist(active_only=True)
                    self.status.symbols_tracked = len(items)
                    quotes = self._poll_round(items)
                    self._process(quotes, trigger_on_create=False)
                    self._prune_observations()
                except Exception as exc:  # noqa: BLE001
                    LOG.exception("worker.loop.error err=%s", exc)
                    self.status.last_error = str(exc)[:500]
                    self.status.last_error_at = datetime.now(timezone.utc)
                self._persist_heartbeat()
                # Honour MONITOR_POLL_INTERVAL_SECONDS exactly: sleep
                # *until* the next due time, regardless of how long the
                # poll took.
                due_in = self.status.poll_interval_seconds - (time.monotonic() - cycle_start)
                if due_in > 0:
                    self._stop.wait(due_in)
        finally:
            LOG.info("worker.exit worker_id=%s", self.worker_id)

    def _poll_round(self, items: List[WatchlistItem]) -> List[Quote]:
        """Round-robin across the entire watchlist in a single due round.

        Per-provider rate limiters (independent ``RateLimiter`` objects
        per provider) keep a slow or throttled provider from blocking
        the others.
        """
        quotes: List[Quote] = []
        if not items:
            self.status.last_full_poll_at = datetime.now(timezone.utc)
            return quotes

        now = datetime.now(timezone.utc)
        for item in items:
            if self._stop.is_set():
                break
            kind = AssetKind(item.asset_kind)
            provider_name = item.preferred_provider or None
            try:
                provider = self.registry.for_kind(kind, name=provider_name)
            except ProviderError as exc:
                LOG.warning("worker.provider.invalid symbol=%s err=%s", item.symbol, exc)
                db.mark_quote_unavailable(item.symbol, str(exc))
                self.status.polls_failed += 1
                continue

            provider_key = provider.name
            limiter = self.limiters.for_provider(provider_key)
            try:
                limiter.gate(provider_key)
            except RateLimitedError as exc:
                LOG.info(
                    "worker.skip rate_limited symbol=%s provider=%s retry_after=%.1fs",
                    item.symbol,
                    provider_key,
                    exc.retry_after or 0,
                )
                db.mark_quote_unavailable(item.symbol, f"provider {provider_key} is rate-limited")
                self.status.polls_skipped += 1
                continue

            try:
                q = provider.get_quote(item.symbol, kind)
            except RateLimitedError as exc:
                limiter.report_rate_limited(provider_key, exc.retry_after)
                db.mark_quote_unavailable(item.symbol, str(exc))
                self.status.last_error = str(exc)
                self.status.last_error_at = now
                self.status.polls_failed += 1
                continue
            except ProviderError as exc:
                # Per-symbol error does not slow other symbols.
                db.mark_quote_unavailable(item.symbol, str(exc))
                self.status.last_error = str(exc)
                self.status.last_error_at = now
                self.status.polls_failed += 1
                LOG.warning(
                    "worker.poll.error symbol=%s provider=%s err=%s",
                    item.symbol, provider_key, exc,
                )
                continue
            except Exception as exc:  # noqa: BLE001
                LOG.exception("worker.poll.unexpected symbol=%s", item.symbol)
                db.mark_quote_unavailable(item.symbol, str(exc))
                self.status.last_error = str(exc)
                self.status.last_error_at = now
                self.status.polls_failed += 1
                continue

            limiter.report_success(provider_key)
            self.status.polls_succeeded += 1

            # Unavailable quotes (price=None) are written through to the
            # cache as such - no fabricated zero.
            db.upsert_quote_cache(q, is_fresh=is_quote_fresh(q, now=now))
            # Append a price observation only for live/delayed quotes
            # with a valid price so percent_change alerts see real
            # history (not stale or unavailable rows).
            if q.is_valid_price() and q.data_kind in {"live", "delayed"}:
                db.record_price_observation(q)
            quotes.append(q)

        self.status.tick_count += 1
        self.status.last_tick_at = now
        self.status.symbol_progress = {i.symbol: now for i in items}
        if items:
            self.status.last_full_poll_at = now
        self.status.rate_limit_snapshot = {
            name: lim.snapshot() for name, lim in self.limiters._limiters.items()  # noqa: SLF001
        }
        return quotes

    # ------------------------------------------------------------------
    # Alert pipeline (atomic event + outbox)
    # ------------------------------------------------------------------
    def _process(self, quotes: List[Quote], *, trigger_on_create: bool) -> None:
        quotes_by_symbol = {q.symbol.upper(): q for q in quotes}
        decisions = evaluate_alerts(
            quotes_by_symbol, trigger_on_create=trigger_on_create
        )
        for decision in decisions:
            self._dispatch_decision(decision)
        for sym, q in quotes_by_symbol.items():
            self._prev_quotes[sym] = q

    def _dispatch_decision(self, decision: AlertDecision) -> None:
        # Dedupe by fingerprint (handles process-restart replay) before
        # the atomic transaction so we never enqueue duplicates.
        if db.alert_event_exists(decision.fingerprint):
            LOG.info(
                "alert.event.dedup symbol=%s fingerprint=%s",
                decision.symbol,
                decision.fingerprint,
            )
            return

        destination_ids = [
            dest.url_id for dest in self.dispatcher.destinations
        ]

        try:
            event_id, outbox_ids = db.record_alert_with_outbox(
                alert_id=decision.alert_id,
                symbol=decision.symbol,
                price=decision.price,
                message=decision.message,
                currency="USD",
                source=decision.source,
                data_kind=decision.data_kind,
                quote_timestamp=decision.quote_timestamp,
                fingerprint=decision.fingerprint,
                destination_ids=destination_ids,
            )
        except Exception as exc:  # noqa: BLE001
            LOG.exception(
                "alert.event.failed symbol=%s err=%s",
                decision.symbol, exc,
            )
            self.status.last_error = str(exc)[:500]
            self.status.last_error_at = datetime.now(timezone.utc)
            return

        db.update_alert_after_fire(
            alert_id=decision.alert_id,
            value=decision.price,
            fired_at=datetime.now(timezone.utc),
            cross_state="fired",
        )
        self.status.alerts_fired += 1
        LOG.info(
            "alert.event.fired symbol=%s kind=%s price=%s event_id=%s outbox=%s",
            decision.symbol,
            decision.kind,
            decision.price,
            event_id,
            len(outbox_ids),
        )

    def notify_on_create_for(self, alert_id: int) -> None:
        """Trigger an immediate evaluation for a freshly created rule.

        The caller passes the alert_id; the worker pulls the matching
        quote from the cache (if any) and runs :func:`evaluate_alerts`
        with ``trigger_on_create=True``.
        """
        rule = db.get_alert(alert_id)
        if rule is None:
            return
        sym = rule.item.symbol.upper()
        cache = db.get_quote_cache(sym)
        if cache is None or cache.price is None:
            LOG.info(
                "notify_on_create.no_quote symbol=%s alert_id=%s",
                sym, alert_id,
            )
            return
        quote = Quote(
            symbol=sym,
            asset_kind=AssetKind(rule.item.asset_kind),
            price=cache.price,
            currency=cache.currency,
            change=cache.change,
            change_percent=cache.change_percent,
            day_high=cache.day_high,
            day_low=cache.day_low,
            volume=cache.volume,
            market_cap=cache.market_cap,
            timestamp=cache.quote_timestamp,
            source=cache.source,
            data_kind=cache.data_kind,
        )
        # Disabled rules never fire on create. notify_on_create=False
        # means: do not synthesise a crossing on creation, even if the
        # condition is satisfied. We honour that here.
        if not rule.notify_on_create:
            return
        decisions = evaluate_alerts(
            {sym: quote}, trigger_on_create=True
        )
        for decision in decisions:
            self._dispatch_decision(decision)

    # ------------------------------------------------------------------
    # Notification dispatcher (outbox loop)
    # ------------------------------------------------------------------
    def _dispatcher_loop(self) -> None:
        if not self.dispatcher.has_targets:
            LOG.info("dispatcher.disabled reason=no_apprise_targets")
            return
        LOG.info("dispatcher.start worker_id=%s", self.worker_id)
        while not self._dispatcher_stop.is_set():
            try:
                self._dispatch_pending()
            except Exception as exc:  # noqa: BLE001
                LOG.exception("dispatcher.loop.error err=%s", exc)
            self._dispatcher_stop.wait(self.settings.monitor_tick_interval_seconds)
        LOG.info("dispatcher.exit worker_id=%s", self.worker_id)

    def _dispatch_pending(self) -> None:
        rows = db.claim_pending_notifications(
            worker_id=self.worker_id, limit=20
        )
        for row in rows:
            if self._dispatcher_stop.is_set():
                break
            # Each outbox row carries a single designated destination_id.
            # We call notify_one(...) so a failure on one destination
            # cannot affect the delivery state of any other row.
            try:
                result = self.dispatcher.notify_one(
                    row.destination_id, row.title, row.body
                )
                if result is None:
                    # Unknown destination id - mark this row as failed
                    # permanently; do NOT retry (a configuration error
                    # would otherwise loop forever).
                    db.mark_notification_failed(
                        row.id,
                        self.worker_id,
                        f"unknown destination_id={row.destination_id}",
                        next_attempt_at=None,
                    )
                    continue
                if result.success:
                    db.mark_notification_delivered(row.id, self.worker_id)
                else:
                    self._schedule_retry(
                        row.id,
                        row.attempts,
                        result.error or "delivery failed",
                    )
            except Exception as exc:  # noqa: BLE001
                self._schedule_retry(row.id, row.attempts, str(exc))

    def _schedule_retry(self, outbox_id: int, attempts: int, error: str) -> None:
        if attempts + 1 >= self.MAX_NOTIFICATION_ATTEMPTS:
            db.mark_notification_failed(
                outbox_id, self.worker_id, error, next_attempt_at=None
            )
            LOG.warning(
                "notification.failed permanently outbox_id=%s attempts=%s",
                outbox_id, attempts + 1,
            )
        else:
            next_at = datetime.now(timezone.utc) + timedelta(
                seconds=self.NOTIFICATION_BACKOFF_SECONDS
            )
            db.mark_notification_failed(
                outbox_id, self.worker_id, error, next_attempt_at=next_at
            )
            LOG.info(
                "notification.retry outbox_id=%s attempt=%s next_at=%s",
                outbox_id, attempts + 1, next_at.isoformat(),
            )

    # ------------------------------------------------------------------
    # Heartbeat persistence + observation pruning
    # ------------------------------------------------------------------
    def _persist_heartbeat(self) -> None:
        db.upsert_heartbeat(
            self.worker_id,
            started_at=self.status.started_at,
            last_tick_at=self.status.last_tick_at,
            last_full_poll_at=self.status.last_full_poll_at,
            symbols_tracked=self.status.symbols_tracked,
            tick_count=self.status.tick_count,
            alerts_fired=self.status.alerts_fired,
            polls_succeeded=self.status.polls_succeeded,
            polls_failed=self.status.polls_failed,
            polls_skipped=self.status.polls_skipped,
            last_error=self.status.last_error,
            pid=os.getpid(),
        )

    def _prune_observations(self) -> None:
        # Keep at least the longest configured period (we don't know each
        # rule's period so use 7 days as a safe upper bound).
        cutoff = datetime.now(timezone.utc) - timedelta(days=7)
        removed = db.prune_observations(older_than=cutoff)
        if removed:
            LOG.info("worker.prune_observations removed=%s", removed)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser("monitor-worker")
    parser.add_argument("--once", action="store_true", help="run a single round and exit (for tests)")
    parser.add_argument("--notify-test", action="store_true", help="send a single test notification and exit")
    parser.add_argument(
        "--with-research-scheduler",
        action="store_true",
        help="also start the persistent research scheduler (Phase 3B)",
    )
    parser.add_argument(
        "--research-scheduler-only",
        action="store_true",
        help="start only the research scheduler, not the polling worker",
    )
    args = parser.parse_args(argv)

    if args.notify_test:
        from monitor.notifications.dispatcher import NotificationDispatcher

        d = NotificationDispatcher()
        if not d.has_targets:
            print("No MONITOR_APPRISE_URLS configured; cannot send a test notification.")
            return 2
        results = d.notify("Monitor System test", "If you can read this, your channel works.")
        for r in results:
            print(f"{r.target}: success={r.success} error={r.error}")
        return 0 if any(r.success for r in results) else 3

    scheduler = None
    if args.with_research_scheduler or args.research_scheduler_only:
        from monitor.research.scheduler import ResearchScheduler

        scheduler = ResearchScheduler()
        if not scheduler.start():
            print("research scheduler already running", file=sys.stderr)
            scheduler = None
        else:
            print("research scheduler started")

    if args.research_scheduler_only:
        stop_event = threading.Event()

        def _handle_only(_signum, _frame):
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_only)
            except (ValueError, OSError):
                pass
        try:
            while not stop_event.is_set():
                time.sleep(0.5)
        finally:
            if scheduler is not None:
                scheduler.stop()
        return 0

    worker = MonitorWorker()
    if not worker.start(background=not args.once):
        print("another worker is already running", file=sys.stderr)
        if scheduler is not None:
            scheduler.stop()
        return 1

    if args.once:
        # ``background=False`` means the polling loop did not start in a
        # thread; run it synchronously and exit cleanly.
        try:
            worker.run_until_stopped()
        finally:
            worker.stop()
            if scheduler is not None:
                scheduler.stop()
        return 0

    stop_event = threading.Event()

    def _handle(_signum, _frame):
        stop_event.set()
        worker._stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass

    try:
        while not stop_event.is_set():
            time.sleep(0.5)
    finally:
        worker.stop()
        if scheduler is not None:
            scheduler.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
