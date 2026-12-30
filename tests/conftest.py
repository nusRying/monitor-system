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
    monkeypatch.setenv("MONITOR_API_TOKEN", "")
    monkeypatch.setenv("MONITOR_DASHBOARD_HOST", "127.0.0.1")
    monkeypatch.setenv("MONITOR_DASHBOARD_PORT", "0")  # unused in tests
    monkeypatch.setenv("MONITOR_ALERT_COOLDOWN_SECONDS", "0")
    # Both poll/tick intervals are small in tests so the dispatcher
    # loop exits quickly between rounds.
    monkeypatch.setenv("MONITOR_POLL_INTERVAL_SECONDS", "1")
    monkeypatch.setenv("MONITOR_TICK_INTERVAL_SECONDS", "1")

    # Reload any cached settings and drop the cached engine/session so a
    # new SQLite file in ``tmp_path`` is picked up.
    from monitor.core.config import get_settings
    from monitor.storage import database as db

    get_settings.cache_clear()
    db.reset_engine()
    yield
    db.reset_engine()
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _patch_registry(monkeypatch: pytest.MonkeyPatch):
    """Replace the provider registry with deterministic mock providers by
    default so unit tests never hit the network.

    Tests that need a real provider can monkeypatch again inside the test
    body; pytest applies the test-body patch last.
    """
    from monitor.core.types import AssetKind
    from monitor.providers import base as base_mod
    from monitor.providers import registry as reg_mod

    class FakeProvider(base_mod.MarketDataProvider):
        name = "fake"

        def supported_kinds(self):
            return (AssetKind.STOCK, AssetKind.ETF, AssetKind.CRYPTO)

        def get_quote(self, symbol, kind):
            from datetime import datetime, timezone

            return base_mod.Quote(
                symbol=symbol.upper(),
                asset_kind=kind,
                price=100.0,
                currency="USD",
                timestamp=datetime.now(timezone.utc),
                source=self.name,
                data_kind="live",
            )

        def get_history(self, symbol, kind, *, range_="1mo", interval="1d"):
            import pandas as pd

            idx = pd.date_range("2025-01-01", periods=2, freq="D")
            return pd.DataFrame(
                {
                    "open": [1.0, 1.4],
                    "high": [1.5, 1.6],
                    "low": [0.9, 1.3],
                    "close": [1.4, 1.5],
                    "volume": [10.0, 11.0],
                },
                index=idx,
            )

    class FakeRegistry:
        def for_kind(self, kind, name=None):
            return FakeProvider()

    monkeypatch.setattr(reg_mod, "ProviderRegistry", FakeRegistry)
    yield


@pytest.fixture()
def fresh_db():
    """Re-initialize the storage layer with an empty schema."""
    from monitor.storage import database as db

    db.reset_engine()
    db.engine()
    return db


@pytest.fixture()
def fake_quote_factory():
    """Returns a callable that builds a canonical Quote."""

    def _make(
        symbol: str,
        price: float,
        *,
        kind=None,
        currency: str = "USD",
        timestamp=None,
        data_kind: str = "live",
        source: str = "fake",
        change_percent: float | None = None,
    ):
        from datetime import datetime, timezone

        from monitor.core.types import AssetKind
        from monitor.providers.base import Quote

        return Quote(
            symbol=symbol.upper(),
            asset_kind=kind or AssetKind.STOCK,
            price=price,
            currency=currency,
            timestamp=timestamp or datetime.now(timezone.utc),
            source=source,
            data_kind=data_kind,
            change_percent=change_percent,
        )

    return _make
