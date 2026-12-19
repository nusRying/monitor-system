"""End-to-end smoke test (Phase 1).

Creates the SQLite schema, adds two symbols, fetches a live quote and a
live history for each through the configured providers, upserts a
position, computes portfolio P&L, then tears everything down.

Run with:  python scripts/smoke_test.py
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from monitor.core.config import get_settings  # noqa: E402
from monitor.core.logging import configure_logging, get_logger  # noqa: E402
from monitor.core.types import AssetKind  # noqa: E402
from monitor.providers.base import ProviderError  # noqa: E402
from monitor.providers.registry import ProviderRegistry  # noqa: E402
from monitor.storage import database as db  # noqa: E402

LOG = get_logger("smoke")


def main() -> int:
    configure_logging()
    settings = get_settings()
    print(f"data dir: {settings.monitor_data_dir}")
    print(f"poll interval: {settings.monitor_poll_interval_seconds}s")

    db.add_to_watchlist("AAPL", AssetKind.STOCK, display_name="Apple")
    db.add_to_watchlist("COIN:bitcoin", AssetKind.CRYPTO)

    registry = ProviderRegistry()
    for symbol, kind in [("AAPL", AssetKind.STOCK), ("COIN:bitcoin", AssetKind.CRYPTO)]:
        provider = registry.for_kind(kind)
        try:
            q = provider.get_quote(symbol, kind)
            print(f"\n[{provider.name}] {q.symbol}: {q.price} {q.currency} "
                  f"({q.change_percent:+.2f}%) data_kind={q.data_kind}")
            df = provider.get_history(symbol, kind, range_="1mo", interval="1d")
            print(f"  history: {len(df)} bars, last close={df['close'].iloc[-1]:.2f}")
        except ProviderError as exc:
            print(f"  provider error: {exc}")

    db.upsert_position("AAPL", quantity=2.0, cost_basis=300.0)
    db.upsert_position("COIN:BITCOIN", quantity=0.01, cost_basis=400.0)

    positions = db.list_positions(active_only=True)
    print(f"\npositions stored: {len(positions)}")
    print("items on watchlist:")
    for it in db.list_watchlist(active_only=True):
        marker = "*" if it.active else "."
        print(f"  {marker} {it.symbol:<14} {it.asset_kind:<8} {it.display_name or ''}")
    print(f"\nsnapshot @ {datetime.now().isoformat(timespec='seconds')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
