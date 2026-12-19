"""Standalone monitor-worker.

Run with::

    python -m monitor.worker

or via the ``monitor-worker`` console script. The worker owns the market
data pipeline: it polls the watchlist on a round-robin schedule, writes
fresh quotes to ``quote_cache`` and durable alert events to the
``notification_outbox`` table.

A separate dispatcher thread polls the outbox and asks Apprise to deliver
each pending notification. Two single-instance locks prevent duplicate
workers running at the same time.

This module is deliberately self-contained so it can run independently
from the FastAPI dashboard; the dashboard only reads from SQLite.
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
from monitor.providers.registry import list_provider_names  # noqa: F401  (re-export)
from monitor.storage import database as db
from monitor.storage.models import AlertEvent, WatchlistItem

LOG = get_logger(__name__)


def _build_registry():
    """Resolve a fresh ``ProviderRegistry``.

    Imported lazily so tests can monkeypatch
    :data:`monitor.providers.registry.ProviderRegistry` and have the
    substitution take effect.
    """
    from monitor.providers.registry import ProviderRegistry

    return ProviderRegistry()


# ---------------------------------------------------------------------------
# Process-level lock
# ---------------------------------------------------------------------------


class ProcessLock:
    """OS-level exclusive lock to prevent two worker processes on the same
    machine from polling concurrently.

    On POSIX we use ``fcntl.flock``; on Windows we use ``msvcrt.locking``.
    The lock is held for the lifetime of the file handle.
    """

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


# ---------------------------------------------------------------------------
# Polling scheduler (round-robin with per-provider rate limits)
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
    last_error: Optional[str] = None
    last_error_at: Optional[datetime] = None
    rate_limit_snapshot: Dict[str, dict] = field(default_factory=dict)
    symbol_progress: Dict[str, datetime] = field(default_factory=dict)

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
            "last_error": self.last_error,
            "last_error_at": self.last_error_at.isoformat() if self.last_error_at else None,
            "rate_limit_snapshot": self.rate_limit_snapshot,
            "symbol_progress": {k: v.isoformat() for k, v in self.symbol_progress.items()},
        }


class MonitorWorker:
    """Standalone monitor loop."""

    MAX_NOTIFICATION_ATTEMPTS = 5
    NOTIFICATION_BACKOFF_SECONDS = 60

    def __init__(self, worker_id: Optional[str] = None) -> None:
        self.settings = get_settings()
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}"
        self.registry = _build_registry()
        self.limiter = RateLimiter(min_interval_seconds=0.5)
        self.dispatcher = NotificationDispatcher()
        self._stop = threading.Event()
        self._dispatcher_stop = threading.Event()
        self.status = WorkerStatus(worker_id=self.worker_id)
        self._prev_prices: Dict[str, float] = {}
        self._lock = threading.RLock()
        self._sqlite_lock = db.WorkerLock(self.worker_id)
        self._process_lock: Optional[ProcessLock] = None
        self._dispatcher_thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> bool:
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
        thread = threading.Thread(target=self._run, name="monitor-worker", daemon=True)
        thread.start()
        LOG.info("worker.start worker_id=%s", self.worker_id)
        return True

    def stop(self, timeout: float = 5.0) -> bool:
        self._stop.set()
        self._dispatcher_stop.set()
        for t_name in ("monitor-worker", "outbox-dispatcher"):
            for t in threading.enumerate():
                if t.name == t_name:
                    t.join(timeout=timeout)
        if self._process_lock is not None:
            self._process_lock.release()
        self._sqlite_lock.release()
        db.delete_heartbeat(self.worker_id)
        LOG.info("worker.stop worker_id=%s", self.worker_id)
        return True

    # ------------------------------------------------------------------
    # Polling loop
    # ------------------------------------------------------------------
    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    items = db.list_watchlist(active_only=True)
                    self.status.symbols_tracked = len(items)
                    quotes = self._poll_round(items)
                    self._process(quotes)
                except Exception as exc:  # noqa: BLE001
                    LOG.exception("worker.loop.error err=%s", exc)
                    self.status.last_error = str(exc)[:500]
                    self.status.last_error_at = datetime.now(timezone.utc)
                self._persist_heartbeat()
                self._stop.wait(self.settings.monitor_tick_interval_seconds)
        finally:
            LOG.info("worker.exit worker_id=%s", self.worker_id)

    def _poll_round(self, items: List[WatchlistItem]) -> List[Quote]:
        """Round-robin across the entire watchlist in a single tick.

        Each item is visited once per round. The provider limiter decides
        whether we can actually fetch now; if a provider is in back-off we
        skip the symbol, mark the cache as ``unavailable`` and move on.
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
            provider = self.registry.for_kind(kind, name=provider_name)
            provider_key = provider.name

            try:
                self.limiter.gate(provider_key)
            except RateLimitedError as exc:
                LOG.info(
                    "worker.skip rate_limited symbol=%s provider=%s retry_after=%.1fs",
                    item.symbol,
                    provider_key,
                    exc.retry_after or 0,
                )
                db.mark_quote_unavailable(item.symbol, f"provider {provider_key} is rate-limited")
                self.status.polls_failed += 1
                continue

            try:
                q = provider.get_quote(item.symbol, kind)
            except RateLimitedError as exc:
                self.limiter.report_rate_limited(provider_key, exc.retry_after)
                db.mark_quote_unavailable(item.symbol, str(exc))
                self.status.last_error = str(exc)
                self.status.last_error_at = now
                self.status.polls_failed += 1
                continue
            except ProviderError as exc:
                # A provider error for one symbol should not slow down the
                # next symbol: don't put the entire provider into back-off
                # for what may be a per-symbol failure. We log it and move on.
                db.mark_quote_unavailable(item.symbol, str(exc))
                self.status.last_error = str(exc)
                self.status.last_error_at = now
                self.status.polls_failed += 1
                LOG.warning("worker.poll.error symbol=%s provider=%s err=%s", item.symbol, provider_key, exc)
                continue
            except Exception as exc:  # noqa: BLE001
                LOG.exception("worker.poll.unexpected symbol=%s", item.symbol)
                self.limiter.report_failure(provider_key)
                db.mark_quote_unavailable(item.symbol, str(exc))
                self.status.last_error = str(exc)
                self.status.last_error_at = now
                self.status.polls_failed += 1
                continue

            self.limiter.report_success(provider_key)
            self.status.polls_succeeded += 1

            if not q.is_valid_price():
                db.mark_quote_unavailable(item.symbol, f"invalid price: {q.price!r}")
                self.status.polls_failed += 1
                continue

            db.upsert_quote_cache(q, is_fresh=is_quote_fresh(q, now=now))
            quotes.append(q)

        self.status.tick_count += 1
        self.status.last_tick_at = now
        self.status.symbol_progress = {i.symbol: now for i in items}
        if items:
            self.status.last_full_poll_at = now
        self.status.rate_limit_snapshot = self.limiter.snapshot()
        return quotes

    # ------------------------------------------------------------------
    # Alert pipeline
    # ------------------------------------------------------------------
    def _process(self, quotes: List[Quote]) -> None:
        quotes_by_symbol = {q.symbol.upper(): q for q in quotes}
        decisions = evaluate_alerts(quotes_by_symbol, self._prev_prices)
        for decision in decisions:
            self._dispatch_decision(decision)

        for sym, q in quotes_by_symbol.items():
            self._prev_prices[sym] = float(q.price)

    def _dispatch_decision(self, decision: AlertDecision) -> None:
        # Dedupe by fingerprint (handles process-restart replay).
        with db.session_scope() as s:
            existing = s.execute(
                select(AlertEvent).where(AlertEvent.fingerprint == decision.fingerprint)
            ).scalar_one_or_none()
            if existing is not None:
                LOG.info(
                    "alert.event.dedup symbol=%s fingerprint=%s",
                    decision.symbol,
                    decision.fingerprint,
                )
                return

        event = db.record_alert_event(
            alert_id=decision.alert_id,
            symbol=decision.symbol,
            price=decision.price,
            message=decision.message,
            currency="USD",
            source=decision.source,
            data_kind=decision.data_kind,
            quote_timestamp=decision.quote_timestamp,
            fingerprint=decision.fingerprint,
        )
        db.update_alert_after_fire(
            alert_id=decision.alert_id,
            value=decision.price,
            fired_at=datetime.now(timezone.utc),
            cross_state="fired",
        )
        self.status.alerts_fired += 1

        body = (
            f"{decision.message}\n"
            f"Price: {decision.price}\n"
            f"Source: {decision.source} ({decision.data_kind})\n"
            f"Quote timestamp: {decision.quote_timestamp.isoformat()}"
        )
        db.enqueue_notification(
            alert_event_id=event.id,
            symbol=decision.symbol,
            title=f"[{decision.symbol}] {decision.kind}",
            body=body,
            fingerprint=decision.fingerprint,
        )
        LOG.info(
            "alert.event.fired symbol=%s kind=%s price=%s fingerprint=%s",
            decision.symbol,
            decision.kind,
            decision.price,
            decision.fingerprint,
        )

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
        pending = db.claim_pending_notifications(limit=20)
        for row in pending:
            if self._dispatcher_stop.is_set():
                break
            try:
                results = self.dispatcher.notify(row.title, row.body)
                ok = bool(results) and all(r.success for r in results)
                if ok:
                    db.mark_notification_delivered(row.id)
                else:
                    err = ", ".join(
                        f"{r.target}:{r.error or 'failed'}" for r in results
                    ) or "no targets"
                    self._schedule_retry(row.id, row.attempts, err)
            except Exception as exc:  # noqa: BLE001
                self._schedule_retry(row.id, row.attempts, str(exc))

    def _schedule_retry(self, outbox_id: int, attempts: int, error: str) -> None:
        if attempts + 1 >= self.MAX_NOTIFICATION_ATTEMPTS:
            db.mark_notification_failed(outbox_id, error, next_attempt_at=None)
            LOG.warning("notification.failed permanently id=%s attempts=%s", outbox_id, attempts + 1)
        else:
            next_at = datetime.now(timezone.utc) + timedelta(seconds=self.NOTIFICATION_BACKOFF_SECONDS)
            db.mark_notification_failed(outbox_id, error, next_attempt_at=next_at)
            LOG.info(
                "notification.retry id=%s attempt=%s next_at=%s",
                outbox_id, attempts + 1, next_at.isoformat(),
            )

    # ------------------------------------------------------------------
    # Heartbeat persistence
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
            last_error=self.status.last_error,
        )


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser("monitor-worker")
    parser.add_argument("--once", action="store_true", help="run a single round and exit (for tests)")
    parser.add_argument("--notify-test", action="store_true", help="send a single test notification and exit")
    args = parser.parse_args(argv)

    if args.notify_test:
        from monitor.notifications.dispatcher import NotificationDispatcher

        d = NotificationDispatcher()
        if not d.has_targets:
            print("No MONITOR_APPRISE_URLS configured; cannot send a test notification.")
            return 2
        results = d.notify("Monitor System test", "If you can read this, your channel works.")
        for r in results:
            print(r)
        return 0 if any(r.success for r in results) else 3

    worker = MonitorWorker()
    if not worker.start():
        print("another worker is already running", file=sys.stderr)
        return 1

    if args.once:
        worker._poll_round(db.list_watchlist(active_only=True))
        worker.stop()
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
