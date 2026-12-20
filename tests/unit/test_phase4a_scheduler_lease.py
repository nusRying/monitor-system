"""Regression tests for the Phase 4A scheduler lease pattern.

- ``claim_scheduler_job`` stamps the row with ``owner_id`` and
  ``lease_expires_at = now + lease_seconds``.
- ``recover_interrupted_scheduler_jobs(claimed_by=owner)`` leaves the
  row alone while the lease is alive; flips it to ``recovered`` once
  the lease expires.
- Two simultaneous schedulers cannot both recover the same active
  job (the second one finds the lease alive and skips).
- ``renew_scheduler_lease`` extends the lease; a non-owner cannot
  renew it.
- ``scheduler_status`` exposes the new fields so the dashboard's
  Status tab can render them.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.storage import database as db
from monitor.storage.models import SchedulerJob


def _now():
    return datetime.now(timezone.utc)


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOR_LOG_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()
    return tmp_path


def test_claim_stamps_owner_and_lease(isolated):
    """Claiming a slot records owner_id and a non-null lease."""
    when = _now()
    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-lease-test-{when.timestamp()}",
        scheduled_for=when,
        owner_id="worker-A",
        lease_seconds=600,
    )
    assert job_id is not None
    with db.session_scope() as s:
        row = s.get(SchedulerJob, job_id)
        assert row.owner_id == "worker-A"
        assert row.lease_expires_at is not None
        # SQLite returns naive datetimes; compare in the same frame.
        lease = row.lease_expires_at.replace(tzinfo=timezone.utc)
        assert lease > when
        assert lease < when + timedelta(seconds=700)


def test_recover_skips_row_under_active_lease(isolated):
    """A row whose lease is alive AND owned by the current scheduler
    is left alone - the second scheduler must not yank a healthy
    worker's job."""
    when = _now()
    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-active-lease-{when.timestamp()}",
        scheduled_for=when,
        owner_id="worker-A",
        lease_seconds=600,
    )
    db.mark_scheduler_job(job_id, status="running", started_at=when)
    recovered = db.recover_interrupted_scheduler_jobs(claimed_by="worker-A")
    assert recovered == 0
    with db.session_scope() as s:
        row = s.get(SchedulerJob, job_id)
        assert row.status == "running"
        assert row.owner_id == "worker-A"


def test_recover_flips_expired_lease_to_recovered(isolated):
    """A row whose lease has expired (simulating a crash that left
    the row in 'running' without a renewal) IS recovered."""
    when = _now() - timedelta(days=2)
    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-expired-{when.timestamp()}",
        scheduled_for=when,
        owner_id="worker-A",
        lease_seconds=600,
    )
    db.mark_scheduler_job(job_id, status="running", started_at=when)
    # Manually expire the lease so recovery can flip the row.
    from sqlalchemy import update as _upd
    with db.session_scope() as s:
        s.execute(
            _upd(SchedulerJob)
            .where(SchedulerJob.id == job_id)
            .values(lease_expires_at=_now() - timedelta(minutes=1))
        )
    recovered = db.recover_interrupted_scheduler_jobs(claimed_by="worker-B")
    assert recovered == 1
    with db.session_scope() as s:
        row = s.get(SchedulerJob, job_id)
        assert row.status == "recovered"
        assert row.owner_id is None  # released for the next claim


def test_two_workers_cannot_steal_each_others_jobs(isolated):
    """Simulate two healthy schedulers running side-by-side.

    Worker A claims the slot; Worker B starts up and runs recovery.
    With the lease alive, Worker B sees the slot is owned and does
    NOT recover it.
    """
    when = _now()
    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-two-workers-{when.timestamp()}",
        scheduled_for=when,
        owner_id="worker-A",
        lease_seconds=600,
    )
    db.mark_scheduler_job(job_id, status="running", started_at=when)

    # Worker B comes along.
    recovered = db.recover_interrupted_scheduler_jobs(claimed_by="worker-B")
    assert recovered == 0
    with db.session_scope() as s:
        row = s.get(SchedulerJob, job_id)
        assert row.status == "running"
        assert row.owner_id == "worker-A"  # B did not steal it


def test_renew_scheduler_lease_only_for_owner(isolated):
    """``renew_scheduler_lease`` returns False when the caller is not
    the row's owner."""
    when = _now()
    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-renew-{when.timestamp()}",
        scheduled_for=when,
        owner_id="worker-A",
        lease_seconds=600,
    )
    db.mark_scheduler_job(job_id, status="running", started_at=when)

    # Owner can renew.
    assert db.renew_scheduler_lease(job_id, owner_id="worker-A", lease_seconds=600) is True
    # Non-owner cannot renew.
    assert db.renew_scheduler_lease(job_id, owner_id="worker-B", lease_seconds=600) is False
    # Row's owner unchanged.
    with db.session_scope() as s:
        row = s.get(SchedulerJob, job_id)
        assert row.owner_id == "worker-A"


def test_scheduler_status_exposes_lease(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOR_LOG_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()

    when = _now()
    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-status-{when.timestamp()}",
        scheduled_for=when,
        owner_id="worker-A",
        lease_seconds=600,
    )
    db.mark_scheduler_job(job_id, status="running", started_at=when)

    status = db.scheduler_status()
    assert status["by_status"].get("running") == 1
    latest = status["latest_daily_job"]
    assert latest is not None
    assert latest["id"] == job_id
