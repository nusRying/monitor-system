"""Regression tests for the Phase 3B ranking/snapshot retrieval
corrections.

Target behaviour:

- ``latest_research_snapshot`` returns the *latest* captured_at row,
  never silently rewinds to an older actionable row when the latest
  is stale.
- ``top_research_snapshots`` selects the most-recent snapshot per
  (symbol, model_id) before applying any eligibility filter.
- Freshness is recomputed on read from the stored ``metrics_as_of``
  (not the write-time ``captured_at``).
- The "newer actionable" trap: when an older snapshot is actionable
  and a newer one is stale, the dashboard's "show me the fresh
  actionable row" query must NOT pick the older actionable row if
  the caller only asked for the latest.  We expose both via the
  ``require_actionable`` flag.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.models.scoring import (
    EQUITY_MODEL_VERSION,
    EquityInputs,
    score_equity,
)
from monitor.storage import database as db


def _seed_snapshot(
    symbol: str,
    *,
    captured_at: datetime,
    metrics_as_of: datetime,
    score: float = 70.0,
) -> int:
    """Insert a snapshot with a deterministic ``captured_at``.

    Returns the row id so tests can disambiguate when they seed two
    rows for the same symbol/model.  Without this, a second
    ``record_research_snapshot`` for the same symbol would receive a
    new default captured_at and the UPDATE that follows would touch
    both rows - violating the unique constraint on
    ``(symbol, model_id, captured_at)``.
    """
    from sqlalchemy import update
    from monitor.storage.models import ResearchSnapshot

    inputs = EquityInputs(
        trailing_pe=12.0,
        price_to_book=2.0,
        price_to_sales=1.5,
        earnings_yield=0.06,
        gross_margin=0.5,
        operating_margin=0.20,
        roe=0.15,
        debt_to_equity=0.5,
        free_cash_flow=1.0,
        revenue_yoy=0.20,
        earnings_yoy=0.25,
        fcf_yoy=0.18,
        return_3m=10.0,
        return_1y=15.0,
        rsi_14=55.0,
        volatility_30d=0.20,
        max_drawdown=-0.20,
        beta=1.0,
        metrics_as_of=metrics_as_of,
    )
    s = score_equity(symbol, inputs)
    s.model_score = score
    s.overall_score = score
    snap = db.record_research_snapshot(score=s)
    # Pin only the just-inserted row.
    with db.session_scope() as sess:
        sess.execute(
            update(ResearchSnapshot)
            .where(ResearchSnapshot.id == snap.id)
            .values(captured_at=captured_at)
        )
    return snap.id


# ---------------------------------------------------------------------------
# latest_research_snapshot must not fall back from a stale latest
# ---------------------------------------------------------------------------


def _norm(dt: datetime) -> datetime:
    """Normalise a datetime to naive UTC for comparison with the
    timezone-naive values that come back from SQLite."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def test_latest_research_snapshot_returns_latest_not_older_actionable():
    """Seed two snapshots: older is actionable, newer is stale.  The
    default ``latest_research_snapshot`` call must return the *newer*
    row even though it's stale - the caller decides whether to filter
    by actionability.
    """
    now = datetime.now(timezone.utc)
    older = now - timedelta(days=10)
    newer = now - timedelta(days=1)
    older_as_of = now - timedelta(days=2)
    newer_as_of = now - timedelta(days=700)  # stale (> 540 days)

    _seed_snapshot("AAPL", captured_at=older, metrics_as_of=older_as_of, score=80.0)
    _seed_snapshot("AAPL", captured_at=newer, metrics_as_of=newer_as_of, score=40.0)

    snap = db.latest_research_snapshot("AAPL", model_id=EQUITY_MODEL_VERSION)
    assert snap is not None
    # The latest by captured_at is the newer row, even though its
    # metrics are stale.
    assert _norm(snap.captured_at) == _norm(newer)
    assert _norm(snap.metrics_as_of) == _norm(newer_as_of)
    # Freshness is recomputed on read: metrics_as_of is > 540 days old
    # so is_stale must be True.
    assert snap.is_stale is True


def test_latest_research_snapshot_require_actionable_skips_stale_latest():
    """``require_actionable=True`` returns the latest *eligible* row,
    not the latest overall.  When the latest is stale, this returns
    None rather than rewinding to an older actionable row - the
    caller asked for the latest AND-eligible row, and we don't
    silently pick an older snapshot."""
    now = datetime.now(timezone.utc)
    older = now - timedelta(days=10)
    newer = now - timedelta(days=1)
    _seed_snapshot("AAPL", captured_at=older, metrics_as_of=now - timedelta(days=2), score=80.0)
    _seed_snapshot("AAPL", captured_at=newer, metrics_as_of=now - timedelta(days=700), score=40.0)

    snap = db.latest_research_snapshot(
        "AAPL", model_id=EQUITY_MODEL_VERSION, require_actionable=True
    )
    assert snap is None  # the only latest is stale; we don't rewind


# ---------------------------------------------------------------------------
# top_research_snapshots must select most-recent per (symbol, model)
# BEFORE filtering
# ---------------------------------------------------------------------------


def test_top_research_snapshots_uses_latest_per_symbol():
    """When two snapshots exist for the same (symbol, model), only
    the latest is eligible for ranking - even if an older one scores
    higher.
    """
    now = datetime.now(timezone.utc)
    older = now - timedelta(days=10)
    newer = now - timedelta(days=1)
    _seed_snapshot("AAPL", captured_at=older, metrics_as_of=now - timedelta(days=2), score=95.0)
    _seed_snapshot("AAPL", captured_at=newer, metrics_as_of=now - timedelta(days=2), score=30.0)

    rows = db.top_research_snapshots(
        model_id=EQUITY_MODEL_VERSION,
        actionable_only=False,
        exclude_stale=False,
    )
    aapl_rows = [r for r in rows if r.symbol == "AAPL"]
    assert len(aapl_rows) == 1
    assert _norm(aapl_rows[0].captured_at) == _norm(newer)
    assert aapl_rows[0].overall_score == 30.0


def test_top_research_snapshots_excludes_stale_latest_from_ranking():
    """If the *latest* snapshot for a symbol is stale, the symbol
    must NOT appear in the default ranking even if the older
    actionable snapshot exists - the latest-is-stale signal wins."""
    now = datetime.now(timezone.utc)
    older = now - timedelta(days=10)
    newer = now - timedelta(days=1)
    _seed_snapshot("MSFT", captured_at=older, metrics_as_of=now - timedelta(days=2), score=85.0)
    _seed_snapshot("MSFT", captured_at=newer, metrics_as_of=now - timedelta(days=700), score=50.0)

    rows = db.top_research_snapshots(
        model_id=EQUITY_MODEL_VERSION,
        actionable_only=True,
        exclude_stale=True,
    )
    msft_rows = [r for r in rows if r.symbol == "MSFT"]
    assert msft_rows == []  # latest is stale, excluded entirely


def test_top_research_snapshots_recomputes_freshness_on_read():
    """A snapshot whose ``metrics_as_of`` was fresh at write time
    but is stale at read time must report ``is_stale=True`` when the
    caller reads it."""
    now = datetime.now(timezone.utc)
    captured = now - timedelta(days=5)
    # metrics_as_of was 600 days ago at write time -> must be stale now
    metrics_as_of = now - timedelta(days=600)
    _seed_snapshot("GOOGL", captured_at=captured, metrics_as_of=metrics_as_of, score=75.0)

    rows = db.top_research_snapshots(
        model_id=EQUITY_MODEL_VERSION,
        actionable_only=False,
        exclude_stale=False,
    )
    goog = [r for r in rows if r.symbol == "GOOGL"][0]
    assert goog.is_stale is True


# ---------------------------------------------------------------------------
# "newer actionable must NOT shadow older stale"
# ---------------------------------------------------------------------------


def test_older_actionable_does_not_replace_newer_stale_in_default_query():
    """The supervisor's exact scenario: a symbol has an older
    actionable snapshot AND a newer stale snapshot.  The default
    query (which wants actionable+not-stale) must NOT pick the older
    actionable row - that would be a silent rewind."""
    now = datetime.now(timezone.utc)
    older = now - timedelta(days=30)
    newer = now - timedelta(days=1)
    # Older: fresh + actionable, high score
    _seed_snapshot("NVDA", captured_at=older, metrics_as_of=now - timedelta(days=10), score=90.0)
    # Newer: stale + low score
    _seed_snapshot("NVDA", captured_at=newer, metrics_as_of=now - timedelta(days=800), score=20.0)

    # Default ranking: must NOT include NVDA (latest is stale).
    default_rows = db.top_research_snapshots(
        model_id=EQUITY_MODEL_VERSION,
        actionable_only=True,
        exclude_stale=True,
    )
    assert [r for r in default_rows if r.symbol == "NVDA"] == []

    # include_inactive: must include the latest (stale, low-score).
    all_rows = db.top_research_snapshots(
        model_id=EQUITY_MODEL_VERSION,
        actionable_only=False,
        exclude_stale=False,
    )
    nvda_latest = [r for r in all_rows if r.symbol == "NVDA"]
    assert len(nvda_latest) == 1
    assert _norm(nvda_latest[0].captured_at) == _norm(newer)
    assert nvda_latest[0].is_stale is True

    # And latest_research_snapshot(default) returns the latest (stale) row.
    snap = db.latest_research_snapshot("NVDA", model_id=EQUITY_MODEL_VERSION)
    assert snap is not None
    assert _norm(snap.captured_at) == _norm(newer)
    assert snap.is_stale is True
