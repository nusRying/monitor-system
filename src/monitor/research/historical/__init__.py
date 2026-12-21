"""Historical data layer for Phase 4A backtesting.

Submodules:

- :mod:`local_store` - SQLite cache with immutable dataset manifests.
- :mod:`fetcher` - Yahoo / CoinGecko / SEC EDGAR backfill + as_of semantics.
- :mod:`coverage` - Per-asset diagnostics (sources, ranges, gaps, eligibility).
"""

from monitor.research.historical import coverage, fetcher, local_store

__all__ = ["coverage", "fetcher", "local_store"]
