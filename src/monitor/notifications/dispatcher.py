"""Notification dispatcher built on Apprise.

Apprise supports ~100 targets (Telegram, Discord, Slack, email, push, etc.)
via a single URL schema; that lets users plug in whichever channel they
already operate without us shipping a custom HTTP client per vendor.

If no URLs are configured, notifications are silently skipped (logged at
``DEBUG``) so dev environments still work without real channels.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional

import apprise

from monitor.core.config import get_settings
from monitor.core.logging import get_logger

LOG = get_logger(__name__)


@dataclass(frozen=True)
class NotificationResult:
    target: str
    success: bool
    error: Optional[str] = None


class NotificationDispatcher:
    def __init__(self, urls: Optional[Iterable[str]] = None) -> None:
        self._urls: List[str] = list(urls) if urls is not None else get_settings().apprise_url_list
        self._apprise = apprise.Apprise()
        for url in self._urls:
            try:
                self._apprise.add(url)
            except Exception as exc:  # noqa: BLE001 - apprise raises stringy errors
                LOG.warning("notify.url.invalid url=%s err=%s", url, exc)

    @property
    def has_targets(self) -> bool:
        return bool(self._apprise)

    def notify(self, title: str, body: str) -> List[NotificationResult]:
        if not self.has_targets:
            LOG.debug("notify.skip reason=no_targets title=%s", title)
            return []
        results: List[NotificationResult] = []
        for url in self._urls:
            single = apprise.Apprise()
            try:
                single.add(url)
            except Exception:  # noqa: BLE001
                results.append(NotificationResult(target=url, success=False, error="invalid url"))
                continue
            ok = single.notify(title=title, body=body)
            results.append(NotificationResult(target=url, success=bool(ok)))
            LOG.info("notify.sent target=%s ok=%s title=%s", _redact(url), ok, title)
        return results


def _redact(url: str) -> str:
    """Hide credentials inside a target URL when logging.

    Apprise URLs typically follow one of:
      - ``scheme://user:secret@host/...`` (HTTP basic)
      - ``scheme://token/...``             (e.g. ``tgram://<bot_token>/<chat_id>``)

    We always keep the scheme; anything past the first ``://`` is replaced
    with ``***`` unless it can be proven to contain no secret material.
    """
    if "://" not in url:
        return "***"
    scheme, _rest = url.split("://", 1)
    return f"{scheme}://***"
