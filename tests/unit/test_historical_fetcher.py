"""Tests for the historical fetcher (no network)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from monitor.core.types import AssetKind
from monitor.providers.base import ProviderError, RateLimitedError
from monitor.research.historical import fetcher, local_store


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOR_LOG_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    local_store.close_historical_db()
    local_store._connections.clear()
    db_path = tmp_path / "historical.sqlite"
    local_store.init_historical_db(db_path)
    yield db_path
    local_store.close_historical_db(db_path)
    local_store._connections.clear()


def _stub_yahoo_history(days: int = 10, start_offset_days: int = 0) -> pd.DataFrame:
    """Return a DataFrame of daily bars starting `start_offset_days` ago."""
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    idx = pd.date_range(base + timedelta(days=start_offset_days),
                        periods=days, freq="1D", tz=timezone.utc).tz_convert(None)
    closes = [100.0 + i for i in range(days)]
    return pd.DataFrame(
        {
            "open": [c - 1 for c in closes],
            "high": [c + 1 for c in closes],
            "low": [c - 2 for c in closes],
            "close": closes,
            "volume": [1e6] * days,
        },
        index=idx,
    )


def _stub_coingecko_history(days: int = 365) -> pd.DataFrame:
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    idx = pd.date_range(base, periods=days, freq="1D", tz=timezone.utc).tz_convert(None)
    closes = [100.0 + i * 0.1 for i in range(days)]
    return pd.DataFrame(
        {
            "open": [c - 1 for c in closes],
            "high": [c + 1 for c in closes],
            "low": [c - 2 for c in closes],
            "close": closes,
            "volume": [float("nan")] * days,
        },
        index=idx,
    )


def _stub_fundamentals(symbol: str = "NVDA", periods: int = 4) -> list:
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    out = []
    for i in range(periods):
        from monitor.research.providers.sec_edgar import FundamentalValue
        period_end = base + timedelta(days=90 * i)
        filed_at = period_end + timedelta(days=45)
        out.append(
            FundamentalValue(
                metric="Revenues",
                period_end=period_end,
                period_type="Q" + str((i % 4) + 1),
                fiscal_year=2024,
                fiscal_period="Q" + str((i % 4) + 1),
                frame="CY2024Q" + str((i % 4) + 1),
                value=1e9 * (i + 1),
                unit="USD",
                scale="",
                accession="0000000000-00-000000",
                filed_at=filed_at,
                form="10-Q",
                source_url="https://example.com/x",
            )
        )
    return out


class _StubYahooProvider:
    name = "yahoo"
    _history = _stub_yahoo_history(10, 0)

    def supported_kinds(self):
        return (AssetKind.STOCK, AssetKind.ETF)

    def get_history(self, symbol, kind, *, range_, interval):
        return self._history


class _StubYahooRateLimited:
    name = "yahoo"
    attempts = 0

    def supported_kinds(self):
        return (AssetKind.STOCK, AssetKind.ETF)

    def get_history(self, symbol, kind, *, range_, interval):
        self.__class__.attempts += 1
        raise RateLimitedError(f"yahoo throttled attempt {self.attempts}", retry_after=0.1)


class _StubYahooFail:
    name = "yahoo"

    def supported_kinds(self):
        return (AssetKind.STOCK, AssetKind.ETF)

    def get_history(self, symbol, kind, *, range_, interval):
        raise ProviderError("yahoo: no data")


class _StubCoinGeckoProvider:
    name = "coingecko"
    _history = _stub_coingecko_history(365)

    def supported_kinds(self):
        return (AssetKind.CRYPTO,)

    def parse_symbol(self, symbol):
        return symbol.replace("COIN:", "").lower()

    def get_history(self, symbol, kind, *, range_, interval):
        return self._history


# ---------------------------------------------------------------------------
# Yahoo
# ---------------------------------------------------------------------------


def test_fetch_ohlcv_yahoo_inserts_manifest_and_bars(isolated_db, monkeypatch):
    monkeypatch.setattr(fetcher, "YahooFinanceProvider", _StubYahooProvider)
    monkeypatch.setattr(fetcher, "CoinGeckoProvider", _StubCoinGeckoProvider)
    r = fetcher.fetch_ohlcv(
        symbol="NVDA",
        asset_kind=AssetKind.STOCK,
        start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        end=datetime(2024, 1, 31, tzinfo=timezone.utc),
    )
    assert r.dataset_id > 0
    assert r.observation_count == 10
    assert r.provider == "yahoo"
    bars = local_store.get_ohlcv_as_of(
        asset_kind="stock", asset="NVDA", as_of=datetime.now(timezone.utc)
    )
    assert len(bars) == 10


def test_fetch_ohlcv_incremental_supersedes(isolated_db, monkeypatch):
    """A second fetch writes a new manifest whose supersedes_id points
    at the first; the first row is preserved (immutable)."""
    monkeypatch.setattr(fetcher, "YahooFinanceProvider", _StubYahooProvider)
    monkeypatch.setattr(fetcher, "CoinGeckoProvider", _StubCoinGeckoProvider)
    first = fetcher.fetch_ohlcv(
        symbol="NVDA",
        asset_kind=AssetKind.STOCK,
        start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        end=datetime(2024, 1, 31, tzinfo=timezone.utc),
    )
    second = fetcher.fetch_ohlcv(
        symbol="NVDA",
        asset_kind=AssetKind.STOCK,
        start=datetime(2024, 2, 1, tzinfo=timezone.utc),
        end=datetime(2024, 2, 29, tzinfo=timezone.utc),
    )
    assert first.dataset_id != second.dataset_id
    m = local_store.latest_manifest_for(
        asset_kind="stock", asset="NVDA", data_kind="ohlcv"
    )
    assert m is not None
    assert m.id == second.dataset_id
    assert m.supersedes_id == first.dataset_id


def test_fetch_ohlcv_rate_limit_retries_then_succeeds(isolated_db, monkeypatch):
    """Stub raises RateLimitedError once, then succeeds.

    We let the real ``_retry_with_backoff`` run by monkeypatching only
    its ``time.sleep`` so the test does not actually wait.
    """
    class _Flaky:
        name = "yahoo"
        attempts = 0
        _hist = _stub_yahoo_history(5, 0)

        def supported_kinds(self):
            return (AssetKind.STOCK, AssetKind.ETF)

        def get_history(self, symbol, kind, *, range_, interval):
            self.__class__.attempts += 1
            if self.attempts == 1:
                raise RateLimitedError("throttle", retry_after=0.1)
            return self._hist

    monkeypatch.setattr(fetcher, "YahooFinanceProvider", _Flaky)
    monkeypatch.setattr(fetcher, "CoinGeckoProvider", _StubCoinGeckoProvider)
    monkeypatch.setattr(fetcher.time, "sleep", lambda s: None)
    r = fetcher.fetch_ohlcv(
        symbol="NVDA",
        asset_kind=AssetKind.STOCK,
        start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        end=datetime(2024, 1, 31, tzinfo=timezone.utc),
    )
    assert r.dataset_id > 0
    assert _Flaky.attempts == 2


def test_fetch_ohlcv_provider_failure_surfaces(isolated_db, monkeypatch):
    monkeypatch.setattr(fetcher, "YahooFinanceProvider", _StubYahooFail)
    monkeypatch.setattr(fetcher, "CoinGeckoProvider", _StubCoinGeckoProvider)
    with pytest.raises(ProviderError):
        fetcher.fetch_ohlcv(
            symbol="BADSYM",
            asset_kind=AssetKind.STOCK,
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 31, tzinfo=timezone.utc),
        )


# ---------------------------------------------------------------------------
# CoinGecko
# ---------------------------------------------------------------------------


def test_fetch_ohlcv_coingecko_inserts(isolated_db, monkeypatch):
    monkeypatch.setattr(fetcher, "YahooFinanceProvider", _StubYahooProvider)
    monkeypatch.setattr(fetcher, "CoinGeckoProvider", _StubCoinGeckoProvider)
    r = fetcher.fetch_ohlcv(
        symbol="COIN:bitcoin",
        asset_kind=AssetKind.CRYPTO,
        start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        end=datetime(2024, 12, 31, tzinfo=timezone.utc),
    )
    assert r.provider == "coingecko"
    assert r.observation_count == 365
    bars = local_store.get_ohlcv_as_of(
        asset_kind="crypto", asset="COIN:bitcoin", as_of=datetime.now(timezone.utc)
    )
    assert len(bars) == 365


# ---------------------------------------------------------------------------
# Fundamentals
# ---------------------------------------------------------------------------


def test_fetch_fundamentals_inserts_observations(isolated_db, monkeypatch):
    monkeypatch.setattr(
        "monitor.research.providers.sec_edgar.fetch_metric",
        lambda cik, metric, **kw: _stub_fundamentals("NVDA", 4),
    )
    r = fetcher.fetch_fundamentals(
        symbol="NVDA",
        cik="0001045810",
        metrics=["Revenues"],
        as_of=datetime(2024, 12, 31, tzinfo=timezone.utc),
    )
    assert r.dataset_id > 0
    assert r.observation_count == 4
    assert r.provider == "sec_edgar"


def test_fetch_fundamentals_foreign_issuer_records_error(isolated_db, monkeypatch):
    from monitor.research.providers.sec_edgar import ForeignIssuerError

    def _raise(cik, metric, **kw):
        raise ForeignIssuerError(f"{cik} is a foreign issuer")

    monkeypatch.setattr(
        "monitor.research.providers.sec_edgar.fetch_metric", _raise
    )
    r = fetcher.fetch_fundamentals(
        symbol="TSM",
        cik="0001046179",
        metrics=["Revenues"],
        as_of=datetime(2024, 12, 31, tzinfo=timezone.utc),
    )
    assert r.observation_count == 0
    assert "foreign_issuer" in (r.error or "")


def test_fetch_fundamentals_as_of_filters_future_filings(isolated_db, monkeypatch):
    """A filing whose filed_at is after as_of must NOT land in the cache.

    We stub ``fetch_metric`` to honour the ``as_of`` kwarg so we can
    prove the cache contains only filings visible at the cutoff.
    """
    from monitor.research.providers.sec_edgar import FundamentalValue

    future_obs = [
        FundamentalValue(
            metric="Revenues",
            period_end=datetime(2025, 12, 31, tzinfo=timezone.utc),
            period_type="FY",
            fiscal_year=2025,
            fiscal_period="FY",
            frame="CY2025FY",
            value=99e9,
            unit="USD",
            scale="",
            accession="0000000000-00-000000",
            filed_at=datetime(2026, 2, 21, tzinfo=timezone.utc),
            form="10-K",
            source_url="https://example.com/x",
        )
    ]
    past_obs = [
        FundamentalValue(
            metric="Revenues",
            period_end=datetime(2023, 12, 31, tzinfo=timezone.utc),
            period_type="FY",
            fiscal_year=2023,
            fiscal_period="FY",
            frame="CY2023FY",
            value=27e9,
            unit="USD",
            scale="",
            accession="0000000000-00-000001",
            filed_at=datetime(2024, 2, 21, tzinfo=timezone.utc),
            form="10-K",
            source_url="https://example.com/x",
        )
    ]

    def _stub(cik, metric, **kw):
        as_of = kw.get("as_of")
        if as_of is None:
            return future_obs + past_obs
        return [v for v in (future_obs + past_obs) if v.filed_at <= as_of]

    monkeypatch.setattr(
        "monitor.research.providers.sec_edgar.fetch_metric", _stub
    )
    r = fetcher.fetch_fundamentals(
        symbol="NVDA",
        cik="0001045810",
        metrics=["Revenues"],
        as_of=datetime(2024, 12, 31, tzinfo=timezone.utc),
    )
    assert r.observation_count == 1
    rows = local_store.get_fundamentals_as_of(
        asset="NVDA", as_of=datetime(2024, 12, 31, tzinfo=timezone.utc)
    )
    assert len(rows) == 1
    assert rows[0][2] == datetime(2024, 2, 21, tzinfo=timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


def test_backfill_universe_with_stub_providers(isolated_db, monkeypatch):
    monkeypatch.setattr(fetcher, "YahooFinanceProvider", _StubYahooProvider)
    monkeypatch.setattr(fetcher, "CoinGeckoProvider", _StubCoinGeckoProvider)
    monkeypatch.setattr(
        "monitor.research.providers.sec_edgar.fetch_metric",
        lambda cik, metric, **kw: _stub_fundamentals("NVDA", 4),
    )
    results = fetcher.backfill_universe(
        [
            ("NVDA", AssetKind.STOCK, "0001045810"),
            ("SPY", AssetKind.ETF, "0000884394"),
            ("COIN:bitcoin", AssetKind.CRYPTO, None),
        ],
        ohlcv_years=1,
        fundamental_years=1,
    )
    # NVDA -> 2 (ohlcv + fundamentals); SPY -> 1 (ETF, no fundamentals
    # branch runs); BTC -> 1 (crypto, no SEC).
    assert len(results) == 4
    providers = {r.provider for r in results}
    assert "yahoo" in providers
    assert "coingecko" in providers
    assert "sec_edgar" in providers
