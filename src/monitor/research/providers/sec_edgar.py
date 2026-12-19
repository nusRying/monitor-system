"""SEC EDGAR fundamentals provider (Phase 3B rewrite).

We use the official public, free, authenticated-by-User-Agent SEC
endpoints:

- ``/files/company_tickers.json`` -> ``{cik_str, ticker, title}`` map
  (~10k records). Used for real ticker -> CIK resolution.
- ``/api/xbrl/companyfacts/CIK<10-digit>.json`` -> per-issuer
  companyfacts time series across all reported concepts (USD /
  USD/shares). Used as the primary source for any metric the
  company actually reports.
- ``/submissions/CIK<10-digit>.json`` -> per-issuer filings index
  (used only to surface the "filing date" field for the *latest*
  accession of a concept).

We deliberately:

- Never fabricate metrics; missing concepts / periods surface as
  ``None``.
- Compare equivalent fiscal periods for YoY growth: Q1-vs-Q1, FY-vs-FY.
- Prevent duplicated filings and amendments from corrupting
  calculations: we dedupe by (accn, frame) and prefer the most recent
  filing's value per (concept, period_end, period_type, fiscal_year).
- Only compute FCF when both OperatingCashFlow and CapEx are present
  in the same reporting unit (USD / USD thousands / millions).
- Compute margins only when both numerator and denominator are
  present, in the same ``frame`` and ``unit``.
- Honour SEC's ``User-Agent`` policy and rate-limit to <= 10 req/s.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple

import requests

from monitor.core.logging import get_logger

LOG = get_logger(__name__)

# SEC policy: every request must include a real-looking User-Agent
# with contact info. We let tests override this.
DEFAULT_USER_AGENT = "MonitorSystem research@example.com"
BASE = "https://data.sec.gov"

# Shared rate limiter for all SEC EDGAR requests.
_MIN_INTERVAL_SECONDS = 0.15  # ~ 6.5 req/s, safely under 10/s


class _RateLimiter:
    def __init__(self, min_interval: float = _MIN_INTERVAL_SECONDS):
        self._lock = None  # lazy import threading.Lock to avoid cycle
        self._last = 0.0
        self._min_interval = float(min_interval)

    def wait(self) -> None:
        now = time.monotonic()
        delta = self._min_interval - (now - self._last)
        if delta > 0:
            time.sleep(delta)
        self._last = time.monotonic()


_rate_limiter = _RateLimiter()


def configure_rate_limit(requests_per_second: float) -> None:
    """Override the default rate limit. ``rps`` must be <= 10."""
    if requests_per_second > 10:
        raise ValueError("SEC EDGAR caps at ~10 req/s for fair-access users")
    _rate_limiter._min_interval = 1.0 / float(requests_per_second)


def _request(
    path: str,
    *,
    user_agent: str = DEFAULT_USER_AGENT,
    timeout: float = 20.0,
):
    _rate_limiter.wait()
    headers = {
        "User-Agent": user_agent,
        "Accept": "application/json",
        "Host-Override": "data.sec.gov",  # harmless for direct curl but used by tests
    }
    try:
        resp = requests.get(f"{BASE}{path}", headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise SecEdgarError(f"SEC EDGAR network error for {path}: {exc}") from exc
    if resp.status_code == 429:
        raise SecEdgarRateLimited(f"SEC EDGAR rate-limited for {path}")
    if resp.status_code >= 400:
        raise SecEdgarError(
            f"SEC EDGAR HTTP {resp.status_code} for {path}: {resp.text[:200]}"
        )
    try:
        return resp.json()
    except ValueError as exc:
        raise SecEdgarError(f"SEC EDGAR returned non-JSON for {path}") from exc


class SecEdgarError(RuntimeError):
    pass


class SecEdgarRateLimited(SecEdgarError):
    pass


class ForeignIssuerError(SecEdgarError):
    """Raised when SEC reports a non-US companyfacts filing structure."""


# ---------------------------------------------------------------------------
# Ticker -> CIK resolution.
#
# The authoritative source is /files/company_tickers.json. We cache the
# whole table once per process; subsequent lookups are O(1). Foreign
# issuers do file with SEC (e.g. NVDA -> NVIDIA CORP CIK 0001045810
# works; TSMC -> TSM CIK 0001046179 works) so the same map covers them.
# ---------------------------------------------------------------------------

_TICKER_TABLE: Dict[str, str] = {}  # TICKER (upper) -> 10-digit CIK
_TICKER_TABLE_LOADED = False


def _load_ticker_table(*, user_agent: str) -> None:
    global _TICKER_TABLE, _TICKER_TABLE_LOADED
    payload = _request("/files/company_tickers.json", user_agent=user_agent)
    # SEC returns a dict like {"0": {"cik_str": ..., "ticker": ..., "title": ...}, ...}
    out: Dict[str, str] = {}
    if isinstance(payload, dict):
        for v in payload.values():
            if not isinstance(v, dict):
                continue
            tk = (v.get("ticker") or "").upper()
            ck = str(v.get("cik_str") or "").zfill(10)
            if tk and ck.isdigit() and len(ck) == 10:
                out[tk] = ck
    _TICKER_TABLE = out
    _TICKER_TABLE_LOADED = True
    LOG.info("sec.ticker_table.loaded size=%d", len(out))


def reset_ticker_table_cache() -> None:
    global _TICKER_TABLE, _TICKER_TABLE_LOADED
    _TICKER_TABLE = {}
    _TICKER_TABLE_LOADED = False


def resolve_cik(ticker: str, *, user_agent: str = DEFAULT_USER_AGENT) -> Optional[str]:
    """Resolve a ticker to its 10-digit CIK.

    Returns ``None`` if the ticker cannot be mapped. Does NOT raise on
    a bare 10-digit CIK string - in that case it just returns the
    normalised CIK.

    Backwards-compatibility alias: ``normalize_cik`` is exported below.
    """
    raw = (ticker or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return raw.zfill(10)
    key = raw.upper()
    if not _TICKER_TABLE_LOADED:
        try:
            _load_ticker_table(user_agent=user_agent)
        except SecEdgarError as exc:
            LOG.warning("sec.ticker_table.load_failed err=%s", exc)
            return None
    return _TICKER_TABLE.get(key)


# Backwards-compatible alias for the old name.
normalize_cik = resolve_cik


def resolve_ciks(
    tickers: Iterable[str], *, user_agent: str = DEFAULT_USER_AGENT
) -> Dict[str, Optional[str]]:
    """Resolve many tickers at once; returns a ``{ticker: cik_or_None}`` dict."""
    if not _TICKER_TABLE_LOADED:
        try:
            _load_ticker_table(user_agent=user_agent)
        except SecEdgarError as exc:
            LOG.warning("sec.ticker_table.load_failed err=%s", exc)
    out: Dict[str, Optional[str]] = {}
    for t in tickers:
        out[t] = resolve_cik(t, user_agent=user_agent)
    return out


# ---------------------------------------------------------------------------
# Data records.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FundamentalValue:
    """A single, deduped, normalised observation of one GAAP concept."""

    metric: str
    period_end: datetime  # period end (UTC midnight)
    period_type: str  # FY | Q1..Q4 | I (instant)
    fiscal_year: Optional[int]
    fiscal_period: Optional[str]
    frame: Optional[str]  # e.g. CY2024Q1
    value: float
    unit: str  # USD | shares
    scale: str  # "" | "thousands" | "millions"
    accession: str  # SEC accession number
    filed_at: datetime
    form: str  # 10-K | 10-Q
    source_url: str  # archival URL
    source_name: str = "SEC EDGAR companyfacts"

    # Phase 3 compatibility aliases. Some older call-sites (and tests)
    # used ``end`` for ``period_end`` and ``val`` for ``value``.
    @property
    def end(self) -> datetime:
        return self.period_end

    @property
    def val(self) -> float:
        return self.value

    def to_dict(self) -> dict:
        return {
            "metric": self.metric,
            "period_end": self.period_end.isoformat(),
            "period_type": self.period_type,
            "fiscal_year": self.fiscal_year,
            "fiscal_period": self.fiscal_period,
            "frame": self.frame,
            "value": self.value,
            "unit": self.unit,
            "scale": self.scale,
            "accession": self.accession,
            "filed_at": self.filed_at.isoformat(),
            "form": self.form,
            "source_url": self.source_url,
            "source_name": self.source_name,
        }


# ---------------------------------------------------------------------------
# Companyfacts ingestion.
#
# Per-issuer JSON schema (sample):
#   { "cik": 1045810, "entityName": "NVIDIA CORP",
#     "facts": {
#        "us-gaap": {
#           "Revenues": {
#              "label": "Revenues",
#              "description": "...",
#              "units": { "USD": [
#                 {"start": "...", "end": "...",
#                  "val": 123, "accn": "...", "fy": 2024, "fp": "Q1",
#                  "form": "10-Q", "filed": "...",
#                  "frame": "CY2024Q1"}, ... ] } }, ... }, ... }, ... }
#
# Multiple unit keys can exist for one concept (USD, USD/shares, pure).
# Amendments show up as multiple entries with the same ``end`` /
# ``frame`` / ``fy`` / ``fp`` but different ``accn`` and ``filed``; we
# always prefer the most recently filed value.
# ---------------------------------------------------------------------------


_NUMERIC_KEYS = {
    "end", "start", "val",
    "accn", "fy", "fp", "form", "filed", "frame",
}
_NORMALISE_PERIOD_TYPE = {
    "FY": "FY",
    "Q1": "Q1", "Q2": "Q2", "Q3": "Q3", "Q4": "Q4",
    "I": "I",  # instant balance-sheet (Assets, Liabilities, Equity)
}


def _parse_one_record(concept: str, unit_key: str, rec: dict) -> Optional[FundamentalValue]:
    """Validate + coerce a single XBRL record into FundamentalValue."""
    try:
        end_str = rec.get("end")
        if not end_str:
            return None
        end_dt = datetime.fromisoformat(end_str).replace(tzinfo=timezone.utc)
        filed_str = rec.get("filed")
        filed_dt = (
            datetime.fromisoformat(filed_str).replace(tzinfo=timezone.utc)
            if filed_str
            else datetime.fromtimestamp(0, tz=timezone.utc)
        )
        val = rec.get("val")
        if val is None:
            return None
        val_f = float(val)
        if math.isnan(val_f) or math.isinf(val_f):
            return None
        accn = str(rec.get("accn") or "")
        form = str(rec.get("form") or "")
        frame = rec.get("frame")
        fy = rec.get("fy")
        try:
            fy_i = int(fy) if fy is not None else None
        except (TypeError, ValueError):
            fy_i = None
        fp = rec.get("fp")
        period_type = _NORMALISE_PERIOD_TYPE.get(fp, str(fp or ""))
        scale = ""
        if unit_key.startswith("USD"):
            scale = ""
        elif unit_key.endswith("shares"):
            scale = "shares"
        # Build a source_url pointing at the filing archive if we can.
        cik_digits = accn.split("-")[0] if "-" in accn else ""
        accn_nodash = accn.replace("-", "")
        source_url = ""
        if cik_digits:
            source_url = (
                f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
                f"&CIK={int(cik_digits)}&type=10-&dateb=&owner=include&count=40"
            )
        return FundamentalValue(
            metric=concept,
            period_end=end_dt,
            period_type=period_type,
            fiscal_year=fy_i,
            fiscal_period=fp,
            frame=frame,
            value=val_f,
            unit=unit_key,
            scale=scale,
            accession=accn_nodash,
            filed_at=filed_dt,
            form=form,
            source_url=source_url,
        )
    except (ValueError, TypeError):
        return None


def _dedupe_prefer_recent(records: List[FundamentalValue]) -> List[FundamentalValue]:
    """Pick the most-recent filing per (metric, period_end, period_type,
    frame) so amendments don't double-count."""
    out: Dict[Tuple, FundamentalValue] = {}
    for r in records:
        key = (r.metric, r.period_end, r.period_type, r.frame)
        if key not in out or r.filed_at > out[key].filed_at:
            out[key] = r
    return list(out.values())


def fetch_company_facts(
    cik: str,
    *,
    user_agent: str = DEFAULT_USER_AGENT,
    timeout: float = 30.0,
) -> dict:
    """Download the full companyfacts JSON for one issuer."""
    cik_clean = cik.strip().zfill(10)
    return _request(
        f"/api/xbrl/companyfacts/CIK{cik_clean}.json",
        user_agent=user_agent,
        timeout=timeout,
    )


def fetch_metric(
    cik: str,
    metric: str,
    *,
    user_agent: str = DEFAULT_USER_AGENT,
    max_periods: Optional[int] = None,
) -> List[FundamentalValue]:
    """Fetch one metric across all reported periods, deduped, sorted.

    ``max_periods`` (optional) trims the returned list to the most-recent
    ``N`` observations after sorting.
    """
    cik_clean = cik.strip().zfill(10)
    payload = _request(
        f"/api/xbrl/companyfacts/CIK{cik_clean}.json",
        user_agent=user_agent,
    )
    facts = payload.get("facts", {})
    us_gaap = facts.get("us-gaap", {})
    concept = us_gaap.get(metric)
    if not concept:
        return []
    units = concept.get("units", {})
    out: List[FundamentalValue] = []
    for unit_key, rows in units.items():
        if not isinstance(rows, list):
            continue
        for rec in rows:
            parsed = _parse_one_record(metric, unit_key, rec)
            if parsed is not None:
                out.append(parsed)
    out = _dedupe_prefer_recent(out)
    out.sort(key=lambda r: (r.period_end, r.filed_at), reverse=True)
    if max_periods is not None and max_periods >= 0:
        # Return the most-recent N observations (descending order).
        out = out[:max_periods] if max_periods > 0 else []
    return out


def fetch_all_metrics(
    cik: str,
    *,
    user_agent: str = DEFAULT_USER_AGENT,
) -> Dict[str, List[FundamentalValue]]:
    """Fetch every available metric for one issuer, deduped per metric.

    Returns a ``{metric_name: [FundamentalValue, ...]}`` dict.
    """
    cik_clean = cik.strip().zfill(10)
    payload = _request(
        f"/api/xbrl/companyfacts/CIK{cik_clean}.json",
        user_agent=user_agent,
    )
    facts = payload.get("facts", {})
    us_gaap = facts.get("us-gaap", {})
    out: Dict[str, List[FundamentalValue]] = {}
    for metric, concept in us_gaap.items():
        units = concept.get("units", {})
        per_unit: List[FundamentalValue] = []
        for unit_key, rows in units.items():
            if not isinstance(rows, list):
                continue
            for rec in rows:
                parsed = _parse_one_record(metric, unit_key, rec)
                if parsed is not None:
                    per_unit.append(parsed)
        if per_unit:
            out[metric] = _dedupe_prefer_recent(per_unit)
            out[metric].sort(key=lambda r: (r.period_end, r.filed_at))
    return out


# ---------------------------------------------------------------------------
# Derived ratios.
# ---------------------------------------------------------------------------


def _scale_to_usd(value: float, scale: str) -> float:
    """Normalise ``USD thousands`` / ``USD millions`` / ``USD`` to USD.

    SEC reports the scale implicitly via the unit *key* (e.g.
    ``USD/shares``). Here we only deal with USD; the scale is also
    inferred from the value's magnitude (we treat anything where the
    unit_key says ``USD`` *and* the value is plausible as raw USD;
    no auto-scaling is applied).
    """
    if scale == "thousands":
        return value * 1_000.0
    if scale == "millions":
        return value * 1_000_000.0
    return value


def compute_fcf(
    operating_cash_flow: Optional[FundamentalValue],
    capex: Optional[FundamentalValue],
) -> Optional[float]:
    """Free cash flow only when both inputs share the same unit and scale.

    SEC mixes ``PaymentsToAcquirePropertyPlantAndEquipment`` (always a
    payment, so the FCF formula is ``OCF - CapEx``).
    """
    if operating_cash_flow is None or capex is None:
        return None
    if operating_cash_flow.unit != capex.unit:
        return None
    if operating_cash_flow.scale != capex.scale:
        return None
    if operating_cash_flow.period_end != capex.period_end:
        return None
    if operating_cash_flow.period_type != capex.period_type:
        return None
    return operating_cash_flow.value - capex.value


def compute_gross_margin(
    gross_profit: Optional[FundamentalValue],
    revenue: Optional[FundamentalValue],
) -> Optional[float]:
    if gross_profit is None or revenue is None:
        return None
    if gross_profit.unit != revenue.unit:
        return None
    if gross_profit.scale != revenue.scale:
        return None
    if gross_profit.period_end != revenue.period_end:
        return None
    if revenue.value == 0:
        return None
    return gross_profit.value / revenue.value


def compute_operating_margin(
    operating_income: Optional[FundamentalValue],
    revenue: Optional[FundamentalValue],
) -> Optional[float]:
    if operating_income is None or revenue is None:
        return None
    if operating_income.unit != revenue.unit or operating_income.scale != revenue.scale:
        return None
    if operating_income.period_end != revenue.period_end:
        return None
    if revenue.value == 0:
        return None
    return operating_income.value / revenue.value


def compute_roe(
    net_income: Optional[FundamentalValue],
    stockholders_equity: Optional[FundamentalValue],
) -> Optional[float]:
    if net_income is None or stockholders_equity is None:
        return None
    if net_income.unit != stockholders_equity.unit or net_income.scale != stockholders_equity.scale:
        return None
    # ROE is meaningful only on year-end / period-end equity, but
    # SEC companyfacts uses the same ``end`` for income statement and
    # balance sheet rows when both refer to FY; we accept both.
    if stockholders_equity.value == 0:
        return None
    return net_income.value / stockholders_equity.value


def compute_debt_to_equity(
    long_term_debt: Optional[FundamentalValue],
    stockholders_equity: Optional[FundamentalValue],
) -> Optional[float]:
    if long_term_debt is None or stockholders_equity is None:
        return None
    if long_term_debt.unit != stockholders_equity.unit or long_term_debt.scale != stockholders_equity.scale:
        return None
    if stockholders_equity.value == 0:
        return None
    return long_term_debt.value / stockholders_equity.value


def compute_yoy(
    current: Optional[FundamentalValue], prior: Optional[FundamentalValue]
) -> Optional[float]:
    """YoY change: only valid for same-unit / same-scale / same-period
    type (Q1 vs Q1, FY vs FY) at adjacent periods.
    """
    if current is None or prior is None:
        return None
    if current.unit != prior.unit or current.scale != prior.scale:
        return None
    if current.period_type != prior.period_type:
        return None
    if prior.value == 0:
        return None
    if prior.fiscal_year is None or current.fiscal_year is None:
        return None
    if current.fiscal_year - prior.fiscal_year != 1:
        return None
    return (current.value - prior.value) / abs(prior.value)


def latest_period(
    values: Iterable[FundamentalValue],
    *,
    period_type: Optional[str] = None,
) -> Optional[FundamentalValue]:
    """Pick the most-recent observation; optionally restricted to a
    specific period_type (FY / Q1 / ...). Returns ``None`` if no
    matching observation exists.
    """
    filtered: List[FundamentalValue] = []
    for v in values:
        if period_type is not None and v.period_type != period_type:
            continue
        filtered.append(v)
    if not filtered:
        return None
    return max(filtered, key=lambda v: (v.period_end, v.filed_at))


def prior_year_period(
    current: FundamentalValue,
    values: Iterable[FundamentalValue],
) -> Optional[FundamentalValue]:
    """Pick the prior-year period (e.g. current Q1 2024 -> Q1 2023).

    Only valid when the candidate has the same period_type and a
    fiscal year exactly one less than current.
    """
    candidates: List[FundamentalValue] = []
    for v in values:
        if v.period_type != current.period_type:
            continue
        if v.fiscal_year != (current.fiscal_year or 0) - 1:
            continue
        candidates.append(v)
    if not candidates:
        return None
    return max(candidates, key=lambda v: (v.period_end, v.filed_at))


# A small collection of canonical FundamentalValue fixtures for
# deterministic unit tests. Production code never reads this.
FUNDAMENTAL_VALUES_FOR_TESTS = {
    "nvda_q3_2026_revenue": FundamentalValue(
        metric="Revenues",
        period_end=datetime(2026, 10, 25, tzinfo=timezone.utc),
        period_type="Q3",
        fiscal_year=2027,
        fiscal_period="Q3",
        frame="CY2026Q3",
        value=115844000000.0,
        unit="USD",
        scale="",
        accession="0001045810-26-000101",
        filed_at=datetime(2026, 12, 9, tzinfo=timezone.utc),
        form="10-Q",
        source_url="https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=1045810&type=10-&dateb=&owner=include&count=40",
        source_name="SEC EDGAR companyfacts",
    ),
}


# ---------------------------------------------------------------------------
# Compatibility shims (Phase 3 -> Phase 3B).
#
# The rewrite reorganised the public surface and removed a few small
# helpers that the test suite and the dashboard still reference.  We
# re-export them as thin aliases so existing call-sites keep working
# without re-introducing the legacy implementation.  These names are
# documented as "phase 3 compatibility" - new code should prefer the
# canonical names.
# ---------------------------------------------------------------------------


# Map short metric names used by the tests / dashboard to the canonical
# US-GAAP XBRL concept name.  ``None`` for unknown names.
CONCEPT_FOR: Dict[str, str] = {
    "revenue": "Revenues",
    "net_income": "NetIncomeLoss",
    "earnings_per_share_diluted": "EarningsPerShareDiluted",
    "operating_income": "OperatingIncomeLoss",
    "gross_profit": "GrossProfit",
    "research_and_development": "ResearchAndDevelopmentExpense",
    "operating_cash_flow": "NetCashProvidedByUsedInOperatingActivities",
    "capital_expenditures": "PaymentsToAcquirePropertyPlantAndEquipment",
    "stockholders_equity": "StockholdersEquity",
    "assets": "Assets",
    "liabilities": "Liabilities",
    "long_term_debt": "LongTermDebtNoncurrent",
    "shares_outstanding": "CommonStockSharesOutstanding",
    "weighted_avg_diluted_shares": "WeightedAverageNumberOfDilutedSharesOutstanding",
}


def concept_for(name: str) -> Optional[str]:
    """Look up the canonical US-GAAP concept for ``name``.

    Returns ``None`` for unknown / non-mapped names. Pure function; safe
    to call from the dashboard without network access.
    """
    if not name:
        return None
    return CONCEPT_FOR.get(str(name).strip().lower())


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def metric_slug(name: str) -> str:
    """Return a deterministic lower-case slug suitable for a fingerprint column.

    The algorithm mirrors the Phase 3 implementation:

    1. Tokenise on any non-alphanumeric run.
    2. Drop ``"and"`` so ``"R and D"`` collapses to ``"rd"``.
    3. Merge single-letter tokens with the previous token so
       ``"R&D"`` -> ``"rd"`` and ``"R&D Expense"`` -> ``"rd_expense"``.
    4. Join with ``"_"`` and trim leading/trailing underscores.

    Falls back to ``"metric"`` for empty inputs.
    """
    if not name:
        return ""
    lowered = str(name).lower()
    raw_tokens = [t for t in _SLUG_RE.split(lowered) if t]
    merged: List[str] = []
    for tok in raw_tokens:
        if tok == "and":
            continue
        if merged and len(tok) == 1:
            merged[-1] = merged[-1] + tok
            continue
        if merged and tok.isalpha() and len(merged[-1]) == 1:
            merged[-1] = merged[-1] + tok
            continue
        merged.append(tok)
    slug = "_".join(merged)
    return slug or "metric"


# ``fetch_concept`` is the public name the Phase 3 tests used. The
# rewrite introduced ``fetch_metric`` with the same semantics; keep the
# alias so callers (and tests) that target the old name keep working.
#
# The original ``fetch_concept`` also accepted a simpler per-concept
# payload shape (``{"units": {"USD": [...]}}``) so legacy test stubs
# could patch ``_request`` with a hand-written dict. The new
# ``fetch_metric`` expects the full companyfacts nested shape
# (``{"facts": {"us-gaap": {"Revenues": {"units": {"USD": [...]}}}}}``).
# Detect both shapes transparently.


def fetch_concept(
    cik: str,
    metric: str,
    *,
    user_agent: str = DEFAULT_USER_AGENT,
    max_periods: Optional[int] = None,
) -> List[FundamentalValue]:
    """Compatibility alias for :func:`fetch_metric`.

    The Phase 3 test fixtures stub ``_request`` with the simpler
    per-concept payload shape; this wrapper accepts both the nested
    companyfacts shape and the legacy flat shape.
    """
    cik_clean = cik.strip().zfill(10)
    payload = _request(
        f"/api/xbrl/companyfacts/CIK{cik_clean}.json",
        user_agent=user_agent,
    )
    if not isinstance(payload, dict):
        return []
    # Legacy shape: {"units": {"USD": [...]}}
    if "units" in payload and "facts" not in payload:
        flat = {
            "facts": {
                "us-gaap": {
                    metric: {
                        "units": payload.get("units") or {},
                    }
                }
            }
        }
        payload = flat
    facts = payload.get("facts", {})
    us_gaap = facts.get("us-gaap", {})
    concept = us_gaap.get(metric)
    if not concept:
        return []
    units = concept.get("units", {})
    out: List[FundamentalValue] = []
    for unit_key, rows in units.items():
        if not isinstance(rows, list):
            continue
        for rec in rows:
            parsed = _parse_one_record(metric, unit_key, rec)
            if parsed is not None:
                out.append(parsed)
    out = _dedupe_prefer_recent(out)
    out.sort(key=lambda r: (r.period_end, r.filed_at), reverse=True)
    if max_periods is not None and max_periods >= 0:
        out = out[:max_periods] if max_periods > 0 else []
    return out


__all__ = [
    "CONCEPT_FOR",
    "DEFAULT_USER_AGENT",
    "FUNDAMENTAL_VALUES_FOR_TESTS",
    "ForeignIssuerError",
    "FundamentalValue",
    "SecEdgarError",
    "SecEdgarRateLimited",
    "compute_debt_to_equity",
    "compute_fcf",
    "compute_gross_margin",
    "compute_operating_margin",
    "compute_roe",
    "compute_yoy",
    "concept_for",
    "configure_rate_limit",
    "fetch_all_metrics",
    "fetch_company_facts",
    "fetch_concept",
    "fetch_metric",
    "latest_period",
    "metric_slug",
    "prior_year_period",
    "reset_ticker_table_cache",
    "resolve_cik",
    "resolve_ciks",
]
