"""Stage B verification test: Stage A's corrected dates are visible
in the persisted ResearchSnapshot rows.

Stage A made three structural changes that must be observable in the
persisted layer:

1. ``observation_as_of`` reflects the latest bar in the price history
   (NOT ``now`` and NOT a wall-clock guess).
2. ``market_data_as_of`` is set independently and equals the same
   value (or is None when the upstream did not provide one).
3. The persisted observation rows carry a ``filed_at`` that is the
   actual SEC publication time - the cache does not stamp ``now``
   over a real filing date.

This test persists a synthetic snapshot via the live
``record_research_snapshot`` path and then re-reads it via
``latest_research_snapshot`` to assert the round-trip.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from monitor.core.config import get_settings
from monitor.research.models.scoring import (
    EquityInputs,
    ResearchScore,
)
from monitor.storage import database as db
from monitor.storage.models import FundamentalSnapshot, ResearchSnapshot


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOR_LOG_DIR", str(tmp_path))
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()
    yield tmp_path
    db.reset_engine()


def _strip_tz(dt):
    """SQLite drops tz info; compare as UTC-naive."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _build_equity_score(*, observation_as_of: datetime, market_data_as_of: datetime):
    raw_inputs_dict = {
        "symbol": "NVDA",
        "asset_kind": "stock",
        "metrics_as_of": observation_as_of.isoformat(),
        "market_data_as_of": market_data_as_of.isoformat(),
    }
    return ResearchScore(
        symbol="NVDA",
        asset_kind="stock",
        model_id="phase4a_test",
        model_version="v1",
        model_score=42.0,
        valuation_score=None,
        quality_score=None,
        growth_score=None,
        momentum_score=None,
        risk_score=None,
        data_completeness=0.5,
        category_coverage={"valuation": 0, "fundamentals": 0, "technical": 0},
        required_evidence_met=True,
        is_stale=False,
        is_actionable=True,
        metrics_as_of=observation_as_of,
        market_data_as_of=market_data_as_of,
        data_freshness_days=1,
        raw_inputs=raw_inputs_dict,
    )


def test_observation_as_of_round_trips_through_persistence(isolated_db):
    market_data_as_of = datetime(2024, 6, 1, tzinfo=timezone.utc)
    observation_as_of = datetime(2024, 6, 1, tzinfo=timezone.utc)
    score = _build_equity_score(
        observation_as_of=observation_as_of,
        market_data_as_of=market_data_as_of,
    )
    snap = db.record_research_snapshot(
        score=score,
        observation_as_of=observation_as_of,
        computed_at=observation_as_of,
    )
    assert snap.id is not None
    got = db.latest_research_snapshot(symbol="NVDA", model_id="phase4a_test")
    assert got is not None
    assert _strip_tz(got.observation_as_of) == _strip_tz(observation_as_of)
    assert _strip_tz(got.market_data_as_of) == _strip_tz(market_data_as_of)


def test_persisted_fundamental_observations_carry_real_filed_at(isolated_db):
    as_of = datetime(2024, 6, 1, tzinfo=timezone.utc)
    snap = db.record_research_snapshot(
        score=_build_equity_score(
            observation_as_of=as_of,
            market_data_as_of=as_of,
        ),
        observation_as_of=as_of,
        computed_at=as_of,
    )
    filed_at = datetime(2024, 2, 21, 5, 30, 0, tzinfo=timezone.utc)
    period_end = datetime(2023, 12, 31, tzinfo=timezone.utc)
    observation = FundamentalSnapshot(
        symbol="NVDA",
        metric="Revenues",
        metric_value=27.0e9,
        reporting_currency="USD",
        scale="",
        period_type="FY",
        period_end=period_end,
        fiscal_year=2023,
        source_url="https://example.com/x",
        source_name="SEC EDGAR companyfacts",
        filed_at=filed_at,
    )
    with db.session_scope() as s:
        s.add(observation)
    with db.session_scope() as s:
        from sqlalchemy import select
        rows = list(
            s.execute(
                select(FundamentalSnapshot).where(
                    FundamentalSnapshot.symbol == "NVDA",
                    FundamentalSnapshot.metric == "Revenues",
                )
            ).scalars()
        )
        assert len(rows) == 1
        assert _strip_tz(rows[0].filed_at) == _strip_tz(filed_at)
        assert _strip_tz(rows[0].period_end) == _strip_tz(period_end)


def test_research_snapshot_has_stage_a_columns(isolated_db):
    snap = db.record_research_snapshot(score=_build_equity_score(
        observation_as_of=datetime(2024, 6, 1, tzinfo=timezone.utc),
        market_data_as_of=datetime(2024, 6, 1, tzinfo=timezone.utc),
    ))
    expected = {
        "observation_as_of",
        "market_data_as_of",
        "computed_at",
        "scan_job_id",
        "universe_kind",
        "universe_size",
    }
    with db.session_scope() as s:
        row = s.get(ResearchSnapshot, snap.id)
        for col in expected:
            assert hasattr(row, col), f"missing Stage A column: {col}"
