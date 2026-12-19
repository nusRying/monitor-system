"""Tests for storage-layer CRUD, validation, migrations and outbox semantics.

Phase 2B additions vs. Phase 2A:

- ``record_alert_with_outbox`` writes the alert event + every outbox
  row in one transaction.
- ``claim_pending_notifications`` uses a worker-id lease.
- ``prune_observations`` removes old price observations.
- ``freshness_status`` recomputes freshness on read.
- Phase 1 -> Phase 2B migration is tested against the actual Phase 1
  schema committed in ``597280f``.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from monitor.core.types import AssetKind
from monitor.storage import database as db
from monitor.storage.models import (
    AlertEvent,
    AlertRule,
    NotificationOutbox,
    PortfolioPosition,
    PriceObservation,
    QuoteCache,
    SchemaMeta,
    WatchlistItem,
)


def _quote(symbol, price, **kw):
    from monitor.providers.base import Quote
    from datetime import datetime, timezone

    return Quote(
        symbol=symbol.upper(),
        asset_kind=AssetKind.STOCK,
        price=price,
        currency="USD",
        timestamp=datetime.now(timezone.utc),
        source="fake",
        data_kind="live",
        **kw,
    )


# ---------------------------------------------------------------------------
# Schema + CRUD
# ---------------------------------------------------------------------------


def test_schema_meta_recorded(fresh_db):
    with fresh_db.session_scope() as s:
        row = s.execute(select(SchemaMeta).where(SchemaMeta.key == "schema_version")).scalar_one()
        assert int(row.value) == db.SCHEMA_VERSION


def test_watchlist_crud(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK, display_name="Apple")
    fresh_db.add_to_watchlist("COIN:bitcoin", AssetKind.CRYPTO)
    items = fresh_db.list_watchlist(active_only=True)
    assert {i.symbol for i in items} == {"AAPL", "COIN:BITCOIN"}
    fresh_db.remove_from_watchlist("AAPL")
    assert {i.symbol for i in fresh_db.list_watchlist(active_only=True)} == {"COIN:BITCOIN"}
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    rows = [i for i in fresh_db.list_watchlist(active_only=False) if i.symbol == "AAPL"]
    assert len(rows) == 1


def test_quote_cache_persists_with_none_price_on_unavailable(fresh_db):
    fresh_db.add_to_watchlist("BAD", AssetKind.STOCK)
    fresh_db.mark_quote_unavailable("BAD", "boom")
    row = fresh_db.get_quote_cache("BAD")
    assert row is not None
    assert row.price is None
    assert row.data_kind == "unavailable"
    # Marking with a valid quote overwrites.
    fresh_db.upsert_quote_cache(_quote("BAD", 100.0), is_fresh=True)
    row = fresh_db.get_quote_cache("BAD")
    assert row.price == 100.0
    assert row.data_kind == "live"


def test_freshness_status_recomputes_on_read(fresh_db):
    from datetime import datetime, timedelta, timezone

    from monitor.providers.base import Quote

    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    fresh_db.upsert_quote_cache(_quote("AAPL", 100.0), is_fresh=True)
    row = fresh_db.get_quote_cache("AAPL")
    assert fresh_db.freshness_status(row) is True
    # Backdate the quote_timestamp to an hour ago so freshness_status
    # returns False even though the row's stored is_fresh is still True.
    backdated = Quote(
        symbol="AAPL",
        asset_kind=AssetKind.STOCK,
        price=100.0,
        currency="USD",
        timestamp=datetime.now(timezone.utc) - timedelta(hours=1),
        source="fake",
        data_kind="live",
    )
    fresh_db.upsert_quote_cache(backdated, is_fresh=True)
    row2 = fresh_db.get_quote_cache("AAPL")
    assert fresh_db.freshness_status(row2) is False


# ---------------------------------------------------------------------------
# Migration from a real Phase 1 schema
# ---------------------------------------------------------------------------


def _phase1_schema_init(db_path: Path, watchlist_rows=None, alert_rows=None, position_rows=None, event_rows=None):
    """Create a database matching the schema committed in 597280f."""
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE watchlist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol VARCHAR(32) NOT NULL UNIQUE,
            asset_kind VARCHAR(16) NOT NULL,
            display_name VARCHAR(128),
            note TEXT,
            active BOOLEAN DEFAULT 1 NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        );
        CREATE TABLE alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            watchlist_id INTEGER NOT NULL REFERENCES watchlist(id) ON DELETE CASCADE,
            name VARCHAR(64) NOT NULL,
            kind VARCHAR(24) NOT NULL,
            threshold FLOAT NOT NULL,
            direction VARCHAR(8) DEFAULT 'above' NOT NULL,
            enabled BOOLEAN DEFAULT 1 NOT NULL,
            last_fired_at DATETIME,
            last_value FLOAT,
            created_at DATETIME NOT NULL,
            UNIQUE(watchlist_id, name)
        );
        CREATE TABLE alert_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            alert_id INTEGER NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
            symbol VARCHAR(32) NOT NULL,
            price FLOAT NOT NULL,
            message TEXT NOT NULL,
            fired_at DATETIME NOT NULL
        );
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            watchlist_id INTEGER NOT NULL REFERENCES watchlist(id) ON DELETE CASCADE,
            quantity FLOAT NOT NULL,
            cost_basis FLOAT NOT NULL,
            currency VARCHAR(8) DEFAULT 'USD' NOT NULL,
            opened_at DATETIME NOT NULL,
            closed_at DATETIME,
            note TEXT,
            UNIQUE(watchlist_id)
        );
        """
    )
    now = datetime.now(timezone.utc).isoformat()
    for sym, kind in (watchlist_rows or []):
        cur.execute(
            "INSERT INTO watchlist (symbol, asset_kind, active, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
            (sym, kind, now, now),
        )
    for name, threshold, watch_sym in (alert_rows or []):
        wid = cur.execute("SELECT id FROM watchlist WHERE symbol=?", (watch_sym,)).fetchone()[0]
        cur.execute(
            "INSERT INTO alerts (watchlist_id, name, kind, threshold, created_at) VALUES (?, ?, 'price_above', ?, ?)",
            (wid, name, threshold, now),
        )
    for qty, cost, currency, watch_sym in (position_rows or []):
        wid = cur.execute("SELECT id FROM watchlist WHERE symbol=?", (watch_sym,)).fetchone()[0]
        cur.execute(
            "INSERT INTO positions (watchlist_id, quantity, cost_basis, currency, opened_at) VALUES (?, ?, ?, ?, ?)",
            (wid, qty, cost, currency, now),
        )
    for sym, price, msg in (event_rows or []):
        # Pick the first alert for the symbol; alert_events doesn't link
        # to a specific symbol in Phase 1, so we record the event under
        # alert_id=1.
        cur.execute(
            "INSERT INTO alert_events (alert_id, symbol, price, message, fired_at) VALUES (1, ?, ?, ?, ?)",
            (sym, price, msg, now),
        )
    conn.commit()
    conn.close()


def test_migrate_from_phase1_preserves_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "monitor.sqlite"
    _phase1_schema_init(
        db_path,
        watchlist_rows=[("AAPL", "stock"), ("MSFT", "stock"), ("COIN:BITCOIN", "crypto")],
        alert_rows=[("breakout", 200.0, "AAPL"), ("mooned", 250.0, "MSFT")],
        position_rows=[(10.0, 1500.0, "USD", "AAPL"), (0.5, 100.0, "EUR", "MSFT")],
        event_rows=[("AAPL", 210.0, "first crossing")],
    )

    # Point MONITOR_DATA_DIR at the file's directory so engine() finds it.
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    db.reset_engine()
    db.engine()

    # The DB file must still exist (not reset) and have been backed up.
    assert db_path.exists()
    backups = list(tmp_path.glob("monitor.sqlite.backup-*"))
    assert backups, "expected a timestamped backup to be created"

    # Phase 1 rows survived the migration.
    items = db.list_watchlist(active_only=False)
    assert {i.symbol for i in items} == {"AAPL", "MSFT", "COIN:BITCOIN"}
    # note: AAPL & MSFT in Phase 1 had no quote_currency column; the
    # migration adds it with the default USD.
    assert {i.quote_currency for i in items} == {"USD"}

    rules = db.list_alerts_all()
    assert len(rules) == 2
    assert {r.name for r in rules} == {"breakout", "mooned"}

    positions = db.list_positions(active_only=False)
    assert len(positions) == 2

    # Schema version should now be 3.
    with db.session_scope() as s:
        row = s.execute(select(SchemaMeta).where(SchemaMeta.key == "schema_version")).scalar_one()
        assert int(row.value) == db.SCHEMA_VERSION


def test_migrate_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "monitor.sqlite"
    _phase1_schema_init(
        db_path,
        watchlist_rows=[("AAPL", "stock")],
    )

    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    db.reset_engine()
    db.engine()  # runs migration once

    # Reset engine and run migration again - it should be a no-op.
    db.reset_engine()
    db.engine()
    with db.session_scope() as s:
        row = s.execute(select(SchemaMeta).where(SchemaMeta.key == "schema_version")).scalar_one()
        assert int(row.value) == db.SCHEMA_VERSION


def test_migrate_keeps_existing_user_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "monitor.sqlite"
    # Pre-existing db with a single watchlist entry. NOT a Phase 1 schema.
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE watchlist (id INTEGER PRIMARY KEY, symbol VARCHAR(32) UNIQUE, asset_kind VARCHAR(16), active BOOLEAN)"
    )
    conn.execute("INSERT INTO watchlist (symbol, asset_kind, active) VALUES ('AAPL', 'stock', 1)")
    conn.commit()
    conn.close()
    before_bytes = db_path.stat().st_size

    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    db.reset_engine()
    db.engine()

    # The file is not reset.
    assert db_path.exists()
    # The original row is still there.
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute("SELECT symbol FROM watchlist").fetchall()
    conn.close()
    assert ("AAPL",) in rows
    # Schema version is now 3.
    conn = sqlite3.connect(str(db_path))
    row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    conn.close()
    assert int(row[0]) == db.SCHEMA_VERSION


# ---------------------------------------------------------------------------
# Atomic alert + outbox
# ---------------------------------------------------------------------------


def test_alert_with_outbox_is_atomic(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    rule = fresh_db.create_alert("AAPL", name="t", kind="price_above", threshold=100.0)
    event_id, outbox_ids = fresh_db.record_alert_with_outbox(
        alert_id=rule.id,
        symbol="AAPL",
        price=150.0,
        message="AAPL price crossed above 100.0000",
        currency="USD",
        source="fake",
        data_kind="live",
        quote_timestamp=datetime.now(timezone.utc),
        fingerprint="abc",
        destination_ids=["telegram:telegram:abc123", "discord:channel:xyz"],
    )
    assert event_id is not None
    assert len(outbox_ids) == 2

    with fresh_db.session_scope() as s:
        events = list(s.execute(select(AlertEvent)).scalars())
        assert len(events) == 1
        outbox = list(s.execute(select(NotificationOutbox)).scalars())
        assert len(outbox) == 2
        # Destination IDs are stored, never URLs.
        assert {o.destination_id for o in outbox} == {
            "telegram:telegram:abc123",
            "discord:channel:xyz",
        }
        assert all("tgram://" not in (o.title + o.body) for o in outbox)


def test_alert_event_exists_dedupes_by_fingerprint(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    rule = fresh_db.create_alert("AAPL", name="t", kind="price_above", threshold=100.0)
    fresh_db.record_alert_with_outbox(
        alert_id=rule.id, symbol="AAPL", price=150.0, message="x",
        currency="USD", source="fake", data_kind="live",
        quote_timestamp=datetime.now(timezone.utc), fingerprint="fp1",
        destination_ids=["telegram:telegram:abc"],
    )
    assert fresh_db.alert_event_exists("fp1")
    assert not fresh_db.alert_event_exists("fp-does-not-exist")


def test_claim_pending_uses_lease(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    rule = fresh_db.create_alert("AAPL", name="t", kind="price_above", threshold=100.0)
    fresh_db.record_alert_with_outbox(
        alert_id=rule.id, symbol="AAPL", price=150.0, message="x",
        currency="USD", source="fake", data_kind="live",
        quote_timestamp=datetime.now(timezone.utc), fingerprint="fp-lease",
        destination_ids=["telegram:telegram:abc"],
    )
    worker_a = fresh_db.claim_pending_notifications(worker_id="worker-A", limit=10)
    assert len(worker_a) == 1
    worker_b = fresh_db.claim_pending_notifications(worker_id="worker-B", limit=10)
    assert worker_b == []  # already leased
    fresh_db.release_outbox_lease(worker_a[0].id, "worker-A")
    worker_b2 = fresh_db.claim_pending_notifications(worker_id="worker-B", limit=10)
    assert len(worker_b2) == 1


def test_claim_releases_stale_leases(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    rule = fresh_db.create_alert("AAPL", name="t", kind="price_above", threshold=100.0)
    fresh_db.record_alert_with_outbox(
        alert_id=rule.id, symbol="AAPL", price=150.0, message="x",
        currency="USD", source="fake", data_kind="live",
        quote_timestamp=datetime.now(timezone.utc), fingerprint="fp-stale",
        destination_ids=["telegram:telegram:abc"],
    )
    worker_a = fresh_db.claim_pending_notifications(worker_id="worker-A", limit=10)
    # Simulate the lease expiring by overwriting locked_at to an
    # ancient timestamp.
    with fresh_db.session_scope() as s:
        row = s.get(NotificationOutbox, worker_a[0].id)
        row.locked_at = datetime.now(timezone.utc) - timedelta(hours=1)
    # Worker B can re-claim because A's lease is stale.
    worker_b = fresh_db.claim_pending_notifications(worker_id="worker-B", lease_seconds=10, limit=10)
    assert len(worker_b) == 1
    assert worker_b[0].id == worker_a[0].id


# ---------------------------------------------------------------------------
# Price observations
# ---------------------------------------------------------------------------


def test_record_and_query_observations(fresh_db, fake_quote_factory):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    for i in range(5):
        q = fake_quote_factory(
            "AAPL",
            100.0 + i,
            timestamp=now - timedelta(minutes=10 * (5 - i)),
        )
        fresh_db.record_price_observation(q)

    history = fresh_db.observations_for("AAPL", since=now - timedelta(minutes=60), until=now)
    assert len(history) == 5
    # Oldest first.
    assert history[0].price == 100.0
    assert history[-1].price == 104.0


def test_prune_observations(fresh_db, fake_quote_factory):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    for age_minutes in (1, 5, 30, 60, 24 * 60):
        q = fake_quote_factory(
            "AAPL",
            100.0,
            timestamp=now - timedelta(minutes=age_minutes),
        )
        fresh_db.record_price_observation(q)

    cutoff = now - timedelta(minutes=10)
    removed = fresh_db.prune_observations(older_than=cutoff)
    assert removed == 3  # the 30m, 60m, 24h observations
    history = fresh_db.observations_for("AAPL", since=now - timedelta(days=2), until=now + timedelta(minutes=1))
    assert len(history) == 2


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_alert_validation_rejects_bad_kind_direction(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    with pytest.raises(db.AlertValidationError):
        fresh_db.create_alert("AAPL", name="x", kind="price_above", threshold=10, direction="up")
    with pytest.raises(db.AlertValidationError):
        fresh_db.create_alert("AAPL", name="x", kind="percent_change", threshold=5, direction="above")
    with pytest.raises(db.AlertValidationError):
        fresh_db.create_alert("AAPL", name="x", kind="percent_change", threshold=-1, period_seconds=60)


def test_alert_validation_rejects_nan_and_negative(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    with pytest.raises(db.AlertValidationError):
        fresh_db.create_alert("AAPL", name="x", kind="price_above", threshold=float("nan"))
    with pytest.raises(db.AlertValidationError):
        fresh_db.create_alert("AAPL", name="x", kind="price_above", threshold=0)


def test_worker_lock_single_instance_and_stale_reclaim(fresh_db):
    a = fresh_db.WorkerLock("worker-A", stale_after_seconds=0)
    b = fresh_db.WorkerLock("worker-B", stale_after_seconds=120)
    assert a.acquire() is True
    assert b.acquire() is False
    a.release()
    assert b.acquire() is True
    b.release()
    # Stale reclaim
    a2 = fresh_db.WorkerLock("worker-A", stale_after_seconds=0)
    a2.acquire()
    import time as _t
    _t.sleep(0.05)
    c = fresh_db.WorkerLock("worker-C", stale_after_seconds=0)
    assert c.acquire() is True
    c.release()


def test_position_validation(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    with pytest.raises(db.AlertValidationError):
        fresh_db.upsert_position("AAPL", quantity=-1, cost_basis=100)
    pos = fresh_db.upsert_position("AAPL", quantity=1, cost_basis=100, currency="EUR")
    assert pos.currency == "EUR"


def test_safe_error_message_redacts_credentials():
    raw = "auth failed token=ABCDEF123 password=hunter2 other=ok"
    out = db._safe_error_message(raw)
    assert "ABCDEF123" not in out
    assert "hunter2" not in out
    assert "other=ok" in out
