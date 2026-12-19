"""Notification-dispatcher tests.

Phase 2B focuses on:

- No raw Apprise URL is ever logged, returned, stored or surfaced to
  the caller. The safe ``destination_id`` is everywhere instead.
- The ``__init__`` exception path does not leak the URL.
- Failed deliveries preserve only non-sensitive error context.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from monitor.notifications.dispatcher import (
    Destination,
    NotificationDispatcher,
    NotificationResult,
    _safe_error_message,
)


TOKEN = "123456789:AAH-secret-token-here"


def test_dispatcher_without_targets():
    d = NotificationDispatcher(urls=[])
    assert d.has_targets is False
    assert d.notify("hi", "there") == []
    assert d.destinations == []


def test_destination_id_is_not_reversible():
    dest = Destination.from_url(f"tgram://{TOKEN}/987654321")
    assert TOKEN not in dest.url_id
    # The url_id is opaque and starts with the URL scheme (tgram) followed
    # by the resolved human-readable channel ("telegram").
    assert dest.url_id.startswith("tgram:telegram:")
    assert dest.url == f"tgram://{TOKEN}/987654321"  # only kept in memory


def test_dispatcher_logs_redaction_no_token_in_logs(caplog):
    fake = MagicMock()
    fake.notify.return_value = True
    with caplog.at_level(logging.WARNING):
        with patch("monitor.notifications.dispatcher.apprise.Apprise", return_value=fake):
            d = NotificationDispatcher(urls=[f"tgram://{TOKEN}/987654321"])
            result = d.notify("title", "body")
    log_text = caplog.text
    assert TOKEN not in log_text
    # target is the safe destination_id; never the URL.
    assert result[0].target.startswith("tgram:telegram:")
    # The full URL must not be present in the result target either.
    assert TOKEN not in result[0].target


def test_dispatcher_init_exception_does_not_leak_url(caplog):
    """Even when Apprise raises while adding a URL, the URL is not logged."""
    fake = MagicMock()
    fake.add.side_effect = RuntimeError(f"upstream error: {TOKEN} leaked")
    fake.notify.return_value = False
    with caplog.at_level(logging.WARNING):
        with patch("monitor.notifications.dispatcher.apprise.Apprise", return_value=fake):
            d = NotificationDispatcher(urls=[f"tgram://{TOKEN}/123"])
            d.notify("title", "body")
    assert TOKEN not in caplog.text
    # Destination is still configured (URL parsed successfully) but the
    # notify call short-circuits with a sanitised error.
    assert d.has_targets is True


def test_dispatcher_does_not_expose_url_in_result(caplog):
    fake = MagicMock()
    fake.notify.side_effect = RuntimeError(f"network failure token={TOKEN}")
    with caplog.at_level(logging.WARNING):
        with patch("monitor.notifications.dispatcher.apprise.Apprise", return_value=fake):
            d = NotificationDispatcher(urls=[f"tgram://{TOKEN}/123"])
            results = d.notify("title", "body")
    assert results
    for r in results:
        assert TOKEN not in r.target
        if r.error:
            assert TOKEN not in r.error


def test_safe_error_message_redacts_known_patterns():
    raw = "auth failed token=ABCDEF123 password=hunter2 other=ok"
    out = _safe_error_message(raw)
    assert "ABCDEF123" not in out
    assert "hunter2" not in out
    assert "other=ok" in out


def test_multiple_destinations_have_distinct_ids():
    d1 = Destination.from_url(f"tgram://{TOKEN}/111")
    d2 = Destination.from_url(f"tgram://{TOKEN}/222")
    assert d1.url_id != d2.url_id
