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

elapsed("pd imported")

# Patch registry BEFORE imports that use it.
from monitor.providers import registry as reg_mod
from monitor.providers import base as base_mod
from monitor.core.types import AssetKind

class FakeProvider(base_mod.MarketDataProvider):
    name = "fake"

    def supported_kinds(self):
        return (AssetKind.STOCK, AssetKind.ETF, AssetKind.CRYPTO)

    def get_quote(self, symbol, kind):
        return base_mod.Quote(
            symbol=symbol.upper(), asset_kind=kind, price=100.0,
            currency="USD",
            timestamp=datetime.now(timezone.utc),
            source=self.name, data_kind="live",
        )

    def get_history(self, symbol, kind, *, range_="1mo", interval="1d"):
        idx = pd.date_range("2025-01-01", periods=2, freq="D")
        return pd.DataFrame(
            {"open": [1.0, 1.4], "high": [1.5, 1.6], "low": [0.9, 1.3],
             "close": [1.4, 1.5], "volume": [10.0, 11.0]},
            index=idx,
        )

class FakeRegistry:
    def for_kind(self, kind, name=None):
        return FakeProvider()

reg_mod.ProviderRegistry = FakeRegistry

from monitor.research.models.scanner import scan_universe
elapsed("import scanner")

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
    "Revenues": [_val("Revenues", 100, 2024, "Q3", "CY2024Q3", "2024-09-30")],
    "NetIncomeLoss": [_val("NetIncomeLoss", 10, 2024, "Q3", "CY2024Q3", "2024-09-30")],
}

def _fetch_all(_cik, **_kw):
    return facts

with patch("monitor.research.models.scanner.resolve_cik", lambda *a, **kw: "0000320193"):
    with patch("monitor.research.models.scanner.fetch_all_metrics", _fetch_all):
        # Patch fetch_yahoo_history to return 250+ bars
        from monitor.research.models import scanner as scanner_mod
        with patch.object(scanner_mod, "fetch_yahoo_history") as fh:
            idx = pd.date_range("2024-01-01", periods=300, freq="D")
            df = pd.DataFrame(
                {"open": [1.0] * 300, "high": [1.5] * 300,
                 "low": [0.9] * 300, "close": [1.4] * 300,
                 "volume": [10.0] * 300},
                index=idx,
            )
            fh.return_value = df
            from monitor.research.providers.yahoo_ratios import YahooRatioSnapshot
            with patch(
                "monitor.research.models.scanner.fetch_ratio_snapshot",
                return_value=YahooRatioSnapshot(
                    symbol="X", price=100.0, currency="USD",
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
            elapsed("about to call scan_universe")
            try:
                result = scan_universe(["AAPL", "MSFT"], asset_kind="stock")
                elapsed("scan_universe returned")
                print(f"result.scanned={result.scanned}", flush=True)
                    print(f"result.persisted={result.persisted}", flush=True)
                    print(f"result.skipped={result.skipped}", flush=True)
                    print(f"snapshots count={len(result.snapshots)}", flush=True)
                except Exception as exc:
                    import traceback
                    traceback.print_exc()
                    print(f"EXC: {exc}", flush=True)
