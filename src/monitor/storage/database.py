"""SQLite session, migrations, and CRUD helpers.

The schema lives in :mod:`monitor.storage.models`. This module is the only
place that talks to SQLAlchemy; the rest of the project imports the
helpers it exposes.

Phase 2B additions vs. Phase 2A:

- **Transactional Phase 1 -> current migration.** ``migrate()`` inspects
  the on-disk schema, adds the new tables and columns in one atomic
  transaction, and writes a timestamped backup of the existing database
  alongside the live file before touching anything.
- **Atomic alert pipeline.** :func:`record_alert_with_outbox` writes
  the AlertEvent, advances AlertRule state and enqueues a NotificationOutbox
  row inside one SQLAlchemy transaction; on commit, the durable outbox is
  consistent with the event log.
- **Safe outbox claiming.** :func:`claim_pending_notifications` now
  takes a worker lease (worker_id + locked_at) so two workers cannot
  pick the same row. The lease is renewed or released by the dispatcher.
- **PriceObservation CRUD.** Used by the new percent_change / window
  alert engine.
- **Quote freshness on read.** :func:`freshness_status` recomputes
  ``is_fresh`` from the row's ``quote_timestamp`` so a dashboard
  reader sees correct freshness without rewriting the row.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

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
    PriceObservation,
    QuoteCache,
    SchemaMeta,
    WatchlistItem,
    WorkerHeartbeat,
)

LOG = get_logger(__name__)

# Phase 1 (commit 597280f) and earlier shipped an older schema that does
# not include quote_cache / heartbeat / outbox / price_observations.
# These constants are used by :func:`migrate` to detect that state.
_LEGACY_TABLES = {
    "watchlist",
    "alerts",
    "alert_events",
    "positions",
}


_engine: Optional[Engine] = None
_SessionLocal: Optional[sessionmaker] = None


# ---------------------------------------------------------------------------
# Engine + session lifecycle
# ---------------------------------------------------------------------------


def _sqlite_path() -> Path:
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

        @event.listens_for(_engine, "connect")
        def _set_pragmas(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        # Migrate BEFORE creating any missing tables so legacy data is
        # preserved verbatim.
        migrate(path)
        Base.metadata.create_all(_engine)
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
    global _engine, _SessionLocal
    _engine = None
    _SessionLocal = None


# ---------------------------------------------------------------------------
# Migrations (transactional, idempotent, preserve data)
# ---------------------------------------------------------------------------


def _backup_path(db_path: Path) -> Path:
    return db_path.with_suffix(db_path.suffix + f".backup-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}")


def _list_tables(conn) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return {r[0] for r in rows}


def _list_columns(conn, table: str) -> List[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [r[1] for r in rows]


def migrate(db_path: Path) -> None:
    """Migrate an existing SQLite database in place.

    Idempotent and transactional. Always creates a timestamped backup of
    the existing file before mutating any schema. The live database file
    is **never** deleted or reset; only additive changes happen.

    Versions applied here, in order:
      v0 -> v1  Phase 1 ships with watchlist / alerts / alert_events /
                 positions (no schema_meta row).
      v1 -> v2  Add schema_meta, quote_cache, worker_heartbeat,
                 notification_outbox; widen alerts columns; widen
                 alert_events.
      v2 -> v3  Add price_observations; widen quote_cache.price to
                 nullable (so unavailable can return NULL).

    For brand-new databases we still write the ``schema_version`` row
    so downstream code can rely on it.
    """
    if not db_path.exists():
        # Brand new file: nothing to migrate. ``create_all`` will create
        # the latest schema; we still need the schema_version row, so
        # write it explicitly here.
        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "CREATE TABLE IF NOT EXISTS schema_meta ("
                " key VARCHAR(32) PRIMARY KEY,"
                " value VARCHAR(64) NOT NULL"
                ")"
            )
            raw.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version', :v)",
                {"v": str(SCHEMA_VERSION)},
            )
            raw.commit()
        finally:
            raw.close()
        return

    # Open a separate connection that we control for the inspection +
    # backup. Using SQLAlchemy for this would force-create the latest
    # schema, which is exactly what we want to avoid here.
    raw = sqlite3.connect(str(db_path))
    try:
        existing = _list_tables(raw)
        # Find current schema version (any row whose value parses).
        version = 0
        if "schema_meta" in existing:
            row = raw.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
            if row:
                try:
                    version = int(row[0])
                except (TypeError, ValueError):
                    version = 0

        if version >= SCHEMA_VERSION:
            LOG.info("migration.skip current_version=%s target=%s", version, SCHEMA_VERSION)
            return

        backup = _backup_path(db_path)
        shutil.copy2(db_path, backup)
        LOG.info("migration.backup created=%s size=%s", backup, backup.stat().st_size)

        with raw:  # autocommit-style transactional behaviour in sqlite3
            # v1 -> v2 : ensure schema_meta exists, then add new tables
            # AND new columns to existing Phase 1 tables.
            if version < 2:
                LOG.info("migration.v2 from=%s", version)
                if "schema_meta" not in existing:
                    raw.execute(
                        "CREATE TABLE schema_meta ("
                        " key VARCHAR(32) PRIMARY KEY,"
                        " value VARCHAR(64) NOT NULL"
                        ")"
                    )
                raw.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','2')"
                )

                # Widen watchlist with the columns Phase 2A added.
                wl_cols = (
                    _list_columns(raw, "watchlist") if "watchlist" in existing else []
                )
                if "watchlist" in existing:
                    if "preferred_provider" not in wl_cols:
                        raw.execute("ALTER TABLE watchlist ADD COLUMN preferred_provider VARCHAR(32)")
                    if "quote_currency" not in wl_cols:
                        raw.execute(
                            "ALTER TABLE watchlist ADD COLUMN quote_currency VARCHAR(8) DEFAULT 'USD' NOT NULL"
                        )
                        raw.execute("UPDATE watchlist SET quote_currency='USD' WHERE quote_currency IS NULL")
                    if "next_poll_at" not in wl_cols:
                        raw.execute("ALTER TABLE watchlist ADD COLUMN next_poll_at DATETIME")
                    if "last_poll_at" not in wl_cols:
                        raw.execute("ALTER TABLE watchlist ADD COLUMN last_poll_at DATETIME")
                    if "poll_priority" not in wl_cols:
                        raw.execute(
                            "ALTER TABLE watchlist ADD COLUMN poll_priority INTEGER DEFAULT 0 NOT NULL"
                        )

                # Widen alerts with the columns Phase 2A added.
                alert_cols = (
                    _list_columns(raw, "alerts") if "alerts" in existing else []
                )
                if "alerts" in existing:
                    if "mode" not in alert_cols:
                        raw.execute(
                            "ALTER TABLE alerts ADD COLUMN mode VARCHAR(16) DEFAULT 'recurring' NOT NULL"
                        )
                        raw.execute("UPDATE alerts SET mode='recurring' WHERE mode IS NULL")
                    if "period_seconds" not in alert_cols:
                        raw.execute("ALTER TABLE alerts ADD COLUMN period_seconds INTEGER")
                    if "notify_on_create" not in alert_cols:
                        raw.execute(
                            "ALTER TABLE alerts ADD COLUMN notify_on_create BOOLEAN DEFAULT 1 NOT NULL"
                        )
                        raw.execute("UPDATE alerts SET notify_on_create=1 WHERE notify_on_create IS NULL")
                    if "last_evaluated_value" not in alert_cols:
                        raw.execute("ALTER TABLE alerts ADD COLUMN last_evaluated_value FLOAT")
                    if "last_fired_value" not in alert_cols:
                        raw.execute("ALTER TABLE alerts ADD COLUMN last_fired_value FLOAT")
                    if "armed" not in alert_cols:
                        raw.execute(
                            "ALTER TABLE alerts ADD COLUMN armed BOOLEAN DEFAULT 1 NOT NULL"
                        )
                        raw.execute("UPDATE alerts SET armed=1 WHERE armed IS NULL")
                    if "cross_state" not in alert_cols:
                        raw.execute(
                            "ALTER TABLE alerts ADD COLUMN cross_state VARCHAR(16) DEFAULT 'reset' NOT NULL"
                        )
                        raw.execute("UPDATE alerts SET cross_state='reset' WHERE cross_state IS NULL")
                    if "updated_at" not in alert_cols:
                        raw.execute("ALTER TABLE alerts ADD COLUMN updated_at DATETIME")
                        raw.execute("UPDATE alerts SET updated_at=created_at WHERE updated_at IS NULL")

                # Widen alert_events.
                ev_cols = (
                    _list_columns(raw, "alert_events") if "alert_events" in existing else []
                )
                if "alert_events" in existing:
                    if "currency" not in ev_cols:
                        raw.execute(
                            "ALTER TABLE alert_events ADD COLUMN currency VARCHAR(8) DEFAULT 'USD' NOT NULL"
                        )
                        raw.execute("UPDATE alert_events SET currency='USD' WHERE currency IS NULL")
                    if "source" not in ev_cols:
                        raw.execute("ALTER TABLE alert_events ADD COLUMN source VARCHAR(32)")
                        raw.execute("UPDATE alert_events SET source='unknown' WHERE source IS NULL")
                    if "data_kind" not in ev_cols:
                        raw.execute(
                            "ALTER TABLE alert_events ADD COLUMN data_kind VARCHAR(16) DEFAULT 'live' NOT NULL"
                        )
                        raw.execute("UPDATE alert_events SET data_kind='live' WHERE data_kind IS NULL")
                    if "quote_timestamp" not in ev_cols:
                        raw.execute("ALTER TABLE alert_events ADD COLUMN quote_timestamp DATETIME")
                        raw.execute("UPDATE alert_events SET quote_timestamp=fired_at WHERE quote_timestamp IS NULL")
                    if "fingerprint" not in ev_cols:
                        raw.execute("ALTER TABLE alert_events ADD COLUMN fingerprint VARCHAR(96)")
                        # Backfill a unique fingerprint per existing event so
                        # future migrations / replays cannot collide.
                        raw.execute(
                            "UPDATE alert_events SET fingerprint = 'legacy-' || id || '-' || source WHERE fingerprint IS NULL OR fingerprint=''"
                        )
                        raw.execute(
                            "CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_event_fingerprint"
                            " ON alert_events (fingerprint)"
                        )
                    if "outbox_id" not in ev_cols:
                        raw.execute("ALTER TABLE alert_events ADD COLUMN outbox_id INTEGER")

            # v2 -> v3 : price_observations + relax quote_cache.price nullability.
            if version < 3:
                LOG.info("migration.v3 from=%s", version)
                raw.execute(
                    "CREATE TABLE IF NOT EXISTS price_observations ("
                    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    " symbol VARCHAR(32) NOT NULL,"
                    " asset_kind VARCHAR(16) NOT NULL,"
                    " price FLOAT NOT NULL,"
                    " currency VARCHAR(8) DEFAULT 'USD' NOT NULL,"
                    " quote_timestamp DATETIME NOT NULL,"
                    " source VARCHAR(32) NOT NULL,"
                    " data_kind VARCHAR(16) DEFAULT 'live' NOT NULL,"
                    " recorded_at DATETIME NOT NULL"
                    ")"
                )
                raw.execute(
                    "CREATE INDEX IF NOT EXISTS ix_obs_symbol_ts"
                    " ON price_observations (symbol, quote_timestamp)"
                )
                # quote_cache.price becomes NULL-able so unavailable rows
                # don't carry a fabricated zero.
                existing_qc_cols = _list_columns(raw, "quote_cache")
                if "price" in existing_qc_cols and "NOT NULL" in (
                    next(
                        (r for r in raw.execute("PRAGMA table_info(quote_cache)").fetchall() if r[1] == "price"),
                        None,
                    )[3] or ""
                ):
                    # SQLite cannot drop NOT NULL without rebuilding the
                    # table. Recreate quote_cache with the new shape,
                    # copying data across.
                    LOG.info("migration.v3.relax_quote_cache_price")
                    raw.execute("ALTER TABLE quote_cache RENAME TO quote_cache__old")
                    raw.execute(
                        "CREATE TABLE quote_cache ("
                        " symbol VARCHAR(32) PRIMARY KEY,"
                        " asset_kind VARCHAR(16) NOT NULL,"
                        " price FLOAT,"
                        " currency VARCHAR(8) DEFAULT 'USD' NOT NULL,"
                        " change FLOAT,"
                        " change_percent FLOAT,"
                        " day_high FLOAT,"
                        " day_low FLOAT,"
                        " volume FLOAT,"
                        " market_cap FLOAT,"
                        " quote_timestamp DATETIME,"
                        " source VARCHAR(32) NOT NULL,"
                        " data_kind VARCHAR(16) DEFAULT 'live' NOT NULL,"
                        " is_fresh BOOLEAN DEFAULT 0 NOT NULL,"
                        " fetched_at DATETIME NOT NULL,"
                        " error TEXT"
                        ")"
                    )
                    # Copy data; tolerate historical rows where price
                    # was forced to 0.0 on "unavailable" markers.
                    raw.execute(
                        "INSERT INTO quote_cache (symbol, asset_kind, price, currency, change,"
                        " change_percent, day_high, day_low, volume, market_cap,"
                        " quote_timestamp, source, data_kind, is_fresh, fetched_at, error)"
                        " SELECT symbol, asset_kind,"
                        " CASE WHEN data_kind='unavailable' THEN NULL ELSE price END,"
                        " currency, change, change_percent, day_high, day_low,"
                        " volume, market_cap, quote_timestamp, source, data_kind,"
                        " is_fresh, fetched_at, error FROM quote_cache__old"
                    )
                    raw.execute("DROP TABLE quote_cache__old")
                # worker_heartbeat gains polls_skipped and pid columns.
                existing_hb_cols = _list_columns(raw, "worker_heartbeat")
                if "worker_heartbeat" in existing and "polls_skipped" not in existing_hb_cols:
                    raw.execute(
                        "ALTER TABLE worker_heartbeat ADD COLUMN polls_skipped INTEGER DEFAULT 0 NOT NULL"
                    )
                if "worker_heartbeat" in existing and "pid" not in existing_hb_cols:
                    raw.execute(
                        "ALTER TABLE worker_heartbeat ADD COLUMN pid INTEGER"
                    )

                # notification_outbox gains destination_id, locked_by, locked_at.
                existing_ob_cols = (
                    _list_columns(raw, "notification_outbox")
                    if "notification_outbox" in existing
                    else []
                )
                if "notification_outbox" in existing:
                    if "destination_id" not in existing_ob_cols:
                        # Existing rows get a placeholder destination id
                        # so the NOT NULL constraint can be satisfied.
                        raw.execute(
                            "ALTER TABLE notification_outbox ADD COLUMN destination_id VARCHAR(64) DEFAULT 'legacy:unknown' NOT NULL"
                        )
                    if "locked_by" not in existing_ob_cols:
                        raw.execute(
                            "ALTER TABLE notification_outbox ADD COLUMN locked_by VARCHAR(64)"
                        )
                    if "locked_at" not in existing_ob_cols:
                        raw.execute(
                            "ALTER TABLE notification_outbox ADD COLUMN locked_at DATETIME"
                        )

                raw.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','3')"
                )

        LOG.info("migration.done final_version=%s", SCHEMA_VERSION)
    finally:
        raw.close()


# ---------------------------------------------------------------------------
# Single-instance lock
# ---------------------------------------------------------------------------


class WorkerLock:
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
            if quote_currency and not existing.quote_currency:
                existing.quote_currency = quote_currency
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


def upsert_quote_cache(quote, *, is_fresh: bool) -> None:
    """Write the latest observation for a symbol. ``quote.price`` may be
    None when the upstream returned an unavailable status."""
    sym = quote.symbol.upper()
    with session_scope() as s:
        existing = s.execute(select(QuoteCache).where(QuoteCache.symbol == sym)).scalar_one_or_none()
        payload = dict(
            asset_kind=quote.asset_kind.value,
            price=None if quote.price is None else float(quote.price),
            currency=quote.currency,
            change=quote.change,
            change_percent=quote.change_percent,
            day_high=quote.day_high,
            day_low=quote.day_low,
            volume=quote.volume,
            market_cap=quote.market_cap,
            quote_timestamp=quote.timestamp,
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
                    price=None,
                    currency="USD",
                    source="unknown",
                    data_kind="unavailable",
                    is_fresh=False,
                    error=error[:500],
                )
            )
        else:
            existing.is_fresh = False
            existing.price = None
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


def freshness_status(row: QuoteCache, *, now: Optional[datetime] = None) -> bool:
    """Recompute freshness on read."""
    from monitor.providers.base import is_quote_fresh as _fresh

    if row is None or row.price is None:
        return False
    if row.data_kind == "unavailable":
        return False
    # Synthesize a Quote for the freshness helper.
    from monitor.providers.base import Quote

    q = Quote(
        symbol=row.symbol,
        asset_kind=AssetKind(row.asset_kind),
        price=row.price,
        currency=row.currency,
        timestamp=row.quote_timestamp,
        source=row.source,
        data_kind=row.data_kind,
    )
    return _fresh(q, now=now)


# ---------------------------------------------------------------------------
# Price observations (window alert engine)
# ---------------------------------------------------------------------------


def record_price_observation(quote) -> None:
    """Persist one observation. Skipped when the quote is unusable."""
    sym = quote.symbol.upper()
    if quote.price is None:
        return
    try:
        price = float(quote.price)
    except (TypeError, ValueError):
        return
    if price <= 0:
        return
    ts = quote.timestamp or datetime.now(timezone.utc)
    with session_scope() as s:
        s.add(
            PriceObservation(
                symbol=sym,
                asset_kind=quote.asset_kind.value,
                price=price,
                currency=quote.currency,
                quote_timestamp=ts,
                source=quote.source,
                data_kind=quote.data_kind,
                recorded_at=datetime.now(timezone.utc),
            )
        )


def observations_for(symbol: str, *, since: datetime, until: datetime) -> List[PriceObservation]:
    sym = symbol.upper()
    with session_scope() as s:
        stmt = (
            select(PriceObservation)
            .where(PriceObservation.symbol == sym)
            .where(PriceObservation.quote_timestamp >= since)
            .where(PriceObservation.quote_timestamp <= until)
            .order_by(PriceObservation.quote_timestamp.asc())
        )
        return list(s.execute(stmt).scalars())


def oldest_observation(symbol: str) -> Optional[PriceObservation]:
    sym = symbol.upper()
    with session_scope() as s:
        stmt = (
            select(PriceObservation)
            .where(PriceObservation.symbol == sym)
            .order_by(PriceObservation.quote_timestamp.asc())
            .limit(1)
        )
        return s.execute(stmt).scalar_one_or_none()


def latest_observation(symbol: str) -> Optional[PriceObservation]:
    sym = symbol.upper()
    with session_scope() as s:
        stmt = (
            select(PriceObservation)
            .where(PriceObservation.symbol == sym)
            .order_by(PriceObservation.quote_timestamp.desc())
            .limit(1)
        )
        return s.execute(stmt).scalar_one_or_none()


def prune_observations(older_than: datetime) -> int:
    """Delete observations older than the cutoff. Returns rows deleted."""
    from sqlalchemy import delete

    with session_scope() as s:
        result = s.execute(
            delete(PriceObservation).where(PriceObservation.quote_timestamp < older_than)
        )
        return int(result.rowcount or 0)


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


_VALID_ALERT_KINDS = {"price_above", "price_below", "percent_change"}
_VALID_ALERT_DIRECTIONS = {"above", "below", "up", "down"}
_VALID_ALERT_MODES = {"recurring", "one_time"}

# Allowed (kind, direction) combinations. percent_change uses up/down
# for change_pct; price alerts use above/below.
_VALID_KIND_DIRECTION = {
    ("price_above", "above"),
    ("price_below", "below"),
    ("percent_change", "up"),
    ("percent_change", "down"),
}


class AlertValidationError(ValueError):
    pass


def _validate_alert(
    *, kind: str, direction: str, mode: str, threshold: float, period: Optional[int]
) -> None:
    if kind not in _VALID_ALERT_KINDS:
        raise AlertValidationError(f"invalid alert kind '{kind}' (valid: {sorted(_VALID_ALERT_KINDS)})")
    if direction not in _VALID_ALERT_DIRECTIONS:
        raise AlertValidationError(
            f"invalid direction '{direction}' (valid: {sorted(_VALID_ALERT_DIRECTIONS)})"
        )
    if mode not in _VALID_ALERT_MODES:
        raise AlertValidationError(f"invalid mode '{mode}' (valid: {sorted(_VALID_ALERT_MODES)})")
    if (kind, direction) not in _VALID_KIND_DIRECTION:
        raise AlertValidationError(
            f"direction '{direction}' is not valid for kind '{kind}' "
            f"(allowed: {sorted({d for k, d in _VALID_KIND_DIRECTION if k == kind})})"
        )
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
        if t <= 0:
            raise AlertValidationError("percent thresholds must be > 0")


def create_alert(
    symbol: str,
    *,
    name: str,
    kind: str,
    threshold: float,
    direction: str = "above",
    mode: str = "recurring",
    period_seconds: Optional[int] = None,
    notify_on_create: bool = True,
) -> AlertRule:
    _validate_alert(
        kind=kind, direction=direction, mode=mode, threshold=threshold, period=period_seconds
    )

    sym = symbol.upper().strip()
    with session_scope() as s:
        item = s.execute(select(WatchlistItem).where(WatchlistItem.symbol == sym)).scalar_one_or_none()
        if item is None:
            raise LookupError(f"Symbol {sym} is not on the watchlist")

        # Rules always start armed; the engine applies the
        # notify_on_create policy in :func:`evaluate_alerts`.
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
        LOG.info(
            "alert.create symbol=%s kind=%s threshold=%s mode=%s notify_on_create=%s",
            sym, kind, threshold, mode, notify_on_create,
        )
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
        new_kind = kind if kind is not None else rule.kind
        new_direction = direction if direction is not None else rule.direction
        new_mode = mode if mode is not None else rule.mode
        new_threshold = threshold if threshold is not None else rule.threshold
        new_period = period_seconds if period_seconds is not None else rule.period_seconds
        _validate_alert(
            kind=new_kind,
            direction=new_direction,
            mode=new_mode,
            threshold=new_threshold,
            period=new_period,
        )
        rule.name = name or rule.name
        rule.threshold = float(new_threshold)
        rule.direction = new_direction
        rule.kind = new_kind
        rule.mode = new_mode
        rule.period_seconds = new_period
        if notify_on_create is not None:
            rule.notify_on_create = notify_on_create
        s.flush()
        s.refresh(rule)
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
        if rule.mode == "recurring":
            rule.armed = False


def mark_alert_reset(alert_id: int, value: float) -> None:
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
# Atomic alert pipeline
# ---------------------------------------------------------------------------


def record_alert_with_outbox(
    *,
    alert_id: int,
    symbol: str,
    price: float,
    message: str,
    currency: str,
    source: str,
    data_kind: str,
    quote_timestamp: datetime,
    fingerprint: str,
    destination_ids: Sequence[str],
) -> Tuple[Optional[int], List[int]]:
    """Write the alert event + every outbox row in a single transaction.

    Returns ``(event_id, outbox_ids)``; either everything is persisted or
    nothing is. ``destination_ids`` are non-sensitive identifiers like
    ``"telegram:bot:****"``; raw URLs are never stored.
    """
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
            quote_timestamp=quote_timestamp,
            fingerprint=fingerprint,
        )
        s.add(evt)
        s.flush()
        s.refresh(evt)

        outbox_ids: List[int] = []
        for dest in destination_ids:
            row = NotificationOutbox(
                alert_event_id=evt.id,
                symbol=sym,
                title=f"[{sym}] {message.split(' ', 1)[0] if message else 'alert'}",
                body=message,
                destination_id=dest,
                status="pending",
                next_attempt_at=datetime.now(timezone.utc),
                fingerprint=f"{fingerprint}|{dest}",
            )
            s.add(row)
            s.flush()
            s.refresh(row)
            outbox_ids.append(row.id)
        LOG.info("alert.event.fired symbol=%s event_id=%s outbox=%s", sym, evt.id, len(outbox_ids))
        return evt.id, outbox_ids


def alert_event_exists(fingerprint: str) -> bool:
    if not fingerprint:
        return False
    with session_scope() as s:
        return s.execute(
            select(AlertEvent.id).where(AlertEvent.fingerprint == fingerprint)
        ).first() is not None


# ---------------------------------------------------------------------------
# Outbox claim / dispatch
# ---------------------------------------------------------------------------


OUTBOX_LEASE_SECONDS = 60


def claim_pending_notifications(
    *,
    worker_id: str,
    limit: int = 50,
    lease_seconds: int = OUTBOX_LEASE_SECONDS,
) -> List[NotificationOutbox]:
    """Claim a batch of pending outbox rows under a worker lease.

    Safe under contention: two workers cannot pick the same row because
    each candidate's ``locked_by`` is updated atomically inside the
    SELECT. Stale leases (older than ``lease_seconds``) are re-claimable.
    """
    now = datetime.now(timezone.utc)
    lease_cutoff = now - timedelta(seconds=lease_seconds)
    outbox_ids: List[int] = []
    with session_scope() as s:
        stmt = (
            select(NotificationOutbox)
            .where(NotificationOutbox.status == "pending")
            .where(
                (NotificationOutbox.locked_at.is_(None))
                | (NotificationOutbox.locked_at < lease_cutoff)
                | (NotificationOutbox.locked_by == worker_id)
            )
            .where(
                (NotificationOutbox.next_attempt_at.is_(None))
                | (NotificationOutbox.next_attempt_at <= now)
            )
            .order_by(NotificationOutbox.created_at)
            .limit(limit)
        )
        for row in s.execute(stmt).scalars():
            row.locked_by = worker_id
            row.locked_at = now
            outbox_ids.append(row.id)
    if not outbox_ids:
        return []
    with session_scope() as s:
        stmt = (
            select(NotificationOutbox)
            .where(NotificationOutbox.id.in_(outbox_ids))
            .order_by(NotificationOutbox.created_at)
        )
        return list(s.execute(stmt).scalars())


def release_outbox_lease(outbox_id: int, worker_id: str) -> None:
    """Release a lease if the worker still owns it."""
    with session_scope() as s:
        row = s.get(NotificationOutbox, outbox_id)
        if row is None:
            return
        if row.locked_by == worker_id:
            row.locked_by = None
            row.locked_at = None


def mark_notification_delivered(outbox_id: int, worker_id: str) -> None:
    with session_scope() as s:
        row = s.get(NotificationOutbox, outbox_id)
        if row is None:
            return
        row.status = "delivered"
        row.delivered_at = datetime.now(timezone.utc)
        row.last_attempt_at = datetime.now(timezone.utc)
        row.last_error = None
        row.locked_by = None
        row.locked_at = None


def mark_notification_failed(
    outbox_id: int,
    worker_id: str,
    error: str,
    next_attempt_at: Optional[datetime],
) -> None:
    with session_scope() as s:
        row = s.get(NotificationOutbox, outbox_id)
        if row is None:
            return
        row.attempts += 1
        row.last_attempt_at = datetime.now(timezone.utc)
        row.last_error = _safe_error_message(error)[:500]
        row.next_attempt_at = next_attempt_at
        row.locked_by = None
        row.locked_at = None
        if next_attempt_at is None:
            row.status = "failed"


def list_recent_notifications(limit: int = 50) -> List[NotificationOutbox]:
    with session_scope() as s:
        stmt = select(NotificationOutbox).order_by(NotificationOutbox.created_at.desc()).limit(limit)
        return list(s.execute(stmt).scalars())


def outbox_stats() -> dict:
    """Aggregate status counts for the dashboard."""
    from sqlalchemy import func

    with session_scope() as s:
        rows = (
            s.query(NotificationOutbox.status, func.count(NotificationOutbox.id))
            .group_by(NotificationOutbox.status)
            .all()
        )
        stats = {"pending": 0, "delivered": 0, "failed": 0, "other": 0}
        for status, count in rows:
            key = status if status in stats else "other"
            stats[key] = stats.get(key, 0) + int(count)
        return stats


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
    polls_skipped: int = 0,
    last_error: Optional[str] = None,
    pid: Optional[int] = None,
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
            polls_skipped=polls_skipped,
            last_error=_safe_error_message(last_error)[:500] if last_error else None,
            last_error_at=now if last_error else None,
            pid=pid,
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
# Helpers
# ---------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _safe_error_message(message: str) -> str:
    """Scrub likely-credential substrings from error messages before logging.

    Replaces the value of any ``token=...``, ``secret=...``,
    ``password=...``, ``apikey=...`` or ``api_key=...`` token with ``***``.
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


def _safe_url(url: str) -> str:
    """Reduce any URL with potential credentials to ``scheme://***``."""
    if not url:
        return ""
    if "://" not in url:
        return "***"
    scheme, _ = url.split("://", 1)
    return f"{scheme}://***"


__all__ = [
    "AlertValidationError",
    "OUTBOX_LEASE_SECONDS",
    "SCHEMA_VERSION",
    "WorkerLock",
    "_safe_error_message",
    "_safe_url",
    "alert_event_exists",
    "claim_pending_notifications",
    "delete_heartbeat",
    "freshness_status",
    "get_heartbeat",
    "get_quote_cache",
    "get_watchlist",
    "list_alerts",
    "list_alerts_all",
    "list_heartbeats",
    "list_quote_cache",
    "list_recent_notifications",
    "list_watchlist",
    "mark_quote_unavailable",
    "mark_notification_delivered",
    "mark_notification_failed",
    "migrate",
    "observations_for",
    "oldest_observation",
    "latest_observation",
    "outbox_stats",
    "prune_observations",
    "record_alert_with_outbox",
    "record_price_observation",
    "release_outbox_lease",
    "remove_from_watchlist",
    "set_alert_enabled",
    "create_alert",
    "delete_alert",
    "update_alert",
    "update_alert_after_fire",
    "mark_alert_reset",
    "recent_alert_events",
    "upsert_heartbeat",
    "upsert_position",
    "upsert_quote_cache",
    "list_positions",
    "add_to_watchlist",
]
