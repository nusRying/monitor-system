"""Alert evaluation with crossing detection, one-time/recurring modes and
rearm on reset.

Crossing semantics
------------------
A *price_above* rule fires when ``prev < threshold and current >= threshold``
(or, on the very first observation after creation, when ``current >= threshold
and notify_on_create`` is set). Once fired, ``armed`` flips to False until the
condition *resets*, i.e. ``current < threshold`` (for above) or
``current > threshold`` (for below). At that point ``armed`` is restored and
the next crossing can fire again.

The same pattern handles ``percent_change``: the rule fires when the
*delta over the configured period* crosses the threshold.

Only ``live`` / ``delayed`` quotes with a usable, finite, non-stale price
are eligible for actionable alerts. ``last_known_good``, ``historical``,
``unavailable`` and ``demo`` quotes never fire alerts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from monitor.core.config import get_settings
from monitor.core.logging import get_logger
from monitor.providers.base import Quote, is_quote_fresh
from monitor.storage import database as db
from monitor.storage.models import AlertRule

LOG = get_logger(__name__)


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
    source: str
    data_kind: str
    quote_timestamp: datetime
    cross_state: str  # "fired" | "reset" | "noop"
    fingerprint: str


def evaluate_alerts(
    quotes_by_symbol: Dict[str, Quote],
    prev_prices: Dict[str, float],
) -> List[AlertDecision]:
    """Evaluate every enabled alert against the freshest quote per symbol.

    Returns the list of *fired* decisions. Reset transitions are recorded
    in-place via :func:`db.mark_alert_reset` so they survive restarts.
    """
    decisions: List[AlertDecision] = []
    cooldown = get_settings().monitor_alert_cooldown_seconds
    now = datetime.now(timezone.utc)

    for rule in db.list_alerts(enabled_only=True):
        sym = rule.item.symbol.upper()
        quote = quotes_by_symbol.get(sym)
        if quote is None:
            continue

        decision = _evaluate_rule(rule, quote, prev_prices.get(sym), now)
        if decision.cross_state == "reset":
            # Persist the reset so the next crossing is armed.
            db.mark_alert_reset(rule.id, quote.price)
        if not decision.fired:
            continue

        # Cooldown prevents duplicate notifications for the same rule.
        if rule.last_fired_at is not None:
            last = _aware(rule.last_fired_at)
            if last and (now - last).total_seconds() < cooldown:
                LOG.debug(
                    "alert.cooldown symbol=%s age=%.1fs cooldown=%ss",
                    sym,
                    (now - last).total_seconds(),
                    cooldown,
                )
                continue

        decisions.append(decision)

    return decisions


# ---------------------------------------------------------------------------
# Per-rule logic
# ---------------------------------------------------------------------------


def _evaluate_rule(
    rule: AlertRule,
    quote: Quote,
    prev_price: Optional[float],
    now: datetime,
) -> AlertDecision:
    """Return a decision; ``fired=True`` only when the rule should emit."""
    sym = quote.symbol.upper()
    price = float(quote.price)
    threshold = float(rule.threshold)
    direction = (rule.direction or "above").lower()

    # Only actionable alerts come from fresh, valid, live-or-delayed quotes.
    actionable = _is_actionable(quote, now)

    fired = False
    cross_state = "noop"
    message = ""

    if rule.kind in {"price_above", "price_below"}:
        if not actionable:
            return _noop(rule, quote)

        above_target = direction == "above"
        if rule.kind == "price_above":
            triggered = price >= threshold if above_target else price <= threshold
        else:
            triggered = price <= threshold if direction == "below" else price >= threshold

        # Edge-triggered: only fire on a transition into the triggered state.
        if triggered and rule.armed:
            fired = True
            cross_state = "fired"
            verb = "crossed above" if direction == "above" else "crossed below"
            message = f"{sym} {verb} {threshold:.4f} (now {price:.4f})"
        elif not triggered:
            # Condition has reset -> re-arm.
            if not rule.armed:
                cross_state = "reset"

    elif rule.kind == "percent_change":
        period = rule.period_seconds or 3600
        # If we don't have a previous quote we cannot compute a change; skip
        # unless notify_on_create is set (then we still don't fire because
        # there's no prior baseline).
        if prev_price is None or prev_price <= 0 or not actionable:
            return _noop(rule, quote)

        change_pct = (price - prev_price) / prev_price * 100.0
        if direction == "up":
            triggered = change_pct >= abs(threshold)
        elif direction == "down":
            triggered = change_pct <= -abs(threshold)
        else:
            triggered = abs(change_pct) >= abs(threshold)

        if triggered and rule.armed:
            fired = True
            cross_state = "fired"
            sign = "+" if change_pct >= 0 else ""
            message = f"{sym} moved {sign}{change_pct:.2f}% over {period}s (threshold {threshold:.2f}%)"
        elif not triggered:
            if not rule.armed:
                cross_state = "reset"

    if not fired and cross_state == "noop":
        return _noop(rule, quote)

    return AlertDecision(
        alert_id=rule.id,
        symbol=sym,
        fired=fired,
        price=price,
        threshold=threshold,
        direction=direction,
        kind=rule.kind,
        message=message,
        source=quote.source,
        data_kind=quote.data_kind,
        quote_timestamp=quote.timestamp or now,
        cross_state=cross_state,
        fingerprint=_fingerprint(rule.id, price, quote),
    )


def _noop(rule: AlertRule, quote: Quote) -> AlertDecision:
    return AlertDecision(
        alert_id=rule.id,
        symbol=quote.symbol.upper(),
        fired=False,
        price=float(quote.price),
        threshold=float(rule.threshold),
        direction=rule.direction,
        kind=rule.kind,
        message="",
        source=quote.source,
        data_kind=quote.data_kind,
        quote_timestamp=quote.timestamp or datetime.now(timezone.utc),
        cross_state="noop",
        fingerprint="",
    )


def _is_actionable(quote: Quote, now: datetime) -> bool:
    if quote.data_kind not in {"live", "delayed"}:
        return False
    if not quote.is_valid_price():
        return False
    if not is_quote_fresh(quote, now=now):
        return False
    return True


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _fingerprint(alert_id: int, price: float, quote: Quote) -> str:
    """Stable id for dedup; rounds price to 4 dp so sub-cent noise doesn't
    create duplicate alert events."""
    bucket = round(price, 4)
    ts = (quote.timestamp or datetime.now(timezone.utc)).isoformat()
    return f"{alert_id}|{quote.source}|{quote.data_kind}|{ts}|{bucket}"
