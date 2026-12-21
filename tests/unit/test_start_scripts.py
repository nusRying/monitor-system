"""Verify ``scripts/start.py`` correctly forwards ``--with-research-scheduler``.

The supervisor instruction for Stage A was explicit: worker.py support
alone is not sufficient; both startup scripts must forward the flag.
We import the start module as a function and inspect the argv it would
spawn, instead of actually launching the worker (which would block).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


@pytest.fixture()
def start_module():
    import start  # type: ignore
    return start


@pytest.fixture()
def capture(monkeypatch, start_module):
    """Replace ``_spawn`` and ``time.sleep`` so start.main() returns
    immediately while we capture the argv it built."""
    captured = []

    class _P:
        def poll(self_inner):
            return 0
        def terminate(self_inner):
            return None
        def wait(self_inner, timeout=None):
            return 0

    monkeypatch.setattr(
        start_module, "_spawn", lambda args: captured.append(args) or _P()
    )
    monkeypatch.setattr(start_module.time, "sleep", lambda _: None)
    return captured


def test_start_forwards_with_research_scheduler_flag(capture, start_module):
    rc = start_module.main(["--with-research-scheduler", "--worker-only"])
    assert rc == 0
    assert len(capture) == 1
    worker_argv = capture[0]
    assert "python" in worker_argv
    assert "-m" in worker_argv
    assert "monitor.worker" in worker_argv
    assert "--with-research-scheduler" in worker_argv


def test_start_without_flag_omits_scheduler(capture, start_module):
    start_module.main(["--worker-only"])
    worker_argv = capture[0]
    assert "--with-research-scheduler" not in worker_argv


def test_start_once_flag_forwarded(capture, start_module):
    start_module.main(["--worker-only", "--once", "--with-research-scheduler"])
    worker_argv = capture[0]
    assert "--once" in worker_argv
    assert "--with-research-scheduler" in worker_argv


def test_start_server_only_does_not_spawn_worker(capture, start_module):
    start_module.main(["--server-only"])
    assert len(capture) == 1
    assert "monitor-server" in capture[0]
    assert "monitor.worker" not in capture[0]
