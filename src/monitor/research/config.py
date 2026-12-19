"""Runtime configuration for the research layer.

Phase 3B additions:

- **Configurable universes.** Stock, ETF and crypto universes are loaded
  from ``monitor_research.yaml`` if present, otherwise the hard-coded
  defaults in :mod:`monitor.research.models.scanner` are used.
- **Scheduler cadence.** Daily / weekly / hourly scan intervals are
  configurable via environment variables and/or the YAML file.
- **Telegram destination resolution.** When ``monitor_apprise_urls``
  contains a ``tgram://`` URL, the research scheduler advertises the
  destination id so daily / weekly reports can be pushed automatically.

The YAML schema is intentionally minimal so a hand-written file remains
auditable.  See ``config/research.example.yaml`` for the canonical
example.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from monitor.core.config import PROJECT_ROOT
from monitor.core.logging import get_logger
from monitor.research.models.scanner import (
    DEFAULT_CRYPTO_UNIVERSE,
    DEFAULT_EQUITY_UNIVERSE,
    DEFAULT_ETF_UNIVERSE,
)

LOG = get_logger(__name__)


CONFIG_PATH = PROJECT_ROOT / "config" / "research.yaml"
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config" / "research.example.yaml"


class ResearchConfigError(RuntimeError):
    """Raised when the YAML config is malformed."""


def _coerce_universe(value) -> List[str]:
    """Coerce a YAML scalar / list / tuple into a list of uppercase symbols."""
    if value is None:
        return []
    if isinstance(value, str):
        # Comma-separated fallback for one-line editing.
        return [s.strip().upper() for s in value.split(",") if s.strip()]
    out: List[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ResearchConfigError(
                f"universe entries must be strings; got {type(item).__name__}: {item!r}"
            )
        s = item.strip().upper()
        if s:
            out.append(s)
    return out


def _coerce_int(value, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ResearchConfigError(f"expected integer; got {value!r}") from exc


def _coerce_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        s = value.strip().lower()
        if s in {"1", "true", "yes", "on"}:
            return True
        if s in {"0", "false", "no", "off"}:
            return False
    raise ResearchConfigError(f"expected boolean; got {value!r}")


def load_research_config(path: Optional[Path] = None) -> Dict:
    """Load the research YAML config (or the defaults if absent).

    Returns a dict with the canonical keys.  Never raises for a missing
    file - returns the hard-coded defaults.  Raises
    :class:`ResearchConfigError` only when the file is present but
    malformed.
    """
    path = path or CONFIG_PATH
    if not path.exists():
        return {
            "universes": {
                "stock": list(DEFAULT_EQUITY_UNIVERSE),
                "etf": list(DEFAULT_ETF_UNIVERSE),
                "crypto": list(DEFAULT_CRYPTO_UNIVERSE),
            },
            "schedule": {
                "daily_hour_utc": 6,
                "weekly_day": 0,  # Monday
                "weekly_hour_utc": 6,
                "telegram_enabled": True,
            },
            "scanner": {
                "min_history_bars": 250,
                "crypto_min_history_bars": 90,
            },
        }
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ResearchConfigError(f"research config at {path} is not valid YAML: {exc}") from exc
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ResearchConfigError(
            f"research config at {path} must be a YAML mapping; got {type(raw).__name__}"
        )

    universes = raw.get("universes") or {}
    if not isinstance(universes, dict):
        raise ResearchConfigError("'universes' must be a YAML mapping")

    out_universes: Dict[str, List[str]] = {}
    for kind in ("stock", "etf", "crypto"):
        try:
            out_universes[kind] = _coerce_universe(universes.get(kind))
        except ResearchConfigError:
            raise
        # Fall back to the in-code defaults if the YAML left the slot empty.
        if not out_universes[kind]:
            if kind == "stock":
                out_universes[kind] = list(DEFAULT_EQUITY_UNIVERSE)
            elif kind == "etf":
                out_universes[kind] = list(DEFAULT_ETF_UNIVERSE)
            else:
                out_universes[kind] = list(DEFAULT_CRYPTO_UNIVERSE)

    schedule = raw.get("schedule") or {}
    if not isinstance(schedule, dict):
        raise ResearchConfigError("'schedule' must be a YAML mapping")
    out_schedule = {
        "daily_hour_utc": _coerce_int(schedule.get("daily_hour_utc"), 6),
        "weekly_day": _coerce_int(schedule.get("weekly_day"), 0),
        "weekly_hour_utc": _coerce_int(schedule.get("weekly_hour_utc"), 6),
        "telegram_enabled": _coerce_bool(schedule.get("telegram_enabled"), True),
    }

    scanner = raw.get("scanner") or {}
    if not isinstance(scanner, dict):
        raise ResearchConfigError("'scanner' must be a YAML mapping")
    out_scanner = {
        "min_history_bars": _coerce_int(scanner.get("min_history_bars"), 250),
        "crypto_min_history_bars": _coerce_int(scanner.get("crypto_min_history_bars"), 90),
    }

    return {
        "universes": out_universes,
        "schedule": out_schedule,
        "scanner": out_scanner,
    }


# Keep the dataclass substitution slot clean; no actual dataclass is
# introduced at module load to avoid a circular import on the project
# root package's ``__init__`` time.


@lru_cache(maxsize=1)
def get_research_config() -> Dict:
    """Return a cached :func:`load_research_config` result.

    Tests can invalidate the cache with :func:`reload_research_config`.
    """
    return load_research_config()


def reload_research_config() -> Dict:
    """Invalidate the cache and re-read from disk."""
    get_research_config.cache_clear()
    return get_research_config()


def universes_for(asset_kind: str) -> List[str]:
    """Return the configured universe for ``asset_kind`` ("stock" / "etf" / "crypto")."""
    cfg = get_research_config()
    return list(cfg["universes"].get(asset_kind, []))


def schedule_for() -> Dict:
    """Return the configured schedule dict."""
    cfg = get_research_config()
    return dict(cfg["schedule"])


def scanner_settings() -> Dict:
    """Return the configured scanner dict."""
    cfg = get_research_config()
    return dict(cfg["scanner"])


# ---------------------------------------------------------------------------
# Environment overrides - take precedence over the YAML file so operators
# can swap universes on the fly without rewriting the file.
# ---------------------------------------------------------------------------


def _env_universe(var_name: str) -> Optional[List[str]]:
    raw = os.environ.get(var_name)
    if not raw:
        return None
    return [s.strip().upper() for s in raw.split(",") if s.strip()]


def effective_universes() -> Dict[str, List[str]]:
    """Return the effective universe, honouring env-var overrides."""
    cfg = get_research_config()
    universes = dict(cfg["universes"])
    for var, kind in (
        ("MONITOR_RESEARCH_STOCK_UNIVERSE", "stock"),
        ("MONITOR_RESEARCH_ETF_UNIVERSE", "etf"),
        ("MONITOR_RESEARCH_CRYPTO_UNIVERSE", "crypto"),
    ):
        env_value = _env_universe(var)
        if env_value is not None:
            universes[kind] = env_value
    return universes


__all__ = [
    "CONFIG_PATH",
    "EXAMPLE_CONFIG_PATH",
    "ResearchConfigError",
    "effective_universes",
    "get_research_config",
    "load_research_config",
    "reload_research_config",
    "schedule_for",
    "scanner_settings",
    "universes_for",
]
