"""Backfill the historical cache and emit a coverage report.

Runs in the existing ``amazon-research`` env.  No new dependencies.

Usage::

    conda run -n amazon-research python -u scripts/backfill_history.py
    conda run -n amazon-research python -u scripts/backfill_history.py --symbols NVDA,SPY,COIN:bitcoin
    conda run -n amazon-research python -u scripts/backfill_history.py --years 5 --report docs/PHASE_4B_BACKFILL_REPORT.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill historical cache")
    parser.add_argument(
        "--symbols",
        default="NVDA,AMD,MSFT,GOOGL,AVGO,TSM,SPY,QQQ,COIN:bitcoin,COIN:ethereum",
        help="comma-separated symbols to backfill",
    )
    parser.add_argument(
        "--years",
        type=int,
        default=5,
        help="years of OHLCV history to request",
    )
    parser.add_argument(
        "--fundamental-years",
        type=int,
        default=10,
        help="years of fundamentals to request",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=Path("docs/PHASE_4B_BACKFILL_REPORT.json"),
        help="coverage report output path",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="override MONITOR_DATA_DIR (default: ephemeral tempdir)",
    )
    parser.add_argument(
        "--keep-db",
        action="store_true",
        help="do not delete the historical DB at the end",
    )
    args = parser.parse_args(argv)

    # Configure data dir before any monitor imports.
    if args.data_dir is None:
        tmp = tempfile.mkdtemp(prefix="backfill-")
        os.environ["MONITOR_DATA_DIR"] = tmp
    else:
        args.data_dir.mkdir(parents=True, exist_ok=True)
        os.environ["MONITOR_DATA_DIR"] = str(args.data_dir)

    from monitor.core.config import get_settings
    get_settings.cache_clear()

    from monitor.core.types import AssetKind
    from monitor.research.historical import coverage, fetcher, local_store
    from monitor.research.providers import sec_edgar

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    stock_symbols = []
    etf_symbols = []
    crypto_symbols = []
    for s in symbols:
        if s.startswith("COIN:"):
            crypto_symbols.append(s)
        elif s in {"SPY", "QQQ", "VOO", "VTI", "DIA", "IWM", "XLK", "AGG"}:
            etf_symbols.append(s)
        else:
            stock_symbols.append(s)

    # Resolve CIKs once; if SEC fails for a foreign issuer we catch
    # in the fetcher.
    cik_by_symbol: dict[str, str] = {}
    for s in stock_symbols:
        cik = sec_edgar.resolve_cik(s)
        if cik:
            cik_by_symbol[s] = cik

    universe_pairs = []
    for s in stock_symbols:
        universe_pairs.append((s, AssetKind.STOCK.value, cik_by_symbol.get(s)))
    for s in etf_symbols:
        universe_pairs.append((s, AssetKind.ETF.value, None))
    for s in crypto_symbols:
        universe_pairs.append((s, AssetKind.CRYPTO.value, None))

    print(f"==> Backfilling {len(universe_pairs)} assets", flush=True)
    t0 = time.time()
    results = fetcher.backfill_universe(
        [
            (s, AssetKind.STOCK if kind == "stock" else AssetKind.ETF if kind == "etf" else AssetKind.CRYPTO, cik)
            for (s, kind, cik) in universe_pairs
        ],
        ohlcv_years=args.years,
        fundamental_years=args.fundamental_years,
    )
    elapsed = time.time() - t0

    # Generate per-asset coverage.
    coverage_pairs = [(s, kind) for (s, kind, _cik) in universe_pairs]
    cov_reports = coverage.coverage_for_universe(coverage_pairs)
    coverage_dict = {
        key: r.as_dict() for key, r in cov_reports.items()
    }
    summary = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": elapsed,
        "symbols_requested": symbols,
        "cik_resolved": cik_by_symbol,
        "fetch_results": [r.as_dict() for r in results],
        "coverage": coverage_dict,
    }

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(summary, indent=2, default=str))
    print(f"==> Wrote coverage report to {args.report}")

    # Storage summary.
    storage_path = local_store._historical_db_path()
    if storage_path.exists():
        size_bytes = storage_path.stat().st_size
        size_mb = round(size_bytes / (1024 * 1024), 2)
        print(f"==> Historical DB at {storage_path} ({size_mb} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
