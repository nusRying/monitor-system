"""Structured logging configuration shared across the application."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from pythonjsonlogger import jsonlogger

from monitor.core.config import get_settings


_CONFIGURED = False


def configure_logging(force: bool = False) -> None:
    """Configure root logging once.

    Writes to stdout (human-readable) and to a rotating file under
    ``logs/`` (JSON, structured for downstream tooling).
    """
    global _CONFIGURED
    if _CONFIGURED and not force:
        return

    settings = get_settings()
    log_dir: Path = settings.monitor_log_dir
    log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)

    root.setLevel(getattr(logging, settings.monitor_log_level, logging.INFO))

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s :: %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    root.addHandler(console)

    file_handler = RotatingFileHandler(
        log_dir / "monitor.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(jsonlogger.JsonFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root.addHandler(file_handler)

    # Quieten noisy third-party loggers.
    for noisy in ("urllib3", "httpx", "requests", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    configure_logging()
    return logging.getLogger(name)
