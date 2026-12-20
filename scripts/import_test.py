"""Verify the scanner imports without hanging."""
import os
import sys
import tempfile
import time

t0 = time.monotonic()

def elapsed(label):
    print(f"{label}: {time.monotonic() - t0:.2f}s", flush=True)

elapsed("start")

tmp = tempfile.mkdtemp(prefix="sec-")
os.environ["MONITOR_DATA_DIR"] = tmp
os.environ["MONITOR_LOG_DIR"] = tmp
os.environ["MONITOR_API_TOKEN"] = ""
os.environ["MONITOR_APPRISE_URLS"] = ""
elapsed("env set")

from monitor.core.config import get_settings
elapsed("after config import")

get_settings.cache_clear()
elapsed("after cache_clear")

from monitor.research.models.scoring import score_equity, EquityInputs
elapsed("after scoring import")

from monitor.research.models.scanner import _new_job_id, scan_one
elapsed("after scanner import")

print("OK", flush=True)
