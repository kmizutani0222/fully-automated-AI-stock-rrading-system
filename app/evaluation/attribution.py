"""Separate positions opened before the baseline from positions opened afterward.

Executions do not point at a position. When a pre-existing position also receives
a later buy, the stored realized PnL mixes both and is left uncalculated.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from app.evaluation.errors import VerificationError


def attribute_closed(positions: list[dict], buys: list[dict], baseline: dict, prior: dict | None = None) -> dict:
    """Attribute only the realized-PnL change since the previous observation.

    Position.realized_pnl is the lifetime total. Using the full total on every
    read would count the same partial close again. A pre-existing position
    contributes its post-baseline change to the excluded amount, not to the
    evaluation result. An add-on after the snapshot cannot be split, so that
    position stays uncalculated.
    """
    captured = _time(baseline.get("captured_at"), "baseline captured_at")
    pre_existing = {int(row["position_id"]): row for row in baseline.get("positions") or []}
    previous_seen = prior or {}
    included = Decimal(0)
    excluded = Decimal(0)
    uncalculated = 0
    for position in positions:
        if _closed_before(position, captured):
            continue
        kind = classify_position(position, set(pre_existing), captured)
        realized = _money(position.get("realized_pnl"))
        identity = position.get("position_id")
        if realized is None or identity is None or not position.get("symbol"):
            uncalculated += 1
            continue
        previous = _previous(int(identity), kind, pre_existing, previous_seen)
        if previous is None or realized < previous:
            uncalculated += 1
            continue
        delta = realized - previous
        if kind == "EVALUATION_NEW":
            included += delta
            continue
        if kind == "PRE_EXISTING" and not _added_after(position, buys, captured):
            excluded += delta
            continue
        uncalculated += 1
    return {
        "daily_evaluation_realized": None if uncalculated else _text(included),
        "daily_excluded": _text(excluded),
        "pre_existing_excluded": _text(excluded),
        "uncalculated_positions": uncalculated,
        "evaluation_mark_pnl": None,
    }


def classify_position(position: dict, pre_existing_ids: set[int], captured: datetime) -> str:
    identity = position.get("position_id")
    opened = position.get("opened_at")
    if identity is None or opened in (None, ""):
        return "UNATTRIBUTED"
    if int(identity) in pre_existing_ids:
        return "PRE_EXISTING"
    opened_at = _time(opened, "opened_at")
    if "visible_at_start" in position:
        visible = position.get("visible_at_start")
        if visible is False:
            return "EVALUATION_NEW"
        if visible is True:
            return "PRE_EXISTING"
        return "UNATTRIBUTED"
    if opened_at < captured:
        return "PRE_EXISTING"
    if opened_at >= captured:
        return "EVALUATION_NEW"
    return "UNATTRIBUTED"


def cumulative(parts: list[dict]) -> dict:
    """Stack evaluation-new PnL from the baseline. A gap makes the official total uncalculated."""
    if any(int(part.get("uncalculated_positions") or 0) > 0 for part in parts):
        known = _sum(part.get("daily_evaluation_realized") for part in parts)
        return {"cumulative_evaluation_realized": None, "cumulative_known": known, "cumulative_complete": False}
    total = Decimal(0)
    for pnl in parts:
        amount = pnl.get("daily_evaluation_realized")
        if amount is None:
            return {"cumulative_evaluation_realized": None, "cumulative_known": None, "cumulative_complete": False}
        total += Decimal(str(amount))
    return {"cumulative_evaluation_realized": _text(total), "cumulative_known": _text(total), "cumulative_complete": True}


def _previous(identity: int, kind: str, pre_existing: dict[int, dict], prior: dict) -> Decimal | None:
    if identity in prior:
        return Decimal(str(prior[identity]))
    if kind == "EVALUATION_NEW":
        return Decimal(0)
    row = pre_existing.get(identity)
    if row is None or row.get("realized_pnl") in (None, ""):
        return None
    return Decimal(str(row["realized_pnl"]))


def _closed_before(position: dict, captured: datetime) -> bool:
    closed_at = position.get("closed_at")
    if closed_at in (None, ""):
        return False
    return _time(closed_at, "closed_at") < captured


def _added_after(position: dict, buys: list[dict], captured: datetime) -> bool:
    closed = _time(position.get("closed_at"), "closed_at") if position.get("closed_at") else None
    symbol = position.get("symbol")
    for buy in buys:
        if buy.get("symbol") != symbol or buy.get("side") != "BUY":
            continue
        executed = _time(buy.get("executed_at"), "executed_at")
        if closed is not None and executed > closed:
            continue
        if "visible_at_start" in buy:
            if buy.get("visible_at_start") is not True:
                return True
            continue
        if executed < captured:
            continue
        return True
    return False


def _time(value, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise VerificationError(f"{label} is missing")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise VerificationError(f"{label} is not a timestamp") from exc
    if parsed.tzinfo is None:
        raise VerificationError(f"{label} must be timezone-aware")
    return parsed


def _money(value) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _text(value: Decimal) -> str:
    return format(value, "f")


def _sum(values) -> str | None:
    total = Decimal(0)
    seen = False
    for value in values:
        if value is None:
            continue
        total += Decimal(str(value))
        seen = True
    if not seen:
        return None
    return format(total, "f")
