"""Test configuration shared across the suite."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Ensure the src layout is importable without an editable install.
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test gets a fresh SQLite database and log directory."""
    data = tmp_path / "data"
    logs = tmp_path / "logs"
    data.mkdir()
    logs.mkdir()
    monkeypatch.setenv("MONITOR_DATA_DIR", str(data))
    monkeypatch.setenv("MONITOR_LOG_DIR", str(logs))
    monkeypatch.setenv("MONITOR_LOG_LEVEL", "WARNING")
    monkeypatch.setenv("MONITOR_APPRISE_URLS", "")

    # Reload any cached settings and drop the cached engine/session so a new
    # SQLite file in ``tmp_path`` is picked up.
    from monitor.core.config import get_settings
    from monitor.storage import database as db

    get_settings.cache_clear()
    db._engine = None  # type: ignore[attr-defined]
    db._SessionLocal = None  # type: ignore[attr-defined]

    yield

    db._engine = None  # type: ignore[attr-defined]
    db._SessionLocal = None  # type: ignore[attr-defined]
    get_settings.cache_clear()
