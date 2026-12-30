"""Portfolio P&L helpers.

Currency handling
-----------------
The dashboard server (:mod:`monitor.dashboard.server`) requests a
position-by-position valuation through :func:`value_positions`. When
the watchlist row's quote currency matches the position's currency the
valuation is computed directly. When they differ, the position is
marked ``valuation_unavailable`` and the dashboard surfaces a clear
"FX required" annotation rather than silently summing incompatible
currencies.

Aggregation (``valuation_totals``) is therefore per-currency. The
caller passes positions of a single currency slice and gets totals in
that slice.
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
    valuation_unavailable: bool = False
    valuation_reason: Optional[str] = None

    def to_dict(self) -> dict:
        return self.__dict__.copy()


def value_positions(
    quotes: Iterable[Quote],
    positions,
    fx_rates: Optional[dict] = None,
) -> List[PositionValuation]:
    """Match ``positions`` (storage rows) against fresh ``quotes``.

    FX-or-unavailable semantics:

    - If the watchlist row's quote currency equals the position's
      currency, the valuation is computed directly.
    - If they differ and no ``fx_rates`` entry covers the conversion,
      the position is flagged ``valuation_unavailable = True`` and
      ``valuation_reason = "cross_currency"``; no synthetic market
      value is emitted.
    - If they differ and ``fx_rates[<from>-><to>]`` is provided, the
      valuation is performed in the position's currency using the rate
      and the result is normalised.
    """
    fx_rates = fx_rates or {}
    quote_by_symbol = {q.symbol.upper(): q for q in quotes}
    out: List[PositionValuation] = []
    for pos in positions:
        sym = pos.item.symbol.upper()
        q = quote_by_symbol.get(sym)
        # Default quote_currency lives on the watchlist row; positions
        # record the cost currency.
        watch_currency = pos.item.quote_currency or "USD"
        pos_currency = pos.currency or watch_currency
        avg_cost = float(pos.cost_basis) / float(pos.quantity) if pos.quantity else 0.0
        if q is None or not q.is_valid_price() or q.price is None:
            out.append(
                PositionValuation(
                    symbol=sym,
                    asset_kind=pos.item.asset_kind,
                    quantity=float(pos.quantity),
                    cost_basis=float(pos.cost_basis),
                    avg_cost=avg_cost,
                    currency=pos_currency,
                    price=None,
                    market_value=None,
                    unrealized_pnl=None,
                    unrealized_pnl_pct=None,
                    price_source="",
                    price_data_kind="unavailable",
                    price_timestamp="",
                    is_fresh=False,
                    error="no quote available",
                    valuation_unavailable=True,
                    valuation_reason="missing_quote",
                )
            )
            continue

        price = float(q.price)
        if pos_currency != watch_currency:
            rate_key = f"{watch_currency}->{pos_currency}"
            rate = fx_rates.get(rate_key)
            if rate is None:
                out.append(
                    PositionValuation(
                        symbol=sym,
                        asset_kind=pos.item.asset_kind,
                        quantity=float(pos.quantity),
                        cost_basis=float(pos.cost_basis),
                        avg_cost=avg_cost,
                        currency=pos_currency,
                        price=price,
                        market_value=None,
                        unrealized_pnl=None,
                        unrealized_pnl_pct=None,
                        price_source=q.source,
                        price_data_kind=q.data_kind,
                        price_timestamp=q.timestamp.isoformat() if q.timestamp else "",
                        is_fresh=True,
                        error=None,
                        valuation_unavailable=True,
                        valuation_reason=f"cross_currency:{watch_currency}->{pos_currency}",
                    )
                )
                continue
            price = price * float(rate)

        market_value = pos.quantity * price
        unrealized = market_value - pos.cost_basis
        pct = (unrealized / pos.cost_basis * 100.0) if pos.cost_basis else 0.0
        out.append(
            PositionValuation(
                symbol=sym,
                asset_kind=pos.item.asset_kind,
                quantity=float(pos.quantity),
                cost_basis=float(pos.cost_basis),
                avg_cost=avg_cost,
                currency=pos_currency,
                price=price,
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
    """Aggregate totals for a single-currency slice of valuations.

    Positions with ``valuation_unavailable = True`` are excluded from
    the totals so the dashboard never reports an incomplete sum as a
    complete valuation.
    """
    total_cost = 0.0
    total_mv = 0.0
    positions = 0
    unavailable = 0
    for v in valuations:
        positions += 1
        if v.valuation_unavailable:
            unavailable += 1
            continue
        total_cost += v.cost_basis
        if v.market_value is not None:
            total_mv += v.market_value
    pnl = total_mv - total_cost
    pct = (pnl / total_cost * 100.0) if total_cost else 0.0
    return {
        "total_cost": total_cost,
        "total_market_value": total_mv,
        "unrealized_pnl": pnl,
        "unrealized_pnl_pct": pct,
        "positions": positions,
        "unavailable": unavailable,
        "is_complete": unavailable == 0,
    }
