"""Historical-data local store for Phase 4A backtesting.

A separate SQLite database (``data/historical.sqlite`` by default) keeps
the historical cache isolated from the operational
``monitor.sqlite``.  This avoids bloating the live DB with millions of
OHLC rows and keeps migrations decoupled.

Invariants
==========

1.  **Manifests are immutable.**  Every row inserted into
    ``dataset_manifest`` carries an immutable ``sha256``; we never
    UPDATE a manifest row, only INSERT a new one that supersedes it.
2.  **No silently backfilled observations.**  Gaps in the underlying
    source stay gaps in the cache; the coverage report counts them
    explicitly so the backtesting engine never fills them.
3.  **No fabricated older data.**  If a provider does not return a
    bar at ``t``, the cache does not invent one.  ``ohlcv_bars``
    contains ONLY what an upstream provider actually returned.
4.  **Point-in-time retrievable.**  Every row carries both the
    *observation timestamp* (``timestamp`` for OHLCV, ``filed_at``
    for fundamentals) and a manifest reference.  Future observations
    never leak into past ``as_of`` windows because retrieval is
    restricted to ``timestamp <= as_of``.

Tables
======

``dataset_manifest``
    One row per fetch.  Carries provider, range, sha256, observation
    count, actual start/end timestamps, completion time, and a
    supersession chain.

``ohlcv_bars``
    Daily OHLCV bars.  Indexed by ``(asset_kind, asset, timestamp)``.
    ``adj_close`` is NULL when the upstream provider did not return
    an adjusted series; this is intentional and surfaces in the
    coverage report.

``corporate_actions``
    Splits and dividends.  Indexed by ``(asset_kind, asset, ex_date)``.
    Empty for crypto and ETFs that have no upstream action feed.

``fundamental_observations``
    One row per GAAP concept per period per filing.  ``filed_at`` is
    the publication time (so restatements filed later do NOT overwrite
    the original record - they appear as a new row whose supersedes
    flag points at the original).
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from monitor.core.logging import get_logger

LOG = get_logger(__name__)

HISTORICAL_SCHEMA_VERSION = 1


def _historical_db_path() -> Path:
    """Resolve ``data/historical.sqlite`` from settings.

    Falls back to ``./historical.sqlite`` if no data dir is configured
    (e.g. when the module is imported before the app settings load).
    """
    try:
        from monitor.core.config import get_settings

        data_dir = get_settings().monitor_data_dir
    except Exception:  # noqa: BLE001
        data_dir = "."
    return Path(data_dir) / "historical.sqlite"


# ---------------------------------------------------------------------------
# Schema bootstrap (idempotent)
# ---------------------------------------------------------------------------


def init_historical_db(path: Optional[Path] = None) -> Path:
    """Create the historical DB and apply migrations idempotently.

    Safe to call repeatedly; every DDL statement uses ``IF NOT EXISTS``
    or guards against duplicate rows in ``schema_meta``.
    """
    p = path or _historical_db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(_INIT_SQL)
        # Record schema version (one row, ever).
        cur = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        )
        row = cur.fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?)",
                (str(HISTORICAL_SCHEMA_VERSION),),
            )
            conn.commit()
        return p
    finally:
        conn.close()


_INIT_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dataset_manifest (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    provider        TEXT NOT NULL,
    asset_kind      TEXT NOT NULL,
    asset           TEXT NOT NULL,
    data_kind       TEXT NOT NULL,         -- 'ohlcv' | 'fundamentals' | 'actions'
    requested_start TEXT NOT NULL,         -- ISO date the caller asked for
    requested_end   TEXT NOT NULL,         -- ISO date the caller asked for
    actual_start    TEXT,                  -- earliest timestamp actually returned
    actual_end      TEXT,                  -- latest timestamp actually returned
    observation_count INTEGER NOT NULL DEFAULT 0,
    sha256          TEXT NOT NULL,         -- payload checksum
    supersedes_id   INTEGER,               -- previous manifest id this replaces
    params_json     TEXT NOT NULL DEFAULT '{}',
    error           TEXT,                  -- non-null on partial / failed fetches
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_manifest_asset
    ON dataset_manifest (asset_kind, asset, data_kind, created_at);

CREATE TABLE IF NOT EXISTS ohlcv_bars (
    asset_kind      TEXT NOT NULL,
    asset           TEXT NOT NULL,
    timestamp       TEXT NOT NULL,         -- ISO date (UTC midnight or real bar ts)
    open            REAL,
    high            REAL,
    low             REAL,
    close           REAL,
    volume          REAL,
    adj_close       REAL,                  -- NULL when provider has no adjusted series
    source          TEXT NOT NULL,
    dataset_id      INTEGER NOT NULL,
    inserted_at     TEXT NOT NULL,
    PRIMARY KEY (asset_kind, asset, timestamp, source, dataset_id)
);
CREATE INDEX IF NOT EXISTS ix_ohlcv_asset_ts
    ON ohlcv_bars (asset_kind, asset, timestamp);

CREATE TABLE IF NOT EXISTS corporate_actions (
    asset_kind      TEXT NOT NULL,
    asset           TEXT NOT NULL,
    ex_date         TEXT NOT NULL,
    kind            TEXT NOT NULL,         -- 'split' | 'dividend'
    ratio           REAL,                  -- split ratio (e.g. 10.0 = 10-for-1)
    amount          REAL,                  -- dividend per share
    source          TEXT NOT NULL,
    dataset_id      INTEGER NOT NULL,
    inserted_at     TEXT NOT NULL,
    PRIMARY KEY (asset_kind, asset, ex_date, kind, source, dataset_id)
);

CREATE TABLE IF NOT EXISTS fundamental_observations (
    asset           TEXT NOT NULL,
    cik             TEXT NOT NULL,
    concept         TEXT NOT NULL,         -- e.g. 'us-gaap:Revenues'
    period_end      TEXT NOT NULL,         -- end of the fiscal period (ISO date)
    filed_at        TEXT NOT NULL,         -- when the filing was published
    value           REAL NOT NULL,
    unit            TEXT NOT NULL,
    frame           TEXT NOT NULL DEFAULT 'instant',  -- 'instant' | 'duration'
    source          TEXT NOT NULL,
    dataset_id      INTEGER NOT NULL,
    inserted_at     TEXT NOT NULL,
    PRIMARY KEY (asset, cik, concept, period_end, filed_at, source, dataset_id)
);
CREATE INDEX IF NOT EXISTS ix_fund_asset_filed
    ON fundamental_observations (asset, filed_at);
CREATE INDEX IF NOT EXISTS ix_fund_period
    ON fundamental_observations (asset, concept, period_end);
"""


# ---------------------------------------------------------------------------
# Connection management (thread-safe)
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_connections: Dict[str, sqlite3.Connection] = {}


def _get_conn(path: Optional[Path] = None) -> sqlite3.Connection:
    p = str(path or _historical_db_path())
    with _lock:
        conn = _connections.get(p)
        if conn is None:
            init_historical_db(Path(p))
            conn = sqlite3.connect(p, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            _connections[p] = conn
        return conn


def close_historical_db(path: Optional[Path] = None) -> None:
    p = str(path or _historical_db_path())
    with _lock:
        conn = _connections.pop(p, None)
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


@contextmanager
def historical_txn(
    path: Optional[Path] = None,
) -> Iterator[sqlite3.Connection]:
    """Transactional context manager; commits on success, rolls back on
    exception.  Use for multi-statement writes."""
    conn = _get_conn(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _iso(date: datetime) -> str:
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date.astimezone(timezone.utc).isoformat()


def _compute_sha256(rows: Iterable[Tuple]) -> str:
    """Stable checksum over an iterable of row tuples."""
    h = hashlib.sha256()
    for row in rows:
        # ``row`` is a tuple of mixed types; canonicalise.
        h.update(repr(row).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ManifestRow:
    id: int
    provider: str
    asset_kind: str
    asset: str
    data_kind: str
    requested_start: str
    requested_end: str
    actual_start: Optional[str]
    actual_end: Optional[str]
    observation_count: int
    sha256: str
    supersedes_id: Optional[int]
    params_json: str
    error: Optional[str]
    created_at: str

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "provider": self.provider,
            "asset_kind": self.asset_kind,
            "asset": self.asset,
            "data_kind": self.data_kind,
            "requested_start": self.requested_start,
            "requested_end": self.requested_end,
            "actual_start": self.actual_start,
            "actual_end": self.actual_end,
            "observation_count": self.observation_count,
            "sha256": self.sha256,
            "supersedes_id": self.supersedes_id,
            "params_json": self.params_json,
            "error": self.error,
            "created_at": self.created_at,
        }


def insert_manifest(
    *,
    provider: str,
    asset_kind: str,
    asset: str,
    data_kind: str,
    requested_start: datetime,
    requested_end: datetime,
    actual_start: Optional[datetime],
    actual_end: Optional[datetime],
    observation_count: int,
    payload_rows: Iterable[Tuple],
    supersedes_id: Optional[int] = None,
    params_json: str = "{}",
    error: Optional[str] = None,
) -> int:
    """Insert a manifest row and return its id.

    The sha256 is computed from ``payload_rows`` so that two equal
    fetches produce the same checksum (and the manifest is then
    deduplicated downstream by ``sha256``).
    """
    sha = _compute_sha256(payload_rows)
    conn = _get_conn()
    cur = conn.execute(
        """
        INSERT INTO dataset_manifest(
            provider, asset_kind, asset, data_kind,
            requested_start, requested_end,
            actual_start, actual_end,
            observation_count, sha256, supersedes_id,
            params_json, error, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            provider,
            asset_kind,
            asset,
            data_kind,
            _iso(requested_start),
            _iso(requested_end),
            _iso(actual_start) if actual_start is not None else None,
            _iso(actual_end) if actual_end is not None else None,
            observation_count,
            sha,
            supersedes_id,
            params_json,
            error,
            _iso(datetime.now(timezone.utc)),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def insert_ohlcv_bars(
    dataset_id: int,
    *,
    asset_kind: str,
    asset: str,
    source: str,
    bars: Iterable[Tuple],
) -> int:
    """Insert (or REPLACE) OHLCV rows tied to ``dataset_id``.

    ``bars`` is an iterable of 9-tuples:
    ``(timestamp: datetime, open, high, low, close, volume, adj_close)``
    where ``adj_close`` may be ``None``.

    Returns the number of rows inserted (rows that were already
    present under the same primary key are *replaced* via ``INSERT
    OR REPLACE`` so a re-fetch with a fresher dataset supersedes
    the stale copy).
    """
    rows = []
    inserted_at = _iso(datetime.now(timezone.utc))
    for bar in bars:
        ts, o, h, l, c, v, adj = bar
        rows.append(
            (
                asset_kind,
                asset,
                _iso(ts),
                None if o is None else float(o),
                None if h is None else float(h),
                None if l is None else float(l),
                None if c is None else float(c),
                None if v is None else float(v),
                None if adj is None else float(adj),
                source,
                dataset_id,
                inserted_at,
            )
        )
    if not rows:
        return 0
    conn = _get_conn()
    cur = conn.executemany(
        """
        INSERT OR REPLACE INTO ohlcv_bars(
            asset_kind, asset, timestamp,
            open, high, low, close, volume, adj_close,
            source, dataset_id, inserted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    return cur.rowcount


def insert_corporate_actions(
    dataset_id: int,
    *,
    asset_kind: str,
    asset: str,
    source: str,
    actions: Iterable[Tuple],
) -> int:
    """Insert corporate-action rows.  ``actions`` is an iterable of
    4-tuples ``(ex_date: datetime, kind: str, ratio: float|None,
    amount: float|None)`` where ``kind in {'split', 'dividend'}``.
    """
    rows = []
    inserted_at = _iso(datetime.now(timezone.utc))
    for ex, kind, ratio, amount in actions:
        rows.append(
            (
                asset_kind,
                asset,
                _iso(ex),
                kind,
                None if ratio is None else float(ratio),
                None if amount is None else float(amount),
                source,
                dataset_id,
                inserted_at,
            )
        )
    if not rows:
        return 0
    conn = _get_conn()
    cur = conn.executemany(
        """
        INSERT OR REPLACE INTO corporate_actions(
            asset_kind, asset, ex_date, kind, ratio, amount,
            source, dataset_id, inserted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    return cur.rowcount


def insert_fundamental_observations(
    dataset_id: int,
    *,
    asset: str,
    cik: str,
    source: str,
    observations: Iterable[Tuple],
) -> int:
    """Insert fundamental rows.  ``observations`` is an iterable of
    7-tuples: ``(concept, period_end: datetime, filed_at: datetime,
    value: float, unit: str, frame: str='instant')``."""
    rows = []
    inserted_at = _iso(datetime.now(timezone.utc))
    for obs in observations:
        concept, period_end, filed_at, value, unit, frame = obs
        rows.append(
            (
                asset,
                cik,
                concept,
                _iso(period_end),
                _iso(filed_at),
                float(value),
                unit,
                frame,
                source,
                dataset_id,
                inserted_at,
            )
        )
    if not rows:
        return 0
    conn = _get_conn()
    cur = conn.executemany(
        """
        INSERT OR REPLACE INTO fundamental_observations(
            asset, cik, concept, period_end, filed_at, value, unit, frame,
            source, dataset_id, inserted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    return cur.rowcount


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def get_manifests(
    *,
    asset: Optional[str] = None,
    asset_kind: Optional[str] = None,
    data_kind: Optional[str] = None,
    provider: Optional[str] = None,
    limit: int = 100,
) -> List[ManifestRow]:
    conn = _get_conn()
    clauses = []
    params: List = []
    if asset is not None:
        clauses.append("asset = ?")
        params.append(asset)
    if asset_kind is not None:
        clauses.append("asset_kind = ?")
        params.append(asset_kind)
    if data_kind is not None:
        clauses.append("data_kind = ?")
        params.append(data_kind)
    if provider is not None:
        clauses.append("provider = ?")
        params.append(provider)
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    cur = conn.execute(
        f"""
        SELECT * FROM dataset_manifest
        {where}
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """,
        (*params, limit),
    )
    return [_row_to_manifest(r) for r in cur.fetchall()]


def get_ohlcv_as_of(
    *,
    asset_kind: str,
    asset: str,
    as_of: datetime,
    limit: Optional[int] = None,
) -> List[Tuple]:
    """Return all OHLCV bars with ``timestamp <= as_of``.

    Sorted ascending by timestamp.  ``as_of`` is a *wall-clock* filter
    - a bar dated 2026-01-01 is NOT included when ``as_of=2025-12-31``.
    """
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    conn = _get_conn()
    cur = conn.execute(
        """
        SELECT timestamp, open, high, low, close, volume, adj_close, source, dataset_id
        FROM ohlcv_bars
        WHERE asset_kind = ? AND asset = ? AND timestamp <= ?
        ORDER BY timestamp ASC
        """,
        (asset_kind, asset, _iso(as_of)),
    )
    rows = cur.fetchall()
    if limit is not None:
        rows = rows[-limit:]
    return [tuple(r) for r in rows]


def get_fundamentals_as_of(
    *,
    asset: str,
    as_of: datetime,
    concept: Optional[str] = None,
) -> List[Tuple]:
    """Return all fundamental rows with ``filed_at <= as_of``.

    Sorted by period_end ascending then filed_at descending so the
    *most-recent filing for each period* is the first row the caller
    sees.  Stage A's ``latest_observation`` invariant: the caller
    picks the first row per (concept, period_end) and that is what
    a backtest at ``as_of`` would have seen.

    Note: this does NOT collapse restatements automatically - the
    caller decides whether the most-recent filing supersedes earlier
    ones (Stage A's ``restatement rejection`` logic does this).
    """
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    conn = _get_conn()
    if concept is not None:
        cur = conn.execute(
            """
            SELECT concept, period_end, filed_at, value, unit, frame, source, dataset_id
            FROM fundamental_observations
            WHERE asset = ? AND filed_at <= ? AND concept = ?
            ORDER BY period_end ASC, filed_at DESC
            """,
            (asset, _iso(as_of), concept),
        )
    else:
        cur = conn.execute(
            """
            SELECT concept, period_end, filed_at, value, unit, frame, source, dataset_id
            FROM fundamental_observations
            WHERE asset = ? AND filed_at <= ?
            ORDER BY period_end ASC, filed_at DESC
            """,
            (asset, _iso(as_of)),
        )
    return [tuple(r) for r in cur.fetchall()]


def get_corporate_actions_as_of(
    *,
    asset_kind: str,
    asset: str,
    as_of: datetime,
) -> List[Tuple]:
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    conn = _get_conn()
    cur = conn.execute(
        """
        SELECT ex_date, kind, ratio, amount, source, dataset_id
        FROM corporate_actions
        WHERE asset_kind = ? AND asset = ? AND ex_date <= ?
        ORDER BY ex_date ASC
        """,
        (asset_kind, asset, _iso(as_of)),
    )
    return [tuple(r) for r in cur.fetchall()]


def latest_manifest_for(
    *,
    asset_kind: str,
    asset: str,
    data_kind: str,
    provider: Optional[str] = None,
) -> Optional[ManifestRow]:
    conn = _get_conn()
    if provider is not None:
        cur = conn.execute(
            """
            SELECT * FROM dataset_manifest
            WHERE asset_kind = ? AND asset = ? AND data_kind = ? AND provider = ?
            ORDER BY id DESC LIMIT 1
            """,
            (asset_kind, asset, data_kind, provider),
        )
    else:
        cur = conn.execute(
            """
            SELECT * FROM dataset_manifest
            WHERE asset_kind = ? AND asset = ? AND data_kind = ?
            ORDER BY id DESC LIMIT 1
            """,
            (asset_kind, asset, data_kind),
        )
    row = cur.fetchone()
    return _row_to_manifest(row) if row is not None else None


def count_observations(
    *,
    asset_kind: str,
    asset: str,
    data_kind: str,
) -> int:
    """Total observations across ALL manifest versions of an asset."""
    conn = _get_conn()
    if data_kind == "ohlcv":
        cur = conn.execute(
            "SELECT COUNT(*) FROM ohlcv_bars WHERE asset_kind = ? AND asset = ?",
            (asset_kind, asset),
        )
    elif data_kind == "fundamentals":
        cur = conn.execute(
            "SELECT COUNT(*) FROM fundamental_observations WHERE asset = ?",
            (asset,),
        )
    elif data_kind == "actions":
        cur = conn.execute(
            "SELECT COUNT(*) FROM corporate_actions WHERE asset_kind = ? AND asset = ?",
            (asset_kind, asset),
        )
    else:
        return 0
    return int(cur.fetchone()[0])


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _row_to_manifest(row: sqlite3.Row) -> ManifestRow:
    return ManifestRow(
        id=row["id"],
        provider=row["provider"],
        asset_kind=row["asset_kind"],
        asset=row["asset"],
        data_kind=row["data_kind"],
        requested_start=row["requested_start"],
        requested_end=row["requested_end"],
        actual_start=row["actual_start"],
        actual_end=row["actual_end"],
        observation_count=row["observation_count"],
        sha256=row["sha256"],
        supersedes_id=row["supersedes_id"],
        params_json=row["params_json"],
        error=row["error"],
        created_at=row["created_at"],
    )
