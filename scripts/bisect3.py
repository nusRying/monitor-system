import os
import tempfile
import time
from datetime import datetime, timezone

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
elapsed("after pandas")
from unittest.mock import patch
elapsed("after mock")
from monitor.providers import registry as reg_mod
from monitor.providers import base as base_mod
from monitor.core.types import AssetKind
elapsed("after base imports")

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
from monitor.research.models.scanner import scan_one, scan_universe, fetch_yahoo_history
elapsed("after import scanner")

# Patch fetch_yahoo_history to return 300 bars so the scanner doesn't
# loop through 10y fetch.
with patch("monitor.research.models.scanner.fetch_yahoo_history") as fh:
    idx = pd.date_range("2024-01-01", periods=300, freq="D")
    fh.return_value = pd.DataFrame(
        {"open": [1.0] * 300, "high": [1.5] * 300,
         "low": [0.9] * 300, "close": [1.4] * 300,
         "volume": [10.0] * 300},
        index=idx,
    )
    # Also patch fetch_all_metrics.
    with patch("monitor.research.models.scanner.fetch_all_metrics", return_value={}):
        with patch("monitor.research.models.scanner.resolve_cik", return_value="0000320193"):
            from monitor.research.providers.yahoo_ratios import YahooRatioSnapshot
            with patch(
                "monitor.research.models.scanner.fetch_ratio_snapshot",
                return_value=YahooRatioSnapshot(
                    symbol="NVDA", price=100.0, currency="USD",
                    market_cap=1e12, previous_close=98.0,
                    fifty_two_week_high=130.0, fifty_two_week_low=80.0,
                    regular_market_volume=5_000_000, trailing_pe=20.0,
                    forward_pe=14.0, price_to_book=3.0,
                    price_to_sales_trailing_12m=2.0,
                    earnings_per_share_trailing_12m=7.0, book_value=33.0,
                    quote_timestamp=datetime.now(timezone.utc),
                    source_url="https://example.invalid/",
                ),
            ):
                elapsed("before scan_one")
                try:
                    score, err, obs, ind = scan_one("NVDA", "stock", min_history_bars=250)
                    elapsed("after scan_one")
                    print(f"score={score}", flush=True)
                except Exception as exc:
                    import traceback
                    traceback.print_exc()
                    print(f"EXC: {exc}", flush=True)

                elapsed("before scan_universe")
                try:
                    from monitor.research.models.scanner import scan_universe
                    result = scan_universe(["AAPL", "MSFT"], asset_kind="stock")
                    elapsed("after scan_universe")
                    print(f"result.scanned={result.scanned}", flush=True)
                    print(f"result.persisted={result.persisted}", flush=True)
                except Exception as exc:
                    import traceback
                    traceback.print_exc()
                    print(f"EXC2: {exc}", flush=True)

