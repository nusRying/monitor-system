"""Strategies that consume :mod:`signal` outputs.

A :class:`Strategy` takes the configured universe + a date and
returns a :class:`SignalResult` (the ranked list of symbols).  Six
strategies ship in Stage C/D:

- :class:`TopKByScore` - replays the production scoring formula
  (Stage A: momentum + quality).  The *primary* strategy.
- :class:`MomentumStrategy` - ranks by 3-month price return.
- :class:`RandomBaseline` - ranks by a seeded RNG draw (Stage E).
- :class:`BuyAndHoldBenchmark` - one symbol held forever.
- :class:`EqualWeightUniverse` - every symbol in the universe
  equal-weighted; the *passive* baseline (Stage D).
- :class:`RiskParity` - ranks by inverse 30-day volatility; the
  *risk-controlled* baseline (Stage D).
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Protocol, Sequence, Tuple

from monitor.research.backtest import signal
from monitor.research.backtest.signal import ScoredSymbol, SignalResult


@dataclass(frozen=True)
class Universe:
    """The list of symbols the strategy is allowed to pick from."""
    entries: Tuple[Tuple[str, str], ...]  # (symbol, asset_kind)

    @classmethod
    def from_symbols(cls, pairs: Sequence[Tuple[str, str]]) -> "Universe":
        return cls(entries=tuple(pairs))

    def __iter__(self):
        return iter(self.entries)

    def __len__(self):
        return len(self.entries)


class Strategy(Protocol):
    """A strategy produces a ranked list of ``ScoredSymbol`` for one date."""

    name: str

    def rank(self, universe: Universe, as_of: datetime) -> SignalResult: ...


# ---------------------------------------------------------------------------
# 1) TopKByScore - replay of the production scoring formula
# ---------------------------------------------------------------------------


def _momentum_score_equity(return_3m: Optional[float]) -> Optional[float]:
    """0-100 momentum sub-score: clip 3m return into a 0-100 band.

    Uses a +/- 50 % band (3m returns outside that map to 0 or 100).
    """
    if return_3m is None:
        return None
    # Clip [-0.5, 0.5] -> [0, 1] -> [0, 100]
    clipped = max(-0.5, min(0.5, return_3m))
    return 50.0 + clipped * 100.0


def _quality_score_equity(filing_count: int) -> Optional[float]:
    """0-100 quality sub-score from the count of distinct SEC filings.

    0 filings -> None.  8+ filings -> 100.  Linear in between.
    """
    if filing_count <= 0:
        return None
    return min(100.0, filing_count * 12.5)


@dataclass
class TopKByScore:
    """Replays the production scoring formula at a backtest date.

    Phase 4A reproduces the Stage A EQUITY_WEIGHTS (valuation 25 %,
    quality 25 %, growth 15 %, momentum 25 %, risk 10 %), but only
    the two sub-scores that can be computed from the historical
    store at the backtest date: quality (filings count) and momentum
    (3m return).  Valuation / growth / risk need additional inputs
    not yet in the cache, so they are weighted as zero with the
    remaining sub-scores renormalised.  Phase 4B adds the missing
    sub-scores once their historical inputs are cached.

    The full sub-score weights (Stage A production):
        valuation 0.25
        quality   0.25
        growth    0.15
        momentum  0.25
        risk      0.10
    """
    name: str = "TopKByScore"

    def rank(self, universe: Universe, as_of: datetime) -> SignalResult:
        scored: List[ScoredSymbol] = []
        for symbol, asset_kind in universe:
            if asset_kind != "stock":
                # ETF and crypto are not covered by this replay in
                # Phase 4A; they are scored in their own strategies.
                continue
            return_3m = signal.momentum_3m_return(
                asset_kind=asset_kind, asset=symbol, as_of=as_of,
            )
            filing_count = signal.count_filings_as_of(
                asset=symbol, as_of=as_of, concept="Revenues",
            )
            mom = _momentum_score_equity(return_3m)
            qual = _quality_score_equity(filing_count)
            sub = {"momentum": mom, "quality": qual}
            weights = {"momentum": 0.5, "quality": 0.5}
            total_w = sum(w for k, w in weights.items() if sub[k] is not None)
            if total_w > 0:
                model_score = sum(
                    sub[k] * weights[k] for k in weights if sub[k] is not None
                ) / total_w
            else:
                model_score = 0.0
            detail = {
                "return_3m": return_3m if return_3m is not None else 0.0,
                "filing_count": float(filing_count),
                "momentum": mom if mom is not None else 0.0,
                "quality": qual if qual is not None else 0.0,
            }
            scored.append(ScoredSymbol(
                symbol=symbol, asset_kind=asset_kind,
                score=model_score, as_of=as_of, detail=detail,
            ))
        scored.sort(key=lambda s: s.score, reverse=True)
        return SignalResult(as_of=as_of, scored=scored)


# ---------------------------------------------------------------------------
# 2) MomentumStrategy - 3m return ranking (Stage D comparison)
# ---------------------------------------------------------------------------


@dataclass
class MomentumStrategy:
    name: str = "Momentum3M"

    def rank(self, universe: Universe, as_of: datetime) -> SignalResult:
        scored: List[ScoredSymbol] = []
        for symbol, asset_kind in universe:
            r = signal.momentum_3m_return(
                asset_kind=asset_kind, asset=symbol, as_of=as_of,
            )
            score = r * 100.0 if r is not None else 0.0
            scored.append(ScoredSymbol(
                symbol=symbol, asset_kind=asset_kind,
                score=score, as_of=as_of,
                detail={"return_3m": r if r is not None else 0.0},
            ))
        scored.sort(key=lambda s: s.score, reverse=True)
        return SignalResult(as_of=as_of, scored=scored)


# ---------------------------------------------------------------------------
# 3) RandomBaseline - seeded random (Stage E comparison)
# ---------------------------------------------------------------------------


@dataclass
class RandomBaseline:
    """Seed with a function of (universe, as_of) so a single backtest
    is deterministic, but a different seed draws a different ranking.
    """
    name: str = "Random"
    seed_offset: int = 0

    def _seed(self, universe: Universe, as_of: datetime) -> int:
        # Hash-like deterministic seed.
        return (
            hash(tuple(universe.entries))
            ^ int(as_of.timestamp())
            ^ self.seed_offset
        ) & 0xFFFFFFFF

    def rank(self, universe: Universe, as_of: datetime) -> SignalResult:
        rng = random.Random(self._seed(universe, as_of))
        scored = [
            ScoredSymbol(
                symbol=s, asset_kind=k,
                score=rng.random(), as_of=as_of, detail={},
            )
            for s, k in universe
        ]
        # Stable ordering: by score desc, ties broken by symbol asc.
        scored.sort(key=lambda s: (-s.score, s.symbol))
        return SignalResult(as_of=as_of, scored=scored)


# ---------------------------------------------------------------------------
# 4) BuyAndHoldBenchmark - one symbol held forever
# ---------------------------------------------------------------------------


@dataclass
class BuyAndHoldBenchmark:
    """Picks a single symbol at the start and holds it forever.

    The benchmark is intentionally NOT signal-driven; ``rank``
    always returns the same top symbol so the portfolio holds it
    through every rebalance.  Used to compare the model against
    passive buy-and-hold of the universe's "default" name (e.g.
    SPY for equities, COIN:bitcoin for crypto).
    """
    name: str = "BuyAndHold"
    symbol: str = "SPY"
    asset_kind: str = "etf"

    def rank(self, universe: Universe, as_of: datetime) -> SignalResult:
        # Only emit the chosen symbol if it is in the universe.
        scored = []
        for s, k in universe:
            if s == self.symbol and k == self.asset_kind:
                scored.append(ScoredSymbol(
                    symbol=s, asset_kind=k,
                    score=1.0, as_of=as_of, detail={},
                ))
            else:
                scored.append(ScoredSymbol(
                    symbol=s, asset_kind=k,
                    score=0.0, as_of=as_of, detail={},
                ))
        scored.sort(key=lambda s: (-s.score, s.symbol))
        return SignalResult(as_of=as_of, scored=scored)


# ---------------------------------------------------------------------------
# 5) EqualWeightUniverse - passive "buy-and-hold the universe" baseline
# ---------------------------------------------------------------------------


@dataclass
class EqualWeightUniverse:
    """Equal-weight the entire universe at every rebalance.

    This is the canonical *passive* baseline.  At each rebalance
    the strategy picks every eligible symbol at score 1.0; the
    portfolio rebalances to equal-weight them all.  This causes
    high turnover (every period), so the resulting returns are
    biased DOWN by transaction costs.  The Stage D comparison run
    also reports a no-fee variant (``transaction_cost_bps=0``) to
    isolate the strategy effect from the cost drag.

    Note: a true "buy and hold the universe once" is structurally
    similar but requires a separate runner mode (Phase 4B).  This
    implementation rebalances every period; the cash drag from
    transaction costs is the price of the explicit
    rebalance-on-every-tick semantics.
    """
    name: str = "EqualWeightUniverse"

    def rank(self, universe: Universe, as_of: datetime) -> SignalResult:
        scored = [
            ScoredSymbol(
                symbol=s, asset_kind=k,
                score=1.0, as_of=as_of, detail={"equal_weight": 1.0},
            )
            for s, k in universe
        ]
        scored.sort(key=lambda s: (-s.score, s.symbol))
        return SignalResult(as_of=as_of, scored=scored)


# ---------------------------------------------------------------------------
# 6) RiskParity - weight by inverse volatility
# ---------------------------------------------------------------------------


def _safe_inv_vol(vol: Optional[float]) -> Optional[float]:
    """Inverse-volatility weight, clipped to a sane band.

    Returns ``None`` when ``vol`` is None or non-positive.
    """
    if vol is None or vol <= 0:
        return None
    return 1.0 / vol


@dataclass
class RiskParity:
    """Ranks by inverse 30-day volatility and equal-weights the top-K.

    The intent is to compare against the equal-weight and
    buy-and-hold baselines: a risk-parity portfolio should have
    lower realised volatility than TopKByScore (which picks
    high-vol winners) and similar CAGR with better Sharpe.

    Lower realised volatility -> higher score.  Symbols with
    insufficient history for the 30-day window get score 0
    (they cannot be ranked safely).
    """
    name: str = "RiskParity"
    window_days: int = 30

    def rank(self, universe: Universe, as_of: datetime) -> SignalResult:
        scored: List[ScoredSymbol] = []
        for symbol, asset_kind in universe:
            vol = signal.volatility_over_window(
                asset_kind=asset_kind, asset=symbol,
                as_of=as_of, window_days=self.window_days,
            )
            inv = _safe_inv_vol(vol)
            score = inv if inv is not None else 0.0
            scored.append(ScoredSymbol(
                symbol=symbol, asset_kind=asset_kind,
                score=score, as_of=as_of,
                detail={
                    "volatility_30d": vol if vol is not None else 0.0,
                    "inv_vol": inv if inv is not None else 0.0,
                },
            ))
        scored.sort(key=lambda s: (-s.score, s.symbol))
        return SignalResult(as_of=as_of, scored=scored)


# ---------------------------------------------------------------------------
# Built-in registry - all strategies in one place
# ---------------------------------------------------------------------------


BUILTIN_STRATEGIES = {
    "TopKByScore": lambda: TopKByScore(),
    "Momentum": lambda: MomentumStrategy(),
    "Random": lambda: RandomBaseline(),
    "BuyAndHold": lambda: BuyAndHoldBenchmark(),
    "EqualWeightUniverse": lambda: EqualWeightUniverse(),
    "RiskParity": lambda: RiskParity(),
}


def strategy_by_name(
    name: str,
    *,
    buy_and_hold_symbol: Optional[Tuple[str, str]] = None,
) -> Strategy:
    """Resolve a strategy name to an instance.

    ``BuyAndHold`` requires the user to pick the symbol it
    should hold forever; the default is ``SPY/etf``.  Pass
    ``buy_and_hold_symbol=(sym, kind)`` to override.
    """
    factory = BUILTIN_STRATEGIES.get(name)
    if factory is None:
        raise KeyError(f"unknown strategy: {name!r}")
    if name == "BuyAndHold":
        sym, kind = buy_and_hold_symbol or ("SPY", "etf")
        return BuyAndHoldBenchmark(symbol=sym, asset_kind=kind)
    return factory()
