"""Persistent research scheduler (Phase 3B).

This module owns the long-lived background loop that:

1. Re-scans each configured universe on a daily / weekly cadence.
2. Persists the resulting :class:`ResearchSnapshot` rows.
3. Builds and persists a daily and weekly Markdown report.
4. Pushes the most recent report through the existing
   :class:`monitor.notifications.dispatcher.NotificationDispatcher` so
   the Telegram channel (and any other configured destination) sees a
   readable brief every morning.

The scheduler is intentionally simple:

- A single background thread runs ``_run_forever``.
- ``stop()`` flips an event flag; ``join()`` waits for the thread to
  exit before returning.
- Cron-style timing is computed from
  :mod:`monitor.research.config` ``schedule`` section.  Daily and
  weekly triggers share the same minute so they don't fight for the
  SQLite lock.
- The scheduler also exposes a synchronous :func:`run_once_now` entry
  point so the operator can trigger an ad-hoc scan from the CLI
  (``monitor-cli research-scheduler --once``).
- Idempotency: the daily / weekly triggers refuse to re-run for the
  same period; we dedupe by the report's ``period_label`` so a
  restart-after-crash never duplicates a delivery.

The scheduler *never* imports from ``monitor.dashboard`` /
``monitor.cli``; it only depends on :mod:`monitor.research`,
:mod:`monitor.storage`, and :mod:`monitor.notifications`.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from monitor.core.logging import configure_logging, get_logger
from monitor.notifications.dispatcher import (
    Destination,
    NotificationDispatcher,
)
from monitor.research import config as research_config
from monitor.research.models.scanner import ScanReport, scan_universe
from monitor.research.reports import (
    build_daily_payload,
    build_weekly_payload,
    render_markdown,
    save_report,
)
from monitor.research.models.scoring import (
    CRYPTO_MODEL_VERSION,
    EQUITY_MODEL_VERSION,
    ETF_MODEL_VERSION,
)
from monitor.storage import database as db

LOG = get_logger(__name__)


# ---------------------------------------------------------------------------
# Scheduling primitives
# ---------------------------------------------------------------------------


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _next_daily_run(now: datetime, daily_hour_utc: int) -> datetime:
    target = now.replace(hour=daily_hour_utc, minute=0, second=0, microsecond=0)
    if target <= now:
        target = target + timedelta(days=1)
    return target


def _next_weekly_run(
    now: datetime,
    weekly_day: int,
    weekly_hour_utc: int,
) -> datetime:
    days_ahead = (weekly_day - now.weekday()) % 7
    target = (now + timedelta(days=days_ahead)).replace(
        hour=weekly_hour_utc, minute=0, second=0, microsecond=0
    )
    if target <= now:
        target = target + timedelta(days=7)
    return target


def _seconds_until(target: datetime) -> float:
    delta = target - _now_utc()
    return max(0.0, delta.total_seconds())


# ---------------------------------------------------------------------------
# Report payload assembly
# ---------------------------------------------------------------------------


def _format_top_candidates(
    snaps: List,
    *,
    max_items: int = 5,
) -> List[Dict]:
    """Return a JSON-friendly summary for the top-N candidates."""
    out: List[Dict] = []
    for s in snaps[:max_items]:
        out.append(
            {
                "symbol": s.symbol,
                "score": round(s.model_score, 2),
                "completeness": round(s.data_completeness, 4),
                "is_actionable": bool(s.is_actionable),
            }
        )
    return out


def _assemble_daily_payload(
    *, top_equities, top_etfs, top_cryptos, news, insufficient
) -> Dict:
    payload = build_daily_payload(
        top_equities=_format_top_candidates(top_equities),
        top_etfs=_format_top_candidates(top_etfs),
        top_cryptos=_format_top_candidates(top_cryptos),
        news=list(news),
        risk_warnings=[
            "Personal-use scoring model; weights are a starting configuration, "
            "not a proven investment strategy.",
            f"{len(insufficient)} symbols were excluded for insufficient data.",
        ],
    )
    return payload.to_dict()


def _assemble_weekly_payload(
    *,
    top_equities,
    top_etfs,
    top_cryptos,
    score_changes,
    news,
    insufficient,
) -> Dict:
    payload = build_weekly_payload(
        top_equities=_format_top_candidates(top_equities),
        top_etfs=_format_top_candidates(top_etfs),
        top_cryptos=_format_top_candidates(top_cryptos),
        score_changes=list(score_changes),
        news=list(news),
        risk_warnings=[
            "Personal-use scoring model; weights are a starting configuration, "
            "not a proven investment strategy.",
            f"{len(insufficient)} symbols were excluded for insufficient data.",
        ],
    )
    return payload.to_dict()


def _insufficient_symbols(
    scan_reports: Dict[str, ScanReport],
) -> List[str]:
    """Aggregate the symbols the scanner skipped because of insufficient data."""
    out: List[str] = []
    for kind, report in scan_reports.items():
        for err in report.skipped_detail:
            if err.reason.startswith("insufficient price history"):
                out.append(f"{err.symbol} ({kind})")
    return out


# ---------------------------------------------------------------------------
# Daily / weekly trigger
# ---------------------------------------------------------------------------


def _period_label(kind: str, when: Optional[datetime] = None) -> str:
    when = when or _now_utc()
    if kind == "daily":
        return f"daily-{when.strftime('%Y-%m-%d')}"
    iso = when.isocalendar()
    return f"weekly-{iso.year}-{iso.week:02d}"


def _latest_report_period(kind: str) -> Optional[str]:
    """Return the period_label of the most-recent ``kind`` report, if any."""
    for r in db.latest_reports(limit=20):
        if r.period == kind:
            # The period_label is encoded in the payload JSON; we
            # re-derive it here so we don't rely on body_markdown.
            try:
                import json as _json

                payload = _json.loads(r.payload_json) if r.payload_json else {}
                return payload.get("period_label")
            except (ValueError, AttributeError):
                return None
    return None


def _already_delivered_for(kind: str, period_label: str) -> bool:
    """Check if a report has already been saved for the given period.

    Deduplication is based on the persisted ``payload.period_label``;
    this works whether or not the dispatcher actually delivered the
    report (e.g. when ``MONITOR_APPRISE_URLS`` is empty).  Without this
    check a restart-after-crash would produce duplicate ``research_reports``
    rows for the same calendar day / ISO week.
    """
    import json as _json

    for r in db.latest_reports(limit=100):
        if r.period != kind:
            continue
        try:
            payload = _json.loads(r.payload_json) if r.payload_json else {}
        except (ValueError, AttributeError):
            continue
        if payload.get("period_label") == period_label:
            return True
    return False


def _scan_all_kinds() -> Dict[str, ScanReport]:
    """Run a synchronous full scan using the configured universes."""
    universes = research_config.effective_universes()
    scanner = research_config.scanner_settings()
    min_bars = scanner.get("min_history_bars", 250)
    reports: Dict[str, ScanReport] = {}
    for kind, universe in universes.items():
        if not universe:
            continue
        report = scan_universe(
            universe,
            asset_kind=kind,
            min_history_bars=min_bars,
        )
        reports[kind] = report
        LOG.info(
            "research.scheduler.scan kind=%s scanned=%s persisted=%s skipped=%s",
            kind,
            report.scanned,
            report.persisted,
            report.skipped,
        )
    return reports


def _top_snapshots(model_id: str, asset_kind: str, limit: int = 5) -> List:
    return db.top_research_snapshots(
        model_id=model_id,
        asset_kind=asset_kind,
        actionable_only=True,
        exclude_stale=True,
        limit=limit,
    )


def _recent_news_for_kinds(kinds: List[str], limit: int = 5) -> List[Dict]:
    from monitor.research.news.ingest import ingest_hackernews

    out: List[Dict] = []
    seen_fingerprints = set()
    for kind in kinds:
        try:
            # ``ingest_hackernews`` accepts a query string.  We pass an
            # asset-class-wide query so we cover the universe without
            # needing the per-ticker call (which would be N HTTP
            # requests).
            ingested = ingest_hackernews(query=kind, limit=limit)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("research.scheduler.news_failed kind=%s err=%s", kind, exc)
            continue
        # ``ingest_hackernews`` returns an int; we re-read the recent
        # news rows from the DB to grab the items we just persisted.
        try:
            stored = db.recent_news(symbols=None, limit=limit)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("research.scheduler.news_read_failed kind=%s err=%s", kind, exc)
            continue
        for item in stored:
            fp = (item.source, item.source_id)
            if fp in seen_fingerprints:
                continue
            seen_fingerprints.add(fp)
            out.append(
                {
                    "title": item.title,
                    "url": item.url,
                    "symbols": item.symbols,
                    "published_at": item.published_at.isoformat() if item.published_at else None,
                }
            )
            if len(out) >= limit:
                return out
    return out


def _deliver_report(report_row, *, body_markdown: str) -> None:
    """Push the report body through the notification dispatcher."""
    try:
        dispatcher = NotificationDispatcher()
    except Exception as exc:  # noqa: BLE001
        LOG.warning("research.scheduler.dispatcher_failed err=%s", exc)
        return
    if not dispatcher.has_targets:
        LOG.info("research.scheduler.no_destinations")
        return
    title = f"Monitor System research - {report_row.period}"
    results = dispatcher.notify(title, body_markdown)
    any_success = False
    for r in results:
        if r.success:
            any_success = True
        else:
            LOG.warning(
                "research.scheduler.deliver_failed target=%s err=%s",
                r.target,
                r.error,
            )
    if any_success:
        try:
            db.mark_report_delivered(report_row.id)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("research.scheduler.mark_delivered_failed err=%s", exc)


def _run_daily(now: datetime) -> None:
    label = _period_label("daily", now)
    if _already_delivered_for("daily", label):
        LOG.info("research.scheduler.daily.skip already_delivered label=%s", label)
        return
    reports = _scan_all_kinds()
    top_eq = _top_snapshots(EQUITY_MODEL_VERSION, "stock", 5)
    top_etf = _top_snapshots(ETF_MODEL_VERSION, "etf", 5)
    top_crypto = _top_snapshots(CRYPTO_MODEL_VERSION, "crypto", 5)
    news = _recent_news_for_kinds(["stock", "etf", "crypto"], limit=5)
    insufficient = _insufficient_symbols(reports)
    payload = _assemble_daily_payload(
        top_equities=top_eq,
        top_etfs=top_etf,
        top_cryptos=top_crypto,
        news=news,
        insufficient=insufficient,
    )
    body = render_markdown(
        # Re-hydrate a ReportPayload so we don't duplicate render logic.
        # We re-import inside to avoid a circular import at module load.
        __import__(
            "monitor.research.reports", fromlist=["ReportPayload"]
        ).ReportPayload(**payload)
    )
    from monitor.research.reports import ReportPayload as _RP

    row = save_report(_RP(**payload), body_markdown=body)
    LOG.info("research.scheduler.daily.saved id=%s label=%s", row.id, label)
    schedule = research_config.schedule_for()
    if schedule.get("telegram_enabled", True):
        _deliver_report(row, body_markdown=body)


def _run_weekly(now: datetime) -> None:
    label = _period_label("weekly", now)
    if _already_delivered_for("weekly", label):
        LOG.info("research.scheduler.weekly.skip already_delivered label=%s", label)
        return
    reports = _scan_all_kinds()
    top_eq = _top_snapshots(EQUITY_MODEL_VERSION, "stock", 5)
    top_etf = _top_snapshots(ETF_MODEL_VERSION, "etf", 5)
    top_crypto = _top_snapshots(CRYPTO_MODEL_VERSION, "crypto", 5)
    news = _recent_news_for_kinds(["stock", "etf", "crypto"], limit=5)
    insufficient = _insufficient_symbols(reports)
    # Weekly score_changes: just surface the model_score from the most
    # recent snapshots; a future Phase can compare against prior week's
    # snapshots to populate real deltas.
    score_changes: List[Dict] = []
    for snap in (top_eq + top_etf + top_crypto):
        score_changes.append(
            {
                "symbol": snap.symbol,
                "class": snap.asset_kind,
                "current_score": round(snap.model_score, 2),
                "previous_score": "n/a",
                "delta": "n/a",
            }
        )
    payload = _assemble_weekly_payload(
        top_equities=top_eq,
        top_etfs=top_etf,
        top_cryptos=top_crypto,
        score_changes=score_changes,
        news=news,
        insufficient=insufficient,
    )
    from monitor.research.reports import ReportPayload as _RP

    body = render_markdown(_RP(**payload))
    row = save_report(_RP(**payload), body_markdown=body)
    LOG.info("research.scheduler.weekly.saved id=%s label=%s", row.id, label)
    schedule = research_config.schedule_for()
    if schedule.get("telegram_enabled", True):
        _deliver_report(row, body_markdown=body)


# ---------------------------------------------------------------------------
# Long-running thread
# ---------------------------------------------------------------------------


class ResearchScheduler:
    """Background scheduler; one instance per worker process."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._last_daily_at: Optional[datetime] = None
        self._last_weekly_at: Optional[datetime] = None

    def start(self) -> bool:
        """Spawn the background thread. Returns False if already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_forever,
                name="ResearchScheduler",
                daemon=True,
            )
            self._thread.start()
            LOG.info("research.scheduler.started")
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        """Signal the thread to exit and wait for it to join."""
        self._stop.set()
        if self._thread is None:
            return True
        self._thread.join(timeout=timeout)
        joined = not self._thread.is_alive()
        # Clear the thread reference so a subsequent ``start()`` can
        # spawn a fresh thread.  Without this the next ``start()`` would
        # still see ``self._thread is not None`` (even though
        # ``is_alive()`` is False) and refuse.
        self._thread = None
        LOG.info("research.scheduler.stopped joined=%s", joined)
        return joined

    def run_once_now(self, *, daily: bool = True, weekly: bool = True) -> Dict[str, int]:
        """Synchronously run a daily / weekly scan + report cycle.

        Used by the CLI ``--once`` path and by tests.
        """
        configure_logging()
        results = {"daily": 0, "weekly": 0}
        if daily:
            try:
                _run_daily(_now_utc())
                results["daily"] = 1
            except Exception as exc:  # noqa: BLE001
                LOG.warning("research.scheduler.daily_failed err=%s", exc)
        if weekly:
            try:
                _run_weekly(_now_utc())
                results["weekly"] = 1
            except Exception as exc:  # noqa: BLE001
                LOG.warning("research.scheduler.weekly_failed err=%s", exc)
        return results

    def _run_forever(self) -> None:
        configure_logging()
        schedule = research_config.schedule_for()
        daily_hour = int(schedule.get("daily_hour_utc", 6))
        weekly_day = int(schedule.get("weekly_day", 0))
        weekly_hour = int(schedule.get("weekly_hour_utc", 6))
        next_daily = _next_daily_run(_now_utc(), daily_hour)
        next_weekly = _next_weekly_run(_now_utc(), weekly_day, weekly_hour)
        LOG.info(
            "research.scheduler.loop next_daily=%s next_weekly=%s",
            next_daily.isoformat(),
            next_weekly.isoformat(),
        )
        while not self._stop.is_set():
            now = _now_utc()
            if now >= next_daily:
                try:
                    _run_daily(now)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("research.scheduler.daily_failed err=%s", exc)
                next_daily = _next_daily_run(now, daily_hour)
            if now >= next_weekly:
                try:
                    _run_weekly(now)
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("research.scheduler.weekly_failed err=%s", exc)
                next_weekly = _next_weekly_run(now, weekly_day, weekly_hour)
            # Sleep until the earlier of the two next runs or 60s.
            sleep_for = min(_seconds_until(next_daily), _seconds_until(next_weekly), 60.0)
            self._stop.wait(timeout=sleep_for)


__all__ = [
    "ResearchScheduler",
    "_assemble_daily_payload",
    "_assemble_weekly_payload",
    "_insufficient_symbols",
    "_next_daily_run",
    "_next_weekly_run",
    "_period_label",
    "_run_daily",
    "_run_weekly",
    "_scan_all_kinds",
]
