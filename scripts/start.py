"""Start the worker and dashboard together in the foreground.

Designed for headless / Linux environments where PowerShell is not
available. Uses the existing ``amazon-research`` Conda environment
without creating a new one.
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
    worker_only = "--worker-only" in (argv or [])
    server_only = "--server-only" in (argv or [])
    once = "--once" in (argv or [])

    procs: list[subprocess.Popen] = []
    if not worker_only:
        print("==> launching dashboard")
        procs.append(_spawn(["monitor-server"]))
    if not server_only:
        args = ["monitor-worker"]
        if once:
            args.append("--once")
        print("==> launching worker")
        procs.append(_spawn(args))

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
