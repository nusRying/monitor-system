"""FastAPI dashboard.

A minimal, single-page dashboard served at ``/`` plus a JSON API at
``/api/*``. No JS framework dependency; everything is plain ES module JS
so the bundle stays under a few KB and the project remains pip-installable.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from monitor.analysis.portfolio import portfolio_totals, value_positions
from monitor.analysis.technicals import summary_stats
from monitor.core.config import get_settings
from monitor.core.engine import MonitorEngine
from monitor.core.logging import configure_logging, get_logger
from monitor.core.types import AssetKind
from monitor.providers.base import ProviderError, Quote
from monitor.providers.registry import ProviderRegistry
from monitor.storage import database as db
from monitor.storage.models import AlertRule, PortfolioPosition, WatchlistItem

LOG = get_logger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

engine = MonitorEngine()


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class WatchlistAddRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    asset_kind: Optional[str] = None
    display_name: Optional[str] = None
    note: Optional[str] = None


class AlertCreateRequest(BaseModel):
    symbol: str
    name: str = Field(min_length=1, max_length=64)
    kind: str  # price_above | price_below | percent_change
    threshold: float
    direction: Optional[str] = None


class PositionUpsertRequest(BaseModel):
    symbol: str
    quantity: float
    cost_basis: float
    currency: str = "USD"
    note: Optional[str] = None


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def _require_token(request: Request) -> None:
    settings = get_settings()
    token = settings.monitor_api_token
    if not token:
        return
    provided = (
        request.headers.get("X-Monitor-Token")
        or request.query_params.get("token")
    )
    if provided != token:
        raise HTTPException(status_code=401, detail="invalid token")


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app() -> FastAPI:
    configure_logging()
    settings = get_settings()
    app = FastAPI(
        title="Monitor System",
        version="0.1.0",
        description="Stock, ETF and cryptocurrency monitor.",
    )

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    _register_routes(app)

    @app.on_event("startup")
    async def _startup() -> None:
        if not engine.status().running:
            engine.start()

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        engine.stop()

    return app


def _register_routes(app: FastAPI) -> None:
    registry = ProviderRegistry()

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        index_path = TEMPLATES_DIR / "index.html"
        if not index_path.exists():
            return HTMLResponse("<h1>Monitor System</h1><p>Template missing.</p>")
        return HTMLResponse(index_path.read_text(encoding="utf-8"))

    @app.get("/api/status")
    def status(_: None = Depends(_require_token)):
        return engine.status().to_dict()

    @app.post("/api/monitor/refresh")
    def manual_refresh(_: None = Depends(_require_token)):
        quotes = engine.refresh_now()
        return {"quotes": [q.__dict__ for q in quotes]}

    # Watchlist ----------------------------------------------------------
    @app.get("/api/watchlist")
    def list_watchlist_endpoint(_: None = Depends(_require_token)):
        items = db.list_watchlist(active_only=False)
        return [_watchlist_to_dict(i) for i in items]

    @app.post("/api/watchlist")
    def add_to_watchlist_endpoint(
        req: WatchlistAddRequest, _: None = Depends(_require_token)
    ):
        try:
            kind = (
                AssetKind(req.asset_kind)
                if req.asset_kind
                else AssetKind.from_symbol(req.symbol)
            )
        except ValueError:
            raise HTTPException(status_code=400, detail=f"unknown asset_kind: {req.asset_kind}")
        item = db.add_to_watchlist(
            req.symbol, kind, display_name=req.display_name, note=req.note
        )
        return _watchlist_to_dict(item)

    @app.delete("/api/watchlist/{symbol}")
    def remove_watchlist_endpoint(symbol: str, _: None = Depends(_require_token)):
        ok = db.remove_from_watchlist(symbol)
        if not ok:
            raise HTTPException(status_code=404, detail="symbol not found")
        return {"removed": symbol.upper()}

    # Quotes -------------------------------------------------------------
    @app.get("/api/quotes")
    def quotes_endpoint(_: None = Depends(_require_token)):
        items = db.list_watchlist(active_only=True)
        quotes: List[Quote] = []
        errors: list = []
        for item in items:
            try:
                kind = AssetKind(item.asset_kind)
                provider = registry.for_kind(kind)
                q = provider.get_quote(item.symbol, kind)
                quotes.append(q)
            except ProviderError as exc:
                errors.append({"symbol": item.symbol, "error": str(exc)})
        return {
            "quotes": [_quote_to_dict(q) for q in quotes],
            "errors": errors,
        }

    @app.get("/api/quote/{symbol}")
    def single_quote(symbol: str, _: None = Depends(_require_token)):
        kind = AssetKind.from_symbol(symbol)
        provider = registry.for_kind(kind)
        try:
            q = provider.get_quote(symbol, kind)
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        return _quote_to_dict(q)

    # History ------------------------------------------------------------
    @app.get("/api/history/{symbol}")
    def history_endpoint(
        symbol: str,
        range: str = "3mo",
        interval: str = "1d",
        _: None = Depends(_require_token),
    ):
        kind = AssetKind.from_symbol(symbol)
        provider = registry.for_kind(kind)
        try:
            df = provider.get_history(symbol, kind, range_=range, interval=interval)
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        records = []
        for ts, row in df.iterrows():
            records.append(
                {
                    "timestamp": ts.isoformat(),
                    "open": float(row.get("open", 0.0)),
                    "high": float(row.get("high", 0.0)),
                    "low": float(row.get("low", 0.0)),
                    "close": float(row.get("close", 0.0)),
                    "volume": float(row.get("volume", 0.0) or 0.0),
                }
            )
        return {"symbol": symbol.upper(), "range": range, "interval": interval, "bars": records, "stats": summary_stats(df)}

    # Alerts -------------------------------------------------------------
    @app.get("/api/alerts")
    def list_alerts_endpoint(_: None = Depends(_require_token)):
        rules = db.list_alerts(enabled_only=False)
        return [_alert_to_dict(r) for r in rules]

    @app.post("/api/alerts")
    def create_alert_endpoint(req: AlertCreateRequest, _: None = Depends(_require_token)):
        try:
            rule = db.create_alert(
                req.symbol,
                name=req.name,
                kind=req.kind,
                threshold=req.threshold,
                direction=req.direction or ("above" if req.kind.endswith("above") else "below"),
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return _alert_to_dict(rule)

    @app.get("/api/alerts/events")
    def list_alert_events_endpoint(limit: int = 50, _: None = Depends(_require_token)):
        evts = db.recent_alert_events(limit=limit)
        return [
            {
                "id": e.id,
                "alert_id": e.alert_id,
                "symbol": e.symbol,
                "price": e.price,
                "message": e.message,
                "notified": e.notified,
                "fired_at": e.fired_at.isoformat(),
            }
            for e in evts
        ]

    # Portfolio ----------------------------------------------------------
    @app.get("/api/portfolio")
    def portfolio_endpoint(_: None = Depends(_require_token)):
        positions = db.list_positions(active_only=True)
        items = db.list_watchlist(active_only=True)
        kind_by_sym = {i.symbol.upper(): AssetKind(i.asset_kind) for i in items}
        quotes: List[Quote] = []
        for sym, kind in kind_by_sym.items():
            try:
                provider = registry.for_kind(kind)
                quotes.append(provider.get_quote(sym, kind))
            except ProviderError as exc:
                LOG.warning("portfolio.quote_error symbol=%s err=%s", sym, exc)
        valuations = value_positions(quotes, positions)
        return {
            "positions": [v.to_dict() for v in valuations],
            "totals": portfolio_totals(valuations),
        }

    @app.post("/api/portfolio")
    def upsert_position_endpoint(req: PositionUpsertRequest, _: None = Depends(_require_token)):
        try:
            pos = db.upsert_position(
                req.symbol,
                quantity=req.quantity,
                cost_basis=req.cost_basis,
                currency=req.currency,
                note=req.note,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {
            "id": pos.id,
            "symbol": pos.item.symbol,
            "quantity": pos.quantity,
            "cost_basis": pos.cost_basis,
            "currency": pos.currency,
        }

    # Providers ----------------------------------------------------------
    @app.get("/api/providers")
    def providers_endpoint(_: None = Depends(_require_token)):
        from monitor.providers.registry import list_provider_names
        return {"available": list_provider_names()}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _quote_to_dict(q: Quote) -> dict:
    return {
        "symbol": q.symbol,
        "asset_kind": q.asset_kind.value,
        "price": q.price,
        "currency": q.currency,
        "change": q.change,
        "change_percent": q.change_percent,
        "day_high": q.day_high,
        "day_low": q.day_low,
        "volume": q.volume,
        "market_cap": q.market_cap,
        "timestamp": q.timestamp.isoformat() if q.timestamp else None,
        "source": q.source,
        "data_kind": q.data_kind,
        "metadata": q.metadata,
    }


def _watchlist_to_dict(item: WatchlistItem) -> dict:
    return {
        "id": item.id,
        "symbol": item.symbol,
        "asset_kind": item.asset_kind,
        "display_name": item.display_name,
        "note": item.note,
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
        "enabled": rule.enabled,
        "last_fired_at": rule.last_fired_at.isoformat() if rule.last_fired_at else None,
        "last_value": rule.last_value,
    }


app = create_app()
