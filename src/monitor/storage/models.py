"""SQLAlchemy models for watchlist, alerts, portfolio, quote cache and outbox.

The schema is intentionally additive compared to Phase 1:

- ``QuoteCache``       -> latest price observation per symbol written by the
                          monitor worker; the dashboard reads from here.
- ``WorkerHeartbeat``  -> single-row health record so the dashboard can
                          surface worker liveness.
- ``NotificationOutbox`` -> durable notification queue with bounded retries
                          and ``pending / delivered / failed`` lifecycle.
- ``PriceObservation`` -> append-only timestamped price history used by
                          percent_change / window alerts. One row per
                          successful worker poll. The alert engine
                          computes changes over ``period_seconds`` from
                          this table; previous-poll comparison is no
                          longer used.

Schema version is stored in ``schema_meta`` so migrations can branch on it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


SCHEMA_VERSION = 12


class Base(DeclarativeBase):
    pass


class SchemaMeta(Base):
    __tablename__ = "schema_meta"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    value: Mapped[str] = mapped_column(String(64), nullable=False)


class WatchlistItem(Base):
    __tablename__ = "watchlist"
    __table_args__ = (UniqueConstraint("symbol", name="uq_watchlist_symbol"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    asset_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    display_name: Mapped[Optional[str]] = mapped_column(String(128))
    note: Mapped[Optional[str]] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    preferred_provider: Mapped[Optional[str]] = mapped_column(String(32))
    quote_currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    next_poll_at: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    last_poll_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    poll_priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )

    alerts: Mapped[list["AlertRule"]] = relationship(
        back_populates="item", cascade="all, delete-orphan", lazy="selectin"
    )
    positions: Mapped[list["PortfolioPosition"]] = relationship(
        back_populates="item", cascade="all, delete-orphan", lazy="selectin"
    )


class QuoteCache(Base):
    """Latest quote observation for a watchlist symbol, written by the worker.

    ``data_kind`` distinguishes live, delayed, last_known_good, historical,
    demo and unavailable. ``is_fresh`` is computed at write time; the
    dashboard recalculates freshness on read so a cached quote can be
    marked stale without rewriting it.
    """

    __tablename__ = "quote_cache"
    __table_args__ = (UniqueConstraint("symbol", name="uq_quote_cache_symbol"),)

    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    asset_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    change: Mapped[Optional[float]] = mapped_column(Float)
    change_percent: Mapped[Optional[float]] = mapped_column(Float)
    day_high: Mapped[Optional[float]] = mapped_column(Float)
    day_low: Mapped[Optional[float]] = mapped_column(Float)
    volume: Mapped[Optional[float]] = mapped_column(Float)
    market_cap: Mapped[Optional[float]] = mapped_column(Float)
    quote_timestamp: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    data_kind: Mapped[str] = mapped_column(String(16), default="live", nullable=False)
    is_fresh: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    error: Mapped[Optional[str]] = mapped_column(Text)


class PriceObservation(Base):
    """Append-only record of every successful quote fetch.

    Powers percent_change and any future window-based analytics. Rows are
    pruned by ``monitor prune-observations`` once they exceed the longest
    configured ``period_seconds`` plus a safety margin.
    """

    __tablename__ = "price_observations"
    __table_args__ = (
        Index("ix_obs_symbol_ts", "symbol", "quote_timestamp"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    asset_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    quote_timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    data_kind: Mapped[str] = mapped_column(String(16), default="live", nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )


class AlertRule(Base):
    __tablename__ = "alerts"
    __table_args__ = (UniqueConstraint("watchlist_id", "name", name="uq_alert_per_item"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    watchlist_id: Mapped[int] = mapped_column(
        ForeignKey("watchlist.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    threshold: Mapped[float] = mapped_column(Float, nullable=False)
    direction: Mapped[str] = mapped_column(String(8), default="above", nullable=False)
    mode: Mapped[str] = mapped_column(String(16), default="recurring", nullable=False)
    period_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    notify_on_create: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_evaluated_value: Mapped[Optional[float]] = mapped_column(Float)
    last_fired_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_fired_value: Mapped[Optional[float]] = mapped_column(Float)
    armed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    cross_state: Mapped[str] = mapped_column(String(16), default="reset", nullable=False)
    # Timestamp of the last reset transition (signal for the alert
    # engine that a genuine "back to unsatisfied" has been observed
    # since the rule was created). NULL until the first reset happens.
    last_reset_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    # Was the most-recent evaluation's condition triggered? Combined
    # with ``cross_state`` this lets the engine detect a true
    # triggered -> untriggered transition for the reset signal.
    last_was_triggered: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, onupdate=_utcnow, nullable=False
    )

    item: Mapped["WatchlistItem"] = relationship(back_populates="alerts", lazy="joined")


class AlertEvent(Base):
    """History of fired alerts. One row per crossing, deduped by fingerprint."""

    __tablename__ = "alert_events"
    __table_args__ = (
        UniqueConstraint("fingerprint", name="uq_alert_event_fingerprint"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alert_id: Mapped[int] = mapped_column(
        ForeignKey("alerts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    data_kind: Mapped[str] = mapped_column(String(16), default="live", nullable=False)
    quote_timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(96), nullable=False)
    outbox_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("notification_outbox.id", ondelete="SET NULL")
    )
    fired_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class PortfolioPosition(Base):
    __tablename__ = "positions"
    __table_args__ = (UniqueConstraint("watchlist_id", name="uq_position_per_item"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    watchlist_id: Mapped[int] = mapped_column(
        ForeignKey("watchlist.id", ondelete="CASCADE"), nullable=False, index=True
    )
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    cost_basis: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    note: Mapped[Optional[str]] = mapped_column(Text)

    item: Mapped["WatchlistItem"] = relationship(back_populates="positions", lazy="joined")


class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeat"

    worker_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_tick_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_full_poll_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    symbols_tracked: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tick_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    alerts_fired: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    polls_succeeded: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    polls_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    polls_skipped: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    last_error_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    pid: Mapped[Optional[int]] = mapped_column(Integer)


class NotificationOutbox(Base):
    """Durable notification queue.

    Each row targets one *logical destination* (apprise URL id) and one
    alert event. ``status`` advances pending -> delivered | failed with
    attempts capped at ``MAX_NOTIFICATION_ATTEMPTS``. ``fingerprint`` is
    the alert_event fingerprint + destination id, so restart replay
    cannot duplicate a successful delivery.
    """

    __tablename__ = "notification_outbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alert_event_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("alert_events.id", ondelete="CASCADE"), index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # Non-sensitive identifier for the destination: e.g. ``telegram:bot:****``.
    destination_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    locked_by: Mapped[Optional[str]] = mapped_column(String(64))
    locked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


# ---------------------------------------------------------------------------
# Research tables (Phase 3)
# ---------------------------------------------------------------------------


class FundamentalSnapshot(Base):
    """Per-symbol fundamental metrics captured at a point in time.

    A single (symbol, period_end, period_type) tuple is unique; we keep
    one row per metric so ``metric`` is part of the natural key.
    """

    __tablename__ = "fundamental_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "metric",
            "period_end",
            "period_type",
            name="uq_fundamental_snapshot",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    metric: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    # ``metric_value`` is the raw number in the source's reporting unit.
    metric_value: Mapped[Optional[float]] = mapped_column(Float)
    # ``reporting_currency`` and ``scale`` (USD thousands, millions, ...)
    # describe the unit. The dashboard surfaces these so consumers never
    # have to guess.
    reporting_currency: Mapped[str] = mapped_column(String(8), default="USD")
    scale: Mapped[str] = mapped_column(String(16), default="")
    period_type: Mapped[str] = mapped_column(String(8), nullable=False)  # FY | Q1-Q4
    period_end: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    fiscal_year: Mapped[Optional[int]] = mapped_column(Integer)
    source_url: Mapped[str] = mapped_column(String(512))
    source_name: Mapped[str] = mapped_column(String(64), default="")
    filed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


class ResearchSnapshot(Base):
    """Versioned research output for a single symbol + scoring model.

    Each snapshot stores the model output, raw inputs the model saw,
    indicator metrics, evidence (rationale, missing metrics) and
    provenance. Historical snapshots are immutable - new evaluations
    write new rows with a fresh ``captured_at`` timestamp; the existing
    ``uq_research_snapshot`` constraint makes that explicit.
    """

    __tablename__ = "research_snapshots"
    __table_args__ = (
        UniqueConstraint("symbol", "model_id", "captured_at", name="uq_research_snapshot"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    asset_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    model_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scoring_model_version: Mapped[str] = mapped_column(String(32), default="1")
    # Components.
    overall_score: Mapped[float] = mapped_column(Float, nullable=False)
    valuation_score: Mapped[float] = mapped_column(Float, nullable=False)
    quality_score: Mapped[float] = mapped_column(Float, nullable=False)
    growth_score: Mapped[float] = mapped_column(Float, nullable=False)
    momentum_score: Mapped[float] = mapped_column(Float, nullable=False)
    risk_score: Mapped[float] = mapped_column(Float, nullable=False)
    # Evidence / completeness.
    data_completeness: Mapped[float] = mapped_column(Float, nullable=False)
    category_coverage_json: Mapped[str] = mapped_column(Text, default="{}")
    required_evidence_met: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_stale: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_actionable: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Free-text layers.
    rationale_json: Mapped[str] = mapped_column(Text, default="{}")
    risks_json: Mapped[str] = mapped_column(Text, default="{}")
    positives_json: Mapped[str] = mapped_column(Text, default="{}")
    negatives_json: Mapped[str] = mapped_column(Text, default="{}")
    missing_metrics_json: Mapped[str] = mapped_column(Text, default="[]")
    is_complete: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Provenance + inputs.
    raw_inputs_json: Mapped[str] = mapped_column(Text, default="{}")
    indicator_metrics_json: Mapped[str] = mapped_column(Text, default="{}")
    sources_json: Mapped[str] = mapped_column(Text, default="[]")
    metrics_as_of: Mapped[Optional[datetime]] = mapped_column(DateTime)
    data_freshness_days: Mapped[Optional[int]] = mapped_column(Integer)
    # Phase 3B: explicit observation vs computation timestamps +
    # persistent job / universe provenance so every row can be
    # reproduced and attributed to a specific scheduler / manual run.
    observation_as_of: Mapped[Optional[datetime]] = mapped_column(DateTime)
    # Phase 4A: market-data timestamp (latest bar in the source price
    # history).  Tracked independently of the GAAP filing date.
    market_data_as_of: Mapped[Optional[datetime]] = mapped_column(DateTime)
    computed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    scan_job_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    universe_kind: Mapped[Optional[str]] = mapped_column(String(16))
    universe_size: Mapped[Optional[int]] = mapped_column(Integer)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False, index=True)

    def to_dict(self) -> dict:
        import json as _json

        def _load(s):
            if not s:
                return {}
            try:
                return _json.loads(s)
            except ValueError:
                return {}

        return {
            "id": self.id,
            "symbol": self.symbol,
            "asset_kind": self.asset_kind,
            "model_id": self.model_id,
            "scoring_model_version": self.scoring_model_version,
            "overall_score": round(self.overall_score, 4),
            "valuation_score": round(self.valuation_score, 4) if self.valuation_score is not None else None,
            "quality_score": round(self.quality_score, 4) if self.quality_score is not None else None,
            "growth_score": round(self.growth_score, 4) if self.growth_score is not None else None,
            "momentum_score": round(self.momentum_score, 4) if self.momentum_score is not None else None,
            "risk_score": round(self.risk_score, 4) if self.risk_score is not None else None,
            "data_completeness": round(self.data_completeness, 4),
            "category_coverage": _load(self.category_coverage_json),
            "required_evidence_met": bool(self.required_evidence_met),
            "is_stale": bool(self.is_stale),
            "is_actionable": bool(self.is_actionable),
            "rationale": _load(self.rationale_json),
            "risks": _load(self.risks_json),
            "positives": _load(self.positives_json),
            "negatives": _load(self.negatives_json),
            "missing_metrics": _load(self.missing_metrics_json),
            "is_complete": bool(self.is_complete),
            "raw_inputs": _load(self.raw_inputs_json),
            "indicator_metrics": _load(self.indicator_metrics_json),
            "sources": _load(self.sources_json),
            "metrics_as_of": self.metrics_as_of.isoformat() if self.metrics_as_of else None,
            "market_data_as_of": self.market_data_as_of.isoformat() if self.market_data_as_of else None,
            "data_freshness_days": self.data_freshness_days,
            "observation_as_of": self.observation_as_of.isoformat() if self.observation_as_of else None,
            "computed_at": self.computed_at.isoformat() if self.computed_at else None,
            "scan_job_id": self.scan_job_id,
            "universe_kind": self.universe_kind,
            "universe_size": self.universe_size,
            "captured_at": self.captured_at.isoformat() if self.captured_at else None,
        }


class NewsItem(Base):
    """Source-attributed news article or filing mention."""

    __tablename__ = "news_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Stable hash of (source, source_id) so the same article is never
    # stored twice across runs.
    fingerprint: Mapped[str] = mapped_column(
        String(128), nullable=False, unique=True, index=True
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_id: Mapped[str] = mapped_column(String(128), default="")
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    url: Mapped[str] = mapped_column(String(512), nullable=False)
    summary: Mapped[str] = mapped_column(Text, default="")
    # Asset tags: comma-separated symbols this article mentions. Kept
    # as a string so the same row can match multiple tickers.
    symbols: Mapped[str] = mapped_column(String(256), default="")
    category: Mapped[str] = mapped_column(String(48), default="")
    published_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "fingerprint": self.fingerprint,
            "source": self.source,
            "source_id": self.source_id,
            "title": self.title,
            "url": self.url,
            "summary": self.summary,
            "symbols": self.symbols,
            "category": self.category,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "captured_at": self.captured_at.isoformat() if self.captured_at else None,
        }


# ---------------------------------------------------------------------------
# Phase 3B - scan error log (drives the "Insufficient data" tab).
# ---------------------------------------------------------------------------


class ScanError(Base):
    """One line per scanner failure; powers the dashboard table."""

    __tablename__ = "scan_errors"
    __table_args__ = (
        Index("ix_scan_errors_kind_ts", "asset_kind", "captured_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    asset_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(String(255), nullable=False)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False, index=True
    )


class ResearchReport(Base):
    """Daily / weekly summary intended for Telegram delivery."""

    __tablename__ = "research_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    period: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    period_start: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    scoring_model_version: Mapped[str] = mapped_column(String(32), default="1")
    body_markdown: Mapped[str] = mapped_column(Text, default="")
    # JSON payload with the structured report (candidates, score
    # deltas, alerts, news).
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    # ``delivered=True`` once the dispatcher has pushed at least one
    # notification for this report (the outbox state is the
    # authoritative record per-row).
    delivered: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)


# ---------------------------------------------------------------------------
# Phase 3B - durable scheduler state.
# ---------------------------------------------------------------------------


class SchedulerJob(Base):
    """One scheduled execution.

    A row in this table represents one concrete instance of a
    daily / weekly scheduler run.  ``status`` advances:

        pending   -> running   -> completed | failed | recovered

    The unique constraint on ``(period_kind, period_label)`` is
    what prevents two concurrent scheduler instances from
    producing duplicate daily / weekly reports - whoever loses the
    race gets a ``UniqueViolation`` and treats the row as already
    taken.

    Phase 4A: ``owner_id`` + ``lease_expires_at`` form an expiring
    ownership lease so two scheduler processes cannot both recover
    and dispatch the same active job.  ``recover_interrupted_jobs``
    only flips a ``running`` row back to ``recovered`` if its lease
    has expired (``now > lease_expires_at``), which prevents a healthy
    worker from being kicked off its job by a second worker that
    just happened to start at the same instant.
    """

    __tablename__ = "scheduler_jobs"
    __table_args__ = (
        UniqueConstraint("period_kind", "period_label", name="uq_scheduler_period"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    period_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    period_label: Mapped[str] = mapped_column(String(64), nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    # Free-form error message when status == 'failed'.
    error: Mapped[Optional[str]] = mapped_column(Text)
    # When a report was successfully generated for this run.
    report_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("research_reports.id", ondelete="SET NULL")
    )
    # Phase 4A: ownership lease.  ``owner_id`` is the scheduler
    # instance that claimed the row; ``lease_expires_at`` is the
    # cutoff after which a second scheduler is allowed to recover
    # the row.  ``recover_interrupted_jobs`` only flips the row when
    # the lease has expired; while the lease is alive the row is
    # considered "owned".
    owner_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    # ``attempts`` counts how many times the scheduler has executed
    # this job.  Bounded so a persistently-failing job cannot loop
    # forever.
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )


class SchedulerDelivery(Base):
    """One delivery attempt per (scheduler_job, destination).

    Tracked independently so a saved report can be re-delivered to
    every destination that did not succeed last time, without
    rewriting the report or losing its history.
    """

    __tablename__ = "scheduler_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "job_id", "destination_id", name="uq_scheduler_delivery"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("scheduler_jobs.id", ondelete="CASCADE"), index=True
    )
    destination_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False
    )
