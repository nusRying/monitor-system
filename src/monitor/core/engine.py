"""Background monitor loop.

Polls the watchlist on a configurable interval, evaluates alerts,
and dispatches notifications. Runs in a daemon thread so the dashboard
process stays responsive while monitoring continues in the background.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from monitor.core.alerts import commit_alert, evaluate_alerts
from monitor.core.config import get_settings
from monitor.core.logging import get_logger
from monitor.core.types import AssetKind
from monitor.notifications.dispatcher import NotificationDispatcher
from monitor.providers.base import ProviderError, Quote, RateLimitedError
from monitor.providers.registry import ProviderRegistry
from monitor.storage import database as db

LOG = get_logger(__name__)


@dataclass
class MonitorStatus:
    running: bool = False
    started_at: Optional[datetime] = None
    last_tick_at: Optional[datetime] = None
    last_full_poll_at: Optional[datetime] = None
    last_error: Optional[str] = None
    tick_count: int = 0
    symbols_tracked: int = 0
    alerts_fired: int = 0
    last_quotes: List[Quote] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "running": self.running,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
            "last_full_poll_at": self.last_full_poll_at.isoformat() if self.last_full_poll_at else None,
            "last_error": self.last_error,
            "tick_count": self.tick_count,
            "symbols_tracked": self.symbols_tracked,
            "alerts_fired": self.alerts_fired,
            "quotes": [
                {
                    "symbol": q.symbol,
                    "asset_kind": q.asset_kind.value,
                    "price": q.price,
                    "change_percent": q.change_percent,
                    "currency": q.currency,
                    "timestamp": q.timestamp.isoformat() if q.timestamp else None,
                    "source": q.source,
                    "data_kind": q.data_kind,
                }
                for q in self.last_quotes
            ],
        }


class MonitorEngine:
    """Single-process background monitor.

    The engine is intentionally thread-only (no async runtime, no external
    scheduler) so it can run inside a FastAPI process without conflicting
    with uvicorn's event loop. A multi-process deployment can be added later
    behind the same API.
    """

    def __init__(self) -> None:
        self._registry = ProviderRegistry()
        self._dispatcher = NotificationDispatcher()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._status = MonitorStatus()
        self._prev_prices: Dict[str, float] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return False
        self._stop.clear()
        self._status.running = True
        self._status.started_at = datetime.now(timezone.utc)
        self._thread = threading.Thread(target=self._run, name="monitor-engine", daemon=True)
        self._thread.start()
        LOG.info("monitor.start")
        return True

    def stop(self, timeout: float = 5.0) -> bool:
        if not self._thread:
            return True
        self._stop.set()
        self._thread.join(timeout=timeout)
        self._status.running = False
        LOG.info("monitor.stop joined=%s", not (self._thread.is_alive()))
        return not self._thread.is_alive()

    def status(self) -> MonitorStatus:
        return self._status

    def refresh_now(self) -> List[Quote]:
        """Trigger an immediate single-poll and return the resulting quotes."""
        items = db.list_watchlist(active_only=True)
        quotes = self._poll_items(items)
        self._process(quotes)
        return quotes

    # ------------------------------------------------------------------
    # Loop
    # ------------------------------------------------------------------
    def _run(self) -> None:
        settings = get_settings()
        while not self._stop.is_set():
            try:
                items = db.list_watchlist(active_only=True)
                quotes = self._poll_items(items)
                self._process(quotes)
            except Exception as exc:  # noqa: BLE001
                LOG.exception("monitor.loop.error err=%s", exc)
                self._status.last_error = str(exc)
            # Sleep between ticks
            self._stop.wait(settings.monitor_tick_interval_seconds)
        LOG.info("monitor.exit")

    def _poll_items(self, items) -> List[Quote]:
        settings = get_settings()
        quotes: List[Quote] = []
        for idx, item in enumerate(items):
            if self._stop.is_set():
                break
            if idx >= settings.monitor_tick_batch and self._status.last_full_poll_at is None:
                # First poll: cap to tick batch to avoid hammering the API on
                # a large watchlist. Subsequent polls continue round-robin.
                break
            kind = AssetKind(item.asset_kind)
            provider = self._registry.for_kind(kind)
            try:
                q = provider.get_quote(item.symbol, kind)
                quotes.append(q)
            except RateLimitedError as exc:
                LOG.warning("monitor.rate_limited symbol=%s err=%s", item.symbol, exc)
                self._status.last_error = str(exc)
                time.sleep(2)
            except ProviderError as exc:
                LOG.warning("monitor.provider_error symbol=%s err=%s", item.symbol, exc)
                self._status.last_error = str(exc)
            except Exception as exc:  # noqa: BLE001
                LOG.exception("monitor.unexpected symbol=%s", item.symbol)
                self._status.last_error = str(exc)
        self._status.tick_count += 1
        self._status.last_tick_at = datetime.now(timezone.utc)
        self._status.symbols_tracked = len(items)
        # Cache the most recent quote per symbol in the status view.
        with self._lock:
            latest = {q.symbol.upper(): q for q in quotes}
            self._status.last_quotes = list(latest.values())
        if len(items) <= settings.monitor_tick_batch:
            self._status.last_full_poll_at = self._status.last_tick_at
        return quotes

    def _process(self, quotes: List[Quote]) -> None:
        quotes_by_symbol = {q.symbol.upper(): q for q in quotes}
        decisions = evaluate_alerts(quotes_by_symbol, self._prev_prices)
        for decision in decisions:
            event_id = commit_alert(decision)
            LOG.info(
                "monitor.alert.fired symbol=%s kind=%s price=%s msg=%s",
                decision.symbol,
                decision.kind,
                decision.price,
                decision.message,
            )
            if self._dispatcher.has_targets:
                results = self._dispatcher.notify(
                    title=f"[{decision.symbol}] {decision.kind}",
                    body=f"{decision.message}\nPrice: {decision.price}\nSource: live market data",
                )
                if all(r.success for r in results):
                    db.mark_alert_event_notified(event_id)
            self._status.alerts_fired += 1

        # Update previous-price cache so percent_change alerts see the
        # last observed price for each symbol.
        for sym, q in quotes_by_symbol.items():
            self._prev_prices[sym] = float(q.price)
