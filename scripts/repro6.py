import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

# Log to file since stderr from python -u doesn't always flush.
LOG = tempfile.NamedTemporaryFile(
    prefix="scan_log_", suffix=".txt", delete=False, mode="w"
)
LOG.close()
LOG_PATH = LOG.name

def log(msg):
    with open(LOG_PATH, "a") as f:
        f.write(msg + "\n")

sys.stdout.reconfigure(line_buffering=True)
t0 = time.monotonic()
def elapsed(label):
    log(f"{label}: {time.monotonic() - t0:.2f}s")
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
import numpy as np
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

# Replicate test_ranking_is_reproducible setup
inputs_map = {
    "AAA": dict(trailing_pe=8.0, price_to_book=0.8, revenue_yoy=0.30,
                return_3m=12.0, operating_margin=0.25, return_1y=30.0,
                volatility_30d=0.15),
    "BBB": dict(trailing_pe=60.0, price_to_book=10.0, revenue_yoy=-0.20,
                return_3m=-20.0, operating_margin=0.02, return_1y=-40.0,
                volatility_30d=0.60),
    "CCC": dict(trailing_pe=18.0, price_to_book=2.5, revenue_yoy=0.05,
                return_3m=0.0, operating_margin=0.10, return_1y=0.0,
                volatility_30d=0.25),
}

def _val(metric, value, fy, fp, frame, end, scale=""):
    from monitor.research.providers.sec_edgar import FundamentalValue
    return FundamentalValue(
        metric=metric,
        period_end=datetime.fromisoformat(end).replace(tzinfo=timezone.utc),
        period_type=fp, fiscal_year=fy, fiscal_period=fp, frame=frame,
        value=value, unit="USD", scale=scale,
        accession="0000000000-00-000000",
        filed_at=datetime.now(timezone.utc),
        form="10-Q",
        source_url="https://example.invalid/",
        source_name="SEC EDGAR companyfacts",
    )

def _fetch_all(_cik, **_kw):
    return {
        "Revenues": [_val("Revenues", 100, 2024, "Q3", "CY2024Q3", "2024-09-30")],
        "NetIncomeLoss": [_val("NetIncomeLoss", 10, 2024, "Q3", "CY2024Q3", "2024-09-30")],
    }


def _df_500():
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

def _make_yahoo(symbol):
    from monitor.research.providers.yahoo_ratios import YahooRatioSnapshot
    cfg = inputs_map[symbol]
    return YahooRatioSnapshot(
        symbol=symbol.upper(), price=100.0, currency="USD",
        market_cap=1e12, previous_close=98.0,
        fifty_two_week_high=130.0, fifty_two_week_low=80.0,
        regular_market_volume=5_000_000,
        trailing_pe=cfg.get("trailing_pe", 15.0),
        forward_pe=14.0,
        price_to_book=cfg.get("price_to_book", 3.0),
        price_to_sales_trailing_12m=cfg.get("price_to_sales", 2.0),
        earnings_per_share_trailing_12m=7.0,
        book_value=33.0,
        quote_timestamp=datetime.now(timezone.utc),
        source_url="https://example.invalid/",
    )

with patch("monitor.research.models.scanner.resolve_cik", lambda *a, **kw: "0000320193"):
    with patch("monitor.research.models.scanner.fetch_all_metrics", _fetch_all):
        with patch("monitor.research.models.scanner.fetch_yahoo_history", lambda *a, **kw: _df_500()):
            with patch("monitor.research.models.scanner.fetch_ratio_snapshot", _make_yahoo):
                elapsed("before scan_universe")
                try:
                    a = scan_universe(["AAA", "BBB", "CCC"], asset_kind="stock")
                    elapsed("after scan_universe")
                    print(f"len(a.snapshots)={len(a.snapshots)}", flush=True)
                except Exception as exc:
                    import traceback
                    traceback.print_exc()
                    print(f"EXC: {exc}", flush=True)
