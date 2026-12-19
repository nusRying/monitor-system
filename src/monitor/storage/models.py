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


SCHEMA_VERSION = 5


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
