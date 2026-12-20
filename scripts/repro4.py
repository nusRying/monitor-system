import os
import sys
import tempfile
import time
import json
from datetime import datetime, timedelta, timezone

t0 = time.monotonic()
def elapsed(label):
    print(f"{label}: {time.monotonic() - t0:.2f}s", flush=True)

elapsed("start")

tmp = tempfile.mkdtemp(prefix="sec-")
os.environ["MONITOR_DATA_DIR"] = tmp
os.environ["MONITOR_LOG_DIR"] = tmp
os.environ["MONITOR_API_TOKEN"] = ""
os.environ["MONITOR_APPRISE_URLS"] = ""
os.environ["MONITOR_ALERT_COOLDOWN_SECONDS"] = "0"
os.environ["MONITOR_POLL_INTERVAL_SECONDS"] = "1"
os.environ["MONITOR_TICK_INTERVAL_SECONDS"] = "1"
os.environ["MONITOR_LOG_LEVEL"] = "WARNING"

import pandas as pd
from unittest.mock import patch
elapsed("after pandas/mock")

# Patch registry BEFORE imports that use it.
from monitor.providers import registry as reg_mod
from monitor.providers import base as base_mod
from monitor.core.types import AssetKind

class FakeProvider(base_mod.MarketDataProvider):
    name = "fake"
    def supported_kinds(self):
        return (AssetKind.STOCK, AssetKind.ETF, AssetKind.CRYPTO)
    def get_quote(self, s, k):
        return base_mod.Quote(
            s.upper(), k, 100.0, "USD",
            datetime.now(timezone.utc), self.name, "live",
        )
    def get_history(self, s, k, *, range_="1mo", interval="1d"):
        idx = pd.date_range("2025-01-01", periods=2, freq="D")
        return pd.DataFrame(
            {"open": [1.0, 1.4], "high": [1.5, 1.6], "low": [0.9, 1.3],
             "close": [1.4, 1.5], "volume": [10.0, 11.0]},
            index=idx,
        )

class FakeRegistry:
    def for_kind(self, k, n=None):
        return FakeProvider()

reg_mod.ProviderRegistry = FakeRegistry
elapsed("after patch")

from monitor.research.models.scanner import scan_universe
elapsed("after import scanner")


def _df_500() -> pd.DataFrame:
    """500 daily bars — enough for SMA200 / 1y returns / 2y comp."""
    import numpy as np
    idx = pd.date_range("2024-12-01", periods=500, freq="1D")
    base = np.linspace(80, 120, len(idx))
    noise = np.sin(np.arange(len(idx))) * 2
    close = base + noise
    return pd.DataFrame(
        {
            "open": close, "high": close + 1, "low": close - 1,
            "close": close, "volume": np.full(len(idx), 1_000_000),
        },
        index=idx,
    )


def _val(metric, value, fy, fp, frame, end, scale=""):
    from monitor.research.providers.sec_edgar import FundamentalValue
    return FundamentalValue(
        metric=metric,
        period_end=datetime.fromisoformat(end).replace(tzinfo=timezone.utc),
        period_type=fp, fiscal_year=fy, fiscal_period=fp, frame=frame,
        value=value, unit="USD", scale=scale,
        accession="0000000000-00-000000",
        filed_at=datetime.now(timezone.utc) - timedelta(days=30),
        form="10-Q",
        source_url="https://example.invalid/",
        source_name="SEC EDGAR companyfacts",
    )


facts = {
    "Revenues": [
        _val("Revenues", 100, 2024, "Q3", "CY2024Q3", "2024-09-30"),
        _val("Revenues", 95, 2024, "Q2", "CY2024Q2", "2024-06-30"),
    ],
    "NetIncomeLoss": [
        _val("NetIncomeLoss", 10, 2024, "Q3", "CY2024Q3", "2024-09-30"),
        _val("NetIncomeLoss", 9, 2024, "Q2", "CY2024Q2", "2024-06-30"),
    ],
}

def _fetch_all(_cik, **_kw):
    return facts


# Now replicate the test:
with patch("monitor.research.models.scanner.resolve_cik", lambda *a, **kw: "0000320193"):
    with patch("monitor.research.models.scanner.fetch_all_metrics", _fetch_all):
        # This is the line that matches the test's _stub_yahoo_history:
        with patch("monitor.research.models.scanner.fetch_yahoo_history", lambda *a, **kw: _df_500()):
            from monitor.research.providers.yahoo_ratios import YahooRatioSnapshot
            snap = YahooRatioSnapshot(
                symbol="TEST", price=100.0, currency="USD",
                market_cap=1e12, previous_close=98.0,
                fifty_two_week_high=130.0, fifty_two_week_low=80.0,
                regular_market_volume=5_000_000, trailing_pe=20.0,
                forward_pe=14.0, price_to_book=3.0,
                price_to_sales_trailing_12m=2.0,
                earnings_per_share_trailing_12m=7.0, book_value=33.0,
                quote_timestamp=datetime.now(timezone.utc),
                source_url="https://example.invalid/",
            )
            with patch("monitor.research.models.scanner.fetch_ratio_snapshot", lambda *a, **kw: snap):
                elapsed("before scan_universe")
                try:
                    result = scan_universe(["AAPL", "MSFT"], asset_kind="stock")
                    elapsed("after scan_universe")
                    print(f"result.scanned={result.scanned}", flush=True)
                    print(f"len(snapshots)={len(result.snapshots)}", flush=True)
                except Exception as exc:
                    import traceback
                    traceback.print_exc()
                    print(f"EXC: {exc}", flush=True)

elapsed("before retry 1 bar")
# Try with 1 bar to isolate.
with patch("monitor.research.models.scanner.resolve_cik", lambda *a, **kw: "0000320193"):
    with patch("monitor.research.models.scanner.fetch_all_metrics", _fetch_all):
        with patch("monitor.research.models.scanner.fetch_yahoo_history",
                   lambda *a, **kw: pd.DataFrame(
                       {"open": [1.0], "high": [1.5], "low": [0.9], "close": [1.4],
                        "volume": [10.0]},
                       index=pd.date_range("2025-01-01", periods=1, freq="D"),
                   )):
            with patch("monitor.research.models.scanner.fetch_ratio_snapshot", lambda *a, **kw: snap):
                try:
                    result = scan_universe(["AAPL"], asset_kind="stock", min_history_bars=1)
                    elapsed("after 1 bar")
                    print(f"1-bar result.scanned={result.scanned}", flush=True)
                except Exception as exc:
                    import traceback
                    traceback.print_exc()
                    print(f"EXC2: {exc}", flush=True)
