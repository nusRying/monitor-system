"""Notification dispatcher built on Apprise.

Phase 2B changes vs. Phase 2A:

- The dispatcher never stores, logs or returns a raw Apprise URL. Each
  configured URL is reduced to a non-sensitive ``Destination``
  identifier (scheme + a few non-secret hints) and an opaque
  ``destination_id`` that the rest of the codebase stores / returns.
- The ``NotificationDispatcher.__init__`` exception path no longer leaks
  the original URL: it logs only the scheme + destination_id and stores
  the redacted reason.
- The dispatcher surfaces a per-destination list of
  ``NotificationResult`` rows whose ``target`` field is the redacted
  destination_id, never the URL.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Iterable, List, Optional

import apprise

from monitor.core.config import get_settings
from monitor.core.logging import get_logger

LOG = get_logger(__name__)


# ---------------------------------------------------------------------------
# Destination identifiers (non-sensitive)
# ---------------------------------------------------------------------------


def _safe_error_message(message: str) -> str:
    """Scrub likely-credential substrings from error messages before logging.

    Redacts:
      - ``token=...``, ``secret=...``, ``password=...``, ``apikey=...``,
        ``api_key=...`` value tokens.
      - any ``scheme://...`` URL down to ``scheme://***`` so an upstream
        exception that echoes the configured Telegram / Discord / SMTP
        URL never leaks the bot token.
      - Telegram bot-token-shaped substrings
        (``<digits>:<long alphanumeric>``) even when embedded in
        non-URL error messages.
    """
    if not message:
        return ""
    import re

    scrubbed = message
    pattern = re.compile(
        r"(token|secret|password|apikey|api_key)\s*=\s*([^\s,&;]+)",
        flags=re.IGNORECASE,
    )
    scrubbed = pattern.sub(lambda m: f"{m.group(1)}=***", scrubbed)

    # Redact any ``scheme://...`` URL (Apprise-style and otherwise).
    url_pattern = re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*)://[^\s,;]+")
    scrubbed = url_pattern.sub(lambda m: f"{m.group(1)}://***", scrubbed)

    # Redact Telegram bot tokens (``<digits>:<alphanumeric>`` >= 35 chars).
    tg_pattern = re.compile(r"\b\d{6,}:[A-Za-z0-9_\-]{20,}\b")
    scrubbed = tg_pattern.sub("telegram:bot:***", scrubbed)
    return scrubbed


@dataclass(frozen=True)
class Destination:
    """A single configured notification target.

    ``url_id`` is an opaque, non-reversible identifier (``scheme:kind:hash``)
    that the dashboard / outbox / logs may safely display. ``url`` is the
    sensitive Apprise URL and **must never be logged, returned or
    persisted**.
    """

    url_id: str
    scheme: str
    label: str
    url: str = field(repr=False)

    @classmethod
    def from_url(cls, url: str) -> "Destination":
        scheme, rest = (url.split("://", 1) + [""])[:2]
        # A short, non-reversible label derived from the rest of the URL.
        # We hash the userinfo + host part so repeated destinations get
        # the same id (good for outbox dedup) without leaking the
        # original secret.
        digest = hashlib.sha256(rest.encode("utf-8")).hexdigest()[:10]
        kind = _kind_for_scheme(scheme)
        url_id = f"{scheme}:{kind}:{digest}"
        return cls(url_id=url_id, scheme=scheme, label=kind, url=url)


def _kind_for_scheme(scheme: str) -> str:
    mapping = {
        "tgram": "telegram",
        "telegram": "telegram",
        "discord": "discord",
        "slack": "slack",
        "mailtos": "email",
        "mailto": "email",
        "json": "webhook",
        "xml": "webhook",
        "pushover": "pushover",
    }
    return mapping.get(scheme.lower(), "channel")


# ---------------------------------------------------------------------------
# Result + dispatcher
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NotificationResult:
    target: str  # non-sensitive destination_id
    success: bool
    error: Optional[str] = None


class NotificationDispatcher:
    def __init__(self, urls: Optional[Iterable[str]] = None) -> None:
        raw_urls = list(urls) if urls is not None else get_settings().apprise_url_list
        self._destinations: List[Destination] = []
        for url in raw_urls:
            try:
                self._destinations.append(Destination.from_url(url))
            except Exception as exc:  # noqa: BLE001
                # Never include the URL in the log; just the scheme and
                # the high-level reason.
                scheme = url.split("://", 1)[0] if "://" in url else "?"
                LOG.warning(
                    "notify.url.invalid scheme=%s reason=%s",
                    scheme,
                    _safe_error_message(str(exc)),
                )
        self._apprise = apprise.Apprise()
        for dest in self._destinations:
            try:
                self._apprise.add(dest.url)
            except Exception:  # noqa: BLE001
                LOG.warning("notify.url.add.failed destination_id=%s", dest.url_id)

    @property
    def has_targets(self) -> bool:
        return bool(self._destinations)

    @property
    def destinations(self) -> List[Destination]:
        return list(self._destinations)

    def notify(self, title: str, body: str) -> List[NotificationResult]:
        if not self._destinations:
            LOG.debug("notify.skip reason=no_targets title=%s", title)
            return []
        results: List[NotificationResult] = []
        for dest in self._destinations:
            results.append(self._send_one(dest, title, body))
        return results

    def notify_one(
        self, destination_id: str, title: str, body: str
    ) -> Optional[NotificationResult]:
        """Send a single notification to a single, designated destination.

        Returns ``None`` when ``destination_id`` is not one of the
        configured destinations (caller should treat that as a
        permanent configuration error rather than retrying).
        """
        dest = next((d for d in self._destinations if d.url_id == destination_id), None)
        if dest is None:
            LOG.error(
                "notify.unknown_destination destination_id=%s known=%s",
                destination_id,
                [d.url_id for d in self._destinations],
            )
            return None
        return self._send_one(dest, title, body)

    def _send_one(
        self, dest: "Destination", title: str, body: str
    ) -> NotificationResult:
        apprise_client = apprise.Apprise()
        try:
            apprise_client.add(dest.url)
        except Exception as exc:  # noqa: BLE001
            LOG.warning(
                "notify.init.failed destination_id=%s err=%s",
                dest.url_id,
                _safe_error_message(str(exc)),
            )
            return NotificationResult(
                target=dest.url_id, success=False, error=_safe_error_message(str(exc))
            )
        try:
            ok = apprise_client.notify(title=title, body=body)
        except Exception as exc:  # noqa: BLE001
            LOG.warning(
                "notify.send.error destination_id=%s err=%s",
                dest.url_id,
                _safe_error_message(str(exc)),
            )
            return NotificationResult(
                target=dest.url_id, success=False, error=_safe_error_message(str(exc))
            )
        LOG.info("notify.sent destination_id=%s ok=%s", dest.url_id, ok)
        return NotificationResult(target=dest.url_id, success=bool(ok))


__all__ = ["Destination", "NotificationDispatcher", "NotificationResult"]
