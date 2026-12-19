"""FastAPI dashboard.

The dashboard is intentionally read-mostly: it reads watchlist, alerts,
positions and ``quote_cache`` from SQLite and never calls market data
providers directly. The :mod:`monitor.worker` process is the sole owner
of market data fetching.

Authentication uses the ``Authorization: Bearer <token>`` header.
``MONITOR_API_TOKEN`` is the only auth surface; ``?token=...`` query
parameters are *never* accepted (Sup. item #8).
"""

from __future__ import annotations

import ipaddress
import secrets
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from monitor.analysis.technicals import summary_stats
from monitor.core.config import get_settings
from monitor.core.logging import configure_logging, get_logger
from monitor.core.types import AssetKind
from monitor.providers.base import history_to_records, is_quote_fresh
from monitor.storage import database as db
from monitor.storage.models import AlertRule, PortfolioPosition, WatchlistItem

LOG = get_logger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def _build_registry():
    """Lazy resolver so tests can monkeypatch ``ProviderRegistry``."""
    from monitor.providers.registry import ProviderRegistry

    return ProviderRegistry()


# ---------------------------------------------------------------------------
# Schemas (with input validation)
# ---------------------------------------------------------------------------


_VALID_ALERT_KINDS = {"price_above", "price_below", "percent_change"}
_VALID_ALERT_DIRECTIONS = {"above", "below", "up", "down"}
_VALID_ALERT_MODES = {"recurring", "one_time"}
_VALID_KINDS = {k.value for k in AssetKind}


class WatchlistAddRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    asset_kind: Optional[str] = None
    display_name: Optional[str] = Field(default=None, max_length=128)
    note: Optional[str] = Field(default=None, max_length=2000)
    quote_currency: str = Field(default="USD", min_length=1, max_length=8)
    preferred_provider: Optional[str] = Field(default=None, max_length=32)

    @field_validator("symbol")
    @classmethod
    def _strip(cls, value: str) -> str:
        s = value.strip().upper()
        if not s:
            raise ValueError("symbol must not be empty")
        if any(c in s for c in "<>\"'`;"):
            raise ValueError("symbol contains invalid characters")
        return s


class AlertCreateRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=64)
    kind: str
    threshold: float
    direction: Optional[str] = None
    mode: Optional[str] = "recurring"
    period_seconds: Optional[int] = None
    notify_on_create: bool = False

    @field_validator("symbol")
    @classmethod
    def _sym(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("kind")
    @classmethod
    def _kind(cls, value: str) -> str:
        if value not in _VALID_ALERT_KINDS:
            raise ValueError(f"invalid kind '{value}'")
        return value

    @field_validator("direction")
    @classmethod
    def _dir(cls, value):
        if value is None:
            return value
        if value not in _VALID_ALERT_DIRECTIONS:
            raise ValueError(f"invalid direction '{value}'")
        return value

    @field_validator("mode")
    @classmethod
    def _mode(cls, value):
        if value is None:
            return "recurring"
        if value not in _VALID_ALERT_MODES:
            raise ValueError(f"invalid mode '{value}'")
        return value

    @field_validator("threshold")
    @classmethod
    def _threshold(cls, value: float) -> float:
        import math

        if math.isnan(value) or math.isinf(value):
            raise ValueError("threshold must be finite")
        return float(value)

    @field_validator("period_seconds")
    @classmethod
    def _period(cls, value):
        if value is None:
            return value
        if value <= 0 or value > 7 * 24 * 3600:
            raise ValueError("period_seconds must be 0 < n <= 604800")
        return value


class AlertUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=64)
    threshold: Optional[float] = None
    direction: Optional[str] = None
    kind: Optional[str] = None
    mode: Optional[str] = None
    period_seconds: Optional[int] = None
    notify_on_create: Optional[bool] = None

    @field_validator("direction")
    @classmethod
    def _dir(cls, value):
        if value is None:
            return value
        if value not in _VALID_ALERT_DIRECTIONS:
            raise ValueError(f"invalid direction '{value}'")
        return value

    @field_validator("kind")
    @classmethod
    def _kind(cls, value):
        if value is None:
            return value
        if value not in _VALID_ALERT_KINDS:
            raise ValueError(f"invalid kind '{value}'")
        return value

    @field_validator("mode")
    @classmethod
    def _mode(cls, value):
        if value is None:
            return value
        if value not in _VALID_ALERT_MODES:
            raise ValueError(f"invalid mode '{value}'")
        return value

    @field_validator("threshold")
    @classmethod
    def _threshold(cls, value):
        if value is None:
            return value
        import math

        if math.isnan(value) or math.isinf(value):
            raise ValueError("threshold must be finite")
        return float(value)


class AlertEnabledRequest(BaseModel):
    enabled: bool


class PositionUpsertRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    quantity: float
    cost_basis: float
    currency: str = Field(default="USD", min_length=1, max_length=8)
    note: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("symbol")
    @classmethod
    def _sym(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("quantity", "cost_basis")
    @classmethod
    def _finite_pos(cls, value: float) -> float:
        import math

        if math.isnan(value) or math.isinf(value):
            raise ValueError("must be finite")
        if value < 0:
            raise ValueError("must be >= 0")
        return float(value)


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


def _extract_token(request: Request) -> Optional[str]:
    """Read the bearer token from the Authorization header only."""
    auth = request.headers.get("Authorization")
    if auth and auth.lower().startswith("bearer "):
        return auth.split(" ", 1)[1].strip() or None
    return None


def _require_auth(request: Request) -> None:
    settings = get_settings()
    expected = settings.monitor_api_token
    if not expected:
        return
    provided = _extract_token(request)
    if provided is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _client_is_local(request: Request) -> bool:
    """Treat loopback clients as trusted; everything else must auth."""
    host = (request.client.host if request.client else "") or ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app() -> FastAPI:
    configure_logging()
    settings = get_settings()
    app = FastAPI(
        title="Monitor System",
        version="0.2.0",
        description="Stock, ETF and cryptocurrency monitor.",
    )

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    _register_routes(app)
    return app


def _register_routes(app: FastAPI) -> None:
    """Register FastAPI routes. The provider registry is resolved per-request
    so test-time monkeypatching always wins."""

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        index_path = TEMPLATES_DIR / "index.html"
        if not index_path.exists():
            return HTMLResponse("<h1>Monitor System</h1><p>Template missing.</p>")
        return HTMLResponse(index_path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Worker / status (read-only)
    # ------------------------------------------------------------------
    @app.get("/api/status")
    def status(_: None = Depends(_require_auth)):
        heartbeats = [hb.__dict__ for hb in db.list_heartbeats()]
        for hb in heartbeats:
            for k in ("started_at", "last_tick_at", "last_full_poll_at", "last_error_at"):
                if hb.get(k):
                    hb[k] = hb[k].isoformat() if hasattr(hb[k], "isoformat") else hb[k]
        return {
            "schema_version": db.SCHEMA_VERSION,
            "heartbeats": heartbeats,
        }

    @app.post("/api/notify-test")
    def notify_test(_: None = Depends(_require_auth)):
        from monitor.notifications.dispatcher import NotificationDispatcher

        d = NotificationDispatcher()
        if not d.has_targets:
            raise HTTPException(
                status_code=409,
                detail="No MONITOR_APPRISE_URLS configured; cannot send a test notification.",
            )
        results = d.notify("Monitor System test", "If you can read this, your channel works.")
        return {"results": [r.__dict__ for r in results]}

    # ------------------------------------------------------------------
    # Watchlist
    # ------------------------------------------------------------------
    @app.get("/api/watchlist")
    def list_watchlist(_: None = Depends(_require_auth)):
        items = db.list_watchlist(active_only=False)
        return [_watchlist_to_dict(i) for i in items]

    @app.post("/api/watchlist")
    def add_to_watchlist(req: WatchlistAddRequest, _: None = Depends(_require_auth)):
        try:
            kind = (
                AssetKind(req.asset_kind)
                if req.asset_kind
                else AssetKind.from_symbol(req.symbol)
            )
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f"unknown asset_kind: {req.asset_kind}"
            )
        item = db.add_to_watchlist(
            req.symbol,
            kind,
            display_name=req.display_name,
            note=req.note,
            quote_currency=req.quote_currency,
            preferred_provider=req.preferred_provider,
        )
        return _watchlist_to_dict(item)

    @app.delete("/api/watchlist/{symbol}")
    def remove_watchlist(symbol: str, _: None = Depends(_require_auth)):
        ok = db.remove_from_watchlist(symbol)
        if not ok:
            raise HTTPException(status_code=404, detail="symbol not found")
        return {"removed": symbol.upper()}

    # ------------------------------------------------------------------
    # Quotes (served from the worker-owned SQLite cache)
    # ------------------------------------------------------------------
    @app.get("/api/quotes")
    def quotes_endpoint(_: None = Depends(_require_auth)):
        items = db.list_watchlist(active_only=True)
        # Build a symbol -> watchlist_item map for metadata.
        meta = {i.symbol.upper(): _watchlist_to_dict(i) for i in items}
        cache_rows = db.list_quote_cache(active_only=True)
        cache_by_symbol = {row.symbol.upper(): row for row in cache_rows}

        out = []
        stale_symbols = []
        unavailable_symbols = []
        for sym_upper in sorted(meta.keys()):
            watch = meta[sym_upper]
            row = cache_by_symbol.get(sym_upper)
            if row is None:
                unavailable_symbols.append(sym_upper)
                out.append({
                    "symbol": sym_upper,
                    "asset_kind": watch["asset_kind"],
                    "quote_currency": watch["quote_currency"],
                    "price": None,
                    "change_percent": None,
                    "timestamp": None,
                    "source": None,
                    "data_kind": "unavailable",
                    "is_fresh": False,
                    "error": "no quote yet - worker has not fetched this symbol",
                    "preferred_provider": watch.get("preferred_provider"),
                })
                continue
            if row.data_kind == "unavailable":
                unavailable_symbols.append(sym_upper)
            elif not row.is_fresh:
                stale_symbols.append(sym_upper)
            out.append({
                "symbol": row.symbol,
                "asset_kind": row.asset_kind,
                "quote_currency": watch["quote_currency"],
                "price": row.price,
                "change_percent": row.change_percent,
                "change": row.change,
                "day_high": row.day_high,
                "day_low": row.day_low,
                "volume": row.volume,
                "market_cap": row.market_cap,
                "currency": row.currency,
                "timestamp": row.quote_timestamp.isoformat() if row.quote_timestamp else None,
                "source": row.source,
                "data_kind": row.data_kind,
                "is_fresh": row.is_fresh,
                "fetched_at": row.fetched_at.isoformat() if row.fetched_at else None,
                "error": row.error,
                "preferred_provider": watch.get("preferred_provider"),
            })
        return {
            "quotes": out,
            "stale_symbols": stale_symbols,
            "unavailable_symbols": unavailable_symbols,
            "fetched_via": "worker-owned SQLite cache",
        }

    # ------------------------------------------------------------------
    # History (provider call - explicit user action, throttled)
    # ------------------------------------------------------------------
    @app.get("/api/history/{symbol}")
    def history_endpoint(
        symbol: str,
        range: str = "3mo",
        interval: str = "1d",
        _: None = Depends(_require_auth),
    ):
        kind = AssetKind.from_symbol(symbol)
        provider = _build_registry().for_kind(kind)
        try:
            df = provider.get_history(symbol, kind, range_=range, interval=interval)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        records = history_to_records(df)
        return {
            "symbol": symbol.upper(),
            "range": range,
            "interval": interval,
            "bars": records,
            "stats": summary_stats(df),
            "source": provider.name,
        }

    # ------------------------------------------------------------------
    # Alerts (full CRUD)
    # ------------------------------------------------------------------
    @app.get("/api/alerts")
    def list_alerts(_: None = Depends(_require_auth)):
        rules = db.list_alerts_all()
        return [_alert_to_dict(r) for r in rules]

    @app.post("/api/alerts")
    def create_alert(req: AlertCreateRequest, _: None = Depends(_require_auth)):
        try:
            rule = db.create_alert(
                req.symbol,
                name=req.name,
                kind=req.kind,
                threshold=req.threshold,
                direction=req.direction or ("above" if req.kind.endswith("above") else "below"),
                mode=req.mode or "recurring",
                period_seconds=req.period_seconds,
                notify_on_create=req.notify_on_create,
            )
        except db.AlertValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return _alert_to_dict(rule)

    @app.patch("/api/alerts/{alert_id}")
    def patch_alert(alert_id: int, req: AlertUpdateRequest, _: None = Depends(_require_auth)):
        try:
            rule = db.update_alert(
                alert_id,
                name=req.name,
                threshold=req.threshold,
                direction=req.direction,
                kind=req.kind,
                mode=req.mode,
                period_seconds=req.period_seconds,
                notify_on_create=req.notify_on_create,
            )
        except db.AlertValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return _alert_to_dict(rule)

    @app.post("/api/alerts/{alert_id}/enabled")
    def set_alert_enabled(alert_id: int, req: AlertEnabledRequest, _: None = Depends(_require_auth)):
        try:
            rule = db.set_alert_enabled(alert_id, req.enabled)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return _alert_to_dict(rule)

    @app.delete("/api/alerts/{alert_id}")
    def delete_alert(alert_id: int, _: None = Depends(_require_auth)):
        ok = db.delete_alert(alert_id)
        if not ok:
            raise HTTPException(status_code=404, detail="alert not found")
        return {"deleted": alert_id}

    @app.get("/api/alerts/events")
    def list_alert_events(limit: int = 50, _: None = Depends(_require_auth)):
        evts = db.recent_alert_events(limit=limit)
        return [_alert_event_to_dict(e) for e in evts]

    # ------------------------------------------------------------------
    # Notifications (outbox visibility)
    # ------------------------------------------------------------------
    @app.get("/api/notifications")
    def list_notifications(limit: int = 50, _: None = Depends(_require_auth)):
        rows = db.list_recent_notifications(limit=limit)
        return [_notification_to_dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Portfolio (currency-aware)
    # ------------------------------------------------------------------
    @app.get("/api/portfolio")
    def portfolio(_: None = Depends(_require_auth)):
        positions = db.list_positions(active_only=True)
        cache_rows = db.list_quote_cache(active_only=True)
        cache_by_symbol = {r.symbol.upper(): r for r in cache_rows}

        groups: dict = defaultdict(lambda: {"positions": [], "totals": _empty_totals()})
        for pos in positions:
            sym = pos.item.symbol.upper()
            cache = cache_by_symbol.get(sym)
            row = _portfolio_row(pos, cache)
            bucket = groups[row["currency"]]
            bucket["positions"].append(row)
            bucket["totals"]["total_cost"] += row["cost_basis"]
            bucket["totals"]["total_market_value"] += row["market_value"] or 0.0
            bucket["totals"]["unrealized_pnl"] += row["unrealized_pnl"] or 0.0
            bucket["totals"]["positions"] += 1
            bucket["totals"]["unavailable"] += 1 if row["price"] is None else 0

        for currency, bucket in groups.items():
            cost = bucket["totals"]["total_cost"]
            if cost > 0:
                bucket["totals"]["unrealized_pnl_pct"] = bucket["totals"]["unrealized_pnl"] / cost * 100.0
            else:
                bucket["totals"]["unrealized_pnl_pct"] = 0.0

        return {"by_currency": groups}

    @app.post("/api/portfolio")
    def upsert_position(req: PositionUpsertRequest, _: None = Depends(_require_auth)):
        try:
            pos = db.upsert_position(
                req.symbol,
                quantity=req.quantity,
                cost_basis=req.cost_basis,
                currency=req.currency,
                note=req.note,
            )
        except db.AlertValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {
            "id": pos.id,
            "symbol": pos.item.symbol,
            "quantity": pos.quantity,
            "cost_basis": pos.cost_basis,
            "currency": pos.currency,
        }

    # ------------------------------------------------------------------
    # Provider info
    # ------------------------------------------------------------------
    @app.get("/api/providers")
    def providers(_: None = Depends(_require_auth)):
        from monitor.providers.registry import list_provider_names
        from monitor.providers.crypto_map import known_tickers

        return {
            "available": list_provider_names(),
            "crypto_tickers": [{"symbol": s, "coingecko_id": v} for s, v in known_tickers()],
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _empty_totals() -> dict:
    return {
        "total_cost": 0.0,
        "total_market_value": 0.0,
        "unrealized_pnl": 0.0,
        "unrealized_pnl_pct": 0.0,
        "positions": 0,
        "unavailable": 0,
    }


def _portfolio_row(pos: PortfolioPosition, cache) -> dict:
    sym = pos.item.symbol.upper()
    avg_cost = float(pos.cost_basis) / float(pos.quantity) if pos.quantity else 0.0
    if cache is None or cache.data_kind == "unavailable" or cache.price is None:
        return {
            "symbol": sym,
            "asset_kind": pos.item.asset_kind,
            "quantity": float(pos.quantity),
            "cost_basis": float(pos.cost_basis),
            "avg_cost": avg_cost,
            "currency": pos.currency,
            "price": None,
            "market_value": None,
            "unrealized_pnl": None,
            "unrealized_pnl_pct": None,
            "source": cache.source if cache else None,
            "data_kind": "unavailable",
            "is_fresh": False,
            "quote_timestamp": None,
            "error": cache.error if cache else "no quote yet",
        }
    price = float(cache.price)
    market_value = float(pos.quantity) * price
    pnl = market_value - float(pos.cost_basis)
    pct = (pnl / float(pos.cost_basis) * 100.0) if pos.cost_basis else 0.0
    return {
        "symbol": sym,
        "asset_kind": pos.item.asset_kind,
        "quantity": float(pos.quantity),
        "cost_basis": float(pos.cost_basis),
        "avg_cost": avg_cost,
        "currency": pos.currency,
        "price": price,
        "market_value": market_value,
        "unrealized_pnl": pnl,
        "unrealized_pnl_pct": pct,
        "source": cache.source,
        "data_kind": cache.data_kind,
        "is_fresh": cache.is_fresh,
        "quote_timestamp": cache.quote_timestamp.isoformat() if cache.quote_timestamp else None,
        "error": cache.error,
    }


def _watchlist_to_dict(item: WatchlistItem) -> dict:
    return {
        "id": item.id,
        "symbol": item.symbol,
        "asset_kind": item.asset_kind,
        "display_name": item.display_name,
        "note": item.note,
        "quote_currency": item.quote_currency,
        "preferred_provider": item.preferred_provider,
        "active": item.active,
        "created_at": item.created_at.isoformat(),
        "updated_at": item.updated_at.isoformat(),
    }


def _alert_to_dict(rule: AlertRule) -> dict:
    return {
        "id": rule.id,
        "symbol": rule.item.symbol,
        "asset_kind": rule.item.asset_kind,
        "name": rule.name,
        "kind": rule.kind,
        "threshold": rule.threshold,
        "direction": rule.direction,
        "mode": rule.mode,
        "period_seconds": rule.period_seconds,
        "notify_on_create": rule.notify_on_create,
        "enabled": rule.enabled,
        "armed": rule.armed,
        "cross_state": rule.cross_state,
        "last_evaluated_value": rule.last_evaluated_value,
        "last_fired_at": rule.last_fired_at.isoformat() if rule.last_fired_at else None,
        "last_fired_value": rule.last_fired_value,
        "created_at": rule.created_at.isoformat(),
        "updated_at": rule.updated_at.isoformat(),
    }


def _alert_event_to_dict(e) -> dict:
    return {
        "id": e.id,
        "alert_id": e.alert_id,
        "symbol": e.symbol,
        "price": e.price,
        "currency": e.currency,
        "message": e.message,
        "source": e.source,
        "data_kind": e.data_kind,
        "quote_timestamp": e.quote_timestamp.isoformat() if e.quote_timestamp else None,
        "fired_at": e.fired_at.isoformat() if e.fired_at else None,
    }


def _notification_to_dict(r) -> dict:
    return {
        "id": r.id,
        "alert_event_id": r.alert_event_id,
        "symbol": r.symbol,
        "title": r.title,
        "status": r.status,
        "attempts": r.attempts,
        "next_attempt_at": r.next_attempt_at.isoformat() if r.next_attempt_at else None,
        "delivered_at": r.delivered_at.isoformat() if r.delivered_at else None,
        "last_error": r.last_error,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


app = create_app()
