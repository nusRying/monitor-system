import os
import tempfile
import sys
import time

sys.stdout.reconfigure(line_buffering=True)

t0 = time.monotonic()
def elapsed(label):
    print(f"{label}: {time.monotonic() - t0:.2f}s", flush=True)

elapsed("start")

tmp = tempfile.mkdtemp()
os.environ["MONITOR_DATA_DIR"] = tmp
os.environ["MONITOR_LOG_DIR"] = tmp

from monitor.research.models.scoring import EquityInputs, score_equity
from monitor.storage import database as db
from datetime import datetime, timezone

elapsed("after imports")
now = datetime.now(timezone.utc)
inputs = EquityInputs(
    trailing_pe=12.0, metrics_as_of=now,
)
score = score_equity("AAPL", inputs, now=now)
elapsed("after score")
snap = db.record_research_snapshot(score=score)
elapsed("after record")
print(f"snap.id={snap.id}", flush=True)
