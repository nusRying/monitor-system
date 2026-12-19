"""SQLite session, migrations, and CRUD helpers.

The schema lives in :mod:`monitor.storage.models`. This module is the only
place that talks to SQLAlchemy; the rest of the project imports the
helpers it exposes.
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, List, Optional

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from monitor.core.config import get_settings
from monitor.core.logging import get_logger
from monitor.core.types import AssetKind
from monitor.storage.models import (
    SCHEMA_VERSION,
    AlertEvent,
    AlertRule,
    Base,
    NotificationOutbox,
    PortfolioPosition,
    QuoteCache,
    SchemaMeta,
    WatchlistItem,
    WorkerHeartbeat,
)

LOG = get_logger(__name__)

_engine: Optional[Engine] = None
_SessionLocal: Optional[sessionmaker] = None


# ---------------------------------------------------------------------------
# Engine + session lifecycle
# ---------------------------------------------------------------------------


def _sqlite_path() -> Path:
    """Resolve the SQLite file path (may not exist yet)."""
    settings = get_settings()
    settings.monitor_data_dir.mkdir(parents=True, exist_ok=True)
    return settings.monitor_data_dir / "monitor.sqlite"


def engine() -> Engine:
    global _engine
    if _engine is None:
        path = _sqlite_path()
        url = f"sqlite:///{path.as_posix()}"
        _engine = create_engine(
            url,
            echo=False,
            future=True,
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        # Pragmas for safer concurrent access from the worker + dashboard.
        @event.listens_for(_engine, "connect")
        def _set_pragmas(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        Base.metadata.create_all(_engine)
        _run_migrations(_engine)
    return _engine


def session_factory() -> sessionmaker:
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=engine(), expire_on_commit=False, future=True)
    return _SessionLocal


@contextmanager
def session_scope() -> Iterable[Session]:
    s = session_factory()()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def reset_engine() -> None:
    """Drop the cached engine / session so a new data directory takes effect
    (used by the test fixture)."""
    global _engine, _SessionLocal
    _engine = None
    _SessionLocal = None


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------


def _run_migrations(_engine: Engine) -> None:
    """Light-touch, additive migrations keyed on ``schema_meta.schema_version``.

    Phase 2A only needs v1 -> v2 (add new tables). Future phases can branch
    on the version without Alembic.
    """
    with _engine.begin() as conn:
        row = conn.execute(text("SELECT value FROM schema_meta WHERE key='schema_version'")).first()
        current = int(row[0]) if row else 0
        if current >= SCHEMA_VERSION:
            return
        if current < 2:
            LOG.info("migration.v2 schema upgrade from=%s to=%s", current, SCHEMA_VERSION)
            conn.execute(
                text(
                    "INSERT INTO schema_meta(key, value) VALUES('schema_version', :v)"
                    " ON CONFLICT(key) DO UPDATE SET value=:v"
                ),
                {"v": str(SCHEMA_VERSION)},
            )


# ---------------------------------------------------------------------------
# Single-instance lock
# ---------------------------------------------------------------------------


class WorkerLock:
    """SQLite-backed advisory lock so two workers cannot poll simultaneously.

    The sentinel row stores ``worker_id|hostname|acquired_at`` so a dead
    worker can be reclaimed after ``stale_after_seconds``.
    """

    KEY = "worker_lock"

    def __init__(self, worker_id: str, stale_after_seconds: int = 120) -> None:
        self.worker_id = worker_id
        self.stale_after = timedelta(seconds=stale_after_seconds)
        self._held = False

    def acquire(self) -> bool:
        with session_scope() as s:
            row = s.execute(
                select(SchemaMeta).where(SchemaMeta.key == self.KEY)
            ).scalar_one_or_none()

            payload = self._serialize(datetime.now(timezone.utc))

            if row is None:
                s.add(SchemaMeta(key=self.KEY, value=payload))
                self._held = True
                LOG.info("worker.lock.acquired worker_id=%s", self.worker_id)
                return True

            holder, hostname, acquired_at = self._deserialize(row.value)
            if holder == self.worker_id:
                # Renew
                row.value = payload
                self._held = True
                return True

            if datetime.now(timezone.utc) - acquired_at > self.stale_after:
                LOG.warning(
                    "worker.lock.reclaimed previous=%s new=%s stale_after=%ss",
                    holder,
                    self.worker_id,
                    int(self.stale_after.total_seconds()),
                )
                row.value = payload
                self._held = True
                return True

            LOG.info("worker.lock.busy held_by=%s@%s", holder, hostname)
            return False

    def release(self) -> None:
        if not self._held:
            return
        with session_scope() as s:
            row = s.execute(
                select(SchemaMeta).where(SchemaMeta.key == self.KEY)
            ).scalar_one_or_none()
            if row is not None:
                holder, _, _ = self._deserialize(row.value)
                if holder == self.worker_id:
                    s.delete(row)
                    LOG.info("worker.lock.released worker_id=%s", self.worker_id)
        self._held = False

    def _serialize(self, now: datetime) -> str:
        import socket
        return f"{self.worker_id}|{socket.gethostname()}|{now.isoformat()}"

    @staticmethod
    def _deserialize(value: str) -> tuple[str, str, datetime]:
        parts = value.split("|", 2)
        if len(parts) != 3:
            return value, "", datetime.now(timezone.utc) - timedelta(days=365)
        holder, hostname, ts = parts
        return holder, hostname, datetime.fromisoformat(ts)


# ---------------------------------------------------------------------------
# Watchlist
# ---------------------------------------------------------------------------


def add_to_watchlist(
    symbol: str,
    asset_kind: AssetKind,
    *,
    display_name: Optional[str] = None,
    note: Optional[str] = None,
    quote_currency: str = "USD",
    preferred_provider: Optional[str] = None,
) -> WatchlistItem:
    sym = symbol.upper().strip()
    with session_scope() as s:
        existing = s.execute(select(WatchlistItem).where(WatchlistItem.symbol == sym)).scalar_one_or_none()
        if existing is not None:
            existing.active = True
            if display_name and not existing.display_name:
                existing.display_name = display_name
            if note and not existing.note:
                existing.note = note
            if preferred_provider and not existing.preferred_provider:
                existing.preferred_provider = preferred_provider
            LOG.info("watchlist.add.skip symbol=%s reason=already_present", sym)
            return existing

        item = WatchlistItem(
            symbol=sym,
            asset_kind=asset_kind.value,
            display_name=display_name,
            note=note,
            quote_currency=quote_currency,
            preferred_provider=preferred_provider,
            active=True,
        )
        s.add(item)
        s.flush()
        s.refresh(item)
        LOG.info("watchlist.add symbol=%s kind=%s", sym, asset_kind.value)
        return item


def list_watchlist(active_only: bool = True) -> List[WatchlistItem]:
    with session_scope() as s:
        stmt = select(WatchlistItem).order_by(WatchlistItem.symbol)
        if active_only:
            stmt = stmt.where(WatchlistItem.active.is_(True))
        return list(s.execute(stmt).scalars())


def get_watchlist(symbol: str) -> Optional[WatchlistItem]:
    sym = symbol.upper().strip()
    with session_scope() as s:
        return s.execute(select(WatchlistItem).where(WatchlistItem.symbol == sym)).scalar_one_or_none()


def remove_from_watchlist(symbol: str) -> bool:
    sym = symbol.upper().strip()
    with session_scope() as s:
        item = s.execute(select(WatchlistItem).where(WatchlistItem.symbol == sym)).scalar_one_or_none()
        if item is None:
            return False
        item.active = False
        LOG.info("watchlist.deactivate symbol=%s", sym)
        return True


# ---------------------------------------------------------------------------
# Quote cache
# ---------------------------------------------------------------------------


def upsert_quote_cache(quote: "QuoteLike", *, is_fresh: bool) -> None:
    sym = quote.symbol.upper()
    with session_scope() as s:
        existing = s.execute(select(QuoteCache).where(QuoteCache.symbol == sym)).scalar_one_or_none()
        payload = dict(
            asset_kind=quote.asset_kind.value,
            price=float(quote.price),
            currency=quote.currency,
            change=quote.change,
            change_percent=quote.change_percent,
            day_high=quote.day_high,
            day_low=quote.day_low,
            volume=quote.volume,
            market_cap=quote.market_cap,
            quote_timestamp=quote.timestamp or datetime.now(timezone.utc),
            source=quote.source,
            data_kind=quote.data_kind,
            is_fresh=is_fresh,
            fetched_at=datetime.now(timezone.utc),
            error=None,
        )
        if existing is None:
            s.add(QuoteCache(symbol=sym, **payload))
        else:
            for k, v in payload.items():
                setattr(existing, k, v)


def mark_quote_unavailable(symbol: str, error: str) -> None:
    sym = symbol.upper()
    with session_scope() as s:
        existing = s.execute(select(QuoteCache).where(QuoteCache.symbol == sym)).scalar_one_or_none()
        if existing is None:
            s.add(
                QuoteCache(
                    symbol=sym,
                    asset_kind="unknown",
                    price=0.0,
                    currency="USD",
                    quote_timestamp=datetime.now(timezone.utc),
                    source="unknown",
                    data_kind="unavailable",
                    is_fresh=False,
                    error=error[:500],
                )
            )
        else:
            existing.is_fresh = False
            existing.data_kind = "unavailable"
            existing.error = error[:500]
            existing.fetched_at = datetime.now(timezone.utc)


def list_quote_cache(active_only: bool = True) -> List[QuoteCache]:
    with session_scope() as s:
        stmt = select(QuoteCache).order_by(QuoteCache.symbol)
        if active_only:
            watch = select(WatchlistItem.symbol).where(WatchlistItem.active.is_(True))
            stmt = stmt.where(QuoteCache.symbol.in_(watch))
        return list(s.execute(stmt).scalars())


def get_quote_cache(symbol: str) -> Optional[QuoteCache]:
    sym = symbol.upper()
    with session_scope() as s:
        return s.execute(select(QuoteCache).where(QuoteCache.symbol == sym)).scalar_one_or_none()


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


_VALID_ALERT_KINDS = {"price_above", "price_below", "percent_change"}
_VALID_ALERT_DIRECTIONS = {"above", "below", "up", "down"}
_VALID_ALERT_MODES = {"recurring", "one_time"}


class AlertValidationError(ValueError):
    pass


def create_alert(
    symbol: str,
    *,
    name: str,
    kind: str,
    threshold: float,
    direction: str = "above",
    mode: str = "recurring",
    period_seconds: Optional[int] = None,
    notify_on_create: bool = False,
) -> AlertRule:
    _validate_alert(kind=kind, direction=direction, mode=mode, threshold=threshold, period=period_seconds)

    sym = symbol.upper().strip()
    with session_scope() as s:
        item = s.execute(select(WatchlistItem).where(WatchlistItem.symbol == sym)).scalar_one_or_none()
        if item is None:
            raise LookupError(f"Symbol {sym} is not on the watchlist")

        rule = AlertRule(
            watchlist_id=item.id,
            name=name,
            kind=kind,
            threshold=float(threshold),
            direction=direction,
            mode=mode,
            period_seconds=period_seconds,
            notify_on_create=notify_on_create,
            enabled=True,
            armed=True,
        )
        s.add(rule)
        s.flush()
        s.refresh(rule)
        LOG.info("alert.create symbol=%s kind=%s threshold=%s mode=%s", sym, kind, threshold, mode)
        return rule


def update_alert(
    alert_id: int,
    *,
    name: Optional[str] = None,
    threshold: Optional[float] = None,
    direction: Optional[str] = None,
    kind: Optional[str] = None,
    mode: Optional[str] = None,
    period_seconds: Optional[int] = None,
    notify_on_create: Optional[bool] = None,
) -> AlertRule:
    with session_scope() as s:
        rule = s.get(AlertRule, alert_id)
        if rule is None:
            raise LookupError(f"alert {alert_id} not found")
        if name is not None:
            rule.name = name
        if threshold is not None:
            rule.threshold = float(threshold)
        if direction is not None:
            rule.direction = direction
        if kind is not None:
            rule.kind = kind
        if mode is not None:
            rule.mode = mode
        if period_seconds is not None:
            rule.period_seconds = period_seconds
        if notify_on_create is not None:
            rule.notify_on_create = notify_on_create
        s.flush()
        s.refresh(rule)
        # Final validation
        _validate_alert(
            kind=rule.kind, direction=rule.direction, mode=rule.mode,
            threshold=rule.threshold, period=rule.period_seconds,
        )
        return rule


def set_alert_enabled(alert_id: int, enabled: bool) -> AlertRule:
    with session_scope() as s:
        rule = s.get(AlertRule, alert_id)
        if rule is None:
            raise LookupError(f"alert {alert_id} not found")
        rule.enabled = bool(enabled)
        if enabled:
            rule.armed = True
        s.flush()
        s.refresh(rule)
        return rule


def delete_alert(alert_id: int) -> bool:
    with session_scope() as s:
        rule = s.get(AlertRule, alert_id)
        if rule is None:
            return False
        s.delete(rule)
        return True


def list_alerts(enabled_only: bool = True) -> List[AlertRule]:
    with session_scope() as s:
        stmt = select(AlertRule).join(WatchlistItem)
        if enabled_only:
            stmt = stmt.where(AlertRule.enabled.is_(True), WatchlistItem.active.is_(True))
        return list(s.execute(stmt).scalars())


def list_alerts_all() -> List[AlertRule]:
    with session_scope() as s:
        return list(s.execute(select(AlertRule).join(WatchlistItem)).scalars())


def get_alert(alert_id: int) -> Optional[AlertRule]:
    with session_scope() as s:
        return s.get(AlertRule, alert_id)


def record_alert_event(
    alert_id: int,
    symbol: str,
    price: float,
    message: str,
    *,
    currency: str = "USD",
    source: str = "unknown",
    data_kind: str = "live",
    quote_timestamp: Optional[datetime] = None,
    fingerprint: str = "",
) -> AlertEvent:
    sym = symbol.upper().strip()
    with session_scope() as s:
        evt = AlertEvent(
            alert_id=alert_id,
            symbol=sym,
            price=float(price),
            currency=currency,
            message=message,
            source=source,
            data_kind=data_kind,
            quote_timestamp=quote_timestamp or datetime.now(timezone.utc),
            fingerprint=fingerprint,
        )
        s.add(evt)
        s.flush()
        s.refresh(evt)
        return evt


def update_alert_after_fire(
    alert_id: int,
    *,
    value: float,
    fired_at: datetime,
    cross_state: str,
) -> None:
    with session_scope() as s:
        rule = s.get(AlertRule, alert_id)
        if rule is None:
            return
        rule.last_fired_at = fired_at
        rule.last_fired_value = value
        rule.last_evaluated_value = value
        rule.cross_state = cross_state
        if rule.mode == "one_time":
            rule.enabled = False
        # For recurring: leave armed=False until the condition resets.
        if rule.mode == "recurring":
            rule.armed = False


def mark_alert_reset(alert_id: int, value: float) -> None:
    """Mark an alert as reset so the next crossing can fire again."""
    with session_scope() as s:
        rule = s.get(AlertRule, alert_id)
        if rule is None:
            return
        rule.armed = True
        rule.cross_state = "reset"
        rule.last_evaluated_value = value


def recent_alert_events(limit: int = 50) -> List[AlertEvent]:
    with session_scope() as s:
        stmt = select(AlertEvent).order_by(AlertEvent.fired_at.desc()).limit(limit)
        return list(s.execute(stmt).scalars())


# ---------------------------------------------------------------------------
# Portfolio
# ---------------------------------------------------------------------------


def upsert_position(
    symbol: str,
    *,
    quantity: float,
    cost_basis: float,
    currency: str = "USD",
    note: Optional[str] = None,
) -> PortfolioPosition:
    sym = symbol.upper().strip()
    if quantity <= 0:
        raise AlertValidationError("quantity must be > 0")
    if cost_basis < 0:
        raise AlertValidationError("cost_basis must be >= 0")
    if not currency or len(currency) > 8:
        raise AlertValidationError("invalid currency code")

    with session_scope() as s:
        item = s.execute(select(WatchlistItem).where(WatchlistItem.symbol == sym)).scalar_one_or_none()
        if item is None:
            raise LookupError(f"Symbol {sym} is not on the watchlist")

        pos = s.execute(
            select(PortfolioPosition).where(PortfolioPosition.watchlist_id == item.id)
        ).scalar_one_or_none()
        if pos is None:
            pos = PortfolioPosition(
                watchlist_id=item.id,
                quantity=quantity,
                cost_basis=cost_basis,
                currency=currency,
                note=note,
            )
            s.add(pos)
        else:
            pos.quantity = quantity
            pos.cost_basis = cost_basis
            pos.currency = currency
            if note is not None:
                pos.note = note
        s.flush()
        s.refresh(pos)
        LOG.info("position.upsert symbol=%s qty=%s cost=%s currency=%s", sym, quantity, cost_basis, currency)
        return pos


def list_positions(active_only: bool = True) -> List[PortfolioPosition]:
    with session_scope() as s:
        stmt = select(PortfolioPosition).join(WatchlistItem)
        if active_only:
            stmt = stmt.where(PortfolioPosition.closed_at.is_(None), WatchlistItem.active.is_(True))
        return list(s.execute(stmt).scalars())


# ---------------------------------------------------------------------------
# Worker heartbeat
# ---------------------------------------------------------------------------


def upsert_heartbeat(
    worker_id: str,
    *,
    started_at: datetime,
    last_tick_at: Optional[datetime] = None,
    last_full_poll_at: Optional[datetime] = None,
    symbols_tracked: int = 0,
    tick_count: int = 0,
    alerts_fired: int = 0,
    polls_succeeded: int = 0,
    polls_failed: int = 0,
    last_error: Optional[str] = None,
) -> None:
    now = datetime.now(timezone.utc)
    with session_scope() as s:
        hb = s.get(WorkerHeartbeat, worker_id)
        payload = dict(
            last_tick_at=last_tick_at,
            last_full_poll_at=last_full_poll_at,
            symbols_tracked=symbols_tracked,
            tick_count=tick_count,
            alerts_fired=alerts_fired,
            polls_succeeded=polls_succeeded,
            polls_failed=polls_failed,
            last_error=last_error[:500] if last_error else None,
            last_error_at=now if last_error else None,
        )
        if hb is None:
            s.add(WorkerHeartbeat(worker_id=worker_id, started_at=started_at, **payload))
        else:
            for k, v in payload.items():
                setattr(hb, k, v)


def get_heartbeat(worker_id: str) -> Optional[WorkerHeartbeat]:
    with session_scope() as s:
        return s.get(WorkerHeartbeat, worker_id)


def list_heartbeats() -> List[WorkerHeartbeat]:
    with session_scope() as s:
        return list(s.execute(select(WorkerHeartbeat).order_by(WorkerHeartbeat.started_at.desc())).scalars())


def delete_heartbeat(worker_id: str) -> None:
    with session_scope() as s:
        hb = s.get(WorkerHeartbeat, worker_id)
        if hb is not None:
            s.delete(hb)


# ---------------------------------------------------------------------------
# Notification outbox
# ---------------------------------------------------------------------------


def enqueue_notification(
    *,
    alert_event_id: Optional[int],
    symbol: str,
    title: str,
    body: str,
    fingerprint: str,
) -> NotificationOutbox:
    sym = symbol.upper()
    with session_scope() as s:
        # Dedup: if a row with the same fingerprint is still pending or
        # was delivered within the last 5 minutes, do not enqueue again.
        existing = s.execute(
            select(NotificationOutbox).where(NotificationOutbox.fingerprint == fingerprint)
        ).scalar_one_or_none()
        if existing is not None:
            if existing.status in {"delivered"} and existing.delivered_at and \
               datetime.now(timezone.utc) - existing.delivered_at < timedelta(minutes=5):
                return existing
            if existing.status == "pending":
                return existing
            # Otherwise reset and reuse
            existing.status = "pending"
            existing.attempts = 0
            existing.last_error = None
            existing.next_attempt_at = None
            return existing

        row = NotificationOutbox(
            alert_event_id=alert_event_id,
            symbol=sym,
            title=title[:255],
            body=body,
            status="pending",
            next_attempt_at=datetime.now(timezone.utc),
            fingerprint=fingerprint,
        )
        s.add(row)
        s.flush()
        s.refresh(row)
        return row


def claim_pending_notifications(limit: int = 50) -> List[NotificationOutbox]:
    with session_scope() as s:
        now = datetime.now(timezone.utc)
        stmt = (
            select(NotificationOutbox)
            .where(NotificationOutbox.status == "pending")
            .where((NotificationOutbox.next_attempt_at.is_(None)) | (NotificationOutbox.next_attempt_at <= now))
            .order_by(NotificationOutbox.created_at)
            .limit(limit)
        )
        return list(s.execute(stmt).scalars())


def mark_notification_delivered(outbox_id: int) -> None:
    with session_scope() as s:
        row = s.get(NotificationOutbox, outbox_id)
        if row is None:
            return
        row.status = "delivered"
        row.delivered_at = datetime.now(timezone.utc)
        row.last_attempt_at = datetime.now(timezone.utc)
        row.last_error = None


def mark_notification_failed(outbox_id: int, error: str, next_attempt_at: Optional[datetime]) -> None:
    with session_scope() as s:
        row = s.get(NotificationOutbox, outbox_id)
        if row is None:
            return
        row.attempts += 1
        row.last_attempt_at = datetime.now(timezone.utc)
        # Truncate and redact credentials before storing.
        row.last_error = _safe_error_message(error)[:500]
        row.next_attempt_at = next_attempt_at
        if next_attempt_at is None:
            row.status = "failed"


def list_recent_notifications(limit: int = 50) -> List[NotificationOutbox]:
    with session_scope() as s:
        stmt = select(NotificationOutbox).order_by(NotificationOutbox.created_at.desc()).limit(limit)
        return list(s.execute(stmt).scalars())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _validate_alert(*, kind: str, direction: str, mode: str, threshold: float, period: Optional[int]) -> None:
    if kind not in _VALID_ALERT_KINDS:
        raise AlertValidationError(f"invalid alert kind '{kind}' (valid: {sorted(_VALID_ALERT_KINDS)})")
    if direction not in _VALID_ALERT_DIRECTIONS:
        raise AlertValidationError(f"invalid direction '{direction}' (valid: {sorted(_VALID_ALERT_DIRECTIONS)})")
    if mode not in _VALID_ALERT_MODES:
        raise AlertValidationError(f"invalid mode '{mode}' (valid: {sorted(_VALID_ALERT_MODES)})")
    # NaN / inf check
    try:
        t = float(threshold)
    except (TypeError, ValueError):
        raise AlertValidationError("threshold must be a finite number")
    if t != t or t in (float("inf"), float("-inf")):
        raise AlertValidationError("threshold must be finite")
    if kind in {"price_above", "price_below"} and t <= 0:
        raise AlertValidationError("price thresholds must be > 0")
    if kind == "percent_change":
        if period is not None and period <= 0:
            raise AlertValidationError("period_seconds must be > 0 for percent_change")


def _safe_error_message(message: str) -> str:
    """Scrub likely-credential substrings from error messages before logging.

    Replaces the value of any ``token=...``, ``secret=...``, ``password=...``,
    ``apikey=...`` or ``api_key=...`` token with ``***``. Subsequent tokens in
    the same string are processed independently.
    """
    if not message:
        return ""
    import re

    scrubbed = message
    pattern = re.compile(
        r"(token|secret|password|apikey|api_key)\s*=\s*([^\s,&;]+)",
        flags=re.IGNORECASE,
    )
    scrubbed = pattern.sub(lambda m: f"{m.group(1)}=***", scrubbed)
    return scrubbed


# ``QuoteLike`` protocol-ish class for type hints without importing providers.
from typing import Protocol  # noqa: E402


class QuoteLike(Protocol):
    symbol: str
    asset_kind: AssetKind
    price: float
    currency: str
    change: Optional[float]
    change_percent: Optional[float]
    day_high: Optional[float]
    day_low: Optional[float]
    volume: Optional[float]
    market_cap: Optional[float]
    timestamp: Optional[datetime]
    source: str
    data_kind: str
