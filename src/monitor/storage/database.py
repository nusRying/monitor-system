"""SQLite session management and CRUD helpers."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterable, List, Optional

from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from monitor.core.config import get_settings
from monitor.core.logging import get_logger
from monitor.core.types import AssetKind
from monitor.storage.models import AlertEvent, AlertRule, Base, PortfolioPosition, WatchlistItem

LOG = get_logger(__name__)

_engine: Optional[Engine] = None
_SessionLocal: Optional[sessionmaker] = None


def engine() -> Engine:
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_engine(
            settings.database_url,
            echo=False,
            future=True,
            connect_args={"check_same_thread": False},
        )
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


# ---------------------------------------------------------------------------
# Watchlist
# ---------------------------------------------------------------------------


def add_to_watchlist(
    symbol: str,
    asset_kind: AssetKind,
    *,
    display_name: Optional[str] = None,
    note: Optional[str] = None,
) -> WatchlistItem:
    sym = symbol.upper().strip()
    with session_scope() as s:
        existing = s.execute(select(WatchlistItem).where(WatchlistItem.symbol == sym)).scalar_one_or_none()
        if existing is not None:
            LOG.info("watchlist.add.skip symbol=%s reason=already_present", sym)
            existing.active = True
            if display_name and not existing.display_name:
                existing.display_name = display_name
            if note and not existing.note:
                existing.note = note
            return existing

        item = WatchlistItem(
            symbol=sym,
            asset_kind=asset_kind.value,
            display_name=display_name,
            note=note,
            active=True,
        )
        s.add(item)
        s.flush()
        s.refresh(item)
        LOG.info("watchlist.add symbol=%s kind=%s", sym, asset_kind.value)
        return item


def list_watchlist(active_only: bool = True) -> List[WatchlistItem]:
    with session_scope() as s:
        stmt = select(WatchlistItem)
        if active_only:
            stmt = stmt.where(WatchlistItem.active.is_(True))
        return list(s.execute(stmt).scalars())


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
# Alerts
# ---------------------------------------------------------------------------


def create_alert(
    symbol: str,
    *,
    name: str,
    kind: str,
    threshold: float,
    direction: str = "above",
) -> AlertRule:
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
            enabled=True,
        )
        s.add(rule)
        s.flush()
        s.refresh(rule)
        LOG.info("alert.create symbol=%s kind=%s threshold=%s", sym, kind, threshold)
        return rule


def list_alerts(enabled_only: bool = True) -> List[AlertRule]:
    with session_scope() as s:
        stmt = select(AlertRule).join(WatchlistItem)
        if enabled_only:
            stmt = stmt.where(AlertRule.enabled.is_(True), WatchlistItem.active.is_(True))
        return list(s.execute(stmt).scalars())


def record_alert_event(alert_id: int, symbol: str, price: float, message: str) -> AlertEvent:
    sym = symbol.upper().strip()
    with session_scope() as s:
        evt = AlertEvent(alert_id=alert_id, symbol=sym, price=price, message=message)
        s.add(evt)
        s.flush()
        s.refresh(evt)
        LOG.info("alert.event symbol=%s price=%s message=%s", sym, price, message)
        return evt


def mark_alert_event_notified(event_id: int) -> None:
    with session_scope() as s:
        evt = s.get(AlertEvent, event_id)
        if evt is not None:
            evt.notified = True


def update_alert_state(alert_id: int, *, last_fired_at: datetime, last_value: float) -> None:
    with session_scope() as s:
        rule = s.get(AlertRule, alert_id)
        if rule is not None:
            rule.last_fired_at = last_fired_at
            rule.last_value = last_value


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
        LOG.info("position.upsert symbol=%s qty=%s cost=%s", sym, quantity, cost_basis)
        return pos


def list_positions(active_only: bool = True) -> List[PortfolioPosition]:
    with session_scope() as s:
        stmt = select(PortfolioPosition).join(WatchlistItem)
        if active_only:
            stmt = stmt.where(PortfolioPosition.closed_at.is_(None), WatchlistItem.active.is_(True))
        return list(s.execute(stmt).scalars())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
