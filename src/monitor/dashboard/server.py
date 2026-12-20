"""FastAPI dashboard.

The dashboard is intentionally read-mostly: it reads watchlist, alerts,
positions and ``quote_cache`` from SQLite and never calls market data
providers for the regular refresh path. The :mod:`monitor.worker`
process is the sole owner of market data fetching. The ``/api/history``
endpoint still hits the provider for explicit, user-initiated chart
loads.

Authentication (Phase 2B):
  - ``Authorization: Bearer <token>`` is the only accepted
    authentication surface.
  - If ``MONITOR_API_TOKEN`` is set, every non-loopback request must
    include the bearer token. Loopback requests are exempt so the user
    can open the dashboard at ``http://127.0.0.1:8765`` without typing
    a token during local development.
  - If ``MONITOR_API_TOKEN`` is **empty** and the bind address is not
    loopback, the request is rejected (Sup. item #6 - "refuse non-local
    deployment without authentication").

Freshness is recomputed on every read so a cached quote can be flagged
stale without rewriting the row.
"""

from __future__ import annotations

import ipaddress
import secrets
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from monitor.analysis.technicals import summary_stats
from monitor.core.config import get_settings
from monitor.core.logging import configure_logging, get_logger
from monitor.core.types import AssetKind
from monitor.notifications.dispatcher import (
    Destination,
    NotificationDispatcher,
)
from monitor.providers.base import history_to_records
from monitor.storage import database as db
from monitor.storage.models import AlertRule, PortfolioPosition, WatchlistItem

LOG = get_logger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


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
    notify_on_create: bool = True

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
    auth = request.headers.get("Authorization")
    if auth and auth.lower().startswith("bearer "):
        return auth.split(" ", 1)[1].strip() or None
    return None


def _client_is_local(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback


def _require_auth(request: Request) -> None:
    """Authentication rules:

    - ``MONITOR_DASHBOARD_AUTH_REQUIRE_FOR_LOCAL=1`` forces auth on
      loopback too (the recommended setting before any remote
      deployment).
    - Otherwise:
        * ``MONITOR_API_TOKEN`` set + non-loopback -> must present a
          valid ``Authorization: Bearer <token>`` header (401 otherwise).
        * ``MONITOR_API_TOKEN`` set + loopback -> allowed (dev
          convenience).
        * No token + loopback -> allowed.
        * No token + non-loopback -> refused (403).
    """
    import os

    settings = get_settings()
    expected = settings.monitor_api_token or None
    is_local = _client_is_local(request)

    strict = os.environ.get("MONITOR_DASHBOARD_AUTH_REQUIRE_FOR_LOCAL", "").strip() in {
        "1",
        "true",
        "yes",
    }

    # Strict mode: enforce auth on loopback too once a token is set.
    if expected and strict and is_local:
        provided = _extract_token(request)
        if provided is None or not secrets.compare_digest(provided, expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    "loopback authentication required: set "
                    "Authorization: Bearer <token> or unset "
                    "MONITOR_DASHBOARD_AUTH_REQUIRE_FOR_LOCAL"
                ),
                headers={"WWW-Authenticate": "Bearer"},
            )
        return

    if is_local and not expected:
        return

    if not expected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "refusing non-localhost access: set MONITOR_API_TOKEN to a "
                "secure bearer token before binding outside 127.0.0.1"
            ),
        )

    if is_local:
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


def _safe_error_detail(message: str) -> str:
    """Sanitize exception text before it leaves the API."""
    from monitor.storage.database import _safe_error_message

    return _safe_error_message(message)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app() -> FastAPI:
    configure_logging()
    settings = get_settings()
    app = FastAPI(
        title="Monitor System",
        version="0.3.0",
        description="Stock, ETF and cryptocurrency monitor.",
    )

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    _register_routes(app)
    return app


def _register_routes(app: FastAPI) -> None:
    """Register FastAPI routes."""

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
            "outbox_stats": db.outbox_stats(),
        }

    @app.post("/api/notify-test")
    def notify_test(_: None = Depends(_require_auth)):
        d = NotificationDispatcher()
        if not d.has_targets:
            raise HTTPException(
                status_code=409,
                detail="No MONITOR_APPRISE_URLS configured; cannot send a test notification.",
            )
        results = d.notify("Monitor System test", "If you can read this, your channel works.")
        return {
            "results": [
                {"target": r.target, "success": r.success, "error": _safe_error_detail(r.error or "")}
                for r in results
            ]
        }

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
        # Reject incompatible provider/kind at the boundary.
        if req.preferred_provider:
            from monitor.providers.registry import validate_provider_selection

            try:
                validate_provider_selection(kind.value, req.preferred_provider)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=_safe_error_detail(str(exc)))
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
        meta = {i.symbol.upper(): _watchlist_to_dict(i) for i in items}
        cache_rows = db.list_quote_cache(active_only=True)
        cache_by_symbol = {row.symbol.upper(): row for row in cache_rows}

        now = datetime.now(timezone.utc)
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
            # Recompute freshness on read so the dashboard never reports a
            # stale row as fresh.
            is_fresh = db.freshness_status(row, now=now)
            if row.data_kind == "unavailable" or row.price is None:
                unavailable_symbols.append(sym_upper)
            elif not is_fresh:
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
                "is_fresh": is_fresh,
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
        from monitor.providers.registry import ProviderRegistry

        kind = AssetKind.from_symbol(symbol)
        try:
            provider = ProviderRegistry().for_kind(kind)
        except ProviderError as exc:
            raise HTTPException(status_code=400, detail=_safe_error_detail(str(exc)))
        try:
            df = provider.get_history(symbol, kind, range_=range, interval=interval)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_safe_error_detail(str(exc)))
        records = history_to_records(df)
        return {
            "symbol": symbol.upper(),
            "range": range,
            "interval": interval,
            "bars": records,
            "stats": summary_stats(df),
            "source": provider.name,
            "data_kind": "historical",
            "actual_interval": interval,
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
            raise HTTPException(status_code=400, detail=_safe_error_detail(str(exc)))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=_safe_error_detail(str(exc)))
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
            raise HTTPException(status_code=400, detail=_safe_error_detail(str(exc)))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=_safe_error_detail(str(exc)))
        return _alert_to_dict(rule)

    @app.post("/api/alerts/{alert_id}/enabled")
    def set_alert_enabled(alert_id: int, req: AlertEnabledRequest, _: None = Depends(_require_auth)):
        try:
            rule = db.set_alert_enabled(alert_id, req.enabled)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=_safe_error_detail(str(exc)))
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
    # Portfolio (currency-aware, FX-or-unavailable)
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
            bucket["totals"]["positions"] += 1
            if row["valuation_unavailable"]:
                bucket["totals"]["unavailable"] += 1
                continue
            bucket["totals"]["total_cost"] += row["cost_basis"]
            if row["market_value"] is not None:
                bucket["totals"]["total_market_value"] += row["market_value"]
                bucket["totals"]["unrealized_pnl"] += row["unrealized_pnl"] or 0.0

        for currency, bucket in groups.items():
            cost = bucket["totals"]["total_cost"]
            mv = bucket["totals"]["total_market_value"]
            bucket["totals"]["unrealized_pnl_pct"] = (
                (bucket["totals"]["unrealized_pnl"] / cost * 100.0) if cost > 0 else 0.0
            )
            bucket["totals"]["is_complete"] = bucket["totals"]["unavailable"] == 0
            bucket["totals"]["valuation_note"] = (
                "complete" if bucket["totals"]["is_complete"]
                else f"{bucket['totals']['unavailable']} position(s) excluded (missing quote or cross-currency)"
            )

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
            raise HTTPException(status_code=400, detail=_safe_error_detail(str(exc)))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=_safe_error_detail(str(exc)))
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

    # ------------------------------------------------------------------
    # Phase 3 - research endpoints
    # ------------------------------------------------------------------
    @app.get("/api/research/opportunities")
    def opportunities(
        asset_kind: str = "stock",
        min_score: float = 0.0,
        min_completeness: float = 0.0,
        include_inactive: bool = False,
        limit: int = 25,
        _: None = Depends(_require_auth),
    ):
        """Actionable research candidates sorted by model_score.

        By default only ``is_actionable=True and not is_stale`` snapshots
        are returned. Pass ``include_inactive=true`` to inspect rows
        that failed the mandatory-evidence gate or have stale data.
        """
        from monitor.research.models.scoring import _model_id_for
        from monitor.storage import database as db
        if asset_kind not in {"stock", "etf", "crypto"}:
            raise HTTPException(
                status_code=400,
                detail=f"unknown asset_kind '{asset_kind}'",
            )
        model_id = _model_id_for(asset_kind)
        snaps = db.top_research_snapshots(
            model_id=model_id,
            asset_kind=asset_kind,
            actionable_only=not include_inactive,
            exclude_stale=not include_inactive,
            limit=limit,
        )
        out = []
        for s in snaps:
            if s.overall_score < min_score:
                continue
            if s.data_completeness < min_completeness:
                continue
            out.append({
                "id": s.id,
                "symbol": s.symbol,
                "asset_kind": s.asset_kind,
                "model_id": s.model_id,
                "model_version": s.scoring_model_version,
                "overall_score": round(s.overall_score, 4),
                "valuation_score": round(s.valuation_score, 4),
                "quality_score": round(s.quality_score, 4),
                "growth_score": round(s.growth_score, 4),
                "momentum_score": round(s.momentum_score, 4),
                "risk_score": round(s.risk_score, 4),
                "data_completeness": round(s.data_completeness, 4),
                "required_evidence_met": bool(s.required_evidence_met),
                "is_stale": bool(s.is_stale),
                "is_actionable": bool(s.is_actionable),
                "metrics_as_of": s.metrics_as_of.isoformat() if s.metrics_as_of else None,
                "data_freshness_days": s.data_freshness_days,
                "captured_at": s.captured_at.isoformat() if s.captured_at else None,
            })
        return out

    @app.get("/api/research/snapshot/{symbol}")
    def snapshot(symbol: str, _: None = Depends(_require_auth)):
        """Return the latest research snapshot per asset kind for ``symbol``.

        Actionable snapshots are preferred; if none exist we fall
        back to the latest in-actionable snapshot so the endpoint
        always reports something rather than a misleading 200 with
        an empty list.
        """
        from monitor.research.models.scoring import (
            EQUITY_MODEL_VERSION,
            ETF_MODEL_VERSION,
            CRYPTO_MODEL_VERSION,
        )
        out = []
        sym = symbol.upper()
        for kind, model_id in (
            ("stock", EQUITY_MODEL_VERSION),
            ("etf", ETF_MODEL_VERSION),
            ("crypto", CRYPTO_MODEL_VERSION),
        ):
            snap = db.latest_research_snapshot(sym, model_id=model_id)
            if snap is not None:
                out.append(snap.to_dict())
        return {"snapshots": out}

    @app.get("/api/research/fundamentals/{symbol}")
    def fundamentals(symbol: str, _: None = Depends(_require_auth)):
        """Return the most-recent ResearchSnapshot for ``symbol``.

        The scanner stores per-symbol snapshots that already contain
        raw inputs, valuation/quality/growth/momentum/risk sub-scores,
        model version and provenance. The dashboard consumes those
        first; if none exist the dashboard triggers a synchronous
        single-symbol scan so the response is always truthful.
        """
        from monitor.research.models.scoring import (
            CRYPTO_MODEL_VERSION,
            EQUITY_MODEL_VERSION,
        )

        sym = symbol.upper().replace("COIN:", "")
        asset_kind = "crypto" if sym.startswith("COIN:") or symbol.upper().startswith("COIN:") else "stock"
        snap = db.latest_research_snapshot(
            sym, model_id=EQUITY_MODEL_VERSION if asset_kind != "crypto" else CRYPTO_MODEL_VERSION
        )
        if snap is not None:
            return snap.to_dict()
        # Cold path: synchronously scan one symbol.
        from monitor.research.models.scanner import scan_one

        try:
            score, _err, _obs, _indicators = scan_one(symbol.upper(), asset_kind)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("dashboard.fundamentals.scan_failed symbol=%s err=%s", symbol, exc)
            score = None
        if score is None:
            raise HTTPException(
                status_code=404,
                detail=f"No fundamentals available for {symbol} (network or rate-limit)",
            )
        return score.to_dict()

    @app.get("/api/research/news")
    def news(symbols: str = "", limit: int = 25, _: None = Depends(_require_auth)):
        from monitor.research import recent_news

        wanted = [s.strip().upper() for s in symbols.split(",") if s.strip()]
        return {
            "items": [n.to_dict() for n in recent_news(symbols=wanted or None, limit=limit)]
        }

    @app.post("/api/research/scan")
    def trigger_scan(
        body: Optional[dict] = None,
        _: None = Depends(_require_auth),
    ):
        """Run a synchronous full scan via the production research
        service. Accepts an optional JSON body ``{"kinds": ["stock",
        "etf", "crypto"], "min_history_bars": 250}`` for partial scans.
        """
        from monitor.research.models.scanner import (
            DEFAULT_CRYPTO_UNIVERSE,
            DEFAULT_EQUITY_UNIVERSE,
            DEFAULT_ETF_UNIVERSE,
            scan_universe,
        )
        body = body or {}
        kinds = body.get("kinds", ["stock", "etf", "crypto"])
        min_history_bars = int(body.get("min_history_bars", 250))
        results: dict = {}
        for kind in kinds:
            if kind == "stock":
                universe = DEFAULT_EQUITY_UNIVERSE
            elif kind == "etf":
                universe = DEFAULT_ETF_UNIVERSE
            elif kind == "crypto":
                universe = DEFAULT_CRYPTO_UNIVERSE
            else:
                continue
            results[kind] = scan_universe(
                universe, asset_kind=kind, min_history_bars=min_history_bars
            ).to_dict()
        return results

    @app.get("/api/research/reports")
    def reports(limit: int = 10, _: None = Depends(_require_auth)):
        from monitor.research import latest_reports

        return {
            "reports": [
                {
                    "id": r.id,
                    "period": r.period,
                    "period_start": r.period_start.isoformat(),
                    "period_end": r.period_end.isoformat(),
                    "scoring_model_version": r.scoring_model_version,
                    "body_markdown": r.body_markdown,
                    "payload": __import__("json").loads(r.payload_json)
                    if r.payload_json
                    else {},
                    "delivered": r.delivered,
                    "created_at": r.created_at.isoformat(),
                }
                for r in latest_reports(limit=limit)
            ]
        }

    @app.get("/api/research/insufficient")
    def insufficient(
        asset_kind: str = "stock",
        limit: int = 50,
        _: None = Depends(_require_auth),
    ):
        """Return the most-recent insufficient-data ScanErrors for an asset kind.

        The dashboard uses this to populate the "Insufficient data"
        section on the Opportunities tab. Each row carries the symbol,
        the reason (typically ``insufficient price history``) and the
        asset kind so the table can show all classes in one place.
        """
        if asset_kind not in {"stock", "etf", "crypto"}:
            raise HTTPException(
                status_code=400,
                detail=f"unknown asset_kind '{asset_kind}'",
            )
        rows = db.recent_scan_errors(asset_kind=asset_kind, limit=limit)
        return [
            {
                "symbol": r.symbol,
                "asset_kind": r.asset_kind,
                "reason": r.reason,
                "captured_at": r.captured_at.isoformat() if r.captured_at else None,
            }
            for r in rows
        ]

    @app.get("/api/research/universe")
    def universe(_: None = Depends(_require_auth)):
        """Return the current research universe + scheduler settings."""
        from monitor.research import config as research_config

        universes = research_config.effective_universes()
        return {
            "universes": universes,
            "schedule": research_config.schedule_for(),
            "scanner": research_config.scanner_settings(),
            "config_path": str(research_config.CONFIG_PATH),
        }

    @app.post("/api/research/scheduler/once")
    def scheduler_once(
        body: Optional[dict] = None,
        _: None = Depends(_require_auth),
    ):
        """Trigger a synchronous daily + weekly report cycle."""
        from monitor.research.scheduler import ResearchScheduler

        body = body or {}
        run_daily = bool(body.get("daily", True))
        run_weekly = bool(body.get("weekly", True))
        scheduler = ResearchScheduler()
        results = scheduler.run_once_now(daily=run_daily, weekly=run_weekly)
        return {"ok": True, "results": results}

    @app.get("/api/research/scheduler/status")
    def scheduler_status(_: None = Depends(_require_auth)):
        """Live scheduler state for the dashboard."""
        from monitor.research.scheduler import ResearchScheduler

        scheduler = ResearchScheduler()
        return scheduler.status()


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
        "is_complete": True,
        "valuation_note": "complete",
    }


def _portfolio_row(pos: PortfolioPosition, cache) -> dict:
    sym = pos.item.symbol.upper()
    avg_cost = float(pos.cost_basis) / float(pos.quantity) if pos.quantity else 0.0
    watch_currency = pos.item.quote_currency or "USD"
    pos_currency = pos.currency or watch_currency
    if cache is None or cache.data_kind == "unavailable" or cache.price is None:
        return {
            "symbol": sym,
            "asset_kind": pos.item.asset_kind,
            "quantity": float(pos.quantity),
            "cost_basis": float(pos.cost_basis),
            "avg_cost": avg_cost,
            "currency": pos_currency,
            "price": None,
            "market_value": None,
            "unrealized_pnl": None,
            "unrealized_pnl_pct": None,
            "source": cache.source if cache else None,
            "data_kind": "unavailable",
            "is_fresh": False,
            "quote_timestamp": None,
            "error": cache.error if cache else "no quote yet",
            "valuation_unavailable": True,
            "valuation_reason": "missing_quote",
        }
    # Currency mismatch without FX: mark unavailable (FX-or-unavailable).
    if pos_currency != (cache.currency or watch_currency):
        return {
            "symbol": sym,
            "asset_kind": pos.item.asset_kind,
            "quantity": float(pos.quantity),
            "cost_basis": float(pos.cost_basis),
            "avg_cost": avg_cost,
            "currency": pos_currency,
            "price": cache.price,
            "market_value": None,
            "unrealized_pnl": None,
            "unrealized_pnl_pct": None,
            "source": cache.source,
            "data_kind": cache.data_kind,
            "is_fresh": db.freshness_status(cache),
            "quote_timestamp": cache.quote_timestamp.isoformat() if cache.quote_timestamp else None,
            "error": None,
            "valuation_unavailable": True,
            "valuation_reason": f"cross_currency:{cache.currency}->{pos_currency}",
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
        "currency": pos_currency,
        "price": price,
        "market_value": market_value,
        "unrealized_pnl": pnl,
        "unrealized_pnl_pct": pct,
        "source": cache.source,
        "data_kind": cache.data_kind,
        "is_fresh": db.freshness_status(cache),
        "quote_timestamp": cache.quote_timestamp.isoformat() if cache.quote_timestamp else None,
        "error": cache.error,
        "valuation_unavailable": False,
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
        "last_reset_at": rule.last_reset_at.isoformat() if rule.last_reset_at else None,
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
        "destination_id": r.destination_id,
        "status": r.status,
        "attempts": r.attempts,
        "next_attempt_at": r.next_attempt_at.isoformat() if r.next_attempt_at else None,
        "delivered_at": r.delivered_at.isoformat() if r.delivered_at else None,
        "last_error": _safe_error_detail(r.last_error or ""),
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


# ---------------------------------------------------------------------------
# Phase 3: research / opportunity endpoints
# ---------------------------------------------------------------------------


class _ResearchProviderBundle:
    """Lazily build the provider bundle so tests can monkey-patch the
    Yahoo / SEC fetchers without touching the import graph at module
    load time."""

    def __init__(self):
        self._yahoo = fetch_ratio_snapshot
        self._sec_fetch = fetch_concept

    def yahoo(self):
        return self._yahoo

    def sec(self):
        return self._sec_fetch


def _build_indicators(symbol: str, *, db_session=None) -> Optional[dict]:
    """Look up the latest computed indicators snapshot for ``symbol``.

    Returns ``None`` when no snapshot exists. The scanner computes
    indicators during scan_one(); the dashboard does not recompute them.
    """
    from monitor.research.models.scoring import (
        CRYPTO_MODEL_VERSION,
        EQUITY_MODEL_VERSION,
        ETF_MODEL_VERSION,
    )

    sym = symbol.upper().replace("COIN:", "")
    candidates = []
    for model_id in (EQUITY_MODEL_VERSION, ETF_MODEL_VERSION, CRYPTO_MODEL_VERSION):
        snap = db.latest_research_snapshot(sym, model_id=model_id)
        if snap is not None:
            candidates.append(snap)
    if not candidates:
        return None
    snap = max(candidates, key=lambda s: s.captured_at)
    return {
        "captured_at": snap.captured_at.isoformat() if snap.captured_at else None,
        "indicator_metrics": snap.indicator_metrics,
        "metrics_as_of": snap.metrics_as_of.isoformat() if snap.metrics_as_of else None,
        "data_freshness_days": snap.data_freshness_days,
    }


def _model_id_for(asset_kind: str) -> str:
    from monitor.research.models.scoring import (
        CRYPTO_MODEL_VERSION,
        EQUITY_MODEL_VERSION,
        ETF_MODEL_VERSION,
    )

    return {
        "stock": EQUITY_MODEL_VERSION,
        "etf": ETF_MODEL_VERSION,
        "crypto": CRYPTO_MODEL_VERSION,
    }.get(asset_kind, EQUITY_MODEL_VERSION)


app = create_app()
