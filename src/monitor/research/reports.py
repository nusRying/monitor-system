"""Daily / weekly research reports.

Each report is a Markdown body plus a structured JSON payload
suitable for Telegram formatting. Reports are versioned and stored
in ``research_reports``. Delivery is opt-in and goes through the
existing outbox dispatcher.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from monitor.core.logging import get_logger
from monitor.research.models.scoring import (
    CRYPTO_MODEL_VERSION,
    EQUITY_MODEL_VERSION,
    ETF_MODEL_VERSION,
)
from monitor.storage import database as db

LOG = get_logger(__name__)


@dataclass
class ReportPayload:
    """Structured content for a research report."""

    period_label: str
    candidates: List[Dict] = field(default_factory=list)
    score_deltas: List[Dict] = field(default_factory=list)
    notable_news: List[Dict] = field(default_factory=list)
    upcoming_events: List[Dict] = field(default_factory=list)
    risk_warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "period_label": self.period_label,
            "candidates": self.candidates,
            "score_deltas": self.score_deltas,
            "notable_news": self.notable_news,
            "upcoming_events": self.upcoming_events,
            "risk_warnings": self.risk_warnings,
        }


def build_daily_payload(
    *,
    top_equities: Iterable[Dict],
    top_etfs: Iterable[Dict],
    top_cryptos: Iterable[Dict],
    news: Iterable[Dict],
    risk_warnings: Optional[List[str]] = None,
) -> ReportPayload:
    now = datetime.now(timezone.utc)
    return ReportPayload(
        period_label=f"daily-{now.strftime('%Y-%m-%d')}",
        candidates=[
            *({"class": "equity", **d} for d in top_equities),
            *({"class": "etf", **d} for d in top_etfs),
            *({"class": "crypto", **d} for d in top_cryptos),
        ],
        score_deltas=[],
        notable_news=list(news),
        upcoming_events=[],
        risk_warnings=risk_warnings or [],
    )


def build_weekly_payload(
    *,
    top_equities: Iterable[Dict],
    top_etfs: Iterable[Dict],
    top_cryptos: Iterable[Dict],
    score_changes: Iterable[Dict],
    news: Iterable[Dict],
    risk_warnings: Optional[List[str]] = None,
) -> ReportPayload:
    """Build a weekly summary. ``score_changes`` lists rows like
    ``{symbol, class, previous_score, current_score, delta}`` so the
    dashboard can render top movers.

    The ``period_label`` uses the ISO 8601 week (``%G`` / ``%V``) so it
    matches :func:`monitor.research.scheduler._period_label` byte for
    byte - the scheduler uses that label for the dedup check.
    """
    now = datetime.now(timezone.utc)
    iso = now.isocalendar()
    period_label = f"weekly-{iso.year}-{iso.week:02d}"
    return ReportPayload(
        period_label=period_label,
        candidates=[
            *({"class": "equity", **d} for d in top_equities),
            *({"class": "etf", **d} for d in top_etfs),
            *({"class": "crypto", **d} for d in top_cryptos),
        ],
        score_deltas=list(score_changes),
        notable_news=list(news),
        upcoming_events=[],
        risk_warnings=risk_warnings or [],
    )


def render_markdown(payload: ReportPayload, *, max_candidates: int = 10) -> str:
    """Render a Telegram-friendly Markdown body."""
    lines: List[str] = []
    period = payload.period_label
    lines.append(f"*Monitor System research - {period}*")
    lines.append("")
    if payload.candidates:
        lines.append("*Top candidates*")
        for c in payload.candidates[:max_candidates]:
            sym = c.get("symbol", "?")
            score = c.get("overall_score")
            score_str = f"{score:.1f}" if isinstance(score, (int, float)) else "n/a"
            asset_class = c.get("class", "?")
            lines.append(f"  - `{asset_class}` *{sym}* - score {score_str}")
        lines.append("")
    if payload.score_deltas:
        lines.append("*Score changes*")
        for d in payload.score_deltas[:max_candidates]:
            lines.append(
                f"  - {d.get('symbol', '?')}: {d.get('previous_score', '?')} -> "
                f"{d.get('current_score', '?')} ({d.get('delta', '?')})"
            )
        lines.append("")
    if payload.notable_news:
        lines.append("*Recent news*")
        for n in payload.notable_news[:max_candidates]:
            title = n.get("title", "?")
            url = n.get("url", "")
            sym = n.get("symbols") or ""
            sym_part = f" ({sym})" if sym else ""
            if url:
                lines.append(f"  - [{title}]({url}){sym_part}")
            else:
                lines.append(f"  - {title}{sym_part}")
        lines.append("")
    if payload.risk_warnings:
        lines.append("*Risk warnings*")
        for w in payload.risk_warnings:
            lines.append(f"  - {w}")
        lines.append("")
    lines.append(
        "_These scores are a starting configuration, not a proven "
        "investment strategy. Verify every signal with your own research._"
    )
    return "\n".join(lines)


def save_report(payload: ReportPayload, *, body_markdown: str) -> "ResearchReport":
    """Persist a report to ``research_reports``. Returns the saved row."""
    now = datetime.now(timezone.utc)
    period_label = payload.period_label
    if period_label.startswith("daily-"):
        period = "daily"
    elif period_label.startswith("weekly-"):
        period = "weekly"
    else:
        period = "ad-hoc"
    # Period window.
    if period == "daily":
        period_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        period_end = now
    elif period == "weekly":
        period_start = now - timedelta(days=7)
        period_end = now
    else:
        period_start = now - timedelta(days=1)
        period_end = now

    return db.record_research_report(
        period=period,
        period_start=period_start,
        period_end=period_end,
        scoring_model_version=EQUITY_MODEL_VERSION,
        body_markdown=body_markdown,
        payload=payload.to_dict(),
    )


__all__ = [
    "ReportPayload",
    "build_daily_payload",
    "build_weekly_payload",
    "render_markdown",
    "save_report",
]
