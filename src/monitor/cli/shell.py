"""Small CLI for managing the watchlist, alerts and positions without the UI."""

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
    p = parser.add_parser("alert", help="create a price/percent alert")
    p.add_argument("symbol")
    p.add_argument("name")
    p.add_argument("kind", choices=["price_above", "price_below", "percent_change"])
    p.add_argument("threshold", type=float)
    p.add_argument("--direction", default=None)
    p.set_defaults(func=_cmd_alert)


def _position(parser: argparse._SubParsersAction) -> None:
    p = parser.add_parser("position", help="upsert a portfolio position")
    p.add_argument("symbol")
    p.add_argument("quantity", type=float)
    p.add_argument("cost_basis", type=float)
    p.add_argument("--currency", default="USD")
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_position)


def main(argv: List[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser("monitor-cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    _add(sub)
    _list(sub)
    _remove(sub)
    _quote(sub)
    _alert(sub)
    _position(sub)
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


def _cmd_add(args: argparse.Namespace) -> int:
    kind = AssetKind(args.kind) if args.kind else AssetKind.from_symbol(args.symbol)
    item = db.add_to_watchlist(args.symbol, kind, display_name=args.name, note=args.note)
    print(f"added {item.symbol} ({item.asset_kind}) id={item.id}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    items = db.list_watchlist(active_only=not args.all)
    for it in items:
        marker = "*" if it.active else "."
        print(f"{marker} {it.symbol:<10} {it.asset_kind:<8} {it.display_name or ''}")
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
    print(f"{q.symbol} {q.price} {q.currency} ({q.change_percent:+.2f}%) source={q.source} kind={q.data_kind}")
    return 0


def _cmd_alert(args: argparse.Namespace) -> int:
    try:
        rule = db.create_alert(
            args.symbol,
            name=args.name,
            kind=args.kind,
            threshold=args.threshold,
            direction=args.direction or ("above" if args.kind.endswith("above") else ("below" if args.kind.endswith("below") else ("up" if args.threshold >= 0 else "down"))),
        )
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"alert #{rule.id} {rule.item.symbol} {rule.kind} {rule.direction} {rule.threshold}")
    return 0


def _cmd_position(args: argparse.Namespace) -> int:
    try:
        pos = db.upsert_position(
            args.symbol,
            quantity=args.quantity,
            cost_basis=args.cost_basis,
            currency=args.currency,
            note=args.note,
        )
    except LookupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"position id={pos.id} symbol={pos.item.symbol} qty={pos.quantity} cost={pos.cost_basis} {pos.currency}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
