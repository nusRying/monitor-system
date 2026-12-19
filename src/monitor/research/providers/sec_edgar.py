"""SEC EDGAR fundamentals provider (public, free).

The US Securities and Exchange Commission publishes structured XBRL
data at ``https://data.sec.gov``. The endpoints we use:

- ``/submissions/CIK<10-digit>.json`` -> list of recent filings and
  the issuer's metadata.
- ``/api/xbrl/companyconcept/CIK<10-digit>/us-gaap/<concept>.json``
  -> historical time series of an accounting concept
  (e.g. ``Revenues``, ``NetIncomeLoss``).

We deliberately do NOT fabricate metrics. If a concept is missing or
the period is missing, we return ``None`` and let the caller mark the
metric as ``unavailable``. The XBRL concepts are case-sensitive; we
normalise them at the boundary.

We always identify ourselves with a ``User-Agent`` header per SEC's
fair-access policy and rate-limit to <= 10 requests/second.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple

import requests

from monitor.core.logging import get_logger

LOG = get_logger(__name__)

DEFAULT_UA = "MonitorSystem research@example.com"
BASE = "https://data.sec.gov"
_MIN_INTERVAL_SECONDS = 0.15  # <= 10 req/s, with safety margin


_last_call_at = 0.0


def _respect_rate_limit() -> None:
    global _last_call_at
    now = time.monotonic()
    wait = _MIN_INTERVAL_SECONDS - (now - _last_call_at)
    if wait > 0:
        time.sleep(wait)
    _last_call_at = time.monotonic()


def _request(path: str, *, params: Optional[dict] = None, timeout: float = 15.0):
    _respect_rate_limit()
    headers = {"User-Agent": DEFAULT_UA, "Accept": "application/json"}
    try:
        resp = requests.get(f"{BASE}{path}", params=params, headers=headers, timeout=timeout)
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


_CIK_LOOKUP_CACHE: Dict[str, str] = {}


def normalize_cik(cik_or_ticker: str) -> str:
    """Return the 10-digit zero-padded CIK for a ticker.

    Caches lookups in-process. Raises ``SecEdgarError`` if the ticker is
    not found. ``CIK`` strings (already 10 digits) are returned as-is.
    """
    raw = cik_or_ticker.strip().upper()
    if raw.isdigit() and len(raw) <= 10:
        return raw.zfill(10)
    if raw in _CIK_LOOKUP_CACHE:
        return _CIK_LOOKUP_CACHE[raw]
    payload = _request("/submissions/CIK" + raw.zfill(10) + ".json")
    cik = str(payload.get("cik") or "").zfill(10)
    _CIK_LOOKUP_CACHE[raw] = cik
    return cik


@dataclass(frozen=True)
class FundamentalPeriod:
    """A single US-GAAP concept observation."""

    concept: str
    end: datetime  # period end date (UTC midnight)
    value: float
    unit: str  # e.g. "USD"
    form: str  # 10-K / 10-Q
    filed_at: datetime
    fiscal_year: Optional[int]
    fiscal_period: Optional[str]
    frame: Optional[str]  # e.g. CY2024Q1

    def to_dict(self) -> dict:
        return {
            "concept": self.concept,
            "end": self.end.isoformat(),
            "value": self.value,
            "unit": self.unit,
            "form": self.form,
            "filed_at": self.filed_at.isoformat(),
            "fiscal_year": self.fiscal_year,
            "fiscal_period": self.fiscal_period,
            "frame": self.frame,
        }


def fetch_concept(
    cik_or_ticker: str,
    concept: str,
    *,
    max_periods: int = 16,
) -> List[FundamentalPeriod]:
    """Fetch a single GAAP concept time series for ``cik_or_ticker``.

    Returns the most recent ``max_periods`` quarterly/annual entries,
    normalised into :class:`FundamentalPeriod` records. ``None`` /
    empty list means the concept is missing for this issuer - callers
    must treat that as unavailable, not as zero.
    """
    cik = normalize_cik(cik_or_ticker)
    payload = _request(f"/api/xbrl/companyconcept/CIK{cik}/us-gaap/{concept}.json")
    units = payload.get("units") or {}
    if not units:
        LOG.debug("sec.concept.empty cik=%s concept=%s", cik, concept)
        return []
    # Use the first unit key (typically USD or USD/shares).
    first_unit = next(iter(units.keys()))
    rows = units[first_unit] or []
    if not rows:
        LOG.debug("sec.concept.no_rows cik=%s concept=%s", cik, concept)
        return []

    out: List[FundamentalPeriod] = []
    # Sort descending by end date and keep the most recent ``max_periods``.
    sorted_rows = sorted(
        rows,
        key=lambda r: (r.get("end") or "", r.get("filed") or ""),
        reverse=True,
    )
    for row in sorted_rows[:max_periods]:
        end_str = row.get("end")
        filed_str = row.get("filed")
        if not end_str or not filed_str:
            continue
        try:
            end_dt = datetime.fromisoformat(end_str).replace(tzinfo=timezone.utc)
            filed_dt = datetime.fromisoformat(filed_str).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        val = row.get("val")
        if val is None:
            continue
        try:
            val_f = float(val)
        except (TypeError, ValueError):
            continue
        out.append(
            FundamentalPeriod(
                concept=concept,
                end=end_dt,
                value=val_f,
                unit=first_unit,
                form=row.get("form") or "",
                filed_at=filed_dt,
                fiscal_year=_safe_int(row.get("fy")),
                fiscal_period=row.get("fp"),
                frame=row.get("frame"),
            )
        )
    return out


def fetch_submissions(cik_or_ticker: str) -> dict:
    """Return the raw ``submissions`` payload for ``cik_or_ticker``."""
    cik = normalize_cik(cik_or_ticker)
    return _request(f"/submissions/CIK{cik}.json")


def _safe_int(value) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def ticker_to_cik_map(tickers: Iterable[str]) -> Dict[str, str]:
    """Best-effort ticker -> CIK mapping via EDGAR's ``/files/company_tickers.json``."""
    try:
        payload = _request("/files/company_tickers.json")
    except SecEdgarError:
        return {}
    fields = payload.get("fields") or []
    rows = payload.get("data") or []
    out: Dict[str, str] = {}
    if not isinstance(fields, list) or "ticker" not in fields or "cik_str" not in fields:
        return {}
    ti = fields.index("ticker")
    ci = fields.index("cik_str")
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) <= max(ti, ci):
            continue
        ticker = str(row[ti]).upper()
        cik = str(row[ci])
        ck = cik.zfill(10)
        if ticker and ck:
            out[ticker] = ck
    return out


# A small set of GAAP concepts we map to dashboard metrics.
CONCEPT_REGISTRY: Dict[str, Tuple[str, str]] = {
    # dashboard metric -> (XBRL concept, scale hint for UI)
    "revenue": ("Revenues", ""),
    "net_income": ("NetIncomeLoss", ""),
    "eps_diluted": ("EarningsPerShareDiluted", "USD"),
    "operating_income": ("OperatingIncomeLoss", ""),
    "gross_profit": ("GrossProfit", ""),
    "rd_expense": ("ResearchAndDevelopmentExpense", ""),
    "operating_cash_flow": ("NetCashProvidedByUsedInOperatingActivities", ""),
    "capital_expenditures": ("PaymentsToAcquirePropertyPlantAndEquipment", ""),
    "stockholders_equity": ("StockholdersEquity", ""),
    "total_assets": ("Assets", ""),
    "total_liabilities": ("Liabilities", ""),
    "long_term_debt": ("LongTermDebtNoncurrent", ""),
    "shares_outstanding": ("CommonStockSharesOutstanding", "shares"),
    "weighted_avg_shares_diluted": ("WeightedAverageNumberOfDilutedSharesOutstanding", "shares"),
}


def concept_for(metric_key: str) -> Optional[str]:
    return CONCEPT_REGISTRY.get(metric_key, (None, ""))[0]


_METRIC_RE = re.compile(r"[^a-z0-9]+")


def metric_slug(text: str) -> str:
    """Normalise a metric name to a stable lowercase slug.

    ``R&D Expense`` -> ``rd_expense`` (single-letter fragments like
    ``R`` and ``D`` are concatenated into a single token rather than
    dropped, so the metric identifier remains recognisable).
    """
    tokens = [t for t in _METRIC_RE.split(text.lower()) if t]
    merged: list[str] = []
    for t in tokens:
        if merged and len(merged[-1]) == 1 and len(t) == 1:
            merged[-1] += t
        elif merged and merged[-1] and len(merged[-1]) < 2 and len(t) < 2 and t.isalpha():
            merged[-1] += t
        else:
            merged.append(t)
    return "_".join(merged)
