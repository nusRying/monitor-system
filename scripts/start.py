"""Start the worker and dashboard together in the foreground.

Designed for headless / Linux environments where PowerShell is not
available. Uses the existing ``amazon-research`` Conda environment
without creating a new one.

The worker is launched via ``python -m monitor.worker`` so it does
not rely on a console-script entry point that may or may not be
installed.  Pass ``--with-research-scheduler`` to start the
Phase 3B research scheduler inside the worker process; the worker
exposes its own scheduler flag so this is forwarded verbatim.

Usage::

    python scripts/start.py                       # worker + dashboard
    python scripts/start.py --worker-only         # only the worker
    python scripts/start.py --server-only         # only the dashboard
    python scripts/start.py --once                # one-shot poll, then exit
    python scripts/start.py --with-research-scheduler
                                                   # Phase 4A durable scheduler
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_NAME = os.environ.get("MONITOR_ENV_NAME", "amazon-research")


def _spawn(args: list[str]) -> subprocess.Popen:
    return subprocess.Popen(
        ["conda", "run", "-n", ENV_NAME, *args],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )


def main(argv: list[str] | None = None) -> int:
    args = list(argv or [])
    worker_only = "--worker-only" in args
    server_only = "--server-only" in args
    once = "--once" in args
    with_scheduler = "--with-research-scheduler" in args

    procs: list[subprocess.Popen] = []
    if not worker_only:
        print("==> launching dashboard")
        procs.append(_spawn(["monitor-server"]))
    if not server_only:
        worker_args = ["python", "-m", "monitor.worker"]
        if once:
            worker_args.append("--once")
        if with_scheduler:
            worker_args.append("--with-research-scheduler")
        print(
            "==> launching worker (with_research_scheduler=%s, once=%s)"
            % (with_scheduler, once)
        )
        procs.append(_spawn(worker_args))

    stop = False

    def _handle(_signum, _frame):
        nonlocal stop
        stop = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass

    try:
        while not stop and any(p.poll() is None for p in procs):
            time.sleep(0.5)
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
