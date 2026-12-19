"""Smoke test that mimics a fresh Git checkout.

We spawn a subprocess that imports the package without the project's
``tests/`` conftest on the path. If the import fails, the package is not
shipping a complete, importable surface.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"


def test_package_imports_without_conftest():
    """A fresh subprocess must be able to import every public module."""
    script = (
        "import sys; sys.path.insert(0, r'%s'); "
        "import monitor, monitor.core, monitor.providers, monitor.storage, "
        "monitor.notifications, monitor.analysis, monitor.dashboard, monitor.worker, "
        "monitor.cli; print('OK')"
    ) % str(SRC).replace("\\", "/")
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        "clean-import failed: stdout=%s stderr=%s" % (result.stdout, result.stderr)
    )
    assert "OK" in result.stdout
