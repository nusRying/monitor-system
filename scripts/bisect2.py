import os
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
elapsed("env")
import pandas as pd
elapsed("pd")
from unittest.mock import patch
elapsed("mock")
from monitor.providers import registry as reg_mod
from monitor.providers import base as base_mod
from monitor.core.types import AssetKind
elapsed("after types")
from monitor.research.models.scanner import scan_universe
elapsed("after scanner")
print("OK", flush=True)
