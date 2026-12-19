"""Portfolio P&L computation, decoupled from any provider."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List

from monitor.providers.base import Quote


@dataclass
class PositionValuation:
    symbol: str
    asset_kind: str
    quantity: float
    cost_basis: float  # total cost in position currency
    avg_cost: float
    currency: str
    price: float
    market_value: float
    unrealized_pnl: float
    unrealized_pnl_pct: float
    price_source: str
    price_data_kind: str
    price_timestamp: str

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def value_positions(quotes: Iterable[Quote], positions) -> List[PositionValuation]:
    """Match ``positions`` (storage rows) against fresh ``quotes``.

    Positions without a quote are skipped (the dashboard surfaces them
    as 'no quote available').
    """
    quote_by_symbol = {q.symbol.upper(): q for q in quotes}
    out: List[PositionValuation] = []
    for pos in positions:
        # SQLAlchemy models expose .symbol via the relationship
        sym = pos.item.symbol.upper()
        q = quote_by_symbol.get(sym)
        if q is None:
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
            )
        )
    return out


def portfolio_totals(valuations: Iterable[PositionValuation]) -> dict:
    total_cost = 0.0
    total_mv = 0.0
    for v in valuations:
        total_cost += v.cost_basis
        total_mv += v.market_value
    pnl = total_mv - total_cost
    pct = (pnl / total_cost * 100.0) if total_cost else 0.0
    return {
        "total_cost": total_cost,
        "total_market_value": total_mv,
        "unrealized_pnl": pnl,
        "unrealized_pnl_pct": pct,
        "positions": len(list(valuations)) if not isinstance(valuations, list) else len(valuations),
    }
