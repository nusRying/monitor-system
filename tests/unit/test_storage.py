"""Storage-layer tests: CRUD, schema migrations, locks, validation."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from monitor.core.types import AssetKind
from monitor.storage import database as db
from monitor.storage.models import (
    SCHEMA_VERSION,
    QuoteCache,
    SchemaMeta,
    WatchlistItem,
)


def test_schema_meta_recorded(fresh_db):
    fresh_db.engine()
    with fresh_db.session_scope() as s:
        row = s.execute(select(SchemaMeta).where(SchemaMeta.key == "schema_version")).scalar_one()
        assert int(row.value) == SCHEMA_VERSION


def test_watchlist_crud(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK, display_name="Apple")
    fresh_db.add_to_watchlist("COIN:bitcoin", AssetKind.CRYPTO)
    items = fresh_db.list_watchlist(active_only=True)
    assert {i.symbol for i in items} == {"AAPL", "COIN:BITCOIN"}

    fresh_db.remove_from_watchlist("AAPL")
    assert {i.symbol for i in fresh_db.list_watchlist(active_only=True)} == {"COIN:BITCOIN"}
    # Re-adding reactivates rather than creating a duplicate.
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    rows = [i for i in fresh_db.list_watchlist(active_only=False) if i.symbol == "AAPL"]
    assert len(rows) == 1
    assert rows[0].active is True


def test_quote_cache_persists(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    q = db.QuoteCache.__class__  # noqa: just to keep linter happy
    # Use real Quote and helpers
    from monitor.providers.base import Quote

    quote = Quote(
        symbol="AAPL",
        asset_kind=AssetKind.STOCK,
        price=150.0,
        currency="USD",
        timestamp=datetime.now(timezone.utc),
        source="yahoo",
        data_kind="live",
    )
    fresh_db.upsert_quote_cache(quote, is_fresh=True)
    rows = fresh_db.list_quote_cache(active_only=True)
    assert len(rows) == 1
    assert rows[0].price == 150.0
    assert rows[0].is_fresh is True

    # Marking unavailable flips the data_kind and is_fresh
    fresh_db.mark_quote_unavailable("AAPL", "boom")
    rows = fresh_db.list_quote_cache(active_only=True)
    assert rows[0].data_kind == "unavailable"
    assert rows[0].is_fresh is False


def test_worker_lock_single_instance(fresh_db):
    lock_a = fresh_db.WorkerLock("worker-A")
    lock_b = fresh_db.WorkerLock("worker-B")
    assert lock_a.acquire() is True
    # Second worker should be denied.
    assert lock_b.acquire() is False
    lock_a.release()
    # Now worker-B can acquire.
    assert lock_b.acquire() is True
    lock_b.release()


def test_worker_lock_reclaims_stale(fresh_db):
    # First worker acquires then 'dies' (no release); stale window is 0 sec
    # so the next worker should reclaim.
    stale = fresh_db.WorkerLock("worker-A", stale_after_seconds=0)
    assert stale.acquire() is True
    # Advance enough to make the lock stale.
    import time as _t
    _t.sleep(0.05)
    new = fresh_db.WorkerLock("worker-B", stale_after_seconds=0)
    assert new.acquire() is True
    new.release()


def test_alert_validation(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    with pytest.raises(db.AlertValidationError):
        fresh_db.create_alert("AAPL", name="bad", kind="unknown", threshold=10)
    with pytest.raises(db.AlertValidationError):
        fresh_db.create_alert("AAPL", name="bad", kind="price_above", threshold=float("nan"))
    with pytest.raises(db.AlertValidationError):
        fresh_db.create_alert(
            "AAPL", name="bad", kind="percent_change", threshold=5, period_seconds=0
        )
    with pytest.raises(db.AlertValidationError):
        fresh_db.create_alert("AAPL", name="bad", kind="price_above", threshold=1, mode="weekly")


def test_alert_crud(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    rule = fresh_db.create_alert(
        "AAPL", name="breakout", kind="price_above", threshold=200.0, mode="one_time"
    )
    assert rule.id is not None
    fetched = fresh_db.update_alert(rule.id, threshold=210.0, mode="recurring")
    assert fetched.threshold == 210.0
    assert fetched.mode == "recurring"
    fetched = fresh_db.set_alert_enabled(rule.id, False)
    assert fetched.enabled is False
    assert fresh_db.delete_alert(rule.id) is True
    assert fresh_db.delete_alert(rule.id) is False


def test_position_currency_required(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    with pytest.raises(db.AlertValidationError):
        fresh_db.upsert_position("AAPL", quantity=1, cost_basis=-1)
    pos = fresh_db.upsert_position("AAPL", quantity=1, cost_basis=100, currency="EUR")
    assert pos.currency == "EUR"


def test_notification_outbox_lifecycle(fresh_db):
    fresh_db.add_to_watchlist("AAPL", AssetKind.STOCK)
    rule = fresh_db.create_alert("AAPL", name="t", kind="price_above", threshold=100.0)
    evt = fresh_db.record_alert_event(
        rule.id,
        "AAPL",
        150.0,
        "hello",
        fingerprint="abc",
        source="yahoo",
        data_kind="live",
    )
    row = fresh_db.enqueue_notification(
        alert_event_id=evt.id, symbol="AAPL", title="t", body="hello", fingerprint="abc"
    )
    assert row.status == "pending"
    pending = fresh_db.claim_pending_notifications(limit=10)
    assert len(pending) == 1
    # Re-queueing the same fingerprint is deduped (still pending).
    again = fresh_db.enqueue_notification(
        alert_event_id=evt.id, symbol="AAPL", title="t", body="hello", fingerprint="abc"
    )
    assert again.id == row.id
    fresh_db.mark_notification_delivered(row.id)
    fresh_db.mark_notification_failed(row.id + 99, "boom", next_attempt_at=None)
    pending2 = fresh_db.claim_pending_notifications(limit=10)
    assert pending2 == []  # delivered one excluded


def test_safe_error_message_redacts(fresh_db):
    raw = "auth failed token=ABCDEF123 password=hunter2 other=ok"
    out = db._safe_error_message(raw)
    assert "ABCDEF123" not in out
    assert "hunter2" not in out
    assert "other=ok" in out
