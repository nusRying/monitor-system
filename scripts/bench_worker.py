"""Watchlist-size benchmark for Phase 2B.

Same harness as Phase 2A's bench_worker.py but against the new
standalone worker with a 5 ms synthetic provider latency.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from monitor.core.types import AssetKind  # noqa: E402
from monitor.providers import base as base_mod  # noqa: E402
from monitor.providers import registry as reg_mod  # noqa: E402
from monitor.storage import database as db  # noqa: E402
from monitor.worker import MonitorWorker  # noqa: E402


class CountingProvider(base_mod.MarketDataProvider):
    name = "fake"

    def __init__(self, latency_seconds: float = 0.005):
        self.latency = latency_seconds
        self.calls = 0
        self.success_calls = 0
        self.failed_calls = 0

    def supported_kinds(self):
        return (AssetKind.STOCK, AssetKind.ETF, AssetKind.CRYPTO)

    def get_quote(self, symbol, kind):
        self.calls += 1
        time.sleep(self.latency)
        if symbol.endswith("FAIL"):
            self.failed_calls += 1
            raise base_mod.ProviderError("synthetic failure")
        self.success_calls += 1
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
        raise NotImplementedError


class CountingRegistry:
    def __init__(self):
        self.provider = CountingProvider(latency_seconds=0.005)

    def for_kind(self, kind, name=None):
        return self.provider


def populate(n: int, fail_every: int = 0) -> list:
    symbols = []
    for i in range(n):
        sym = f"SYM{i:04d}"
        if fail_every and i % fail_every == 0:
            sym += "FAIL"
        db.add_to_watchlist(sym, AssetKind.STOCK)
        symbols.append(sym)
    return symbols


def benchmark(n: int, duration_seconds: float = 3.0, fail_every: int = 0):
    db.reset_engine()
    populate(n, fail_every=fail_every)
    reg = CountingRegistry()
    orig = reg_mod.ProviderRegistry
    reg_mod.ProviderRegistry = lambda: reg
    try:
        worker = MonitorWorker(worker_id=f"bench-{n}", min_provider_interval=0.0)
        t0 = time.monotonic()
        worker.start(background=True)
        time.sleep(duration_seconds)
        worker.stop()
        elapsed = time.monotonic() - t0
    finally:
        reg_mod.ProviderRegistry = orig
    cache = db.list_quote_cache(active_only=True)
    unavailable = [r for r in cache if r.data_kind == "unavailable"]
    return {
        "watchlist_size": n,
        "elapsed_seconds": round(elapsed, 2),
        "calls": reg.provider.calls,
        "success": reg.provider.success_calls,
        "failed": reg.provider.failed_calls,
        "throughput_qps": round(reg.provider.calls / elapsed, 2),
        "cache_rows": len(cache),
        "unavailable_rows": len(unavailable),
        "tick_count": worker.status.tick_count,
        "symbols_tracked": worker.status.symbols_tracked,
        "alerts_fired": worker.status.alerts_fired,
    }


def main() -> int:
    results = []
    for size in (5, 10, 25, 50):
        r = benchmark(size, duration_seconds=3.0)
        results.append(r)
        print(r)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
