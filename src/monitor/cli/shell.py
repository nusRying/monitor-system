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
from monitor.providers.registry import ProviderRegistry
from monitor.storage import database as db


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
    p.add_argument("--notify-on-create", action="store_true")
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


def main(argv: List[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser("monitor-cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for fn in (
        _add, _list, _remove, _quote, _alert, _alerts_list, _alert_disable,
        _alert_enable, _alert_delete, _position, _worker, _notify_test,
    ):
        fn(sub)
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


def _cmd_add(args: argparse.Namespace) -> int:
    kind = AssetKind(args.kind) if args.kind else AssetKind.from_symbol(args.symbol)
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
            f"{it.preferred_provider or '(auto)':<10} {it.display_name or ''}"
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
        f"thr={rule.threshold} mode={rule.mode} period={rule.period_seconds}"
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
    if not worker.start():
        print("another worker is already running", file=sys.stderr)
        return 1
    if args.once:
        worker._poll_round(db.list_watchlist(active_only=True))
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
        print(f"{r.target}: success={r.success} error={r.error}")
    return 0 if any(r.success for r in results) else 3


if __name__ == "__main__":
    raise SystemExit(main())
