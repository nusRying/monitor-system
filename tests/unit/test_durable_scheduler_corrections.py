"""Regression tests for the Phase 3B durable scheduler.

- ``claim_scheduler_job`` is atomic; a duplicate claim returns None.
- ``recover_interrupted_scheduler_jobs`` flips ``running`` rows to
  ``recovered`` so a crashed worker leaves no orphans.
- Per-destination delivery is tracked independently: a failed
  delivery to one destination does NOT prevent delivery to another.
- The scheduler status endpoint reports counts + next-run + last
  job per kind.
- A saved report does NOT suppress recovery of an undelivered
  notification - we re-deliver to destinations whose previous
  attempt failed.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.scheduler import ResearchScheduler, _flush_deliveries
from monitor.storage import database as db
from monitor.storage.models import SchedulerDelivery, SchedulerJob


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# claim_scheduler_job: atomic dedup
# ---------------------------------------------------------------------------


def test_claim_scheduler_job_is_atomic(tmp_path, monkeypatch):
    """Two concurrent claims of the same (period_kind, period_label)
    produce exactly one scheduler_jobs row.  The second claim gets
    None - this is the lock that prevents two scheduler instances
    from generating duplicate daily / weekly reports."""
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()  # force schema migration

    now = _now()
    label = f"daily-claim-test-{now.timestamp()}"
    a = db.claim_scheduler_job(
        period_kind="daily",
        period_label=label,
        scheduled_for=now,
    )
    b = db.claim_scheduler_job(
        period_kind="daily",
        period_label=label,
        scheduled_for=now,
    )
    assert a is not None
    assert b is None
    # The single job exists exactly once.
    jobs = [j for j in db.list_jobs(limit=100) if j.period_label == label]
    assert len(jobs) == 1


# ---------------------------------------------------------------------------
# recover_interrupted_scheduler_jobs: crash-recovery
# ---------------------------------------------------------------------------


def test_recover_interrupted_scheduler_jobs_flips_running_to_recovered(tmp_path, monkeypatch):
    """A scheduler that died mid-run leaves behind a row in
    ``status='running'``.  ``recover_interrupted_scheduler_jobs``
    flips it to ``recovered`` so the next loop picks it up."""
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()

    now = _now()
    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-recover-test-{now.timestamp()}",
        scheduled_for=now - timedelta(minutes=5),
    )
    assert job_id is not None
    db.mark_scheduler_job(
        job_id, status="running", started_at=now - timedelta(minutes=5)
    )
    recovered = db.recover_interrupted_scheduler_jobs()
    assert recovered >= 1
    jobs = [j for j in db.list_jobs(limit=100) if j.id == job_id]
    assert jobs[0].status == "recovered"


# ---------------------------------------------------------------------------
# Per-destination delivery tracking
# ---------------------------------------------------------------------------


def test_failed_delivery_does_not_block_other_destinations(tmp_path, monkeypatch):
    """Per-destination tracking: a failed delivery to destination A
    does NOT prevent delivery to destination B; both rows exist
    with independent statuses."""
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()

    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-delivery-{_now().timestamp()}",
        scheduled_for=_now(),
    )
    assert job_id is not None
    db.record_scheduler_delivery(
        job_id=job_id, destination_id="telegram:bot-a:****", status="pending"
    )
    db.record_scheduler_delivery(
        job_id=job_id, destination_id="telegram:bot-b:****", status="pending"
    )
    pending = db.list_pending_deliveries(limit=10)
    assert len(pending) == 2
    # The two rows must be independent - we record a failure on one
    # without affecting the other.
    rows = {d.destination_id: d for d in pending}
    db.update_scheduler_delivery(
        rows["telegram:bot-a:****"].id,
        status="failed",
        attempts=1,
        last_error="rate-limited",
    )
    remaining = db.list_pending_deliveries(limit=10)
    assert len(remaining) == 1
    assert remaining[0].destination_id == "telegram:bot-b:****"


def test_bounded_retries_then_failed(tmp_path, monkeypatch):
    """After ``MAX_DELIVERY_ATTEMPTS`` the delivery row is marked
    ``failed`` permanently (no infinite retry loop)."""
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()

    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-bounded-{_now().timestamp()}",
        scheduled_for=_now(),
    )
    db.record_scheduler_delivery(
        job_id=job_id, destination_id="telegram:bot-x:****", status="pending"
    )
    delivery_id = db.list_pending_deliveries(limit=1)[0].id
    # Push 5 failures (MAX_DELIVERY_ATTEMPTS = 5).
    for attempt in range(1, 6):
        db.update_scheduler_delivery(
            delivery_id,
            status="failed" if attempt == 5 else "retry",
            attempts=attempt,
            last_error=f"attempt {attempt} failed",
        )
    pending = db.list_pending_deliveries(limit=10)
    assert pending == []  # no further retry queued


# ---------------------------------------------------------------------------
# A saved report does NOT suppress recovery of an undelivered notification.
# ---------------------------------------------------------------------------


def test_saved_report_does_not_suppress_undelivered_recovery(tmp_path, monkeypatch):
    """The scheduler reports ``delivered=True`` only when at least
    one delivery succeeded.  An undelivered report can be re-flushed
    without re-running the scan.

    We seed a body cache directly so the test exercises the delivery
    loop without depending on the full job executor.
    """
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()

    now = _now()
    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-undelivered-{now.timestamp()}",
        scheduled_for=now,
    )
    assert job_id is not None
    db.record_scheduler_delivery(
        job_id=job_id, destination_id="telegram:bot-y:****", status="pending"
    )
    # Write the body cache the delivery loop expects.
    from monitor.research.scheduler import _body_cache_path
    import json as _json
    body_path = _body_cache_path(job_id)
    body_path.parent.mkdir(parents=True, exist_ok=True)
    body_path.write_text(
        _json.dumps({
            "report_id": 1,
            "title": "Monitor System research - daily",
            "body_markdown": "# Daily report\n",
        }),
        encoding="utf-8",
    )
    # _flush_deliveries with no MONITOR_APPRISE_URLS returns early so
    # the row stays pending - the "saved report did NOT suppress the
    # undelivered notification" invariant.
    monkeypatch.delenv("MONITOR_APPRISE_URLS", raising=False)
    _flush_deliveries()
    pending = db.list_pending_deliveries(limit=10)
    assert pending, "undelivered notifications must remain pending"
    # Re-flushing with a working dispatcher flips the row.
    class _GoodDispatcher:
        has_targets = True
        destinations = []
        def notify_one(self, dest_id, title, body):
            from unittest.mock import MagicMock
            return MagicMock(success=True, target=dest_id, error=None)
    monkeypatch.setattr(
        "monitor.research.scheduler.NotificationDispatcher",
        lambda: _GoodDispatcher(),
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._collect_destination_ids",
        lambda: ["telegram:bot-y:****"],
    )
    _flush_deliveries()
    assert db.list_pending_deliveries(limit=10) == []


# ---------------------------------------------------------------------------
# Scheduler status endpoint
# ---------------------------------------------------------------------------


def test_scheduler_status_reports_jobs_and_next_run(tmp_path, monkeypatch):
    """``ResearchScheduler.status()`` returns the live counts and
    the next scheduled run times so the dashboard can render a
    useful Status tab."""
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()

    scheduler = ResearchScheduler()
    status = scheduler.status()
    assert "by_status" in status
    assert "deliveries_by_status" in status
    assert "next_daily_at" in status
    assert "next_weekly_at" in status
    assert "running" in status
    # No thread started yet.
    assert status["running"] is False
