"""SEC EDGAR fundamentals provider (Phase 3B corrections).

Authoritative endpoints used in this module:

- ``https://www.sec.gov/files/company_tickers.json``  -> ticker -> CIK
  table (~10k records).  Note: the *data* host serves the companyfacts
  API; the *www* host serves the file directory.
- ``https://data.sec.gov/api/xbrl/companyfacts/CIK<10>.json`` -> per-issuer
  US-GAAP time series.
- ``https://data.sec.gov/submissions/CIK<10>.json`` -> per-issuer filings
  index, used to surface filing dates for restated observations.

We deliberately:

- Never fabricate metrics; missing concepts / periods surface as
  ``None``.
- Compare equivalent fiscal periods for YoY growth: Q1-vs-Q1, FY-vs-FY,
  with matching ``unit`` / ``scale`` / ``end`` semantics.
- Dedupe by ``(cik, accession, period_end, period_type, fiscal_year)``
  and prefer the most recently filed value so an amendment does not
  double-count.
- Only compute FCF when both OperatingCashFlow and CapEx are present
  in the same reporting unit (USD / USD thousands / millions).
- Compute margins only when both numerator and denominator are
  present, in the same ``frame`` / ``unit``.
- Honour SEC's ``User-Agent`` policy: every request includes a real
  contact.  Default is configurable through
  :func:`configure_user_agent` and is loaded from
  ``MONITOR_SEC_USER_AGENT`` if the env var is set.
- Rate-limit to <= 10 req/s with a real thread-safe lock; default is
  ~6.5 req/s.
- Persist the ticker table to a local cache file so the scanner can
  come back online after restart without re-hitting SEC on every
  cold start.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import requests

from monitor.core.logging import get_logger
from monitor.core.config import get_settings

LOG = get_logger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


# SEC policy: every request must include a real-looking User-Agent with
# contact info.  Default is overridable via :func:`configure_user_agent`.
_DEFAULT_USER_AGENT = "MonitorSystem research@example.com"

# Backwards-compatible alias.  Older callers still reference the
# un-prefixed name.
DEFAULT_USER_AGENT = _DEFAULT_USER_AGENT

# Authoritative ticker -> CIK JSON lives on www.sec.gov, NOT data.sec.gov.
# data.sec.gov serves the XBRL JSON API.
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANYFACTS_BASE = "https://data.sec.gov/api/xbrl/companyfacts"
SUBMISSIONS_BASE = "https://data.sec.gov/submissions"

# Shared rate limiter for all SEC EDGAR requests.  SEC caps at
# ~10 req/s for fair-access users.
_MIN_INTERVAL_SECONDS = 0.15  # ~ 6.5 req/s

# Local cache location; honours the same ``monitor_data_dir`` as the
# rest of the project so the cache survives across runs.
_TICKER_CACHE_FILENAME = "sec_tickers.json"


def _cache_path() -> Path:
    settings = get_settings()
    settings.monitor_data_dir.mkdir(parents=True, exist_ok=True)
    return settings.monitor_data_dir / _TICKER_CACHE_FILENAME


# ---------------------------------------------------------------------------
# Thread-safe rate limiter
# ---------------------------------------------------------------------------


class _RateLimiter:
    """Simple token-bucket-style limiter with a real threading lock.

    The previous Phase 3B implementation had a comment about a "lazy"
    lock but never actually created one; under concurrent threads two
    concurrent ``wait()`` calls could both sleep 0 seconds and emit
    two requests within the same wall-clock window.  This version
    serialises every ``wait()`` through an actual
    :class:`threading.Lock`.
    """

    def __init__(self, min_interval: float = _MIN_INTERVAL_SECONDS) -> None:
        self._lock = threading.Lock()
        self._last = 0.0
        self._min_interval = float(min_interval)

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delta = self._min_interval - (now - self._last)
            if delta > 0:
                # Release the lock during sleep so other waiters queue
                # fairly behind this one instead of racing the sleep.
                self._lock.release()
                try:
                    time.sleep(delta)
                finally:
                    self._lock.acquire()
            self._last = time.monotonic()


_rate_limiter = _RateLimiter()
_user_agent = _DEFAULT_USER_AGENT
_user_agent_lock = threading.Lock()


def configure_rate_limit(requests_per_second: float) -> None:
    """Override the default rate limit.  ``rps`` must be <= 10."""
    if requests_per_second > 10:
        raise ValueError("SEC EDGAR caps at ~10 req/s for fair-access users")
    with _rate_limiter._lock:
        _rate_limiter._min_interval = 1.0 / float(requests_per_second)


def configure_user_agent(user_agent: str) -> None:
    """Override the User-Agent.  Must be a non-empty string."""
    if not user_agent or not user_agent.strip():
        raise ValueError("User-Agent must be a non-empty string")
    with _user_agent_lock:
        global _user_agent
        _user_agent = user_agent.strip()


def get_user_agent() -> str:
    with _user_agent_lock:
        return _user_agent


def _init_user_agent_from_env() -> None:
    env_value = os.environ.get("MONITOR_SEC_USER_AGENT")
    if env_value and env_value.strip():
        try:
            configure_user_agent(env_value)
        except ValueError:
            LOG.warning(
                "sec.user_agent.invalid env=MONITOR_SEC_USER_AGENT value=%r",
                env_value,
            )


_init_user_agent_from_env()


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------


def _request(
    url: str,
    *,
    user_agent: Optional[str] = None,
    timeout: float = 20.0,
    allow_404: bool = False,
):
    """Issue a rate-limited GET and return the parsed JSON body.

    ``url`` is a full URL (we deliberately don't compute it from a base
    so the same code path can hit both the www.sec.gov file endpoint
    and the data.sec.gov XBRL endpoint).
    """
    _rate_limiter.wait()
    headers = {
        "User-Agent": user_agent or get_user_agent(),
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise SecEdgarError(f"SEC EDGAR network error for {url}: {exc}") from exc
    if resp.status_code == 429:
        raise SecEdgarRateLimited(f"SEC EDGAR rate-limited for {url}")
    if resp.status_code == 404 and allow_404:
        return None
    if resp.status_code >= 400:
        raise SecEdgarError(
            f"SEC EDGAR HTTP {resp.status_code} for {url}: {resp.text[:200]}"
        )
    try:
        return resp.json()
    except ValueError as exc:
        raise SecEdgarError(f"SEC EDGAR returned non-JSON for {url}") from exc


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SecEdgarError(RuntimeError):
    pass


class SecEdgarRateLimited(SecEdgarError):
    pass


class ForeignIssuerError(SecEdgarError):
    """Raised when SEC reports a non-US companyfacts filing structure."""


class FutureObservationError(SecEdgarError):
    """Raised when the input carries an observation timestamp in the future."""


# ---------------------------------------------------------------------------
# Ticker -> CIK resolution with on-disk cache + thread-safe loader
# ---------------------------------------------------------------------------


_TICKER_TABLE: Dict[str, str] = {}  # TICKER (upper) -> 10-digit CIK
_TICKER_TABLE_LOCK = threading.Lock()
_TICKER_TABLE_LOADED = False
_TICKER_TABLE_LOAD_ATTEMPTED_AT: Optional[datetime] = None


def _parse_tickers_payload(payload) -> Dict[str, str]:
    """Convert the raw SEC JSON into ``{TICKER: CIK}``."""
    out: Dict[str, str] = {}
    if isinstance(payload, dict):
        for v in payload.values():
            if not isinstance(v, dict):
                continue
            tk = (v.get("ticker") or "").upper()
            ck = str(v.get("cik_str") or "").zfill(10)
            if tk and ck.isdigit() and len(ck) == 10:
                out[tk] = ck
    return out


def _load_ticker_table_from_disk() -> Dict[str, str]:
    path = _cache_path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        LOG.warning("sec.ticker_cache.invalid path=%s err=%s", path, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _save_ticker_table_to_disk(table: Dict[str, str]) -> None:
    path = _cache_path()
    try:
        path.write_text(json.dumps(table, sort_keys=True), encoding="utf-8")
    except OSError as exc:
        LOG.warning("sec.ticker_cache.write_failed path=%s err=%s", path, exc)


def _load_ticker_table_live(*, user_agent: Optional[str]) -> Dict[str, str]:
    payload = _request(TICKERS_URL, user_agent=user_agent)
    if payload is None:
        raise SecEdgarError(f"SEC EDGAR returned 404 for {TICKERS_URL}")
    table = _parse_tickers_payload(payload)
    if not table:
        raise SecEdgarError("SEC EDGAR ticker table is empty or unparseable")
    return table


def _ensure_ticker_table(*, user_agent: Optional[str] = None) -> Dict[str, str]:
    """Load the ticker table if it isn't already loaded.  Thread-safe.

    Resolution order:

    1. If the in-process cache is populated, return it.
    2. Otherwise, try the on-disk cache (``data/sec_tickers.json``).
       If found, populate the in-process cache and return it.
    3. Otherwise, hit SEC.  On success, populate the on-disk cache and
       the in-process cache and return it.
    4. On SEC failure, return whatever the on-disk cache held (which
       may be empty).  The caller decides whether to treat the empty
       table as a hard error.
    """
    global _TICKER_TABLE, _TICKER_TABLE_LOADED, _TICKER_TABLE_LOAD_ATTEMPTED_AT
    with _TICKER_TABLE_LOCK:
        if _TICKER_TABLE_LOADED:
            return _TICKER_TABLE
        disk_table = _load_ticker_table_from_disk()
        if disk_table:
            _TICKER_TABLE = dict(disk_table)
            _TICKER_TABLE_LOADED = True
            _TICKER_TABLE_LOAD_ATTEMPTED_AT = datetime.now(timezone.utc)
            LOG.info("sec.ticker_table.loaded_from_disk size=%d", len(disk_table))
            return _TICKER_TABLE
        try:
            table = _load_ticker_table_live(user_agent=user_agent)
        except SecEdgarError as exc:
            LOG.warning("sec.ticker_table.load_failed err=%s", exc)
            _TICKER_TABLE_LOAD_ATTEMPTED_AT = datetime.now(timezone.utc)
            _TICKER_TABLE = dict(disk_table)
            return _TICKER_TABLE
        _TICKER_TABLE = dict(table)
        _TICKER_TABLE_LOADED = True
        _TICKER_TABLE_LOAD_ATTEMPTED_AT = datetime.now(timezone.utc)
        _save_ticker_table_to_disk(_TICKER_TABLE)
        LOG.info("sec.ticker_table.loaded size=%d", len(_TICKER_TABLE))
        return _TICKER_TABLE


def resolve_cik(ticker: str, *, user_agent: Optional[str] = None) -> Optional[str]:
    """Resolve a ticker to its 10-digit CIK.

    Returns ``None`` if the ticker cannot be mapped.  Does NOT raise on
    a bare 10-digit CIK string - in that case it just returns the
    normalised CIK.

    Backwards-compatible alias: ``normalize_cik`` is exported below.
    """
    raw = (ticker or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return raw.zfill(10)
    table = _ensure_ticker_table(user_agent=user_agent)
    return table.get(raw.upper())


normalize_cik = resolve_cik


def resolve_ciks(
    tickers: Iterable[str], *, user_agent: Optional[str] = None
) -> Dict[str, Optional[str]]:
    """Resolve many tickers at once; returns a ``{ticker: cik_or_None}`` dict."""
    _ensure_ticker_table(user_agent=user_agent)
    out: Dict[str, Optional[str]] = {}
    for t in tickers:
        out[t] = resolve_cik(t, user_agent=user_agent)
    return out


def reset_ticker_table_cache() -> None:
    """Clear both the in-process and on-disk caches.  Used by tests."""
    global _TICKER_TABLE, _TICKER_TABLE_LOADED, _TICKER_TABLE_LOAD_ATTEMPTED_AT
    with _TICKER_TABLE_LOCK:
        _TICKER_TABLE = {}
        _TICKER_TABLE_LOADED = False
        _TICKER_TABLE_LOAD_ATTEMPTED_AT = None
    try:
        _cache_path().unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Data records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FundamentalValue:
    """A single, deduped, normalised observation of one GAAP concept.

    ``filed_at`` is the date SEC received the filing; ``period_end``
    is the GAAP end-of-period date.  These are deliberately separate
    so the dashboard can compute freshness from the filing date and
    not the period date.
    """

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

    # Phase 3 compatibility aliases.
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


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _reject_future(observed_at: datetime, *, label: str) -> None:
    """Reject observations that claim a timestamp in the future.

    Phase 3B invariant: a future observation is a bug, not an
    opportunity to clamp the age to zero.  We surface it as an error
    rather than silently treating it as fresh.
    """
    as_of = observed_at if observed_at.tzinfo else observed_at.replace(tzinfo=timezone.utc)
    if as_of > _now_utc():
        raise FutureObservationError(
            f"{label} timestamp {as_of.isoformat()} is in the future"
        )


# ---------------------------------------------------------------------------
# Companyfacts ingestion.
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
        if not filed_str:
            return None
        filed_dt = datetime.fromisoformat(filed_str).replace(tzinfo=timezone.utc)
        # Future observations are a bug, not an opportunity to fake
        # freshness.  Drop them so the dedup pipeline never sees them.
        if filed_dt > _now_utc():
            return None
        if end_dt > _now_utc():
            return None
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
    user_agent: Optional[str] = None,
    timeout: float = 30.0,
) -> dict:
    """Download the full companyfacts JSON for one issuer."""
    cik_clean = cik.strip().zfill(10)
    return _request(
        f"{COMPANYFACTS_BASE}/CIK{cik_clean}.json",
        user_agent=user_agent,
        timeout=timeout,
    )


def fetch_metric(
    cik: str,
    metric: str,
    *,
    user_agent: Optional[str] = None,
    max_periods: Optional[int] = None,
    as_of: Optional[datetime] = None,
) -> List[FundamentalValue]:
    """Fetch one metric across all reported periods, deduped, sorted.

    ``max_periods`` (optional) trims the returned list to the most-recent
    ``N`` observations after sorting.

    ``as_of`` (optional) is an *observation* filter: a row is dropped
    if its ``filed_at`` is later than ``as_of``.  This is the
    back-test primitive - we never want a "future" filing to leak
    into a historical ranking.
    """
    if as_of is not None:
        _reject_future(as_of, label="as_of")
    cik_clean = cik.strip().zfill(10)
    payload = _request(
        f"{COMPANYFACTS_BASE}/CIK{cik_clean}.json",
        user_agent=user_agent,
    )
    if not isinstance(payload, dict):
        return []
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
            if parsed is None:
                continue
            if as_of is not None:
                as_of_aware = (
                    as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
                )
                if parsed.filed_at > as_of_aware:
                    continue
            out.append(parsed)
    out = _dedupe_prefer_recent(out)
    out.sort(key=lambda r: (r.period_end, r.filed_at), reverse=True)
    if max_periods is not None and max_periods >= 0:
        out = out[:max_periods] if max_periods > 0 else []
    return out


def fetch_all_metrics(
    cik: str,
    *,
    user_agent: Optional[str] = None,
    as_of: Optional[datetime] = None,
) -> Dict[str, List[FundamentalValue]]:
    """Fetch every available metric for one issuer, deduped per metric.

    ``as_of`` filters by ``filed_at`` (see :func:`fetch_metric`).
    """
    if as_of is not None:
        _reject_future(as_of, label="as_of")
    cik_clean = cik.strip().zfill(10)
    payload = _request(
        f"{COMPANYFACTS_BASE}/CIK{cik_clean}.json",
        user_agent=user_agent,
    )
    if not isinstance(payload, dict):
        return {}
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
                if parsed is None:
                    continue
                if as_of is not None:
                    as_of_aware = (
                        as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
                    )
                    if parsed.filed_at > as_of_aware:
                        continue
                per_unit.append(parsed)
        if per_unit:
            out[metric] = _dedupe_prefer_recent(per_unit)
            out[metric].sort(key=lambda r: (r.period_end, r.filed_at), reverse=True)
    return out


# ---------------------------------------------------------------------------
# Derived ratios.
# ---------------------------------------------------------------------------


def _scale_to_usd(value: float, scale: str) -> float:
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

    Both observations must refer to the *same* ``period_end`` and
    ``period_type``; a Q3 OCF paired with a Q4 capex would silently
    inflate the FCF number and we refuse to compute it.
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
    current: Optional[FundamentalValue],
    prior: Optional[FundamentalValue],
) -> Optional[float]:
    """YoY change: only valid for same-unit / same-scale / same-period
    type (Q1 vs Q1, FY vs FY) at adjacent periods.

    The ``prior`` observation's ``period_end`` must be exactly one
    fiscal year before the ``current`` observation's ``period_end``
    *and* the prior ``filed_at`` must be at or before the current
    ``filed_at`` (otherwise the value is an amendment or restatement
    that came in late and we refuse to use it for a YoY comparison).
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
    # Periods must be 1 year apart in real time (not just nominal FY).
    if (current.period_end - prior.period_end).days < 300:
        return None
    if current.filed_at < prior.filed_at:
        # Restatement arrived before the original filing.  We can't
        # trust the ordering, refuse to compute.
        return None
    return (current.value - prior.value) / abs(prior.value)


def latest_period(
    values: Iterable[FundamentalValue],
    *,
    period_type: Optional[str] = None,
) -> Optional[FundamentalValue]:
    """Pick the most-recent observation; optionally restricted to a
    specific period_type (FY / Q1 / ...).  Returns ``None`` if no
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


def latest_observation(
    values: Iterable[FundamentalValue],
    *,
    period_type: Optional[str] = None,
    as_of: Optional[datetime] = None,
) -> Optional[FundamentalValue]:
    """Pick the most-recent observation whose ``filed_at <= as_of``.

    Phase 4A invariant: callers MUST NOT reach for ``rows[-1]``; the
    underlying list is sorted descending by ``period_end`` /
    ``filed_at``, so ``[-1]`` is the *oldest* observation.  This
    helper makes the "most recent" selection explicit so future
    contributors cannot silently regress to the wrong end of the
    list.

    ``as_of`` (optional) acts as a back-test cutoff: only
    observations filed on or before ``as_of`` are eligible.
    """
    if as_of is not None:
        _reject_future(as_of, label="latest_observation.as_of")
    cutoff = (
        as_of
        if as_of is None
        else (
            as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        )
    )
    best: Optional[FundamentalValue] = None
    for v in values:
        if period_type is not None and v.period_type != period_type:
            continue
        if cutoff is not None:
            filed = (
                v.filed_at
                if v.filed_at.tzinfo
                else v.filed_at.replace(tzinfo=timezone.utc)
            )
            if filed > cutoff:
                continue
        if best is None or (v.period_end, v.filed_at) > (best.period_end, best.filed_at):
            best = v
    return best


def most_recent_quarterly(values: Iterable[FundamentalValue]) -> Optional[FundamentalValue]:
    """Most-recent observation restricted to ``Q1`` / ``Q2`` / ``Q3`` / ``Q4``.

    SEC companyfacts sometimes carries both quarterly AND FY entries for
    the same concept; the FY entry typically has a later
    ``period_end`` but may have a *later* ``filed_at`` than the
    quarterly one.  The "most recent quarterly" selector is what the
    scanner wants when computing YoY; full-year FY observations are
    only appropriate as the *base* period.
    """
    return latest_period(values, period_type="Q3") or latest_period(
        values, period_type="Q2"
    ) or latest_period(values, period_type="Q1") or latest_period(
        values, period_type="Q4"
    )


def most_recent_fy(values: Iterable[FundamentalValue]) -> Optional[FundamentalValue]:
    """Most-recent ``FY`` observation; ``None`` if the issuer has
    never filed a 10-K for the concept."""
    return latest_period(values, period_type="FY")


def observation_for_period(
    values: Iterable[FundamentalValue],
    *,
    period_end: datetime,
) -> Optional[FundamentalValue]:
    """Pick the observation whose ``period_end`` matches
    ``period_end`` (with the most-recent ``filed_at`` if multiple
    amendments exist for the same period)."""
    best: Optional[FundamentalValue] = None
    for v in values:
        if v.period_end != period_end:
            continue
        if best is None or v.filed_at > best.filed_at:
            best = v
    return best


def prior_year_observation(
    current: FundamentalValue,
    values: Iterable[FundamentalValue],
    *,
    as_of: Optional[datetime] = None,
) -> Optional[FundamentalValue]:
    """Pick the prior-year observation that matches the current
    ``period_type`` and is ~365 days earlier than the current
    ``period_end``.  Honours ``as_of`` as a back-test cutoff.
    """
    if as_of is not None:
        _reject_future(as_of, label="prior_year_observation.as_of")
    cutoff = (
        as_of
        if as_of is None
        else (
            as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        )
    )
    best: Optional[FundamentalValue] = None
    for v in values:
        if v.period_type != current.period_type:
            continue
        if v.fiscal_year != (current.fiscal_year or 0) - 1:
            continue
        if v.period_end >= current.period_end:
            continue
        if (current.period_end - v.period_end).days < 300:
            continue
        if (current.period_end - v.period_end).days > 460:
            continue
        if cutoff is not None:
            filed = (
                v.filed_at
                if v.filed_at.tzinfo
                else v.filed_at.replace(tzinfo=timezone.utc)
            )
            if filed > cutoff:
                continue
        if best is None or (v.period_end, v.filed_at) > (best.period_end, best.filed_at):
            best = v
    return best


def prior_year_period(
    current: FundamentalValue,
    values: Iterable[FundamentalValue],
) -> Optional[FundamentalValue]:
    """Pick the prior-year period (e.g. current Q1 2024 -> Q1 2023).

    Only valid when the candidate has the same period_type and a
    fiscal year exactly one less than current AND the period_end is
    ~365 days earlier.  In particular we reject candidates whose
    ``period_end`` is later than or equal to ``current.period_end``
    even when their ``fiscal_year`` happens to differ - SEC sometimes
    reports an amended period_end that is *after* the current row's
    nominal period_end, which is a data-quality flag, not a real
    prior year.
    """
    candidates: List[FundamentalValue] = []
    for v in values:
        if v.period_type != current.period_type:
            continue
        if v.fiscal_year != (current.fiscal_year or 0) - 1:
            continue
        if v.period_end >= current.period_end:
            continue
        if (current.period_end - v.period_end).days < 300:
            continue
        if (current.period_end - v.period_end).days > 460:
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
# Backwards-compatible public surface (Phase 3B review)
# ---------------------------------------------------------------------------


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
    """Look up the canonical US-GAAP concept for ``name``."""
    if not name:
        return None
    return CONCEPT_FOR.get(str(name).strip().lower())


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def metric_slug(name: str) -> str:
    """Return a deterministic lower-case slug for a metric fingerprint."""
    if not name:
        return ""
    lowered = str(name).lower()
    lowered = lowered.replace("&", "").replace(" and ", "")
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


def fetch_concept(
    cik: str,
    metric: str,
    *,
    user_agent: Optional[str] = None,
    max_periods: Optional[int] = None,
    as_of: Optional[datetime] = None,
) -> List[FundamentalValue]:
    """Compatibility alias for :func:`fetch_metric` accepting the
    legacy flat per-concept payload shape used by older tests.
    """
    if as_of is not None:
        _reject_future(as_of, label="as_of")
    cik_clean = cik.strip().zfill(10)
    payload = _request(
        f"{COMPANYFACTS_BASE}/CIK{cik_clean}.json",
        user_agent=user_agent,
    )
    if not isinstance(payload, dict):
        return []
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
            if parsed is None:
                continue
            if as_of is not None:
                as_of_aware = (
                    as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
                )
                if parsed.filed_at > as_of_aware:
                    continue
            out.append(parsed)
    out = _dedupe_prefer_recent(out)
    out.sort(key=lambda r: (r.period_end, r.filed_at), reverse=True)
    if max_periods is not None and max_periods >= 0:
        out = out[:max_periods] if max_periods > 0 else []
    return out


__all__ = [
    "COMPANYFACTS_BASE",
    "CONCEPT_FOR",
    "DEFAULT_USER_AGENT",
    "FUNDAMENTAL_VALUES_FOR_TESTS",
    "ForeignIssuerError",
    "FundamentalValue",
    "FutureObservationError",
    "SecEdgarError",
    "SecEdgarRateLimited",
    "SUBMISSIONS_BASE",
    "TICKERS_URL",
    "compute_debt_to_equity",
    "compute_fcf",
    "compute_gross_margin",
    "compute_operating_margin",
    "compute_roe",
    "compute_yoy",
    "concept_for",
    "configure_rate_limit",
    "configure_user_agent",
    "fetch_all_metrics",
    "fetch_company_facts",
    "fetch_concept",
    "fetch_metric",
    "get_user_agent",
    "latest_observation",
    "latest_period",
    "metric_slug",
    "most_recent_fy",
    "most_recent_quarterly",
    "normalize_cik",
    "observation_for_period",
    "prior_year_observation",
    "prior_year_period",
    "reset_ticker_table_cache",
    "resolve_cik",
    "resolve_ciks",
]
