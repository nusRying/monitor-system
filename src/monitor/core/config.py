"""Runtime configuration loaded from environment variables / .env files.

Centralises every tunable knob so individual modules never read os.environ directly.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import List, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    """Strongly-typed runtime settings.

    Reads from a ``.env`` file if present, otherwise from the process environment.
    """

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    monitor_env: str = "development"
    monitor_log_level: str = "INFO"
    monitor_data_dir: Path = PROJECT_ROOT / "data"
    monitor_log_dir: Path = PROJECT_ROOT / "logs"

    monitor_poll_interval_seconds: int = 60
    monitor_tick_interval_seconds: int = 10
    monitor_tick_batch: int = 5

    monitor_dashboard_host: str = "127.0.0.1"
    monitor_dashboard_port: int = 8765
    monitor_api_token: Optional[str] = None

    monitor_stock_provider: str = "yahoo"
    monitor_crypto_provider: str = "coingecko"

    alpha_vantage_api_key: Optional[str] = None
    finnhub_api_key: Optional[str] = None
    polygon_api_key: Optional[str] = None

    monitor_apprise_urls: str = ""
    monitor_alert_cooldown_seconds: int = 900

    @field_validator("monitor_log_level")
    @classmethod
    def _normalise_log_level(cls, value: str) -> str:
        return value.upper()

    @property
    def apprise_url_list(self) -> List[str]:
        return [u.strip() for u in self.monitor_apprise_urls.split(",") if u.strip()]

    @property
    def database_url(self) -> str:
        self.monitor_data_dir.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{(self.monitor_data_dir / 'monitor.sqlite').as_posix()}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
