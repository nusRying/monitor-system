"""Run the FastAPI dashboard (uvicorn)."""

from __future__ import annotations

import uvicorn

from monitor.core.config import get_settings
from monitor.core.logging import configure_logging


def main() -> None:
    configure_logging()
    settings = get_settings()
    uvicorn.run(
        "monitor.dashboard.server:app",
        host=settings.monitor_dashboard_host,
        port=settings.monitor_dashboard_port,
        reload=False,
        log_config=None,
    )


if __name__ == "__main__":
    main()
