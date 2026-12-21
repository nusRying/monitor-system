"""Equal-weight top-K portfolio with holding period + transaction costs.

The portfolio is stateful across rebalances: it carries ``cash``,
``positions`` (a dict of ``symbol -> shares``) and ``cost_basis``
(price at which each position was last acquired).  A rebalance
reshapes the holdings to match a *target* set of symbols with an
*equal-weight* allocation per symbol.

Transaction cost model: 10 bps round-trip default (5 bps on each
leg).  Set ``transaction_cost_bps=0`` for a frictionless run.

No-future-data: the portfolio only sees prices for the *current*
``as_of`` date.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Sequence


@dataclass
class Position:
    symbol: str
    shares: float
    cost_basis: float
    opened_at: datetime


@dataclass
class PortfolioState:
    cash: float
    positions: Dict[str, Position] = field(default_factory=dict)
    as_of: Optional[datetime] = None

    def market_value(self, prices: Dict[str, float]) -> float:
        mv = self.cash
        for sym, pos in self.positions.items():
            p = prices.get(sym, pos.cost_basis)
            mv += pos.shares * p
        return mv

    def held_symbols(self) -> List[str]:
        return list(self.positions.keys())

    def holding_value(self, sym: str, price: float) -> float:
        pos = self.positions.get(sym)
        return pos.shares * price if pos else 0.0


@dataclass
class Trade:
    symbol: str
    side: str
    shares: float
    price: float
    notional: float
    fee_paid: float


@dataclass
class RebalanceResult:
    target_symbols: List[str]
    trades: List[Trade] = field(default_factory=list)
    target_weights: Dict[str, float] = field(default_factory=dict)
    held_value_before: float = 0.0
    held_value_after: float = 0.0
    cash_after: float = 0.0
    turnover: float = 0.0


def rebalance(
    *,
    state: PortfolioState,
    target_symbols: Sequence[str],
    prices: Dict[str, float],
    as_of: datetime,
    target_count: int,
    transaction_cost_bps: float = 10.0,
    cash_drag_per_period: float = 0.0,
) -> RebalanceResult:
    if target_count <= 0:
        return RebalanceResult(target_symbols=[])

    mv_before = state.market_value(prices)

    desired: List[str] = []
    for s in target_symbols[:target_count]:
        if s in prices and prices.get(s) is not None and prices[s] > 0:
            desired.append(s)

    n = len(desired)
    if n == 0:
        return RebalanceResult(
            target_symbols=[],
            held_value_before=mv_before,
            held_value_after=mv_before,
            cash_after=state.cash,
            turnover=0.0,
        )
    target_weight = 1.0 / n
    target_value_per_position = mv_before * target_weight
    fee_half = transaction_cost_bps / 2.0 / 10000.0

    trades: List[Trade] = []
    for sym in list(state.positions.keys()):
        if sym in desired:
            continue
        pos = state.positions[sym]
        price = prices.get(sym, pos.cost_basis)
        if price <= 0:
            continue
        gross = pos.shares * price
        fee = gross * fee_half
        net = gross - fee
        trades.append(Trade(
            symbol=sym, side="sell", shares=pos.shares,
            price=price * (1 - fee_half), notional=net, fee_paid=fee,
        ))
        state.cash += net
        del state.positions[sym]

    for sym in desired:
        price = prices[sym]
        desired_notional = target_value_per_position
        fee = desired_notional * fee_half
        buyable_notional = desired_notional - fee
        shares_to_buy = buyable_notional / (price * (1 + fee_half))
        existing = state.positions.get(sym)
        if existing is None:
            if shares_to_buy > 0:
                state.positions[sym] = Position(
                    symbol=sym, shares=shares_to_buy,
                    cost_basis=price, opened_at=as_of,
                )
                state.cash -= desired_notional
                trades.append(Trade(
                    symbol=sym, side="buy", shares=shares_to_buy,
                    price=price * (1 + fee_half), notional=-desired_notional,
                    fee_paid=fee,
                ))
        else:
            target_shares = buyable_notional / (price * (1 + fee_half))
            delta = target_shares - existing.shares
            if abs(delta) < 1e-12:
                continue
            if delta > 0:
                buy_notional = (delta * price) * (1 + fee_half)
                state.cash -= buy_notional
                new_cost = (existing.cost_basis * existing.shares + price * delta) / (
                    existing.shares + delta
                )
                trades.append(Trade(
                    symbol=sym, side="buy", shares=delta,
                    price=price * (1 + fee_half), notional=-buy_notional,
                    fee_paid=buy_notional * fee_half / (1 + fee_half),
                ))
            else:
                sell_shares = -delta
                sell_notional = (sell_shares * price) * (1 - fee_half)
                state.cash += sell_notional
                trades.append(Trade(
                    symbol=sym, side="sell", shares=sell_shares,
                    price=price * (1 - fee_half), notional=sell_notional,
                    fee_paid=sell_shares * price * fee_half,
                ))
                new_cost = existing.cost_basis
                if abs(target_shares) < 1e-12:
                    del state.positions[sym]
                    continue
            existing.shares = target_shares
            existing.cost_basis = new_cost

    if cash_drag_per_period != 0.0:
        state.cash *= (1.0 + cash_drag_per_period)

    mv_after = state.market_value(prices)
    state.as_of = as_of

    if mv_before > 0:
        gross_traded = sum(abs(t.notional) for t in trades)
        turnover = gross_traded / mv_before
    else:
        turnover = 0.0

    return RebalanceResult(
        target_symbols=desired,
        trades=trades,
        target_weights={s: target_weight for s in desired},
        held_value_before=mv_before,
        held_value_after=mv_after,
        cash_after=state.cash,
        turnover=turnover,
    )


def period_return(
    state_before: PortfolioState,
    state_after: PortfolioState,
    *,
    prices_before: Dict[str, float],
    prices_after: Dict[str, float],
) -> float:
    mv_before = state_before.market_value(prices_before)
    mv_after = state_after.market_value(prices_after)
    if mv_before <= 0:
        return 0.0
    return mv_after / mv_before - 1.0
