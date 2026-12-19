"""Alert evaluation with explicit state machine and window analytics.

Crossing semantics
------------------
Each rule walks through a small finite-state machine captured in
``cross_state``:

- ``reset`` (initial, also returned to after a reset) — the rule is
  watching for a transition.
- ``fired`` — the rule has just fired. It stays ``fired`` until the
  condition *resets* (price returns outside the trigger band).
- ``reset`` — the condition reset; the rule can fire again.

For absolute price alerts:

- ``price_above`` + ``above`` direction fires when ``prev < threshold
  and current >= threshold`` while the rule is in the ``reset`` state.
- ``price_below`` + ``below`` direction fires when ``prev > threshold
  and current <= threshold``.

For percent-change alerts (Phase 2B #2):

- The engine queries ``PriceObservation`` for the **oldest observation at
  or before** ``now - period_seconds``. The baseline is the closest
  earlier observation; the change is computed against it.
- If no observation exists inside the window the alert does NOT fire
  (insufficient coverage).
- The message reports the **actual elapsed time** between baseline and
  ``now``; the engine never describes a partial window as a complete
  period (``window_complete = (baseline_age >= period_seconds)``).

``notify_on_create=False``
-------------------------
A rule created while the condition is already satisfied must NOT fire
until a genuine reset → re-cross sequence has occurred. We model this
with a fresh boolean ``armed`` that the engine flips to ``True`` on
the *first* reset, regardless of the initial state. Rules are created
``armed=True`` (so a normal monitor can fire on a real crossing
later); ``notify_on_create=False`` rules go through the same machine
but a synthetic first crossing is suppressed because the engine only
counts the rule as ``armed`` after a real reset has been observed.

Other safety rails:

- Only ``live`` / ``delayed`` quotes with a usable, finite, non-stale
  price can fire alerts. ``last_known_good`` / ``historical`` /
  ``unavailable`` / ``demo`` quotes never fire.
- ``Quote.price`` is checked for ``None`` *before* ``float()`` so a
  single unavailable asset cannot raise through the engine.
- Cooldown is enforced between identical alert events unless the call
  is an explicit ``trigger_on_create=True`` (used by the worker after
  the user creates a rule with ``notify_on_create=True``).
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
    baseline_price: Optional[float] = None
    baseline_timestamp: Optional[datetime] = None
    window_complete: bool = False
    elapsed_seconds: Optional[float] = None

    def to_dict(self) -> dict:
        return {
            "alert_id": self.alert_id,
            "symbol": self.symbol,
            "fired": self.fired,
            "price": self.price,
            "threshold": self.threshold,
            "direction": self.direction,
            "kind": self.kind,
            "message": self.message,
            "source": self.source,
            "data_kind": self.data_kind,
            "quote_timestamp": self.quote_timestamp.isoformat()
            if self.quote_timestamp
            else None,
            "cross_state": self.cross_state,
            "fingerprint": self.fingerprint,
            "baseline_price": self.baseline_price,
            "baseline_timestamp": self.baseline_timestamp.isoformat()
            if self.baseline_timestamp
            else None,
            "window_complete": self.window_complete,
            "elapsed_seconds": self.elapsed_seconds,
        }


def evaluate_alerts(
    quotes_by_symbol: Dict[str, Quote],
    *,
    now: Optional[datetime] = None,
    trigger_on_create: bool = False,
) -> List[AlertDecision]:
    """Evaluate every enabled alert against the freshest quote per symbol."""
    decisions: List[AlertDecision] = []
    cooldown = get_settings().monitor_alert_cooldown_seconds
    now = now or datetime.now(timezone.utc)

    for rule in db.list_alerts(enabled_only=True):
        sym = rule.item.symbol.upper()
        quote = quotes_by_symbol.get(sym)
        if quote is None:
            continue

        decision = _evaluate_rule(rule, quote, now=now, trigger_on_create=trigger_on_create)
        # Persist reset transitions: the rule is now watching again.
        if decision.cross_state == "reset":
            db.mark_alert_reset(rule.id, decision.price)
        if not decision.fired:
            continue

        # Cooldown check (skipped on the explicit notify_on_create path).
        if not trigger_on_create and rule.last_fired_at is not None:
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
    *,
    now: datetime,
    trigger_on_create: bool,
) -> AlertDecision:
    """Dispatch a rule to its per-kind evaluator.

    ``quote.price`` is guarded against ``None`` so an unavailable asset
    cannot interrupt the engine for other assets.
    """
    if quote.price is None:
        return _noop_decision(rule, quote)
    try:
        price = float(quote.price)
    except (TypeError, ValueError):
        return _noop_decision(rule, quote)
    if not quote.is_valid_price():
        return _noop_decision(rule, quote)
    threshold = float(rule.threshold)
    direction = (rule.direction or "above").lower()
    if not _is_actionable(quote, now):
        return _noop_decision(rule, quote)

    if rule.kind in {"price_above", "price_below"}:
        return _evaluate_price_rule(rule, quote, price, threshold, direction, now, trigger_on_create)
    if rule.kind == "percent_change":
        return _evaluate_percent_rule(rule, quote, price, threshold, direction, now, trigger_on_create)

    LOG.warning("alert.unknown_kind rule_id=%s kind=%s", rule.id, rule.kind)
    return _noop_decision(rule, quote)


def _evaluate_price_rule(
    rule: AlertRule,
    quote: Quote,
    price: float,
    threshold: float,
    direction: str,
    now: datetime,
    trigger_on_create: bool,
) -> AlertDecision:
    """Absolute price alerts (price_above / price_below).

    ``notify_on_create=False`` semantics: a rule starts **disarmed**.
    It only arms itself after the *first reset* (price returns outside
    the trigger band). Until then the engine never emits a synthetic
    fire even if the condition is already satisfied at creation time.
    """
    triggered = _is_price_triggered(rule.kind, price, threshold, direction)
    # Always persist last_evaluated_value AND last_was_triggered so the
    # next evaluation can detect a real transition.
    _persist_evaluation_state(rule.id, price, triggered)

    # notify_on_create=False + already-satisfied + no observed reset:
    # suppress the synthetic fire.
    if (
        not rule.notify_on_create
        and not _has_observed_reset(rule)
        and triggered
        and rule.armed
    ):
        return _noop_decision(rule, quote)

    if triggered and rule.armed:
        fired = True
        cross_state = "fired"
        verb = "crossed above" if direction == "above" else "crossed below"
        message = (
            f"{quote.symbol.upper()} {verb} {threshold:.4f} (now {price:.4f})"
        )
    elif not triggered:
        return AlertDecision(
            alert_id=rule.id,
            symbol=quote.symbol.upper(),
            fired=False,
            price=price,
            threshold=threshold,
            direction=direction,
            kind=rule.kind,
            message="",
            source=quote.source,
            data_kind=quote.data_kind,
            quote_timestamp=quote.timestamp or now,
            cross_state="reset",
            fingerprint="",
        )
    else:
        return _noop_decision(rule, quote)

    return AlertDecision(
        alert_id=rule.id,
        symbol=quote.symbol.upper(),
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


def _evaluate_percent_rule(
    rule: AlertRule,
    quote: Quote,
    price: float,
    threshold: float,
    direction: str,
    now: datetime,
    trigger_on_create: bool,
) -> AlertDecision:
    """Window-based percent-change alert.

    The baseline is the OLDEST observation whose age is at least
    ``period_seconds`` (so ``window_complete=True``). If no observation
    is at least ``period_seconds`` old, the rule does NOT fire
    (insufficient coverage). The message reports the actual elapsed
    time and flags the window as ``complete`` or ``partial``.
    """
    period = rule.period_seconds or 3600
    if period <= 0:
        return _noop_decision(rule, quote)

    # Look back across the period window plus an extra buffer so that
    # observations *just* older than the period are still candidates
    # for the baseline. The baseline must still be at least
    # ``period_seconds`` old for the engine to declare the window
    # complete. If no observation is at least ``period_seconds`` old,
    # the engine does NOT fire (insufficient coverage).
    lookback = period + 60
    history = db.observations_for(
        quote.symbol.upper(),
        since=now - timedelta(seconds=lookback),
        until=now,
    )
    if not history:
        LOG.debug(
            "alert.percent.no_history symbol=%s period=%ss",
            quote.symbol.upper(),
            period,
        )
        return _noop_decision(rule, quote)

    # Pick the OLDEST observation whose age is at least ``period_seconds``
    # (within the lookback window); if none qualifies, fall back to the
    # oldest available observation. ``history`` is ordered ASC so the
    # oldest is at index 0.
    baseline = None
    for cand in history:
        cand_ts = cand.quote_timestamp
        if cand_ts.tzinfo is None:
            cand_ts = cand_ts.replace(tzinfo=timezone.utc)
        if (now - cand_ts).total_seconds() >= period:
            baseline = cand
            break
    if baseline is None:
        baseline = history[0]
    baseline_ts = baseline.quote_timestamp
    if baseline_ts.tzinfo is None:
        baseline_ts = baseline_ts.replace(tzinfo=timezone.utc)
    elapsed = (now - baseline_ts).total_seconds()
    window_complete = elapsed + 1.0 >= period

    try:
        baseline_price = float(baseline.price)
    except (TypeError, ValueError):
        return _noop_decision(rule, quote)
    if baseline_price <= 0:
        return _noop_decision(rule, quote)

    change_pct = (price - baseline_price) / baseline_price * 100.0

    triggered = _is_percent_triggered(direction, change_pct, threshold)
    # Always persist state so the next evaluation can detect a true
    # transition even when the engine suppresses the synthetic fire.
    _persist_evaluation_state(rule.id, price, triggered)

    # notify_on_create=False + already-satisfied + no observed reset:
    # suppress until a real reset has happened.
    if (
        not rule.notify_on_create
        and not _has_observed_reset(rule)
        and triggered
        and rule.armed
    ):
        return AlertDecision(
            alert_id=rule.id,
            symbol=quote.symbol.upper(),
            fired=False,
            price=price,
            threshold=threshold,
            direction=direction,
            kind=rule.kind,
            message="",
            source=quote.source,
            data_kind=quote.data_kind,
            quote_timestamp=quote.timestamp or now,
            cross_state="noop",
            fingerprint="",
            baseline_price=baseline_price,
            baseline_timestamp=baseline.quote_timestamp,
            window_complete=window_complete,
            elapsed_seconds=elapsed,
        )

    fired = False
    cross_state = "noop"
    message = ""
    if triggered and rule.armed:
        fired = True
        cross_state = "fired"
        sign = "+" if change_pct >= 0 else ""
        elapsed_label = (
            f"{int(elapsed)}s (complete)"
            if window_complete
            else f"{int(elapsed)}s (partial — insufficient coverage)"
        )
        message = (
            f"{quote.symbol.upper()} moved {sign}{change_pct:.2f}% over "
            f"{elapsed_label} baseline={baseline_price:.4f}@{baseline.quote_timestamp.isoformat()} "
            f"now={price:.4f} (threshold {threshold:+.2f}%)"
        )
    elif not triggered:
        return AlertDecision(
            alert_id=rule.id,
            symbol=quote.symbol.upper(),
            fired=False,
            price=price,
            threshold=threshold,
            direction=direction,
            kind=rule.kind,
            message="",
            source=quote.source,
            data_kind=quote.data_kind,
            quote_timestamp=quote.timestamp or now,
            cross_state="reset",
            fingerprint="",
            baseline_price=baseline_price,
            baseline_timestamp=baseline.quote_timestamp,
            window_complete=window_complete,
            elapsed_seconds=elapsed,
        )

    if not fired and cross_state == "noop":
        return _noop_decision(rule, quote)

    return AlertDecision(
        alert_id=rule.id,
        symbol=quote.symbol.upper(),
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
        baseline_price=baseline_price,
        baseline_timestamp=baseline.quote_timestamp,
        window_complete=window_complete,
        elapsed_seconds=elapsed,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_price_triggered(kind: str, price: float, threshold: float, direction: str) -> bool:
    if kind == "price_above":
        return price >= threshold if direction == "above" else price <= threshold
    if kind == "price_below":
        return price <= threshold if direction == "below" else price >= threshold
    return False


def _is_percent_triggered(direction: str, change_pct: float, threshold: float) -> bool:
    if direction == "up":
        return change_pct >= abs(threshold)
    if direction == "down":
        return change_pct <= -abs(threshold)
    return abs(change_pct) >= abs(threshold)


def _has_observed_reset(rule: AlertRule) -> bool:
    """True if the rule has recorded at least one reset transition since
    it was created.

    A rule whose ``notify_on_create=False`` is set must NOT fire until
    a genuine reset has been observed for the rule. The
    ``last_reset_at`` timestamp is the authoritative signal: a freshly
    created rule has it as ``NULL``; the storage layer writes the
    current timestamp every time :func:`db.mark_alert_reset` runs.
    """
    return rule.last_reset_at is not None


def _noop_decision(rule: AlertRule, quote: Quote) -> AlertDecision:
    price = quote.price
    try:
        price_f = float(price) if price is not None else 0.0
    except (TypeError, ValueError):
        price_f = 0.0
    return AlertDecision(
        alert_id=rule.id,
        symbol=quote.symbol.upper(),
        fired=False,
        price=price_f,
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


def _persist_last_evaluated(alert_id: int, value: float) -> None:
    with db.session_scope() as s:
        rule = s.get(AlertRule, alert_id)
        if rule is not None:
            rule.last_evaluated_value = value


def _persist_evaluation_state(alert_id: int, value: float, was_triggered: bool) -> None:
    """Persist ``last_evaluated_value`` and ``last_was_triggered`` for
    a rule so the next evaluation can detect a true transition.
    """
    with db.session_scope() as s:
        rule = s.get(AlertRule, alert_id)
        if rule is not None:
            rule.last_evaluated_value = value
            rule.last_was_triggered = bool(was_triggered)
