import os
import sys
import tempfile
import time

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

# Pre-import everything the conftest uses.
elapsed("import core.config")
from monitor.core.config import get_settings
get_settings.cache_clear()
elapsed("import registry")
from monitor.providers import registry as reg_mod
from monitor.providers import base as base_mod
from monitor.core.types import AssetKind
import pandas as pd
from datetime import datetime, timezone
elapsed("make fake provider")

class FakeProvider(base_mod.MarketDataProvider):
    name = "fake"

    def supported_kinds(self):
        return (AssetKind.STOCK, AssetKind.ETF, AssetKind.CRYPTO)

    def get_quote(self, symbol, kind):
        return base_mod.Quote(
            symbol=symbol.upper(),
            asset_kind=kind,
            price=100.0,
            currency="USD",
            timestamp=datetime.now(timezone.utc),
            source=self.name,
            data_kind="live",
        )

    def get_history(self, symbol, kind, *, range_="1mo", interval="1d"):
        idx = pd.date_range("2025-01-01", periods=2, freq="D")
        return pd.DataFrame(
            {
                "open": [1.0, 1.4],
                "high": [1.5, 1.6],
                "low": [0.9, 1.3],
                "close": [1.4, 1.5],
                "volume": [10.0, 11.0],
            },
            index=idx,
        )

class FakeRegistry:
    def for_kind(self, kind, name=None):
        return FakeProvider()

reg_mod.ProviderRegistry = FakeRegistry
elapsed("patched")
print("OK", flush=True)
