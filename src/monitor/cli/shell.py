"""Small CLI for managing the watchlist, alerts and positions without the UI.

Run with::

    monitor-cli add AAPL --name Apple
    monitor-cli quote AAPL
    monitor-cli alert AAPL breakout price_above 200 --mode recurring
    monitor-cli alerts-list
    monitor-cli alert-disable 1
    monitor-cli alert-delete 1
    monitor-cli position AAPL 10 1500 --currency USD
"""

from __future__ import annotations

import argparse
import sys
from typing import List

from monitor.core.logging import configure_logging
from monitor.core.types import AssetKind
from monitor.providers.base import ProviderError
from monitor.providers.registry import ProviderRegistry, validate_provider_selection
from monitor.storage import database as db


DEFAULT_DEMO_WATCHLIST = [
    ("NVDA",  "stock",  "NVIDIA",                 "USD"),
    ("AMD",   "stock",  "Advanced Micro Devices", "USD"),
    ("MSFT",  "stock",  "Microsoft",             "USD"),
    ("GOOGL", "stock",  "Alphabet Class A",      "USD"),
    ("AVGO",  "stock",  "Broadcom",              "USD"),
    ("TSM",   "stock",  "TSMC",                  "USD"),
    ("COIN:bitcoin", "crypto", "Bitcoin",  "USD"),
    ("COIN:ethereum", "crypto", "Ethereum", "USD"),
    ("COIN:solana",  "crypto", "Solana",  "USD"),
]


def _add(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("add", help="add a symbol to the watchlist")
    p.add_argument("symbol")
    p.add_argument("--kind", choices=[k.value for k in AssetKind], default=None)
    p.add_argument("--name", default=None)
    p.add_argument("--note", default=None)
    p.add_argument("--currency", default="USD")
    p.add_argument("--provider", default=None)
    p.set_defaults(func=_cmd_add)


def _list(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("list", help="list watchlist symbols")
    p.add_argument("--all", action="store_true", help="include inactive")
    p.set_defaults(func=_cmd_list)


def _remove(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("remove", help="deactivate a symbol")
    p.add_argument("symbol")
    p.set_defaults(func=_cmd_remove)


def _quote(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("quote", help="print a single quote")
    p.add_argument("symbol")
    p.set_defaults(func=_cmd_quote)


def _alert(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("alert", help="create an alert")
    p.add_argument("symbol")
    p.add_argument("name")
    p.add_argument("kind", choices=["price_above", "price_below", "percent_change"])
    p.add_argument("threshold", type=float)
    p.add_argument("--direction", default=None)
    p.add_argument("--mode", default="recurring", choices=["recurring", "one_time"])
    p.add_argument("--period", type=int, default=None)
    p.add_argument("--notify-on-create", action="store_true", default=True, help="default: fire if condition already satisfied at creation time")
    p.add_argument("--no-notify-on-create", dest="notify_on_create", action="store_false", help="do NOT fire if condition already satisfied at creation time")
    p.set_defaults(func=_cmd_alert)


def _alerts_list(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("alerts-list", help="list alerts")
    p.set_defaults(func=_cmd_alerts_list)


def _alert_disable(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("alert-disable", help="disable an alert")
    p.add_argument("alert_id", type=int)
    p.set_defaults(func=_cmd_alert_disable)


def _alert_enable(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("alert-enable", help="enable an alert")
    p.add_argument("alert_id", type=int)
    p.set_defaults(func=_cmd_alert_enable)


def _alert_delete(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("alert-delete", help="delete an alert")
    p.add_argument("alert_id", type=int)
    p.set_defaults(func=_cmd_alert_delete)


def _position(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("position", help="upsert a portfolio position")
    p.add_argument("symbol")
    p.add_argument("quantity", type=float)
    p.add_argument("cost_basis", type=float)
    p.add_argument("--currency", default="USD")
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_position)


def _worker(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("worker", help="run the standalone worker")
    p.add_argument("--once", action="store_true")
    p.set_defaults(func=_cmd_worker)


def _notify_test(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("notify-test", help="send a single test notification")
    p.set_defaults(func=_cmd_notify_test)


def _prune(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser(
        "prune-observations",
        help="delete price_observations older than N days (default 7)",
    )
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(func=_cmd_prune)


def _default_watchlist(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser(
        "default-watchlist",
        help="add a small demonstration watchlist (NVDA, AMD, MSFT, GOOGL, AVGO, TSM, BTC, ETH, SOL)",
    )
    p.set_defaults(func=_cmd_default_watchlist)


def _schema(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("schema-info", help="print the schema version and table inventory")
    p.set_defaults(func=_cmd_schema)


def _research_scan(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser(
        "research-scan",
        help="run a synchronous research scan using the configured universes",
    )
    p.add_argument(
        "--kind",
        choices=["stock", "etf", "crypto"],
        default=None,
        help="restrict to a single asset class; default scans all configured universes",
    )
    p.add_argument(
        "--min-history-bars",
        type=int,
        default=None,
        help="override the configured min_history_bars for this run",
    )
    p.set_defaults(func=_cmd_research_scan)


def _research_scheduler(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser(
        "research-scheduler",
        help="start the persistent research scheduler (Ctrl-C to stop)",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="run a single daily + weekly cycle on the calling thread and exit",
    )
    p.set_defaults(func=_cmd_research_scheduler)


def _research_report(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser(
        "research-report",
        help="list the most recent research reports",
    )
    p.add_argument("--limit", type=int, default=5)
    p.set_defaults(func=_cmd_research_report)


def _research_universe(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser(
        "research-universe",
        help="print the active research universes (env vars override YAML)",
    )
    p.set_defaults(func=_cmd_research_universe)


def _research_scheduler_status(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser(
        "research-scheduler-status",
        help="print the durable scheduler state",
    )
    p.set_defaults(func=_cmd_research_scheduler_status)


def _research_config(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser(
        "research-config",
        help="print the research YAML + scheduler config",
    )
    p.set_defaults(func=_cmd_research_config)


def main(argv: List[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser("monitor-cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for fn in (
        _add, _list, _remove, _quote, _alert, _alerts_list, _alert_disable,
        _alert_enable, _alert_delete, _position, _worker, _notify_test,
        _prune, _default_watchlist, _schema,
        _research_scan, _research_scheduler, _research_report,
        _research_universe, _research_config, _research_scheduler_status,
    ):
        fn(sub)
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


def _cmd_add(args: argparse.Namespace) -> int:
    kind = AssetKind(args.kind) if args.kind else AssetKind.from_symbol(args.symbol)
    if args.provider:
        try:
            validate_provider_selection(kind.value, args.provider)
        except ProviderError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    item = db.add_to_watchlist(
        args.symbol, kind, display_name=args.name, note=args.note,
        quote_currency=args.currency, preferred_provider=args.provider,
    )
    print(f"added {item.symbol} ({item.asset_kind}) id={item.id}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    items = db.list_watchlist(active_only=not args.all)
    for it in items:
        marker = "*" if it.active else "."
        print(
            f"{marker} {it.symbol:<14} {it.asset_kind:<8} {it.quote_currency:<5} "
            f"{(it.preferred_provider or '(auto)'):<10} {it.display_name or ''}"
        )
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    ok = db.remove_from_watchlist(args.symbol)
    print("removed" if ok else "not found")
    return 0 if ok else 1


def _cmd_quote(args: argparse.Namespace) -> int:
    kind = AssetKind.from_symbol(args.symbol)
    provider = ProviderRegistry().for_kind(kind)
    try:
        q = provider.get_quote(args.symbol, kind)
    except ProviderError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if q.price is None:
        print(f"{q.symbol} unavailable source={q.source}")
        return 0
    print(
        f"{q.symbol} {q.price} {q.currency} ({q.change_percent:+.2f}%) "
        f"source={q.source} kind={q.data_kind} valid={q.is_valid_price()}"
    )
    return 0


def _cmd_alert(args: argparse.Namespace) -> int:
    try:
        rule = db.create_alert(
            args.symbol,
            name=args.name,
            kind=args.kind,
            threshold=args.threshold,
            direction=args.direction or _default_direction(args.kind, args.threshold),
            mode=args.mode,
            period_seconds=args.period,
            notify_on_create=args.notify_on_create,
        )
    except (db.AlertValidationError, LookupError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"alert #{rule.id} {rule.item.symbol} {rule.kind} {rule.direction} "
        f"thr={rule.threshold} mode={rule.mode} period={rule.period_seconds} "
        f"notify_on_create={rule.notify_on_create}"
    )
    return 0


def _default_direction(kind: str, threshold: float) -> str:
    if kind.endswith("above"):
        return "above"
    if kind.endswith("below"):
        return "below"
    return "up" if threshold >= 0 else "down"


def _cmd_alerts_list(args: argparse.Namespace) -> int:
    for rule in db.list_alerts_all():
        print(
            f"#{rule.id:<4} {rule.item.symbol:<10} {rule.kind:<14} "
            f"{rule.direction:<5} thr={rule.threshold} mode={rule.mode:<9} "
            f"enabled={rule.enabled} armed={rule.armed} cross_state={rule.cross_state}"
        )
    return 0


def _cmd_alert_disable(args: argparse.Namespace) -> int:
    try:
        rule = db.set_alert_enabled(args.alert_id, False)
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"disabled alert #{rule.id}")
    return 0


def _cmd_alert_enable(args: argparse.Namespace) -> int:
    try:
        rule = db.set_alert_enabled(args.alert_id, True)
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"enabled alert #{rule.id}")
    return 0


def _cmd_alert_delete(args: argparse.Namespace) -> int:
    ok = db.delete_alert(args.alert_id)
    print("deleted" if ok else "not found")
    return 0 if ok else 1


def _cmd_position(args: argparse.Namespace) -> int:
    try:
        pos = db.upsert_position(
            args.symbol,
            quantity=args.quantity,
            cost_basis=args.cost_basis,
            currency=args.currency,
            note=args.note,
        )
    except (db.AlertValidationError, LookupError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"position id={pos.id} symbol={pos.item.symbol} qty={pos.quantity} "
        f"cost={pos.cost_basis} {pos.currency}"
    )
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    from monitor.worker import MonitorWorker

    worker = MonitorWorker()
    if not worker.start(background=not args.once):
        print("another worker is already running", file=sys.stderr)
        return 1
    if args.once:
        # ``--once`` runs a single poll round on the calling thread and
        # exits. The dispatcher thread is not started so no background
        # and manual polls can overlap.
        try:
            from monitor.storage import database as db

            items = db.list_watchlist(active_only=True)
            worker._poll_round(items)
        finally:
            worker.stop()
        return 0

    import signal
    import time

    stop_event = worker._stop

    def _handle(_sig, _frame):
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass
    try:
        while not stop_event.is_set():
            time.sleep(0.5)
    finally:
        worker.stop()
    return 0


def _cmd_notify_test(args: argparse.Namespace) -> int:
    from monitor.notifications.dispatcher import NotificationDispatcher

    d = NotificationDispatcher()
    if not d.has_targets:
        print("No MONITOR_APPRISE_URLS configured; cannot send a test notification.")
        return 2
    results = d.notify("Monitor System test", "If you can read this, your channel works.")
    for r in results:
        # ``target`` is the safe destination_id - never the URL.
        print(f"{r.target}: success={r.success} error={r.error}")
    return 0 if any(r.success for r in results) else 3


def _cmd_prune(args: argparse.Namespace) -> int:
    from datetime import datetime, timedelta, timezone

    cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
    removed = db.prune_observations(older_than=cutoff)
    print(f"removed {removed} observations older than {args.days} days")
    return 0


def _cmd_default_watchlist(args: argparse.Namespace) -> int:
    for symbol, kind, name, currency in DEFAULT_DEMO_WATCHLIST:
        db.add_to_watchlist(symbol, AssetKind(kind), display_name=name, quote_currency=currency)
    print(f"added {len(DEFAULT_DEMO_WATCHLIST)} demonstration symbols to the watchlist")
    return 0


def _cmd_schema(args: argparse.Namespace) -> int:
    print(f"schema_version={db.SCHEMA_VERSION}")
    with db.session_scope() as s:
        from sqlalchemy import text

        rows = s.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ).fetchall()
        for r in rows:
            print(f"table={r[0]}")
    return 0


def _cmd_research_scan(args: argparse.Namespace) -> int:
    from monitor.research import config as research_config
    from monitor.research.models.scanner import scan_universe

    universes = research_config.effective_universes()
    scanner = research_config.scanner_settings()
    min_bars = args.min_history_bars or scanner.get("min_history_bars", 250)
    kinds = [args.kind] if args.kind else [k for k, v in universes.items() if v]
    for kind in kinds:
        if kind not in universes or not universes[kind]:
            print(f"kind={kind}: universe is empty; skipping", file=sys.stderr)
            continue
        report = scan_universe(
            universes[kind],
            asset_kind=kind,
            min_history_bars=min_bars,
        )
        print(
            f"kind={kind} scanned={report.scanned} persisted={report.persisted} "
            f"skipped={report.skipped} actionable={report.actionable}"
        )
        for err in report.skipped_detail[:5]:
            print(f"  skipped: {err.symbol} -> {err.reason}")
    return 0


def _cmd_research_scheduler(args: argparse.Namespace) -> int:
    from monitor.research.scheduler import ResearchScheduler

    scheduler = ResearchScheduler()
    if args.once:
        result = scheduler.run_once_now()
        print(f"ran_once result={result}")
        return 0
    if not scheduler.start():
        print("scheduler already running", file=sys.stderr)
        return 1
    print("scheduler started; press Ctrl-C to stop")
    try:
        import signal
        import time as _time

        stop_event = scheduler._stop

        def _handle(_sig, _frame):
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle)
            except (ValueError, OSError):
                pass
        while not stop_event.is_set():
            _time.sleep(0.5)
    finally:
        scheduler.stop()
    return 0


def _cmd_research_report(args: argparse.Namespace) -> int:
    from monitor.storage.database import latest_reports

    rows = latest_reports(limit=args.limit)
    for r in rows:
        print(
            f"#{r.id:<4} period={r.period:<6} range={r.period_start.isoformat()} -> "
            f"{r.period_end.isoformat()} v={r.scoring_model_version} "
            f"delivered={bool(r.delivered)}"
        )
    return 0


def _cmd_research_universe(args: argparse.Namespace) -> int:
    from monitor.research import config as research_config

    universes = research_config.effective_universes()
    for kind in ("stock", "etf", "crypto"):
        syms = universes.get(kind, [])
        print(f"{kind} ({len(syms)}): {', '.join(syms[:12])}{'...' if len(syms) > 12 else ''}")
    return 0


def _cmd_research_config(args: argparse.Namespace) -> int:
    import json as _json

    from monitor.research import config as research_config

    cfg = research_config.get_research_config()
    print(f"config_path={research_config.CONFIG_PATH}")
    print(f"exists={research_config.CONFIG_PATH.exists()}")
    print(_json.dumps(cfg, indent=2, default=str))
    return 0


def _cmd_research_scheduler_status(args: argparse.Namespace) -> int:
    import json as _json

    from monitor.research.scheduler import ResearchScheduler

    scheduler = ResearchScheduler()
    print(_json.dumps(scheduler.status(), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
