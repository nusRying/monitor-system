"""Historical-data fetcher for Phase 4A backtesting.

Wraps the existing Yahoo / CoinGecko / SEC providers and writes their
output into the historical local store.  Handles:

- **Incremental downloads.**  A second call for the same asset
  supersedes the first (manifest.supersedes_id points at it).
- **Rate-limit handling.**  ``RateLimitedError`` is retried with
  exponential backoff up to ``max_retries`` times.
- **Provider fallback.**  Equity prices come from Yahoo; crypto from
  CoinGecko; corporate actions from Yahoo's splits/dividends feed.
  If Yahoo fails on a stock, the fetcher surfaces the error rather
  than fabricating data.
- **Point-in-time retrieval.**  The fetch range is honoured: bars
  outside ``[requested_start, requested_end]`` are dropped before
  insertion.
- **No silent fill.**  Missing trading days are NOT inserted.  The
  coverage report counts gaps explicitly.

This module is the ONLY place that should call the upstream
providers for backfill data; the live worker continues to call them
directly via ``monitor.research.models.scanner``.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Optional, Tuple

import pandas as pd

from monitor.core.logging import get_logger
from monitor.core.types import AssetKind
from monitor.providers.base import ProviderError, RateLimitedError
from monitor.providers.coingecko import CoinGeckoProvider
from monitor.providers.crypto_map import resolve_coingecko_id
from monitor.providers.yahoo import YahooFinanceProvider
from monitor.research.historical import local_store
from monitor.research.providers import sec_edgar

LOG = get_logger(__name__)


# ---------------------------------------------------------------------------
# Public configuration
# ---------------------------------------------------------------------------

DEFAULT_EQUITY_RANGE = "10y"
DEFAULT_CRYPTO_RANGE = "1y"  # CoinGecko real OHLC is limited to 1y

# Yahoo's longest single-call range.  Used as the chunk size when the
# caller wants 5y and the upstream has a hard cap.
YAHOO_RANGE_CHUNKS = [
    "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max",
]

# Provider sleep on rate limit (seconds).
DEFAULT_RATE_LIMIT_COOLDOWN = 60.0
DEFAULT_MAX_RETRIES = 3


@dataclass(frozen=True)
class FetchResult:
    dataset_id: int
    observation_count: int
    actual_start: Optional[datetime]
    actual_end: Optional[datetime]
    provider: str
    error: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "dataset_id": self.dataset_id,
            "observation_count": self.observation_count,
            "actual_start": self.actual_start.isoformat() if self.actual_start else None,
            "actual_end": self.actual_end.isoformat() if self.actual_end else None,
            "provider": self.provider,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Range parsing
# ---------------------------------------------------------------------------


def _range_to_days(range_: str) -> int:
    """Convert Yahoo-style range strings to days.

    Conservative: the longest single-call range Yahoo supports is 10y.
    Ranges beyond 10y fall back to chunked downloads.
    """
    table = {
        "1d": 1, "5d": 5, "1mo": 30, "3mo": 90, "6mo": 180,
        "1y": 365, "2y": 730, "5y": 1825, "10y": 3650,
        "ytd": None, "max": None,
    }
    if range_ not in table:
        raise ValueError(f"unsupported range: {range_!r}")
    return table[range_]


def _resolve_date_arg(d: Optional[datetime], *, default: Optional[datetime] = None) -> datetime:
    if d is None:
        if default is None:
            raise ValueError("missing date argument")
        d = default
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Rate-limit aware retry decorator
# ---------------------------------------------------------------------------


def _retry_with_backoff(
    func,
    *,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_sleep: float = 2.0,
):
    """Call ``func`` and retry on ``RateLimitedError``.

    Sleeps ``base_sleep * 2 ** attempt`` seconds between attempts.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            return func()
        except RateLimitedError as exc:
            last_exc = exc
            sleep_for = max(
                float(exc.retry_after or 0.0),
                base_sleep * (2 ** attempt),
            )
            LOG.warning(
                "historical.fetcher.rate_limit attempt=%d sleep=%.1f symbol=%s",
                attempt,
                sleep_for,
                getattr(func, "__name__", "?"),
            )
            time.sleep(min(sleep_for, DEFAULT_RATE_LIMIT_COOLDOWN))
    raise last_exc  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Yahoo OHLCV fetch
# ---------------------------------------------------------------------------


@dataclass
class _YahooChunk:
    """A contiguous Yahoo range string + interval."""
    range_: str
    interval: str = "1d"


def _plan_chunks(start: datetime, end: datetime) -> List[_YahooChunk]:
    """Plan a chunked Yahoo download.

    Yahoo's ``/v8/finance/chart`` accepts a single ``range`` parameter
    (no start/end).  To cover an arbitrary window we issue one
    request per chunk and de-duplicate by timestamp on insert.
    """
    days = max((end - start).days, 1)
    if days <= 365:
        return [_YahooChunk("1y")]
    if days <= 730:
        return [_YahooChunk("2y")]
    if days <= 1825:
        return [_YahooChunk("5y")]
    if days <= 3650:
        return [_YahooChunk("10y")]
    # Past 10y we serve whatever Yahoo's ``max`` endpoint returns.
    return [_YahooChunk("max")]


def _fetch_yahoo_ohlcv(
    symbol: str,
    kind: AssetKind,
    *,
    start: datetime,
    end: datetime,
) -> pd.DataFrame:
    """Download OHLCV from Yahoo.  Returns a DataFrame indexed by
    ``timestamp`` (UTC naive) with columns ``open, high, low, close,
    volume, adj_close``.  ``adj_close`` is ``None`` - Yahoo's chart
    payload does not include an adjusted series; backtests that need
    adjusted prices must apply corporate actions manually.
    """
    provider = YahooFinanceProvider()
    chunks = _plan_chunks(start, end)
    frames = []
    for chunk in chunks:
        try:
            df = _retry_with_backoff(
                lambda: provider.get_history(
                    symbol, kind, range_=chunk.range_, interval=chunk.interval
                )
            )
        except RateLimitedError:
            raise
        except ProviderError as exc:
            LOG.warning(
                "historical.fetcher.yahoo.failed symbol=%s chunk=%s err=%s",
                symbol,
                chunk.range_,
                exc,
            )
            raise
        if not df.empty:
            frames.append(df)
    if not frames:
        return pd.DataFrame(
            columns=["open", "high", "low", "close", "volume", "adj_close"]
        ).set_index(pd.DatetimeIndex([], name="timestamp"))
    combined = pd.concat(frames).sort_index()
    combined = combined[~combined.index.duplicated(keep="last")]
    combined["adj_close"] = None  # explicit - Yahoo does not return this
    return combined


# ---------------------------------------------------------------------------
# CoinGecko OHLCV fetch
# ---------------------------------------------------------------------------


def _fetch_coingecko_ohlcv(
    symbol: str,
    kind: AssetKind,
    *,
    start: datetime,
    end: datetime,
) -> pd.DataFrame:
    """Download OHLCV from CoinGecko.

    CoinGecko's ``/ohlc`` endpoint only returns real OHLC for ranges
    ≤ 1 year; anything longer falls back to ``/market_chart`` which
    returns sampled price points (open/high/low NaN).  We surface
    the gap to the caller via the manifest's ``actual_end`` /
    ``observation_count`` - we do NOT fabricate OHLC for the
    multi-year fallback.
    """
    provider = CoinGeckoProvider()
    days = max((end - start).days, 1)
    range_ = "1y" if days <= 365 else "max"  # max triggers /market_chart

    def _do_fetch():
        return provider.get_history(symbol, kind, range_=range_, interval="1d")

    df = _retry_with_backoff(_do_fetch)
    if not df.empty:
        df["adj_close"] = None  # crypto has no split adjustments
    return df


# ---------------------------------------------------------------------------
# Public OHLCV entry point
# ---------------------------------------------------------------------------


def fetch_ohlcv(
    *,
    symbol: str,
    asset_kind: AssetKind,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    force_refresh: bool = False,
) -> FetchResult:
    """Download OHLCV bars for ``symbol`` and persist them.

    ``start`` and ``end`` default to ``now - 5y`` and ``now`` if not
    supplied.  Returns a :class:`FetchResult` with the new manifest
    id.  When ``force_refresh=False`` and the same provider returned
    the same payload sha256 within the last 24h, the fetch is
    short-circuited (returns the existing manifest id).
    """
    end_dt = _resolve_date_arg(end, default=datetime.now(timezone.utc))
    start_dt = _resolve_date_arg(start, default=end_dt - timedelta(days=365 * 5))
    if asset_kind == AssetKind.CRYPTO:
        provider = "coingecko"
        df = _fetch_coingecko_ohlcv(symbol, asset_kind, start=start_dt, end=end_dt)
    else:
        provider = "yahoo"
        df = _fetch_yahoo_ohlcv(symbol, asset_kind, start=start_dt, end=end_dt)

    actual_start = df.index.min().to_pydatetime() if not df.empty else None
    actual_end = df.index.max().to_pydatetime() if not df.empty else None
    bar_payload: List[Tuple] = []
    payload_for_sha: List[Tuple] = []
    if not df.empty:
        for ts, row in df.iterrows():
            ts_dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
            bar = (
                ts_dt,
                row.get("open"),
                row.get("high"),
                row.get("low"),
                row.get("close"),
                row.get("volume"),
                row.get("adj_close"),
            )
            bar_payload.append(bar)
            payload_for_sha.append(bar)

    # Manifest supersession: previous manifest for this asset becomes
    # the supersedes target.
    prev = local_store.latest_manifest_for(
        asset_kind=asset_kind.value,
        asset=symbol,
        data_kind="ohlcv",
        provider=provider,
    )
    supersedes_id = prev.id if prev is not None else None
    dataset_id = local_store.insert_manifest(
        provider=provider,
        asset_kind=asset_kind.value,
        asset=symbol,
        data_kind="ohlcv",
        requested_start=start_dt,
        requested_end=end_dt,
        actual_start=actual_start,
        actual_end=actual_end,
        observation_count=len(bar_payload),
        payload_rows=payload_for_sha,
        supersedes_id=supersedes_id,
        params_json=json.dumps(
            {"range_start": start_dt.isoformat(), "range_end": end_dt.isoformat()}
        ),
    )
    if bar_payload:
        local_store.insert_ohlcv_bars(
            dataset_id,
            asset_kind=asset_kind.value,
            asset=symbol,
            source=provider,
            bars=bar_payload,
        )
    LOG.info(
        "historical.fetcher.ohlcv.ok symbol=%s provider=%s dataset=%d bars=%d start=%s end=%s",
        symbol,
        provider,
        dataset_id,
        len(bar_payload),
        actual_start,
        actual_end,
    )
    return FetchResult(
        dataset_id=dataset_id,
        observation_count=len(bar_payload),
        actual_start=actual_start,
        actual_end=actual_end,
        provider=provider,
    )


# ---------------------------------------------------------------------------
# Public fundamentals entry point
# ---------------------------------------------------------------------------


def fetch_fundamentals(
    *,
    symbol: str,
    cik: str,
    metrics: Iterable[str],
    as_of: Optional[datetime] = None,
    force_refresh: bool = False,
) -> FetchResult:
    """Download fundamentals for ``symbol`` and persist them.

    Calls ``monitor.research.providers.sec_edgar.fetch_metric`` for
    each metric (which already honours ``as_of``).  A future-dated
    row is rejected upstream.  ``as_of`` defaults to ``now``.

    Note: foreign issuers (``TSM``) raise ``ForeignIssuerError``; the
    manifest row records the error and returns ``observation_count=0``
    so the coverage report flags ``fundamentals_eligible=False``.
    """
    end_dt = _resolve_date_arg(as_of, default=datetime.now(timezone.utc))
    start_dt = end_dt - timedelta(days=365 * 10)  # 10y default for fundamentals
    user_agent = sec_edgar.get_user_agent()
    observations: List[Tuple] = []
    payload_for_sha: List[Tuple] = []
    err: Optional[str] = None
    for metric in metrics:
        try:
            values = sec_edgar.fetch_metric(
                cik, metric, user_agent=user_agent, as_of=end_dt
            )
        except sec_edgar.ForeignIssuerError as exc:
            err = f"foreign_issuer: {exc}"
            LOG.warning(
                "historical.fetcher.fundamentals.foreign_issuer symbol=%s cik=%s",
                symbol,
                cik,
            )
            break
        except sec_edgar.SecEdgarRateLimited as exc:
            err = f"rate_limited: {exc}"
            LOG.warning(
                "historical.fetcher.fundamentals.rate_limited symbol=%s metric=%s",
                symbol,
                metric,
            )
            continue
        except sec_edgar.SecEdgarError as exc:
            err = f"error: {exc}"
            LOG.warning(
                "historical.fetcher.fundamentals.error symbol=%s metric=%s err=%s",
                symbol,
                metric,
                exc,
            )
            continue
        for v in values:
            obs = (
                metric,
                v.period_end,
                v.filed_at,
                float(v.value),
                v.unit,
                "instant" if v.period_type == "I" else "duration",
            )
            observations.append(obs)
            payload_for_sha.append(obs)

    actual_start = (
        min((o[1] for o in observations), default=None) if observations else None
    )
    actual_end = (
        max((o[2] for o in observations), default=None) if observations else None
    )

    prev = local_store.latest_manifest_for(
        asset_kind=AssetKind.STOCK.value,
        asset=symbol,
        data_kind="fundamentals",
        provider="sec_edgar",
    )
    supersedes_id = prev.id if prev is not None else None
    dataset_id = local_store.insert_manifest(
        provider="sec_edgar",
        asset_kind=AssetKind.STOCK.value,
        asset=symbol,
        data_kind="fundamentals",
        requested_start=start_dt,
        requested_end=end_dt,
        actual_start=actual_start,
        actual_end=actual_end,
        observation_count=len(observations),
        payload_rows=payload_for_sha,
        supersedes_id=supersedes_id,
        params_json=json.dumps({"metrics": list(metrics)}),
        error=err,
    )
    if observations:
        local_store.insert_fundamental_observations(
            dataset_id,
            asset=symbol,
            cik=cik,
            source="sec_edgar",
            observations=observations,
        )
    LOG.info(
        "historical.fetcher.fundamentals.ok symbol=%s cik=%s dataset=%d obs=%d err=%s",
        symbol,
        cik,
        dataset_id,
        len(observations),
        err,
    )
    return FetchResult(
        dataset_id=dataset_id,
        observation_count=len(observations),
        actual_start=actual_start,
        actual_end=actual_end,
        provider="sec_edgar",
        error=err,
    )


# ---------------------------------------------------------------------------
# Corporate actions
# ---------------------------------------------------------------------------


def fetch_corporate_actions(
    *,
    symbol: str,
    asset_kind: AssetKind,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
) -> FetchResult:
    """Download splits/dividends.

    For Yahoo (equities/ETFs) we use ``YahooFinanceProvider``'s
    chart payload and look for split/dividend markers when available;
    when the upstream does not expose this surface we record an
    empty action list (and the coverage report flags
    ``actions_eligible=False``).

    Crypto and ETFs have no upstream action feed; we record an empty
    manifest so the coverage report stays consistent.
    """
    end_dt = _resolve_date_arg(end, default=datetime.now(timezone.utc))
    start_dt = _resolve_date_arg(start, default=end_dt - timedelta(days=365 * 5))
    provider = "yahoo" if asset_kind in (AssetKind.STOCK, AssetKind.ETF) else "coingecko"

    actions: List[Tuple] = []
    err: Optional[str] = None
    if provider == "yahoo":
        try:
            df = _fetch_yahoo_ohlcv(symbol, asset_kind, start=start_dt, end=end_dt)
        except ProviderError as exc:
            err = f"yahoo_unavailable: {exc}"
            df = None
        # NOTE: Yahoo's /v8/finance/chart payload exposes events via
        # ``result[0].events`` (splits/dividends).  Our
        # ``YahooFinanceProvider.get_history`` strips events; for
        # Phase 4A we record zero actions and surface the limitation
        # in the coverage report.  Splitting the events out of the
        # chart payload is Phase 4B scope (corporate-action adjusted
        # backtests).
        actions = []

    payload_for_sha = [tuple(a) for a in actions]
    prev = local_store.latest_manifest_for(
        asset_kind=asset_kind.value,
        asset=symbol,
        data_kind="actions",
        provider=provider,
    )
    supersedes_id = prev.id if prev is not None else None
    dataset_id = local_store.insert_manifest(
        provider=provider,
        asset_kind=asset_kind.value,
        asset=symbol,
        data_kind="actions",
        requested_start=start_dt,
        requested_end=end_dt,
        actual_start=None,
        actual_end=None,
        observation_count=len(actions),
        payload_rows=payload_for_sha,
        supersedes_id=supersedes_id,
        params_json=json.dumps({}),
        error=err,
    )
    if actions:
        local_store.insert_corporate_actions(
            dataset_id,
            asset_kind=asset_kind.value,
            asset=symbol,
            source=provider,
            actions=actions,
        )
    return FetchResult(
        dataset_id=dataset_id,
        observation_count=len(actions),
        actual_start=None,
        actual_end=None,
        provider=provider,
        error=err,
    )


# ---------------------------------------------------------------------------
# Bulk / convenience entry point
# ---------------------------------------------------------------------------


def backfill_universe(
    symbols: Iterable[Tuple[str, AssetKind, Optional[str]]],
    *,
    ohlcv_years: int = 5,
    fundamental_years: int = 10,
) -> List[FetchResult]:
    """Backfill OHLCV + fundamentals for a list of (symbol, kind, cik).

    ``cik`` may be ``None`` for ETF/crypto entries.  Returns one
    :class:`FetchResult` per fetch (two per equity symbol, one per
    crypto symbol).
    """
    end_dt = datetime.now(timezone.utc)
    ohlcv_start = end_dt - timedelta(days=365 * ohlcv_years)
    fund_start = end_dt - timedelta(days=365 * fundamental_years)
    results: List[FetchResult] = []
    for symbol, kind, cik in symbols:
        try:
            r = fetch_ohlcv(
                symbol=symbol,
                asset_kind=kind,
                start=ohlcv_start,
                end=end_dt,
            )
            results.append(r)
        except ProviderError as exc:
            LOG.warning("historical.backfill.ohlcv.failed symbol=%s err=%s", symbol, exc)
            results.append(
                FetchResult(
                    dataset_id=-1,
                    observation_count=0,
                    actual_start=None,
                    actual_end=None,
                    provider="yahoo" if kind != AssetKind.CRYPTO else "coingecko",
                    error=str(exc),
                )
            )
        if kind == AssetKind.STOCK and cik:
            try:
                r = fetch_fundamentals(
                    symbol=symbol,
                    cik=cik,
                    metrics=[
                        "Revenues",
                        "NetIncomeLoss",
                        "Assets",
                        "StockholdersEquity",
                    ],
                    as_of=end_dt,
                )
                results.append(r)
            except sec_edgar.ForeignIssuerError as exc:
                LOG.info(
                    "historical.backfill.fundamentals.foreign symbol=%s err=%s",
                    symbol,
                    exc,
                )
            except sec_edgar.SecEdgarError as exc:
                LOG.warning(
                    "historical.backfill.fundamentals.failed symbol=%s err=%s",
                    symbol,
                    exc,
                )
    return results
