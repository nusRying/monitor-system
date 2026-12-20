import os
import sys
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

from monitor.core.config import get_settings
get_settings.cache_clear()
elapsed("cfg")

from monitor.research.models.scanner import scan_one, fetch_equity_fundamentals
from monitor.research.models.scoring import EquityInputs
from unittest.mock import patch
elapsed("imports")

# Patch the live providers.
with patch("monitor.research.models.scanner.fetch_all_metrics", return_value={}):
    with patch("monitor.research.models.scanner.resolve_cik", return_value="0000320193"):
        with patch(
            "monitor.providers.registry.ProviderRegistry",
            lambda *a, **kw: None,  # placeholder
        ):
            elapsed("before scan_one")
            try:
                from monitor.providers import base
                from monitor.providers import registry as reg
                from monitor.core.types import AssetKind

                class FakeProvider(base.MarketDataProvider):
                    name = "fake"

                    def supported_kinds(self):
                        return (AssetKind.STOCK, AssetKind.ETF, AssetKind.CRYPTO)

                    def get_quote(self, symbol, kind):
                        from datetime import datetime, timezone
                        return base.Quote(
                            symbol=symbol.upper(),
                            asset_kind=kind,
                            price=100.0,
                            currency="USD",
                            timestamp=datetime.now(timezone.utc),
                            source=self.name,
                            data_kind="live",
                        )

                    def get_history(self, symbol, kind, *, range_="1mo", interval="1d"):
                        import pandas as pd
                        idx = pd.date_range("2025-01-01", periods=300, freq="D")
                        return pd.DataFrame(
                            {
                                "open": [1.0] * 300,
                                "high": [1.5] * 300,
                                "low": [0.9] * 300,
                                "close": [1.4] * 300,
                                "volume": [10.0] * 300,
                                "adjclose": [1.4] * 300,
                            },
                            index=idx,
                        )

                class FakeRegistry:
                    def for_kind(self, kind, name=None):
                        return FakeProvider()

                with patch("monitor.providers.registry.ProviderRegistry", FakeRegistry):
                    from monitor.research.providers.yahoo_ratios import YahooRatioSnapshot
                    with patch(
                        "monitor.research.models.scanner.fetch_ratio_snapshot",
                        return_value=YahooRatioSnapshot(
                            symbol="NVDA",
                            price=100.0,
                            currency="USD",
                            trailing_pe=20.0,
                            price_to_book=3.0,
                            price_to_sales_trailing_12m=2.0,
                            market_cap=1e12,
                            previous_close=98.0,
                            fifty_two_week_high=130.0,
                            fifty_two_week_low=80.0,
                            regular_market_volume=5_000_000,
                            earnings_per_share_trailing_12m=7.0,
                            forward_pe=14.0,
                            book_value=33.0,
                            quote_timestamp=datetime.now(timezone.utc),
                            source_url="https://example.invalid/",
                        ),
                    ):
                        elapsed("before scan_one call")
                        score, err, obs, ind = scan_one("NVDA", "stock", min_history_bars=250)
                        elapsed("after scan_one")
                        print(f"score={score}", flush=True)
                        if err:
                            print(f"err={err.reason}", flush=True)
            except Exception as exc:
                import traceback
                traceback.print_exc()
                print(f"EXC: {exc}", flush=True)
