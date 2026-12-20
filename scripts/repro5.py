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

from monitor.research.models.scoring import (
    EquityInputs, score_equity, EQUITY_MODEL_VERSION
)
from monitor.storage import database as db
elapsed("after imports")

now = datetime.now(timezone.utc)
inputs = EquityInputs(
    trailing_pe=12.0, price_to_book=2.0, price_to_sales=1.5,
    earnings_yield=0.06, gross_margin=0.5, operating_margin=0.20,
    roe=0.15, debt_to_equity=0.5, free_cash_flow=1.0,
    revenue_yoy=0.20, earnings_yoy=0.25, fcf_yoy=0.18,
    return_3m=10.0, return_1y=15.0, rsi_14=55.0,
    volatility_30d=0.20, max_drawdown=-0.20, beta=1.0,
    metrics_as_of=now,
)
elapsed("before score")
score = score_equity("AAPL", inputs, now=now)
elapsed("after score")
print(f"score={score.model_score}", flush=True)
elapsed("before record")
snap = db.record_research_snapshot(score=score)
elapsed("after record")
print(f"snap.id={snap.id}", flush=True)
