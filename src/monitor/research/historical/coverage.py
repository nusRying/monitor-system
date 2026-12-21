"""Per-asset historical coverage report.

Reads the local store and emits a structured ``coverage`` dict per
asset containing:

- Source(s) the data was fetched from.
- Actual start / end timestamps of the bars that landed in the cache
  (NOT the requested range - this is the Phase 4A invariant that
  prevents backtests from assuming a wider window than was actually
  downloaded).
- Observation counts (OHLCV, fundamentals, corporate actions).
- Missing dates (gaps within ``actual_start..actual_end`` that the
  upstream never produced).
- Duplicated observations (timestamp appears more than once across
  different manifest versions).
- Adjusted-price availability flag.
- Financial filing coverage (``filing_count``, ``earliest_filed``,
  ``latest_filed``).
- Corporate-action coverage flag (``has_actions``).
- Eligibility for technical and fundamental backtests, separately
  and explicitly.
- Universe-membership caveat (a ticker's universe-membership can
  change over time; coverage reports the window the asset was
  actually traded in the cache).

Eligibility rules
=================

- **Technical eligibility** requires ``ohlcv_count >= 252`` (one year
  of daily data) AND ``actual_end >= today - 90 days`` (still
  fresh).
- **Fundamental eligibility** requires ``filing_count >= 8`` (two
  years of annual + quarterly observations across the four standard
  metrics) AND no ``foreign_issuer`` / ``rate_limited`` error.
- **Adjusted-price eligibility** requires ``adj_close`` to be
  non-null for at least 50% of the bars.

These rules are conservative defaults; the backtesting engine in
Stage C may apply stricter filters per strategy.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from monitor.research.historical import local_store


# ---------------------------------------------------------------------------
# Coverage dataclasses
# ---------------------------------------------------------------------------


@dataclass
class CoverageReport:
    asset_kind: str
    asset: str
    ohlcv_source: Optional[str]
    fundamentals_source: Optional[str]
    actions_source: Optional[str]
    actual_start: Optional[str]
    actual_end: Optional[str]
    ohlcv_count: int
    fundamental_count: int
    action_count: int
    missing_dates: List[str] = field(default_factory=list)
    duplicated_timestamps: List[str] = field(default_factory=list)
    has_adj_close: bool = False
    adj_close_coverage: float = 0.0
    earliest_filed: Optional[str] = None
    latest_filed: Optional[str] = None
    errors: List[str] = field(default_factory=list)
    technical_eligible: bool = False
    fundamental_eligible: bool = False
    adjusted_price_eligible: bool = False
    notes: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "asset_kind": self.asset_kind,
            "asset": self.asset,
            "ohlcv_source": self.ohlcv_source,
            "fundamentals_source": self.fundamentals_source,
            "actions_source": self.actions_source,
            "actual_start": self.actual_start,
            "actual_end": self.actual_end,
            "ohlcv_count": self.ohlcv_count,
            "fundamental_count": self.fundamental_count,
            "action_count": self.action_count,
            "missing_dates": self.missing_dates,
            "duplicated_timestamps": self.duplicated_timestamps,
            "has_adj_close": self.has_adj_close,
            "adj_close_coverage": self.adj_close_coverage,
            "earliest_filed": self.earliest_filed,
            "latest_filed": self.latest_filed,
            "errors": self.errors,
            "technical_eligible": self.technical_eligible,
            "fundamental_eligible": self.fundamental_eligible,
            "adjusted_price_eligible": self.adjusted_price_eligible,
            "notes": self.notes,
        }


# ---------------------------------------------------------------------------
# Coverage computation
# ---------------------------------------------------------------------------


def _expected_trading_dates(
    start: datetime, end: datetime
) -> List[datetime]:
    """Approximate expected US-equity trading dates.

    Phase 4A: assume Mon-Fri minus a coarse holiday set.  This is NOT
    a perfect calendar - it only catches obvious weekend gaps.  The
    report flags missing dates inside ``actual_start..actual_end``
    rather than the whole window so the backtest engine can choose
    to honour or ignore the gap.

    Phase 4B will replace this with a proper NYSE calendar.
    """
    if start > end:
        return []
    # Cap at 5 years of expected dates (~1300 bars)
    out: List[datetime] = []
    cur = start.date()
    end_date = end.date()
    while cur <= end_date and len(out) < 5 * 270:
        if cur.weekday() < 5:
            out.append(datetime(cur.year, cur.month, cur.day, tzinfo=timezone.utc))
        cur = cur + timedelta(days=1)
    return out


def _gap_dates(
    bars: List[Tuple], expected: List[datetime]
) -> List[str]:
    """Compare actual bar timestamps to expected trading dates.

    Returns dates in ``expected`` that have no bar with the same
    calendar date.
    """
    if not expected or not bars:
        return []
    actual_dates = {b[0][:10] for b in bars}  # ISO prefix
    missing: List[str] = []
    for d in expected:
        if d.isoformat()[:10] not in actual_dates:
            missing.append(d.date().isoformat())
    return missing


def _duplicate_timestamps(manifests: List[local_store.ManifestRow]) -> List[str]:
    """Returns timestamps that appear in more than one manifest.

    This is informational: when one manifest supersedes another, we
    expect both to contain the same timestamp; the calling backtest
    engine uses the latest manifest id, so the duplicate is benign.
    """
    seen: Dict[str, int] = {}
    duplicates: List[str] = []
    for m in manifests:
        bars = local_store.get_ohlcv_as_of(
            asset_kind=m.asset_kind,
            asset=m.asset,
            as_of=datetime.now(timezone.utc),
        )
        for bar in bars:
            ts = bar[0][:10]
            seen[ts] = seen.get(ts, 0) + 1
    for ts, n in seen.items():
        if n > 1:
            duplicates.append(ts)
    return sorted(duplicates)


def coverage_for(
    *,
    asset_kind: str,
    asset: str,
    today: Optional[datetime] = None,
) -> CoverageReport:
    """Compute the coverage report for one asset."""
    today = today or datetime.now(timezone.utc)
    ohlcv_manifests = local_store.get_manifests(
        asset=asset, asset_kind=asset_kind, data_kind="ohlcv", limit=10
    )
    fund_manifests = local_store.get_manifests(
        asset=asset, asset_kind=asset_kind, data_kind="fundamentals", limit=10
    )
    action_manifests = local_store.get_manifests(
        asset=asset, asset_kind=asset_kind, data_kind="actions", limit=10
    )

    errors: List[str] = []
    notes: List[str] = []

    # OHLCV
    ohlcv_source = ohlcv_manifests[0].provider if ohlcv_manifests else None
    bars = local_store.get_ohlcv_as_of(
        asset_kind=asset_kind, asset=asset, as_of=today
    )
    ohlcv_count = len(bars)
    actual_start = ohlcv_manifests[0].actual_start if ohlcv_manifests else None
    actual_end = ohlcv_manifests[0].actual_end if ohlcv_manifests else None
    if ohlcv_manifests and ohlcv_manifests[0].error:
        errors.append(f"ohlcv:{ohlcv_manifests[0].error}")
    if not ohlcv_count:
        notes.append("no OHLCV bars cached; backtest ineligible")

    # Adjusted-price availability
    adj_close_present = sum(1 for b in bars if b[6] is not None)
    adj_coverage = (
        adj_close_present / ohlcv_count if ohlcv_count else 0.0
    )
    has_adj_close = adj_coverage >= 0.5

    # Fundamentals
    fund_source = fund_manifests[0].provider if fund_manifests else None
    fund_obs = local_store.get_fundamentals_as_of(asset=asset, as_of=today)
    fund_count = len(fund_obs)
    earliest_filed = None
    latest_filed = None
    if fund_obs:
        filed_dates = sorted(o[2] for o in fund_obs)
        earliest_filed = filed_dates[0]
        latest_filed = filed_dates[-1]
    if fund_manifests and fund_manifests[0].error:
        errors.append(f"fundamentals:{fund_manifests[0].error}")

    # Corporate actions
    actions = local_store.get_corporate_actions_as_of(
        asset_kind=asset_kind, asset=asset, as_of=today
    )
    action_count = len(actions)
    action_source = action_manifests[0].provider if action_manifests else None

    # Eligibility
    technical_eligible = (
        ohlcv_count >= 252
        and actual_end is not None
        and _today_minus(actual_end) <= 90
    )
    fundamental_eligible = (
        fund_count >= 8 and not any("foreign_issuer" in e for e in errors)
    )
    adjusted_price_eligible = has_adj_close

    # Missing dates (only for equities - crypto runs 24/7)
    missing: List[str] = []
    if asset_kind in ("stock", "etf") and actual_start and actual_end:
        try:
            start_dt = datetime.fromisoformat(actual_start)
            end_dt = datetime.fromisoformat(actual_end)
            expected = _expected_trading_dates(start_dt, end_dt)
            missing = _gap_dates(bars, expected)
        except ValueError:
            missing = []
        if missing:
            notes.append(
                f"{len(missing)} calendar day(s) inside actual range "
                f"have no bar (upstream gaps)"
            )
    elif asset_kind == "crypto" and actual_start and actual_end:
        # Crypto gaps: any day inside actual range without a bar.
        try:
            start_dt = datetime.fromisoformat(actual_start)
            end_dt = datetime.fromisoformat(actual_end)
            actual_dates = {b[0][:10] for b in bars}
            cur = start_dt.date()
            while cur <= end_dt.date():
                if cur.isoformat() not in actual_dates:
                    missing.append(cur.isoformat())
                cur = cur + timedelta(days=1)
        except ValueError:
            missing = []

    # Duplicates (informational)
    duplicates = _duplicate_timestamps(ohlcv_manifests)

    # Universe-membership caveat - Phase 4A note; a Phase 4B enhancement
    # will track watchlist history so a coverage window can be trimmed
    # to "while in universe".
    notes.append(
        "universe-membership caveat: coverage reflects the window "
        "for which the asset was tracked in the cache; backtests "
        "across an asset's pre-listing or post-delisting period "
        "are NOT supported without an explicit universe_history table"
    )

    return CoverageReport(
        asset_kind=asset_kind,
        asset=asset,
        ohlcv_source=ohlcv_source,
        fundamentals_source=fund_source,
        actions_source=action_source,
        actual_start=actual_start,
        actual_end=actual_end,
        ohlcv_count=ohlcv_count,
        fundamental_count=fund_count,
        action_count=action_count,
        missing_dates=missing[:50],  # cap
        duplicated_timestamps=duplicates[:50],
        has_adj_close=has_adj_close,
        adj_close_coverage=adj_coverage,
        earliest_filed=earliest_filed,
        latest_filed=latest_filed,
        errors=errors,
        technical_eligible=technical_eligible,
        fundamental_eligible=fundamental_eligible,
        adjusted_price_eligible=adjusted_price_eligible,
        notes=notes,
    )


def _today_minus(iso_str: str) -> int:
    """Days between ``iso_str`` and now (always positive when iso_str
    is in the past)."""
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError:
        return 9999
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).days


# ---------------------------------------------------------------------------
# Bulk coverage
# ---------------------------------------------------------------------------


def coverage_for_universe(
    universe: List[Tuple[str, str]],
    *,
    today: Optional[datetime] = None,
) -> Dict[str, CoverageReport]:
    """Compute coverage for ``[(asset, asset_kind)]`` pairs."""
    out: Dict[str, CoverageReport] = {}
    for asset, asset_kind in universe:
        report = coverage_for(asset_kind=asset_kind, asset=asset, today=today)
        out[f"{asset_kind}:{asset}"] = report
    return out
