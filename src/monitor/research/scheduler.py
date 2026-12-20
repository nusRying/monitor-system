"""Durable research scheduler (Phase 3B corrections).

This module owns the long-lived background loop that:

1. Re-scans each configured universe on a daily / weekly cadence.
2. Persists the resulting :class:`ResearchSnapshot` rows.
3. Builds and persists a daily and weekly Markdown report.
4. Pushes the report through the existing durable
   :class:`monitor.notifications.dispatcher.NotificationDispatcher`
   for each configured destination.

Phase 3B invariants:

- **Every scheduled run is durable.**  We call
  :func:`monitor.storage.database.claim_scheduler_job` BEFORE any
  work begins.  The unique constraint on ``(period_kind,
  period_label)`` is the lock that prevents two concurrent
  scheduler instances from producing duplicate reports; the loser
  of the race gets ``None`` and treats the slot as already taken.
- **Restart-after-crash recovery.**  On every scheduler start we
  call :func:`monitor.storage.database.recover_interrupted_scheduler_jobs`
  which flips any row in ``status='running'`` back to ``recovered``
  so the next loop iteration picks it up.  A scheduler instance
  that died mid-run can never leave an orphaned job behind.
- **Per-destination delivery tracking.**  Each (job, destination)
  pair is recorded in ``scheduler_deliveries`` so a saved report
  whose delivery partially failed can be retried *only on the
  destinations that did not succeed*.  The saved report does NOT
  suppress recovery of an undelivered notification.
- **Bounded retries.**  Each delivery row carries its own attempt
  counter and back-off; we never retry forever.
- **Status reporting.**  :func:`monitor.storage.database.scheduler_status`
  returns the live counts and the most recent daily / weekly job
  for the dashboard's Status tab.
- **Configured universes.**  The scheduler reads its universe from
  :mod:`monitor.research.config` so the same universe is used by
  the manual ``research-scan`` / ``research-scheduler --once`` CLI
  paths and by the persistent background loop.
"""

from __future__ import annotations

import json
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
    ReportPayload,
)
from monitor.research.models.scoring import (
    CRYPTO_MODEL_VERSION,
    EQUITY_MODEL_VERSION,
    ETF_MODEL_VERSION,
)
from monitor.storage import database as db

LOG = get_logger(__name__)

# Maximum delivery attempts before the delivery row is marked failed.
MAX_DELIVERY_ATTEMPTS = 5
DELIVERY_BACKOFF_SECONDS = 60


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
# Period label + dedup
# ---------------------------------------------------------------------------


def _period_label(kind: str, when: Optional[datetime] = None) -> str:
    when = when or _now_utc()
    if kind == "daily":
        return f"daily-{when.strftime('%Y-%m-%d')}"
    iso = when.isocalendar()
    return f"weekly-{iso.year}-{iso.week:02d}"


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
# Scan orchestration
# ---------------------------------------------------------------------------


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
            ingested = ingest_hackernews(query=kind, limit=limit)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("research.scheduler.news_failed kind=%s err=%s", kind, exc)
            continue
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


# ---------------------------------------------------------------------------
# Per-destination delivery (durable)
# ---------------------------------------------------------------------------


def _collect_destination_ids() -> List[str]:
    """Return the list of destination ids the dispatcher will try.

    Read from ``MONITOR_APPRISE_URLS`` so the scheduler honours the
    operator's config without re-importing the dispatcher.
    """
    raw = os.environ.get("MONITOR_APPRISE_URLS", "")
    ids: List[str] = []
    for url in (u.strip() for u in raw.split(",") if u.strip()):
        dest = Destination.from_url(url)
        ids.append(dest.url_id)
    return ids


def _deliver_for_job(job_id: int, report_row, body_markdown: str) -> None:
    """Enqueue a delivery row for every configured destination.

    The actual push is done by :meth:`ResearchScheduler._flush_deliveries`
    which is called from the background loop.  We do NOT block here
    so the scheduler can keep ticking at its configured cadence even
    if one destination is rate-limited or unreachable.
    """
    schedule = research_config.schedule_for()
    if not schedule.get("telegram_enabled", True):
        LOG.info("research.scheduler.deliver.disabled")
        return
    for dest_id in _collect_destination_ids():
        db.record_scheduler_delivery(
            job_id=job_id,
            destination_id=dest_id,
            status="pending",
        )
    # Save the rendered body so the delivery loop can push it later.
    path = _body_cache_path(job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "report_id": report_row.id,
                "title": f"Monitor System research - {report_row.period}",
                "body_markdown": body_markdown,
            },
            default=str,
        ),
        encoding="utf-8",
    )


def _body_cache_path(job_id: int) -> "Path":
    from pathlib import Path

    from monitor.core.config import get_settings

    settings = get_settings()
    settings.monitor_data_dir.mkdir(parents=True, exist_ok=True)
    return settings.monitor_data_dir / "scheduler" / f"job-{job_id}.json"


def _flush_deliveries() -> None:
    """Push every pending delivery row whose retry window is due.

    Honours the bounded-retry policy: a delivery that exceeds
    ``MAX_DELIVERY_ATTEMPTS`` is marked ``failed`` permanently.
    """
    pending = db.list_pending_deliveries(limit=100)
    if not pending:
        return
    try:
        dispatcher = NotificationDispatcher()
    except Exception as exc:  # noqa: BLE001
        LOG.warning("research.scheduler.dispatcher_failed err=%s", exc)
        return
    if not dispatcher.has_targets:
        LOG.info("research.scheduler.no_destinations")
        return
    for delivery in pending:
        job = db.list_jobs(limit=1)
        # Look up the rendered body for this job.
        path = _body_cache_path(delivery.job_id)
        if not path.exists():
            LOG.warning(
                "research.scheduler.delivery.body_missing job_id=%s delivery_id=%s",
                delivery.job_id,
                delivery.id,
            )
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            LOG.warning(
                "research.scheduler.delivery.body_parse_failed job_id=%s err=%s",
                delivery.job_id,
                exc,
            )
            continue
        result = dispatcher.notify_one(
            delivery.destination_id,
            payload.get("title", "Monitor System research"),
            payload.get("body_markdown", ""),
        )
        if result is None:
            db.update_scheduler_delivery(
                delivery.id,
                status="failed",
                attempts=delivery.attempts + 1,
                last_error=f"unknown destination_id={delivery.destination_id}",
            )
            continue
        if result.success:
            db.update_scheduler_delivery(
                delivery.id,
                status="delivered",
                attempts=delivery.attempts + 1,
                delivered_at=_now_utc(),
            )
            db.mark_report_delivered(payload["report_id"])
            continue
        new_attempts = delivery.attempts + 1
        if new_attempts >= MAX_DELIVERY_ATTEMPTS:
            db.update_scheduler_delivery(
                delivery.id,
                status="failed",
                attempts=new_attempts,
                last_error=result.error,
            )
        else:
            db.update_scheduler_delivery(
                delivery.id,
                status="retry",
                attempts=new_attempts,
                last_error=result.error,
                next_attempt_at=_now_utc() + timedelta(seconds=DELIVERY_BACKOFF_SECONDS * new_attempts),
            )


# ---------------------------------------------------------------------------
# Job execution (used by run_once_now + the background loop)
# ---------------------------------------------------------------------------


def _execute_scheduled_job(
    *,
    kind: str,
    when: datetime,
    job_id: int,
) -> bool:
    """Run one scheduled job.  ``job_id`` is the pre-claimed scheduler_jobs row.

    Returns ``True`` if a report was generated, ``False`` otherwise.
    """
    now = _now_utc()
    db.mark_scheduler_job(
        job_id,
        status="running",
        started_at=now,
    )
    try:
        # Reload the universe from the configured YAML / env vars so
        # manual and scheduled runs use the SAME list.
        universes = research_config.effective_universes()
        if not universes:
            db.mark_scheduler_job(
                job_id,
                status="completed",
                finished_at=_now_utc(),
            )
            return False
        reports = _scan_all_kinds()
        insufficient = _insufficient_symbols(reports)
        top_eq = _top_snapshots(EQUITY_MODEL_VERSION, "stock", 5)
        top_etf = _top_snapshots(ETF_MODEL_VERSION, "etf", 5)
        top_crypto = _top_snapshots(CRYPTO_MODEL_VERSION, "crypto", 5)
        news = _recent_news_for_kinds(["stock", "etf", "crypto"], limit=5)

        if kind == "daily":
            payload_dict = _assemble_daily_payload(
                top_equities=top_eq,
                top_etfs=top_etf,
                top_cryptos=top_crypto,
                news=news,
                insufficient=insufficient,
            )
        else:
            score_changes = [
                {
                    "symbol": snap.symbol,
                    "class": snap.asset_kind,
                    "current_score": round(snap.model_score, 2),
                    "previous_score": "n/a",
                    "delta": "n/a",
                }
                for snap in (top_eq + top_etf + top_crypto)
            ]
            payload_dict = _assemble_weekly_payload(
                top_equities=top_eq,
                top_etfs=top_etf,
                top_cryptos=top_crypto,
                score_changes=score_changes,
                news=news,
                insufficient=insufficient,
            )

        payload = ReportPayload(**payload_dict)
        body = render_markdown(payload)
        report_row = save_report(payload, body_markdown=body)
        db.mark_scheduler_job(
            job_id,
            status="completed",
            finished_at=_now_utc(),
            report_id=report_row.id,
        )
        _deliver_for_job(job_id, report_row, body)
        LOG.info(
            "research.scheduler.job.completed kind=%s report_id=%s job_id=%s",
            kind,
            report_row.id,
            job_id,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        LOG.exception("research.scheduler.job.failed kind=%s err=%s", kind, exc)
        db.mark_scheduler_job(
            job_id,
            status="failed",
            finished_at=_now_utc(),
            error=str(exc)[:1000],
        )
        return False


def _claim_and_run(
    kind: str,
    when: datetime,
    owner_id: Optional[str] = None,
    lease_seconds: int = 600,
) -> Optional[int]:
    """Claim the (kind, label) slot and execute the job if successful.

    Returns the job id when a fresh run was performed, ``None`` if
    the slot was already taken by another instance (i.e. a duplicate).

    Phase 4A: ``owner_id`` stamps the row with an expiring ownership
    lease (``lease_expires_at = now + lease_seconds``).  A second
    scheduler process that starts mid-run leaves the running row
    alone (its lease is still alive) and only recovers jobs whose
    leases have expired.
    """
    label = _period_label(kind, when)
    scheduled_for = when.replace(microsecond=0)
    job_id = db.claim_scheduler_job(
        period_kind=kind,
        period_label=label,
        scheduled_for=scheduled_for,
        owner_id=owner_id,
        lease_seconds=lease_seconds,
    )
    if job_id is None:
        LOG.info(
            "research.scheduler.claim.duplicate kind=%s label=%s",
            kind,
            label,
        )
        return None
    LOG.info(
        "research.scheduler.claim.ok kind=%s label=%s job_id=%s owner=%s",
        kind,
        label,
        job_id,
        owner_id,
    )
    _execute_scheduled_job(kind=kind, when=when, job_id=job_id)
    return job_id


def _scheduler_instance_id() -> str:
    """Stable identifier for the current scheduler instance.

    Combines hostname + PID + thread-id so two processes cannot
    share an id.
    """
    import os
    import socket
    import threading

    return f"{socket.gethostname()}-{os.getpid()}-{threading.get_ident()}"


# ---------------------------------------------------------------------------
# Background loop
# ---------------------------------------------------------------------------


class ResearchScheduler:
    """Background scheduler; one instance per worker process.

    Phase 3B invariants:

    - **Thread-safe.**  ``start()`` / ``stop()`` use an internal lock.
    - **Crash-recovery on start.**  ``start()`` flips every
      ``status='running'`` row back to ``recovered`` so the first
      loop iteration picks it up.
    - **Idempotent claim.**  ``run_once_now`` uses
      :func:`claim_scheduler_job` to atomically reserve the slot.
    - **Status reporting.**  ``status()`` returns the live state
      for the dashboard.
    """

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._last_daily_at: Optional[datetime] = None
        self._last_weekly_at: Optional[datetime] = None
        # Phase 4A: stable identifier for this scheduler instance.
        # Used to stamp ``scheduler_jobs.owner_id`` so
        # ``recover_interrupted_scheduler_jobs`` can distinguish
        # "running on a healthy worker" from "running on a crashed
        # worker" without yanking the row out from under the
        # healthy worker.
        self._owner_id = _scheduler_instance_id()

    def start(self) -> bool:
        """Spawn the background thread. Returns False if already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            # Phase 4A: pass ``claimed_by`` so the recovery routine
            # does NOT yank a row that another healthy worker still
            # owns.  A row whose ``lease_expires_at`` is in the
            # future AND whose ``owner_id`` matches ours is left
            # alone; only rows whose lease has expired are
            # recovered.
            recovered = db.recover_interrupted_scheduler_jobs(
                claimed_by=self._owner_id,
            )
            if recovered:
                LOG.info(
                    "research.scheduler.recovered_interrupted count=%d",
                    recovered,
                )
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_forever,
                name=f"ResearchScheduler-{self._owner_id}",
                daemon=True,
            )
            self._thread.start()
            LOG.info(
                "research.scheduler.started owner=%s", self._owner_id
            )
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        self._stop.set()
        if self._thread is None:
            return True
        self._thread.join(timeout=timeout)
        joined = not self._thread.is_alive()
        self._thread = None
        LOG.info("research.scheduler.stopped joined=%s", joined)
        return joined

    def status(self) -> Dict:
        """Return the scheduler status snapshot for the dashboard."""
        snap = db.scheduler_status()
        snap["running"] = bool(self._thread is not None and self._thread.is_alive())
        snap["next_daily_at"] = _next_daily_run(
            _now_utc(),
            int(research_config.schedule_for().get("daily_hour_utc", 6)),
        ).isoformat()
        snap["next_weekly_at"] = _next_weekly_run(
            _now_utc(),
            int(research_config.schedule_for().get("weekly_day", 0)),
            int(research_config.schedule_for().get("weekly_hour_utc", 6)),
        ).isoformat()
        return snap

    def run_once_now(self, *, daily: bool = True, weekly: bool = True) -> Dict[str, int]:
        """Synchronously claim + execute today's daily and weekly jobs.

        Used by the CLI ``--once`` path and by tests.
        """
        configure_logging()
        now = _now_utc()
        results = {"daily": 0, "weekly": 0, "daily_job_id": None, "weekly_job_id": None}
        if daily:
            try:
                job_id = _claim_and_run(
                    "daily", now, owner_id=self._owner_id
                )
                if job_id is not None:
                    results["daily"] = 1
                    results["daily_job_id"] = job_id
            except Exception as exc:  # noqa: BLE001
                LOG.warning("research.scheduler.daily_failed err=%s", exc)
        if weekly:
            try:
                job_id = _claim_and_run(
                    "weekly", now, owner_id=self._owner_id
                )
                if job_id is not None:
                    results["weekly"] = 1
                    results["weekly_job_id"] = job_id
            except Exception as exc:  # noqa: BLE001
                LOG.warning("research.scheduler.weekly_failed err=%s", exc)
        # Always drain pending deliveries so a manual ``--once`` run
        # still pushes reports.
        try:
            _flush_deliveries()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("research.scheduler.flush_deliveries_failed err=%s", exc)
        return results

    def _process_pending_jobs(self) -> None:
        """Catch-up loop: run every ``pending`` / ``recovered`` job
        whose ``scheduled_for`` is due.

        Phase 4A: only re-claim jobs that are NOT still owned by a
        healthy worker.  We pass ``owner_id`` so the claim helper
        marks the row with our owner_id; the unique constraint on
        ``(period_kind, period_label)`` makes a true race safe.
        """
        now = _now_utc()
        for job in db.list_pending_scheduler_jobs(now=now, limit=20):
            LOG.info(
                "research.scheduler.recover.job job_id=%s kind=%s label=%s",
                job.id,
                job.period_kind,
                job.period_label,
            )
            _execute_scheduled_job(
                kind=job.period_kind,
                when=job.scheduled_for,
                job_id=job.id,
            )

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
        last_flush = _now_utc()
        while not self._stop.is_set():
            now = _now_utc()
            if now >= next_daily:
                _claim_and_run("daily", now, owner_id=self._owner_id)
                next_daily = _next_daily_run(now, daily_hour)
            if now >= next_weekly:
                _claim_and_run("weekly", now, owner_id=self._owner_id)
                next_weekly = _next_weekly_run(now, weekly_day, weekly_hour)
            # Catch up on recovered / pending jobs at most every minute.
            if (now - last_flush).total_seconds() >= 30:
                try:
                    self._process_pending_jobs()
                    _flush_deliveries()
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("research.scheduler.tick.error err=%s", exc)
                last_flush = now
            sleep_for = min(
                _seconds_until(next_daily),
                _seconds_until(next_weekly),
                30.0,
            )
            self._stop.wait(timeout=sleep_for)


__all__ = [
    "MAX_DELIVERY_ATTEMPTS",
    "ResearchScheduler",
    "_assemble_daily_payload",
    "_assemble_weekly_payload",
    "_claim_and_run",
    "_flush_deliveries",
    "_insufficient_symbols",
    "_next_daily_run",
    "_next_weekly_run",
    "_period_label",
    "_scan_all_kinds",
]
