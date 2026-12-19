"""Persistence layer (SQLite via SQLAlchemy).

Exposes the schema models and the helpers in :mod:`monitor.storage.database`.
"""

from monitor.storage.database import (
    AlertValidationError,
    WorkerLock,
    enqueue_notification,
    list_recent_notifications,
    mark_notification_delivered,
    mark_notification_failed,
    claim_pending_notifications,
)
from monitor.storage.models import (
    SCHEMA_VERSION,
    AlertEvent,
    AlertRule,
    Base,
    NotificationOutbox,
    PortfolioPosition,
    QuoteCache,
    SchemaMeta,
    WatchlistItem,
    WorkerHeartbeat,
)

__all__ = [
    "SCHEMA_VERSION",
    "AlertEvent",
    "AlertRule",
    "AlertValidationError",
    "Base",
    "NotificationOutbox",
    "PortfolioPosition",
    "QuoteCache",
    "SchemaMeta",
    "WatchlistItem",
    "WorkerHeartbeat",
    "WorkerLock",
    "claim_pending_notifications",
    "enqueue_notification",
    "list_recent_notifications",
    "mark_notification_delivered",
    "mark_notification_failed",
]
