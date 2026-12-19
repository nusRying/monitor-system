"""Portfolio P&L helpers.

Currency awareness
------------------
The dashboard server (:mod:`monitor.dashboard.server`) is responsible for
grouping positions by currency because it has access to the full
:class:`WatchlistItem` and the latest quote cache. This module offers
pure-math helpers that the API layer calls into; the API layer is the
single place that knows how to merge currencies safely.

We deliberately do **not** add positions in different currencies together
- ``valuation_totals`` returns per-currency totals only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional

from monitor.providers.base import Quote


@dataclass
class PositionValuation:
    symbol: str
    asset_kind: str
    quantity: float
    cost_basis: float  # total cost in position currency
    avg_cost: float
    currency: str
    price: Optional[float]
    market_value: Optional[float]
    unrealized_pnl: Optional[float]
    unrealized_pnl_pct: Optional[float]
    price_source: str
    price_data_kind: str
    price_timestamp: str
    is_fresh: bool
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def value_positions(quotes: Iterable[Quote], positions) -> List[PositionValuation]:
    """Match ``positions`` (storage rows) against fresh ``quotes``.

    Positions without a usable quote are returned with ``price=None`` and
    ``unrealized_pnl=None`` so callers can render them as "no quote".
    """
    quote_by_symbol = {q.symbol.upper(): q for q in quotes}
    out: List[PositionValuation] = []
    for pos in positions:
        sym = pos.item.symbol.upper()
        q = quote_by_symbol.get(sym)
        if q is None or not q.is_valid_price():
            out.append(
                PositionValuation(
                    symbol=sym,
                    asset_kind=pos.item.asset_kind,
                    quantity=float(pos.quantity),
                    cost_basis=float(pos.cost_basis),
                    avg_cost=float(pos.cost_basis) / float(pos.quantity) if pos.quantity else 0.0,
                    currency=pos.currency,
                    price=None,
                    market_value=None,
                    unrealized_pnl=None,
                    unrealized_pnl_pct=None,
                    price_source="",
                    price_data_kind="unavailable",
                    price_timestamp="",
                    is_fresh=False,
                    error="no quote available",
                )
            )
            continue
        market_value = pos.quantity * q.price
        unrealized = market_value - pos.cost_basis
        pct = (unrealized / pos.cost_basis * 100.0) if pos.cost_basis else 0.0
        out.append(
            PositionValuation(
                symbol=sym,
                asset_kind=pos.item.asset_kind,
                quantity=float(pos.quantity),
                cost_basis=float(pos.cost_basis),
                avg_cost=float(pos.cost_basis) / float(pos.quantity) if pos.quantity else 0.0,
                currency=pos.currency or q.currency,
                price=float(q.price),
                market_value=market_value,
                unrealized_pnl=unrealized,
                unrealized_pnl_pct=pct,
                price_source=q.source,
                price_data_kind=q.data_kind,
                price_timestamp=q.timestamp.isoformat() if q.timestamp else "",
                is_fresh=True,
            )
        )
    return out


def valuation_totals(valuations: Iterable[PositionValuation]) -> dict:
    """Aggregate totals for a single-currency slice of valuations."""
    total_cost = 0.0
    total_mv = 0.0
    positions = 0
    unavailable = 0
    for v in valuations:
        positions += 1
        total_cost += v.cost_basis
        if v.market_value is not None:
            total_mv += v.market_value
        else:
            unavailable += 1
    pnl = total_mv - total_cost
    pct = (pnl / total_cost * 100.0) if total_cost else 0.0
    return {
        "total_cost": total_cost,
        "total_market_value": total_mv,
        "unrealized_pnl": pnl,
        "unrealized_pnl_pct": pct,
        "positions": positions,
        "unavailable": unavailable,
    }
