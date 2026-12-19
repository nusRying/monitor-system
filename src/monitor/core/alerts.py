"""Alert evaluation logic.

Two alert kinds are supported in v0.1:
- ``price_above`` / ``price_below``     : simple price thresholds.
- ``percent_change`` (over a session)  : compare against last poll.

Cooldown is enforced via :func:`storage.database.update_alert_state` and
``AlertRule.last_fired_at`` to avoid duplicate notifications.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional

from monitor.core.config import get_settings
from monitor.core.logging import get_logger
from monitor.providers.base import Quote
from monitor.storage import database as db
from monitor.storage.models import AlertRule

LOG = get_logger(__name__)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Treat naive datetimes as UTC so subtraction never raises."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


@dataclass
class AlertDecision:
    alert_id: int
    symbol: str
    fired: bool
    price: float
    threshold: float
    direction: str
    kind: str
    message: str


def evaluate_alerts(quotes_by_symbol, prev_prices: dict) -> List[AlertDecision]:
    """Return one :class:`AlertDecision` per active alert.

    ``quotes_by_symbol`` maps ``symbol.upper() -> Quote``.
    ``prev_prices`` maps ``symbol.upper() -> last_seen_price`` (may be missing).
    """
    decisions: List[AlertDecision] = []
    cooldown = get_settings().monitor_alert_cooldown_seconds
    now = datetime.now(timezone.utc)

    for rule in db.list_alerts(enabled_only=True):
        sym = rule.item.symbol.upper()
        quote = quotes_by_symbol.get(sym)
        if quote is None:
            continue

        fired, message = _evaluate_rule(rule, quote, prev_prices.get(sym))
        if not fired:
            continue

        if rule.last_fired_at is not None:
            age = (now - _aware(rule.last_fired_at)).total_seconds()
            if age < cooldown:
                LOG.debug(
                    "alert.cooldown symbol=%s age=%.1fs cooldown=%ss",
                    sym,
                    age,
                    cooldown,
                )
                continue

        decisions.append(
            AlertDecision(
                alert_id=rule.id,
                symbol=sym,
                fired=True,
                price=float(quote.price),
                threshold=float(rule.threshold),
                direction=rule.direction,
                kind=rule.kind,
                message=message,
            )
        )

    return decisions


def _evaluate_rule(rule: AlertRule, quote: Quote, prev_price: Optional[float]):
    kind = rule.kind
    price = float(quote.price)
    threshold = float(rule.threshold)

    if kind in {"price_above", "price_below"}:
        direction = rule.direction or ("above" if kind == "price_above" else "below")
        if direction == "above" and price >= threshold:
            return True, f"{quote.symbol} price {price:.4f} crossed above {threshold:.4f}"
        if direction == "below" and price <= threshold:
            return True, f"{quote.symbol} price {price:.4f} crossed below {threshold:.4f}"
        return False, ""

    if kind == "percent_change":
        if prev_price is None or prev_price == 0:
            return False, ""
        change_pct = (price - prev_price) / prev_price * 100.0
        direction = rule.direction or ("up" if threshold >= 0 else "down")
        if direction == "up" and change_pct >= abs(threshold):
            return True, f"{quote.symbol} up {change_pct:.2f}% (threshold {threshold:.2f}%)"
        if direction == "down" and change_pct <= -abs(threshold):
            return True, f"{quote.symbol} down {change_pct:.2f}% (threshold -{abs(threshold):.2f}%)"
        return False, ""

    LOG.warning("alert.unknown_kind rule_id=%s kind=%s", rule.id, kind)
    return False, ""


def commit_alert(decision: AlertDecision) -> int:
    """Persist a fired decision and return its event id."""
    event = db.record_alert_event(
        decision.alert_id, decision.symbol, decision.price, decision.message
    )
    db.update_alert_state(
        decision.alert_id, last_fired_at=datetime.now(timezone.utc), last_value=decision.price
    )
    return event.id
