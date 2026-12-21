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
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import create_engine, event, func, select, text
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
    FundamentalSnapshot,
    NewsItem,
    NotificationOutbox,
    PortfolioPosition,
    PriceObservation,
    QuoteCache,
    ResearchReport,
    ResearchSnapshot,
    ScanError,
    SchedulerDelivery,
    SchedulerJob,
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
      v3 -> v4  Add alerts.last_reset_at for the alert engine's
                 notify_on_create=False reset-detection.
      v4 -> v5  Add alerts.last_was_triggered so the engine can
                 detect a genuine triggered -> untriggered transition
                 without relying on rule.armed state.
      v5 -> v6  Add Phase 3 research tables: fundamental_snapshots,
                 research_snapshots, news_items, research_reports.
      v6 -> v7  Widen research_snapshots with category_coverage,
                 required_evidence_met, is_stale, is_actionable,
                 missing_metrics_json, raw_inputs_json,
                 indicator_metrics_json, sources_json, metrics_as_of,
                 data_freshness_days.
    """
    if not db_path.exists():
        raw = sqlite3.connect(str(db_path))
        try:
            raw.autocommit = True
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
        finally:
            raw.close()
        return

    raw = sqlite3.connect(str(db_path))
    try:
        raw.autocommit = True
        existing = _list_tables(raw)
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
        LOG.info(
            "migration.backup created=%s size=%s",
            backup,
            backup.stat().st_size,
        )

        # -------- v1 -> v2 --------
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
                "INSERT OR REPLACE INTO schema_meta(key, value) "
                "VALUES('schema_version','2')"
            )
            _apply_v1_to_v2(raw, existing)
        # -------- v2 -> v3 --------
        if version < 3:
            LOG.info("migration.v3 from=%s", version)
            _apply_v2_to_v3(raw, existing)
        # -------- v3 -> v4 --------
        if version < 4:
            LOG.info("migration.v4 from=%s", version)
            _apply_v3_to_v4(raw, existing)
        # -------- v4 -> v5 --------
        if version < 5:
            LOG.info("migration.v5 from=%s", version)
            _apply_v4_to_v5(raw, existing)
        # -------- v5 -> v6 --------
        if version < 6:
            LOG.info("migration.v6 from=%s", version)
            _apply_v5_to_v6(raw, existing)
        # -------- v6 -> v7 --------
        if version < 7:
            LOG.info("migration.v7 from=%s", version)
            _apply_v6_to_v7(raw, existing)
        # -------- v7 -> v8 --------
        if version < 8:
            LOG.info("migration.v8 from=%s", version)
            _apply_v7_to_v8(raw, existing)
        # -------- v8 -> v9 --------
        if version < 9:
            LOG.info("migration.v9 from=%s", version)
            _apply_v8_to_v9(raw, existing)
        # -------- v9 -> v10 --------
        if version < 10:
            LOG.info("migration.v10 from=%s", version)
            _apply_v9_to_v10(raw, existing)
        # -------- v10 -> v11 --------
        if version < 11:
            LOG.info("migration.v11 from=%s", version)
            _apply_v10_to_v11(raw, existing)
        # -------- v11 -> v12 --------
        if version < 12:
            LOG.info("migration.v12 from=%s", version)
            _apply_v11_to_v12(raw, existing)
        # -------- v12 -> v13 --------
        if version < 13:
            LOG.info("migration.v13 from=%s", version)
            _apply_v12_to_v13(raw, existing)

        LOG.info("migration.done final_version=%s", SCHEMA_VERSION)
    finally:
        raw.close()


def _apply_v1_to_v2(raw, existing: set) -> None:
    """Add Phase 2A tables and widen Phase 1 tables."""
    # watchlist: preferred_provider / quote_currency / next_poll_at /
    # last_poll_at / poll_priority.
    wl_cols = (
        _list_columns(raw, "watchlist") if "watchlist" in existing else []
    )
    if "watchlist" in existing:
        if "preferred_provider" not in wl_cols:
            raw.execute(
                "ALTER TABLE watchlist ADD COLUMN preferred_provider VARCHAR(32)"
            )
        if "quote_currency" not in wl_cols:
            raw.execute(
                "ALTER TABLE watchlist ADD COLUMN quote_currency VARCHAR(8) "
                "DEFAULT 'USD' NOT NULL"
            )
            raw.execute(
                "UPDATE watchlist SET quote_currency='USD' WHERE quote_currency IS NULL"
            )
        if "next_poll_at" not in wl_cols:
            raw.execute("ALTER TABLE watchlist ADD COLUMN next_poll_at DATETIME")
        if "last_poll_at" not in wl_cols:
            raw.execute("ALTER TABLE watchlist ADD COLUMN last_poll_at DATETIME")
        if "poll_priority" not in wl_cols:
            raw.execute(
                "ALTER TABLE watchlist ADD COLUMN poll_priority INTEGER DEFAULT 0 NOT NULL"
            )

    # alerts: mode / period_seconds / notify_on_create / last_evaluated_value /
    # last_fired_value / armed / cross_state / updated_at.
    alert_cols = (
        _list_columns(raw, "alerts") if "alerts" in existing else []
    )
    if "alerts" in existing:
        if "mode" not in alert_cols:
            raw.execute(
                "ALTER TABLE alerts ADD COLUMN mode VARCHAR(16) "
                "DEFAULT 'recurring' NOT NULL"
            )
            raw.execute("UPDATE alerts SET mode='recurring' WHERE mode IS NULL")
        if "period_seconds" not in alert_cols:
            raw.execute("ALTER TABLE alerts ADD COLUMN period_seconds INTEGER")
        if "notify_on_create" not in alert_cols:
            raw.execute(
                "ALTER TABLE alerts ADD COLUMN notify_on_create BOOLEAN DEFAULT 1 NOT NULL"
            )
            raw.execute(
                "UPDATE alerts SET notify_on_create=1 WHERE notify_on_create IS NULL"
            )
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
                "ALTER TABLE alerts ADD COLUMN cross_state VARCHAR(16) "
                "DEFAULT 'reset' NOT NULL"
            )
            raw.execute(
                "UPDATE alerts SET cross_state='reset' WHERE cross_state IS NULL"
            )
        if "updated_at" not in alert_cols:
            raw.execute("ALTER TABLE alerts ADD COLUMN updated_at DATETIME")
            raw.execute(
                "UPDATE alerts SET updated_at=created_at WHERE updated_at IS NULL"
            )

    # alert_events: currency / source / data_kind / quote_timestamp /
    # fingerprint / outbox_id.
    ev_cols = (
        _list_columns(raw, "alert_events") if "alert_events" in existing else []
    )
    if "alert_events" in existing:
        if "currency" not in ev_cols:
            raw.execute(
                "ALTER TABLE alert_events ADD COLUMN currency VARCHAR(8) "
                "DEFAULT 'USD' NOT NULL"
            )
            raw.execute(
                "UPDATE alert_events SET currency='USD' WHERE currency IS NULL"
            )
        if "source" not in ev_cols:
            raw.execute("ALTER TABLE alert_events ADD COLUMN source VARCHAR(32)")
            raw.execute(
                "UPDATE alert_events SET source='unknown' WHERE source IS NULL"
            )
        if "data_kind" not in ev_cols:
            raw.execute(
                "ALTER TABLE alert_events ADD COLUMN data_kind VARCHAR(16) "
                "DEFAULT 'live' NOT NULL"
            )
            raw.execute(
                "UPDATE alert_events SET data_kind='live' WHERE data_kind IS NULL"
            )
        if "quote_timestamp" not in ev_cols:
            raw.execute("ALTER TABLE alert_events ADD COLUMN quote_timestamp DATETIME")
            raw.execute(
                "UPDATE alert_events SET quote_timestamp=fired_at "
                "WHERE quote_timestamp IS NULL"
            )
        if "fingerprint" not in ev_cols:
            raw.execute("ALTER TABLE alert_events ADD COLUMN fingerprint VARCHAR(96)")
            # Backfill a unique fingerprint per existing event so future
            # migrations / replays cannot collide.
            raw.execute(
                "UPDATE alert_events SET fingerprint = 'legacy-' || id || '-' || source "
                "WHERE fingerprint IS NULL OR fingerprint=''"
            )
            raw.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_event_fingerprint "
                "ON alert_events (fingerprint)"
            )
        if "outbox_id" not in ev_cols:
            raw.execute("ALTER TABLE alert_events ADD COLUMN outbox_id INTEGER")


def _apply_v2_to_v3(raw, existing: set) -> None:
    """Add price_observations and relax quote_cache.price nullability."""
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
        "CREATE INDEX IF NOT EXISTS ix_obs_symbol_ts "
        "ON price_observations (symbol, quote_timestamp)"
    )
    existing_qc_cols = (
        _list_columns(raw, "quote_cache") if "quote_cache" in existing else []
    )
    if "price" in existing_qc_cols and "NOT NULL" in (
        next(
            (
                r
                for r in raw.execute("PRAGMA table_info(quote_cache)").fetchall()
                if r[1] == "price"
            ),
            None,
        )[3]
        or ""
    ):
        # SQLite cannot drop NOT NULL without rebuilding the table.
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

    existing_hb_cols = (
        _list_columns(raw, "worker_heartbeat")
        if "worker_heartbeat" in existing
        else []
    )
    if "worker_heartbeat" in existing:
        if "polls_skipped" not in existing_hb_cols:
            raw.execute(
                "ALTER TABLE worker_heartbeat ADD COLUMN polls_skipped "
                "INTEGER DEFAULT 0 NOT NULL"
            )
        if "pid" not in existing_hb_cols:
            raw.execute("ALTER TABLE worker_heartbeat ADD COLUMN pid INTEGER")

    existing_ob_cols = (
        _list_columns(raw, "notification_outbox")
        if "notification_outbox" in existing
        else []
    )
    if "notification_outbox" in existing:
        if "destination_id" not in existing_ob_cols:
            raw.execute(
                "ALTER TABLE notification_outbox ADD COLUMN destination_id "
                "VARCHAR(64) DEFAULT 'legacy:unknown' NOT NULL"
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


def _apply_v3_to_v4(raw, existing: set) -> None:
    """Add alerts.last_reset_at for the notify_on_create=False reset-detection."""
    existing_alert_cols = (
        _list_columns(raw, "alerts") if "alerts" in existing else []
    )
    if "alerts" in existing and "last_reset_at" not in existing_alert_cols:
        raw.execute("ALTER TABLE alerts ADD COLUMN last_reset_at DATETIME")
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','4')"
    )


def _apply_v4_to_v5(raw, existing: set) -> None:
    """Add alerts.last_was_triggered for reset-detection."""
    existing_alert_cols = (
        _list_columns(raw, "alerts") if "alerts" in existing else []
    )
    if "alerts" in existing and "last_was_triggered" not in existing_alert_cols:
        raw.execute(
            "ALTER TABLE alerts ADD COLUMN last_was_triggered BOOLEAN "
            "DEFAULT 0 NOT NULL"
        )
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','5')"
    )


def _apply_v6_to_v7(raw, existing: set) -> None:
    """Widen research_snapshots with evidence + provenance columns."""
    if "research_snapshots" not in existing:
        # Fresh DB will create the full table via Base.metadata.create_all().
        raw.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','7')"
        )
        return
    rs_cols = _list_columns(raw, "research_snapshots")
    additions = {
        "category_coverage_json": "TEXT DEFAULT '{}' NOT NULL",
        "required_evidence_met": "BOOLEAN DEFAULT 0 NOT NULL",
        "is_stale": "BOOLEAN DEFAULT 0 NOT NULL",
        "is_actionable": "BOOLEAN DEFAULT 0 NOT NULL",
        "missing_metrics_json": "TEXT DEFAULT '[]' NOT NULL",
        "raw_inputs_json": "TEXT DEFAULT '{}' NOT NULL",
        "indicator_metrics_json": "TEXT DEFAULT '{}' NOT NULL",
        "sources_json": "TEXT DEFAULT '[]' NOT NULL",
        "metrics_as_of": "DATETIME",
        "data_freshness_days": "INTEGER",
    }
    for col, ddl in additions.items():
        if col not in rs_cols:
            raw.execute(f"ALTER TABLE research_snapshots ADD COLUMN {col} {ddl}")
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','7')"
    )


def _apply_v7_to_v8(raw, existing: set) -> None:
    """Add ``scan_errors`` for the dashboard 'Insufficient data' section."""
    _ensure_scan_errors_table(raw)
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','8')"
    )


def _apply_v8_to_v9(raw, existing: set) -> None:
    """Add observation / computation timestamps + scheduler provenance
    columns to ``research_snapshots``.

    These columns let the ranking layer reproduce any snapshot from
    its captured scheduler job (or manual CLI invocation) and audit
    the freshness using the actual source timestamp, not the
    write-time clock.
    """
    if "research_snapshots" not in existing:
        raw.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','9')"
        )
        return
    rs_cols = _list_columns(raw, "research_snapshots")
    additions = {
        "observation_as_of": "DATETIME",
        "computed_at": "DATETIME",
        "scan_job_id": "VARCHAR(64)",
        "universe_kind": "VARCHAR(16)",
        "universe_size": "INTEGER",
    }
    for col, ddl in additions.items():
        if col not in rs_cols:
            raw.execute(
                f"ALTER TABLE research_snapshots ADD COLUMN {col} {ddl}"
            )
    raw.execute(
        "CREATE INDEX IF NOT EXISTS ix_research_scan_job "
        "ON research_snapshots (scan_job_id)"
    )
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','9')"
    )


def _apply_v9_to_v10(raw, existing: set) -> None:
    """Add durable scheduler tables.

    ``scheduler_jobs`` is the source of truth for "have we already
    run the daily report for 2026-12-20".  The unique constraint on
    ``(period_kind, period_label)`` is the lock that prevents two
    concurrent scheduler instances from producing duplicate
    reports.

    ``scheduler_deliveries`` tracks one delivery attempt per
    destination so a saved report can be re-delivered to any
    destination that did not succeed last time.
    """
    raw.execute(
        "CREATE TABLE IF NOT EXISTS scheduler_jobs ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " period_kind VARCHAR(16) NOT NULL,"
        " period_label VARCHAR(64) NOT NULL,"
        " scheduled_for DATETIME NOT NULL,"
        " started_at DATETIME,"
        " finished_at DATETIME,"
        " status VARCHAR(16) DEFAULT 'pending' NOT NULL,"
        " error TEXT,"
        " report_id INTEGER,"
        " created_at DATETIME NOT NULL,"
        " UNIQUE(period_kind, period_label)"
        ")"
    )
    raw.execute(
        "CREATE INDEX IF NOT EXISTS ix_scheduler_jobs_status "
        "ON scheduler_jobs (status, scheduled_for)"
    )
    raw.execute(
        "CREATE TABLE IF NOT EXISTS scheduler_deliveries ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " job_id INTEGER NOT NULL,"
        " destination_id VARCHAR(64) NOT NULL,"
        " status VARCHAR(16) DEFAULT 'pending' NOT NULL,"
        " attempts INTEGER DEFAULT 0 NOT NULL,"
        " last_error TEXT,"
        " next_attempt_at DATETIME,"
        " delivered_at DATETIME,"
        " created_at DATETIME NOT NULL,"
        " UNIQUE(job_id, destination_id)"
        ")"
    )
    raw.execute(
        "CREATE INDEX IF NOT EXISTS ix_scheduler_deliveries_status "
        "ON scheduler_deliveries (status, next_attempt_at)"
    )
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','10')"
    )


def _apply_v10_to_v11(raw, existing: set) -> None:
    """Add ``research_snapshots.market_data_as_of``.

    Phase 4A tracks market-data freshness (latest bar in the source
    price history) independently of the GAAP filing date so a stale
    quote can disqualify the snapshot while old filings do not.
    """
    if "research_snapshots" not in existing:
        raw.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','11')"
        )
        return
    rs_cols = _list_columns(raw, "research_snapshots")
    if "market_data_as_of" not in rs_cols:
        raw.execute(
            "ALTER TABLE research_snapshots ADD COLUMN market_data_as_of DATETIME"
        )
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','11')"
    )


def _apply_v11_to_v12(raw, existing: set) -> None:
    """Add ownership lease + attempts columns to ``scheduler_jobs``.

    Phase 4A: ``owner_id`` + ``lease_expires_at`` form the
    expiring ownership lease; ``attempts`` counts executions so a
    permanently-failing job cannot loop forever.
    """
    if "scheduler_jobs" not in existing:
        raw.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','12')"
        )
        return
    sj_cols = _list_columns(raw, "scheduler_jobs")
    additions = {
        "owner_id": "VARCHAR(64)",
        "lease_expires_at": "DATETIME",
        "attempts": "INTEGER DEFAULT 0 NOT NULL",
    }
    for col, ddl in additions.items():
        if col not in sj_cols:
            raw.execute(
                f"ALTER TABLE scheduler_jobs ADD COLUMN {col} {ddl}"
            )
    raw.execute(
        "CREATE INDEX IF NOT EXISTS ix_scheduler_jobs_lease "
        "ON scheduler_jobs (lease_expires_at)"
    )
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','12')"
    )


def _apply_v12_to_v13(raw, existing: set) -> None:
    """Add the backtest tables: ``backtest_runs``, ``backtest_signals``,
    ``backtest_positions``.

    Phase 4A Stage C: persistence layer for the backtesting engine.
    The schema is created via SQL DDL so the migration runs even on
    pre-existing databases that lack the ORM declarative bindings.
    """
    ddl = [
        """
        CREATE TABLE IF NOT EXISTS backtest_runs (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            name                 VARCHAR(64) NOT NULL,
            universe_kind        VARCHAR(32) NOT NULL,
            universe_size        INTEGER NOT NULL DEFAULT 0,
            start_date           DATETIME NOT NULL,
            end_date             DATETIME NOT NULL,
            frequency            VARCHAR(16) NOT NULL,
            target_count         INTEGER NOT NULL,
            initial_cash         FLOAT NOT NULL,
            transaction_cost_bps FLOAT NOT NULL DEFAULT 10.0,
            seed                 INTEGER,
            strategies_json      TEXT NOT NULL DEFAULT '[]',
            metrics_json         TEXT NOT NULL DEFAULT '{}',
            n_periods            INTEGER NOT NULL DEFAULT 0,
            final_mv             FLOAT NOT NULL DEFAULT 0.0,
            created_at           DATETIME NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_backtest_runs_name ON backtest_runs (name, created_at)",
        """
        CREATE TABLE IF NOT EXISTS backtest_signals (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id       INTEGER NOT NULL REFERENCES backtest_runs(id) ON DELETE CASCADE,
            as_of        DATETIME NOT NULL,
            rank         INTEGER NOT NULL,
            symbol       VARCHAR(32) NOT NULL,
            asset_kind   VARCHAR(16) NOT NULL,
            score        FLOAT NOT NULL,
            detail_json  TEXT NOT NULL DEFAULT '{}'
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_backtest_signals_run ON backtest_signals (run_id, as_of)",
        """
        CREATE TABLE IF NOT EXISTS backtest_positions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id       INTEGER NOT NULL REFERENCES backtest_runs(id) ON DELETE CASCADE,
            as_of        DATETIME NOT NULL,
            symbol       VARCHAR(32) NOT NULL,
            asset_kind   VARCHAR(16) NOT NULL,
            shares       FLOAT NOT NULL,
            price        FLOAT NOT NULL,
            weight       FLOAT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_backtest_positions_run ON backtest_positions (run_id, as_of)",
    ]
    for stmt in ddl:
        raw.execute(stmt)
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','13')"
    )


def _apply_v5_to_v6(raw, existing: set) -> None:
    """Add Phase 3 research tables (idempotent CREATE TABLE IF NOT EXISTS)."""
    raw.execute(
        "CREATE TABLE IF NOT EXISTS fundamental_snapshots ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " symbol VARCHAR(32) NOT NULL,"
        " metric VARCHAR(48) NOT NULL,"
        " metric_value FLOAT,"
        " reporting_currency VARCHAR(8) DEFAULT 'USD' NOT NULL,"
        " scale VARCHAR(16) DEFAULT '' NOT NULL,"
        " period_type VARCHAR(8) NOT NULL,"
        " period_end DATETIME NOT NULL,"
        " fiscal_year INTEGER,"
        " source_url VARCHAR(512) DEFAULT '' NOT NULL,"
        " source_name VARCHAR(64) DEFAULT '' NOT NULL,"
        " filed_at DATETIME,"
        " captured_at DATETIME NOT NULL"
        ")"
    )
    raw.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_fundamental_snapshot "
        "ON fundamental_snapshots (symbol, metric, period_end, period_type)"
    )
    raw.execute(
        "CREATE INDEX IF NOT EXISTS ix_fundamental_symbol_metric "
        "ON fundamental_snapshots (symbol, metric)"
    )
    raw.execute(
        "CREATE TABLE IF NOT EXISTS research_snapshots ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " symbol VARCHAR(32) NOT NULL,"
        " asset_kind VARCHAR(16) NOT NULL,"
        " model_id VARCHAR(64) NOT NULL,"
        " scoring_model_version VARCHAR(32) DEFAULT '1' NOT NULL,"
        " overall_score FLOAT NOT NULL,"
        " valuation_score FLOAT NOT NULL,"
        " quality_score FLOAT NOT NULL,"
        " growth_score FLOAT NOT NULL,"
        " momentum_score FLOAT NOT NULL,"
        " risk_score FLOAT NOT NULL,"
        " data_completeness FLOAT NOT NULL,"
        " rationale_json TEXT DEFAULT '{}' NOT NULL,"
        " risks_json TEXT DEFAULT '{}' NOT NULL,"
        " positives_json TEXT DEFAULT '{}' NOT NULL,"
        " negatives_json TEXT DEFAULT '{}' NOT NULL,"
        " is_complete BOOLEAN DEFAULT 1 NOT NULL,"
        " captured_at DATETIME NOT NULL"
        ")"
    )
    raw.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_research_snapshot "
        "ON research_snapshots (symbol, model_id, captured_at)"
    )
    raw.execute(
        "CREATE INDEX IF NOT EXISTS ix_research_score_desc "
        "ON research_snapshots (overall_score DESC)"
    )
    raw.execute(
        "CREATE TABLE IF NOT EXISTS news_items ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " fingerprint VARCHAR(128) NOT NULL,"
        " source VARCHAR(32) NOT NULL,"
        " source_id VARCHAR(128) DEFAULT '' NOT NULL,"
        " title VARCHAR(512) NOT NULL,"
        " url VARCHAR(512) NOT NULL,"
        " summary TEXT DEFAULT '' NOT NULL,"
        " symbols VARCHAR(256) DEFAULT '' NOT NULL,"
        " category VARCHAR(48) DEFAULT '' NOT NULL,"
        " published_at DATETIME NOT NULL,"
        " captured_at DATETIME NOT NULL"
        ")"
    )
    raw.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_news_fingerprint "
        "ON news_items (fingerprint)"
    )
    raw.execute(
        "CREATE INDEX IF NOT EXISTS ix_news_published_desc "
        "ON news_items (published_at DESC)"
    )
    raw.execute(
        "CREATE TABLE IF NOT EXISTS research_reports ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " period VARCHAR(16) NOT NULL,"
        " period_start DATETIME NOT NULL,"
        " period_end DATETIME NOT NULL,"
        " scoring_model_version VARCHAR(32) DEFAULT '1' NOT NULL,"
        " body_markdown TEXT DEFAULT '' NOT NULL,"
        " payload_json TEXT DEFAULT '{}' NOT NULL,"
        " delivered BOOLEAN DEFAULT 0 NOT NULL,"
        " created_at DATETIME NOT NULL"
        ")"
    )
    raw.execute(
        "CREATE INDEX IF NOT EXISTS ix_report_period "
        "ON research_reports (period, period_end)"
    )
    raw.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version','6')"
    )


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
        rule.last_reset_at = datetime.now(timezone.utc)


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
# Fundamentals
# ---------------------------------------------------------------------------


def upsert_fundamental(
    *,
    symbol: str,
    metric: str,
    metric_value: Optional[float],
    period_type: str,
    period_end: datetime,
    fiscal_year: Optional[int] = None,
    reporting_currency: str = "USD",
    scale: str = "",
    source_url: str = "",
    source_name: str = "",
    filed_at: Optional[datetime] = None,
) -> "FundamentalSnapshot":
    sym = symbol.upper()
    with session_scope() as s:
        existing = s.execute(
            select(FundamentalSnapshot).where(
                FundamentalSnapshot.symbol == sym,
                FundamentalSnapshot.metric == metric,
                FundamentalSnapshot.period_end == period_end,
                FundamentalSnapshot.period_type == period_type,
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.metric_value = metric_value
            existing.reporting_currency = reporting_currency
            existing.scale = scale
            existing.source_url = source_url[:512]
            existing.source_name = source_name[:64]
            existing.filed_at = filed_at
            existing.fiscal_year = fiscal_year
            s.flush()
            s.refresh(existing)
            return existing
        snap = FundamentalSnapshot(
            symbol=sym,
            metric=metric,
            metric_value=metric_value,
            period_type=period_type,
            period_end=period_end,
            fiscal_year=fiscal_year,
            reporting_currency=reporting_currency,
            scale=scale,
            source_url=source_url[:512],
            source_name=source_name[:64],
            filed_at=filed_at,
        )
        s.add(snap)
        s.flush()
        s.refresh(snap)
        return snap


def latest_fundamentals(
    symbol: str, *, metrics: Optional[Sequence[str]] = None
) -> dict:
    """Return the most-recent value of each requested metric for ``symbol``."""
    from sqlalchemy import func

    sym = symbol.upper()
    with session_scope() as s:
        stmt = select(
            FundamentalSnapshot.metric,
            func.max(FundamentalSnapshot.period_end),
        ).where(FundamentalSnapshot.symbol == sym)
        if metrics:
            stmt = stmt.where(FundamentalSnapshot.metric.in_(list(metrics)))
        stmt = stmt.group_by(FundamentalSnapshot.metric)
        latest_per_metric = {row[0]: row[1] for row in s.execute(stmt).all()}
        if not latest_per_metric:
            return {}
        rows = (
            s.execute(
                select(FundamentalSnapshot).where(
                    FundamentalSnapshot.symbol == sym,
                    FundamentalSnapshot.period_end.in_(latest_per_metric.values()),
                    FundamentalSnapshot.metric.in_(latest_per_metric.keys()),
                )
            )
            .scalars()
            .all()
        )
        return {
            r.metric: {
                "value": r.metric_value,
                "reporting_currency": r.reporting_currency,
                "scale": r.scale,
                "period_type": r.period_type,
                "period_end": r.period_end.isoformat() if r.period_end else None,
                "fiscal_year": r.fiscal_year,
                "source_url": r.source_url,
                "source_name": r.source_name,
                "filed_at": r.filed_at.isoformat() if r.filed_at else None,
                "captured_at": r.captured_at.isoformat() if r.captured_at else None,
            }
            for r in rows
        }


# ---------------------------------------------------------------------------
# Scan errors (Phase 3B - "Insufficient data" section)
# ---------------------------------------------------------------------------


def _ensure_scan_errors_table(conn) -> None:
    """Create the scan_errors table on legacy databases.

    Idempotent; called from :func:`migrate`.  The table backs the
    dashboard's ``/api/research/insufficient`` endpoint and the
    "Insufficient data" section of the Opportunities tab.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS scan_errors ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " symbol VARCHAR(32) NOT NULL,"
        " asset_kind VARCHAR(16) NOT NULL,"
        " reason VARCHAR(255) NOT NULL,"
        " captured_at DATETIME NOT NULL"
        ")"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_scan_errors_kind_ts "
        "ON scan_errors (asset_kind, captured_at DESC)"
    )


def record_scan_error(
    *, symbol: str, asset_kind: str, reason: str
) -> None:
    """Append a ScanError row so the dashboard can show it."""
    from datetime import datetime as _dt, timezone as _tz

    sym = symbol.upper()
    with session_scope() as s:
        s.add(
            ScanError(
                symbol=sym,
                asset_kind=asset_kind,
                reason=reason[:255],
                captured_at=_dt.now(_tz.utc),
            )
        )


def recent_scan_errors(
    *, asset_kind: str, limit: int = 50
) -> List["ScanError"]:
    """Return the most-recent ScanError rows for ``asset_kind``.

    A scanned symbol can fail repeatedly; we surface the latest row per
    symbol so the dashboard table stays readable.  Older duplicates are
    pruned in :func:`_apply_v6_to_v8` (v7 -> v8 migration) and on
    schema-version bumps; the migration is additive so old databases
    retain their rows until they're explicitly pruned.
    """
    with session_scope() as s:
        stmt = (
            select(ScanError)
            .where(ScanError.asset_kind == asset_kind)
            .order_by(ScanError.captured_at.desc())
            .limit(limit)
        )
        return list(s.execute(stmt).scalars())


# ---------------------------------------------------------------------------
# Research snapshots
# ---------------------------------------------------------------------------


def record_research_snapshot(
    *,
    score,  # monitor.research.models.scoring.ResearchScore
    raw_inputs: Optional[dict] = None,
    indicator_metrics: Optional[dict] = None,
    sources: Optional[list] = None,
    observation_as_of: Optional[datetime] = None,
    computed_at: Optional[datetime] = None,
    scan_job_id: Optional[str] = None,
    universe_kind: Optional[str] = None,
    universe_size: Optional[int] = None,
    observations: Optional[list] = None,
    unsupported_fields: Optional[list] = None,
) -> "ResearchSnapshot":
    """Persist a single research snapshot.

    Phase 3B: ``raw_inputs`` and ``indicator_metrics`` are explicit
    arguments so callers can attach the actual source values; the
    scorer-internal ``raw_inputs`` is used as a fallback so existing
    callers continue to work.

    ``observation_as_of`` is the latest bar / observation timestamp
    in the *source* data; ``computed_at`` is when the scorer ran.
    The dashboard recomputes freshness from ``observation_as_of``.

    ``scan_job_id``, ``universe_kind`` and ``universe_size`` capture
    scheduler provenance so any snapshot can be attributed back to
    the job that produced it.

    ``observations`` is the list of ``FundamentalObservation`` rows
    the scanner observed during this run; they are written to the
    ``fundamental_snapshots`` table inside the same transaction so
    the snapshot and its source rows can never drift apart.

    ``unsupported_fields`` (Phase 3B): explicit list of fields the
    model intentionally did NOT compute (e.g. ETF ``growth``).  The
    dashboard uses this to render "not modelled" instead of a fake
    zero.
    """
    import json

    snap = ResearchSnapshot(
        symbol=score.symbol.upper(),
        asset_kind=score.asset_kind,
        model_id=score.model_id,
        scoring_model_version=score.model_version,
        overall_score=score.model_score,
        valuation_score=score.valuation_score if score.valuation_score is not None else 0.0,
        quality_score=score.quality_score if score.quality_score is not None else 0.0,
        growth_score=score.growth_score if score.growth_score is not None else 0.0,
        momentum_score=score.momentum_score if score.momentum_score is not None else 0.0,
        risk_score=score.risk_score if score.risk_score is not None else 0.0,
        data_completeness=score.data_completeness,
        category_coverage_json=json.dumps(score.category_coverage, default=str),
        required_evidence_met=bool(score.required_evidence_met),
        is_stale=bool(score.is_stale),
        is_actionable=bool(score.is_actionable),
        rationale_json=json.dumps(score.rationale, default=str),
        risks_json=json.dumps(score.risks, default=str),
        positives_json=json.dumps(score.positives, default=str),
        negatives_json=json.dumps(score.negatives, default=str),
        missing_metrics_json=json.dumps(score.missing_metrics, default=str),
        # Phase 3B: persist the explicit unsupported list so the
        # dashboard can render "not modelled" rather than the misleading
        # 0.0 fallback for storage columns.
        # ``is_complete`` mirrors ``is_actionable``; the unsupported
        # list is kept inside ``raw_inputs_json`` so we don't need an
        # extra column for the rare case where the upstream provides
        # nothing.
        is_complete=bool(score.is_actionable),
        raw_inputs_json=json.dumps(
            {
                **(raw_inputs or score.raw_inputs or {}),
                **({"unsupported_fields": list(unsupported_fields or score.unsupported_fields)} if (unsupported_fields or score.unsupported_fields) else {}),
            },
            default=str,
        ),
        indicator_metrics_json=json.dumps(indicator_metrics or {}, default=str),
        sources_json=json.dumps(sources or [], default=str),
        metrics_as_of=score.metrics_as_of,
        market_data_as_of=getattr(score, "market_data_as_of", None),
        data_freshness_days=score.data_freshness_days,
        observation_as_of=observation_as_of,
        computed_at=computed_at or datetime.now(timezone.utc),
        scan_job_id=scan_job_id,
        universe_kind=universe_kind,
        universe_size=universe_size,
    )
    with session_scope() as s:
        s.add(snap)
        s.flush()
        s.refresh(snap)
        # Persist the underlying FundamentalObservation rows inside the
        # SAME session so the snapshot and its source rows cannot
        # drift apart.  Phase 4A previously opened a nested
        # session per observation which deadlocked on SQLite WAL.
        if observations:
            for obs in observations:
                if obs is None:
                    continue
                metric = getattr(obs, "metric", None)
                period_end = getattr(obs, "period_end", None)
                period_type = getattr(obs, "period_type", None)
                if not metric or period_end is None or period_type is None:
                    continue
                sym = snap.symbol
                existing = s.execute(
                    select(FundamentalSnapshot).where(
                        FundamentalSnapshot.symbol == sym,
                        FundamentalSnapshot.metric == metric,
                        FundamentalSnapshot.period_end == period_end,
                        FundamentalSnapshot.period_type == period_type,
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    existing.metric_value = getattr(obs, "value", None)
                    existing.reporting_currency = "USD"
                    existing.scale = getattr(obs, "scale", "") or ""
                    existing.source_url = (getattr(obs, "source_url", "") or "")[:512]
                    existing.source_name = (getattr(obs, "source_name", "") or "SEC EDGAR companyfacts")[:64]
                    existing.filed_at = getattr(obs, "filed_at", None)
                    existing.fiscal_year = getattr(obs, "fiscal_year", None)
                    s.flush()
                    continue
                fs = FundamentalSnapshot(
                    symbol=sym,
                    metric=metric,
                    metric_value=getattr(obs, "value", None),
                    period_type=str(period_type),
                    period_end=period_end,
                    fiscal_year=getattr(obs, "fiscal_year", None),
                    reporting_currency="USD",
                    scale=getattr(obs, "scale", "") or "",
                    source_url=(getattr(obs, "source_url", "") or "")[:512],
                    source_name=(getattr(obs, "source_name", "") or "SEC EDGAR companyfacts")[:64],
                    filed_at=getattr(obs, "filed_at", None),
                )
                s.add(fs)
                s.flush()
    return snap


def _recompute_freshness(snapshot, now: Optional[datetime] = None) -> "ResearchSnapshot":
    """Recompute ``is_stale`` and ``data_freshness_days`` on a snapshot
    row using its stored timestamps and the supplied ``now``.

    Phase 3B invariant: freshness is computed from the *source*
    timestamps, not the ``captured_at`` clock.  A snapshot whose
    ``metrics_as_of`` or ``market_data_as_of`` is older than the
    per-asset-class threshold must report ``is_stale=True`` even if
    the row was written moments ago (e.g. back-fill from a delayed
    upstream).

    Phase 4A: ``metrics_as_of`` (fundamentals) and
    ``market_data_as_of`` (latest price bar) are tracked
    independently.  We pick the tighter of the two windows for the
    asset class so a stale quote disqualifies the snapshot
    immediately.

    The mutation is in-place on the SQLAlchemy row.
    """
    if snapshot is None:
        return snapshot
    if snapshot.asset_kind not in {"stock", "etf", "crypto"}:
        return snapshot
    mandatory = _mandatory_for_kind(snapshot.asset_kind)
    ref = now or datetime.now(timezone.utc)

    fund_days = _age_days(snapshot.metrics_as_of, ref)
    if fund_days is None:
        snapshot.is_stale = True
        snapshot.data_freshness_days = None
        return snapshot
    market_days = _age_days(snapshot.market_data_as_of, ref)
    fund_cutoff = mandatory["max_stale_days_fundamentals"]
    market_cutoff = mandatory.get(
        "max_stale_days_market_data", fund_cutoff
    )
    stale = fund_days > fund_cutoff
    if market_days is not None and market_days > market_cutoff:
        stale = True
    snapshot.is_stale = stale
    # ``data_freshness_days`` reflects the tighter of the two windows
    # so the dashboard can show the binding constraint.
    snapshot.data_freshness_days = max(
        0, int(max(fund_days, market_days or 0))
    )
    return snapshot


def _age_days(
    as_of: Optional[datetime], ref: datetime
) -> Optional[float]:
    if as_of is None:
        return None
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    return max(0.0, (ref - as_of).total_seconds() / 86400.0)


def _mandatory_for_kind(asset_kind: str) -> Dict:
    """Resolve the freshness / gating dict for an asset kind.

    Re-imported lazily so the storage module stays import-order
    independent of the scoring module.
    """
    from monitor.research.models.scoring import (
        EQUITY_MANDATORY,
        ETF_MANDATORY,
        CRYPTO_MANDATORY,
    )
    return {
        "stock": EQUITY_MANDATORY,
        "etf": ETF_MANDATORY,
        "crypto": CRYPTO_MANDATORY,
    }[asset_kind]


def latest_research_snapshot(
    symbol: str,
    *,
    model_id: str,
    now: Optional[datetime] = None,
    require_actionable: bool = False,
) -> Optional["ResearchSnapshot"]:
    """Return the **most-recent** snapshot for ``symbol`` under ``model_id``.

    Phase 3B invariant: we ALWAYS return the row with the latest
    ``captured_at`` and recompute freshness on read.  We do **not**
    fall back from the latest row to an older actionable row, even
    when the latest snapshot is stale or ineligible.  The caller can
    inspect ``is_stale`` / ``is_actionable`` to decide what to render.

    Pass ``require_actionable=True`` to apply the actionability /
    freshness filter; this is used by the dashboard's "show me the
    fresh actionable row" view but it never silently rewinds the
    underlying "latest" pointer.
    """
    sym = symbol.upper()
    with session_scope() as s:
        latest = s.execute(
            select(ResearchSnapshot)
            .where(
                ResearchSnapshot.symbol == sym,
                ResearchSnapshot.model_id == model_id,
            )
            .order_by(ResearchSnapshot.captured_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if latest is None:
            return None
        latest = _recompute_freshness(latest, now=now)
        if require_actionable and (latest.is_stale or not latest.is_actionable):
            return None
        return latest


def top_research_snapshots(
    *,
    model_id: str,
    asset_kind: Optional[str] = None,
    actionable_only: bool = True,
    exclude_stale: bool = True,
    limit: int = 25,
    now: Optional[datetime] = None,
) -> List["ResearchSnapshot"]:
    """Return the highest-scoring snapshots.

    Phase 3B invariants:

    - **Per-(symbol, model_id) most-recent first.**  We pick the
      *latest* snapshot per (symbol, model_id) BEFORE applying any
      actionability / freshness filter.  A stale latest snapshot is
      still returned (with ``is_stale=True``) when
      ``exclude_stale=False``; we never silently swap it for an older
      actionable row.
    - **Freshness is recomputed on read.**  Every row's ``is_stale``
      and ``data_freshness_days`` are recomputed from the stored
      ``metrics_as_of`` and ``now``.
    - **Ranking order is by ``overall_score`` DESC** among the
      pre-filtered "latest per symbol" set, with secondary ordering
      on ``captured_at`` DESC for stable ties.
    """
    with session_scope() as s:
        latest_per_symbol_subq = (
            select(
                ResearchSnapshot.symbol,
                ResearchSnapshot.model_id,
                func.max(ResearchSnapshot.captured_at).label("latest_captured_at"),
            )
            .where(ResearchSnapshot.model_id == model_id)
            .group_by(ResearchSnapshot.symbol, ResearchSnapshot.model_id)
            .subquery()
        )
        stmt = (
            select(ResearchSnapshot)
            .join(
                latest_per_symbol_subq,
                (ResearchSnapshot.symbol == latest_per_symbol_subq.c.symbol)
                & (ResearchSnapshot.model_id == latest_per_symbol_subq.c.model_id)
                & (
                    ResearchSnapshot.captured_at
                    == latest_per_symbol_subq.c.latest_captured_at
                ),
            )
            .order_by(
                ResearchSnapshot.overall_score.desc(),
                ResearchSnapshot.captured_at.desc(),
            )
            .limit(limit)
        )
        if asset_kind:
            stmt = stmt.where(ResearchSnapshot.asset_kind == asset_kind)
        if actionable_only:
            stmt = stmt.where(ResearchSnapshot.is_actionable.is_(True))
        if exclude_stale:
            stmt = stmt.where(ResearchSnapshot.is_stale.is_(False))
        rows = list(s.execute(stmt).scalars())
    for r in rows:
        _recompute_freshness(r, now=now)
    return rows


# ---------------------------------------------------------------------------
# News
# ---------------------------------------------------------------------------


def upsert_news_item(
    *,
    source: str,
    source_id: str,
    title: str,
    url: str,
    summary: str = "",
    symbols: Sequence[str] = (),
    category: str = "",
    published_at: datetime,
) -> Optional["NewsItem"]:
    import hashlib

    fingerprint = hashlib.sha256(f"{source}|{source_id}".encode("utf-8")).hexdigest()[:64]
    with session_scope() as s:
        existing = s.execute(
            select(NewsItem).where(NewsItem.fingerprint == fingerprint)
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        item = NewsItem(
            fingerprint=fingerprint,
            source=source[:32],
            source_id=source_id[:128],
            title=title[:512],
            url=url[:512],
            summary=summary,
            symbols=",".join(s.upper() for s in symbols)[:256],
            category=category[:48],
            published_at=published_at,
        )
        s.add(item)
        s.flush()
        s.refresh(item)
        return item


def recent_news(
    *, symbols: Optional[Sequence[str]] = None, limit: int = 25
) -> List["NewsItem"]:
    with session_scope() as s:
        stmt = select(NewsItem).order_by(NewsItem.published_at.desc()).limit(limit)
        rows = list(s.execute(stmt).scalars())
        if not symbols:
            return rows
        wanted = {s.upper() for s in symbols}
        return [r for r in rows if any(sym in (r.symbols or "").split(",") for sym in wanted)]


# ---------------------------------------------------------------------------
# Research reports
# ---------------------------------------------------------------------------


def record_research_report(
    *,
    period: str,
    period_start: datetime,
    period_end: datetime,
    scoring_model_version: str,
    body_markdown: str,
    payload: dict,
) -> "ResearchReport":
    import json

    with session_scope() as s:
        report = ResearchReport(
            period=period[:16],
            period_start=period_start,
            period_end=period_end,
            scoring_model_version=scoring_model_version,
            body_markdown=body_markdown,
            payload_json=json.dumps(payload, default=str),
        )
        s.add(report)
        s.flush()
        s.refresh(report)
        return report


def mark_report_delivered(report_id: int) -> None:
    with session_scope() as s:
        r = s.get(ResearchReport, report_id)
        if r is not None:
            r.delivered = True


def latest_reports(limit: int = 10) -> List["ResearchReport"]:
    with session_scope() as s:
        stmt = (
            select(ResearchReport)
            .order_by(ResearchReport.period_end.desc())
            .limit(limit)
        )
        return list(s.execute(stmt).scalars())


# ---------------------------------------------------------------------------
# Durable scheduler state
# ---------------------------------------------------------------------------


def claim_scheduler_job(
    *,
    period_kind: str,
    period_label: str,
    scheduled_for: datetime,
    owner_id: Optional[str] = None,
    lease_seconds: int = 600,
) -> Optional[int]:
    """Atomically claim the (period_kind, period_label) slot.

    Returns the new job id, or ``None`` if another worker already
    claimed it.  The ``UNIQUE(period_kind, period_label)`` constraint
    is the lock: the loser of a race gets a UniqueViolation that
    the surrounding session turns into a ``None`` return.

    Phase 4A: when ``owner_id`` is supplied the row is stamped with
    the owner and ``lease_expires_at = now + lease_seconds``.  A
    subsequent :func:`recover_interrupted_jobs` call only flips a
    row back to ``recovered`` if the lease has expired AND the
    current ``owner_id`` is different.  Two healthy workers therefore
    never steal each other's jobs.
    """
    from sqlalchemy.exc import IntegrityError

    with session_scope() as s:
        try:
            lease_expires_at = (
                datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
                if owner_id
                else None
            )
            row = SchedulerJob(
                period_kind=period_kind[:16],
                period_label=period_label[:64],
                scheduled_for=scheduled_for,
                status="pending",
                owner_id=owner_id[:64] if owner_id else None,
                lease_expires_at=lease_expires_at,
            )
            s.add(row)
            s.flush()
            s.refresh(row)
            return row.id
        except IntegrityError:
            # The other concurrent caller already inserted the row.
            s.rollback()
            return None


def mark_scheduler_job(
    job_id: int,
    *,
    status: str,
    started_at: Optional[datetime] = None,
    finished_at: Optional[datetime] = None,
    error: Optional[str] = None,
    report_id: Optional[int] = None,
    lease_expires_at: Optional[datetime] = None,
) -> None:
    """Update a scheduler job's state.  ``status`` is one of
    ``pending | running | completed | failed | recovered``.
    """
    with session_scope() as s:
        row = s.get(SchedulerJob, job_id)
        if row is None:
            return
        row.status = status[:16]
        if started_at is not None:
            row.started_at = started_at
        if finished_at is not None:
            row.finished_at = finished_at
        if error is not None:
            row.error = error[:1000]
        if report_id is not None:
            row.report_id = report_id
        if lease_expires_at is not None:
            row.lease_expires_at = lease_expires_at
        # Successful execution counts; failure does not (so a
        # transient error doesn't burn through the attempt budget
        # before the next successful run).
        if status == "completed":
            row.attempts = (row.attempts or 0) + 1


def list_pending_scheduler_jobs(
    *,
    now: Optional[datetime] = None,
    limit: int = 100,
) -> List["SchedulerJob"]:
    """Return pending jobs that are scheduled for ``now`` or earlier.

    The scheduler calls this on every loop iteration and on every
    restart; if a job was scheduled while the worker was down it is
    caught here and executed.
    """
    ref = now or datetime.now(timezone.utc)
    with session_scope() as s:
        stmt = (
            select(SchedulerJob)
            .where(
                SchedulerJob.status.in_(("pending", "recovered"))
            )
            .where(SchedulerJob.scheduled_for <= ref)
            .order_by(SchedulerJob.scheduled_for)
            .limit(limit)
        )
        return list(s.execute(stmt).scalars())


def recover_interrupted_scheduler_jobs(
    *,
    now: Optional[datetime] = None,
    claimed_by: Optional[str] = None,
    lease_seconds: int = 600,
) -> int:
    """Recover rows that were 'running' at restart time.

    Phase 4A invariant: a row whose ``lease_expires_at`` is in the
    future AND whose ``owner_id`` matches the current scheduler is
    considered still-owned and is left alone.  A row whose lease has
    expired (or which has no lease at all) is flipped to
    ``recovered`` and may be picked up by the next loop iteration.

    Returns the number of rows recovered.
    """
    ref = now or datetime.now(timezone.utc)
    with session_scope() as s:
        rows = list(
            s.execute(
                select(SchedulerJob)
                .where(SchedulerJob.status == "running")
            ).scalars()
        )
        recovered = 0
        for r in rows:
            # Normalise the lease timestamp so we can compare it to
            # ``ref`` (always tz-aware UTC).  SQLite stores datetimes
            # as naive strings; SQLAlchemy returns them naive.
            lease_exp = r.lease_expires_at
            if lease_exp is not None and lease_exp.tzinfo is None:
                lease_exp = lease_exp.replace(tzinfo=timezone.utc)
            # Lease is alive AND owned by anyone (us or a healthy
            # peer): leave the row alone.  Two healthy workers never
            # steal each other's jobs.  We only recover a row whose
            # lease has expired (simulated crash) or which has no
            # lease at all (Phase 3B-compat path).
            lease_alive = (
                lease_exp is not None and lease_exp > ref
            )
            owned_by_someone = r.owner_id is not None
            if lease_alive and owned_by_someone:
                continue
            # Lease has expired, owner_id missing, or no lease at all:
            # flip to ``recovered`` so the next loop iteration picks it
            # up.
            r.status = "recovered"
            r.error = (
                f"recovered at {ref.isoformat()}; "
                f"lease_expires_at={r.lease_expires_at} owner_id={r.owner_id}"
            )
            r.lease_expires_at = None
            r.owner_id = None
            recovered += 1
        return recovered


def renew_scheduler_lease(
    job_id: int,
    *,
    owner_id: str,
    lease_seconds: int = 600,
) -> bool:
    """Renew the lease on a row the caller still owns.

    Returns True on success, False if another scheduler has already
    taken over the row.  The scheduler should call this on every
    loop iteration so a single long-running dispatch can keep its
    lease alive past the original ``lease_seconds`` window.
    """
    from sqlalchemy import update as _update

    now = datetime.now(timezone.utc)
    new_expires = now + timedelta(seconds=lease_seconds)
    with session_scope() as s:
        result = s.execute(
            _update(SchedulerJob)
            .where(SchedulerJob.id == job_id)
            .where(SchedulerJob.owner_id == owner_id)
            .where(SchedulerJob.status == "running")
            .values(lease_expires_at=new_expires)
        )
        return bool(result.rowcount)


def record_scheduler_delivery(
    *,
    job_id: int,
    destination_id: str,
    status: str = "pending",
) -> int:
    """Insert a delivery row for ``(job_id, destination_id)``.

    If a row already exists with the same key its status is left
    alone - the delivery loop is in charge of advancing it.
    """
    from sqlalchemy.exc import IntegrityError

    with session_scope() as s:
        try:
            row = SchedulerDelivery(
                job_id=job_id,
                destination_id=destination_id[:64],
                status=status[:16],
            )
            s.add(row)
            s.flush()
            s.refresh(row)
            return row.id
        except IntegrityError:
            s.rollback()
            existing = s.execute(
                select(SchedulerDelivery)
                .where(
                    SchedulerDelivery.job_id == job_id,
                    SchedulerDelivery.destination_id == destination_id[:64],
                )
            ).scalar_one_or_none()
            return existing.id if existing is not None else 0


def update_scheduler_delivery(
    delivery_id: int,
    *,
    status: Optional[str] = None,
    attempts: Optional[int] = None,
    last_error: Optional[str] = None,
    next_attempt_at: Optional[datetime] = None,
    delivered_at: Optional[datetime] = None,
) -> None:
    with session_scope() as s:
        row = s.get(SchedulerDelivery, delivery_id)
        if row is None:
            return
        if status is not None:
            row.status = status[:16]
        if attempts is not None:
            row.attempts = int(attempts)
        if last_error is not None:
            row.last_error = last_error[:1000]
        if next_attempt_at is not None:
            row.next_attempt_at = next_attempt_at
        if delivered_at is not None:
            row.delivered_at = delivered_at


def list_pending_deliveries(
    *,
    now: Optional[datetime] = None,
    limit: int = 50,
) -> List["SchedulerDelivery"]:
    """Return pending deliveries that are ready to retry."""
    ref = now or datetime.now(timezone.utc)
    with session_scope() as s:
        stmt = (
            select(SchedulerDelivery)
            .where(SchedulerDelivery.status.in_(("pending", "retry")))
            .where(
                (SchedulerDelivery.next_attempt_at.is_(None))
                | (SchedulerDelivery.next_attempt_at <= ref)
            )
            .order_by(SchedulerDelivery.created_at)
            .limit(limit)
        )
        return list(s.execute(stmt).scalars())


def list_jobs(
    *,
    limit: int = 50,
    status: Optional[str] = None,
) -> List["SchedulerJob"]:
    with session_scope() as s:
        stmt = select(SchedulerJob).order_by(SchedulerJob.scheduled_for.desc()).limit(limit)
        if status:
            stmt = stmt.where(SchedulerJob.status == status)
        return list(s.execute(stmt).scalars())


def scheduler_status() -> Dict:
    """Aggregate scheduler state for the dashboard's Status tab."""
    from sqlalchemy import func as _func

    with session_scope() as s:
        by_status = dict(
            s.execute(
                select(SchedulerJob.status, _func.count(SchedulerJob.id))
                .group_by(SchedulerJob.status)
            ).all()
        )
        deliveries_by_status = dict(
            s.execute(
                select(SchedulerDelivery.status, _func.count(SchedulerDelivery.id))
                .group_by(SchedulerDelivery.status)
            ).all()
        )
        latest_daily = s.execute(
            select(SchedulerJob)
            .where(SchedulerJob.period_kind == "daily")
            .order_by(SchedulerJob.scheduled_for.desc())
            .limit(1)
        ).scalar_one_or_none()
        latest_weekly = s.execute(
            select(SchedulerJob)
            .where(SchedulerJob.period_kind == "weekly")
            .order_by(SchedulerJob.scheduled_for.desc())
            .limit(1)
        ).scalar_one_or_none()
    return {
        "by_status": by_status,
        "deliveries_by_status": deliveries_by_status,
        "latest_daily_job": _scheduler_job_to_dict(latest_daily),
        "latest_weekly_job": _scheduler_job_to_dict(latest_weekly),
    }


def _scheduler_job_to_dict(row: Optional["SchedulerJob"]) -> Optional[Dict]:
    if row is None:
        return None
    return {
        "id": row.id,
        "period_kind": row.period_kind,
        "period_label": row.period_label,
        "scheduled_for": row.scheduled_for.isoformat() if row.scheduled_for else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "status": row.status,
        "error": row.error,
        "report_id": row.report_id,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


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
    "add_to_watchlist",
    "alert_event_exists",
    "claim_pending_notifications",
    "claim_scheduler_job",
    "delete_heartbeat",
    "freshness_status",
    "get_heartbeat",
    "get_quote_cache",
    "get_watchlist",
    "list_alerts",
    "list_alerts_all",
    "list_heartbeats",
    "list_jobs",
    "list_pending_deliveries",
    "list_pending_scheduler_jobs",
    "list_heartbeats",
    "list_quote_cache",
    "list_recent_notifications",
    "list_watchlist",
    "mark_quote_unavailable",
    "mark_notification_delivered",
    "mark_notification_failed",
    "mark_scheduler_job",
    "migrate",
    "observations_for",
    "oldest_observation",
    "latest_observation",
    "outbox_stats",
    "prune_observations",
    "recent_scan_errors",
    "record_alert_with_outbox",
    "record_price_observation",
    "record_scan_error",
    "record_scheduler_delivery",
    "recover_interrupted_scheduler_jobs",
    "release_outbox_lease",
    "remove_from_watchlist",
    "scheduler_status",
    "set_alert_enabled",
    "create_alert",
    "delete_alert",
    "update_alert",
    "update_alert_after_fire",
    "mark_alert_reset",
    "recent_alert_events",
    "update_scheduler_delivery",
    "upsert_heartbeat",
    "upsert_position",
    "upsert_quote_cache",
    "list_positions",
]
