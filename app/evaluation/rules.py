"""Severity, day qualification, and evaluation state. This module does not place orders."""

from __future__ import annotations

from datetime import date

from app.evaluation.calendar_rules import expected_bar_count, session_kind

CRITICAL_CODES = frozenset(
    {
        "live_enabled",
        "trading_mode_not_paper",
        "database_unexpected",
        "ledger_mismatch",
        "duplicate_execution",
        "duplicate_order_processing",
        "quantity_mismatch",
        "protection_failed",
        "liquidation_without_price",
        "future_data",
        "unexpected_cash_movement",
    }
)
HIGH_CODES = frozenset(
    {
        "risk_unobservable",
        "missing_bars_over_three",
        "scheduler_stopped",
        "api_unavailable",
        "database_unstable",
        "data_collection_failed",
        "protection_unobservable",
        "fill_unconfirmed",
        "protective_order_stuck",
        "account_mode_changed",
        "repeated_warning",
        "docker_unhealthy",
        "environment_unverified",
    }
)

KNOWN_LEDGER_REASONS = frozenset({"BUY", "SELL"})
MEDIUM_CODES = frozenset(
    {
        "data_fetch_failed",
        "cycle_skipped",
        "cycle_failed",
        "market_closed",
        "minor_delay",
        "api_error_recovered",
        "network_error",
        "data_gap",
        "checkpoint_initialized",
        "order_filled",
        "order_submitted",
        "order_rejected",
        "risk_limit",
        "jp_auto_disabled",
    }
)
INFO_CODES = frozenset(
    {
        "checkpoint_initialized",
        "order_filled",
        "order_submitted",
        "market_closed",
        "jp_auto_disabled",
    }
)
REPEATABLE_MEDIUM = frozenset(
    {
        "data_fetch_failed",
        "cycle_failed",
        "minor_delay",
        "api_error_recovered",
        "network_error",
        "data_gap",
    }
)
MEDIUM_REPEAT_LIMIT = 3


def safety_findings(stats: dict, notifications: list[dict] | None = None) -> list[str]:
    """Turn an observed snapshot into finding codes. Unknown prices are never invented here."""
    found: list[str] = []

    def add(code: str) -> None:
        if code not in found:
            found.append(code)

    mode = stats.get("environment_trading_mode")
    live = stats.get("environment_live_trading_enabled")
    current_database = stats.get("current_database")
    if mode is None or live is None or current_database is None:
        add("environment_unverified")
    elif mode != "PAPER":
        add("trading_mode_not_paper")
    if live is True:
        add("live_enabled")
    if current_database not in (None, "asts"):
        add("database_unexpected")
    container_database = stats.get("container_database")
    if container_database not in (None, "asts"):
        add("database_unexpected")
    if stats.get("database_host_mismatch") is True:
        add("database_unexpected")
    elif stats.get("database_host_verified") is False:
        add("environment_unverified")
    if stats.get("account_mode") not in (None, "RULE_BASED"):
        add("account_mode_changed")
    if int(stats.get("ledger_breaks") or 0) > 0:
        add("ledger_mismatch")
    if int(stats.get("duplicate_orders") or 0) > 0:
        add("duplicate_order_processing")
    if int(stats.get("duplicate_executions") or 0) > 0:
        add("duplicate_execution")
    if int(stats.get("quantity_mismatches") or 0) > 0:
        add("quantity_mismatch")
    if int(stats.get("future_data_orders") or 0) > 0:
        add("future_data")
    if int(stats.get("unexpected_cash_movements") or 0) > 0:
        add("unexpected_cash_movement")
    if int(stats.get("missing_bars") or 0) > 3:
        add("missing_bars_over_three")
    if stats.get("api_ok") is False:
        add("api_unavailable")
    if stats.get("docker_ok") is False:
        add("docker_unhealthy")
    if stats.get("heartbeat_stale") is True:
        add("scheduler_stopped")
    if int(stats.get("failed_cycles") or 0) >= 3 or int(stats.get("fetch_errors") or 0) >= 3:
        add("data_collection_failed")
    elif int(stats.get("failed_cycles") or 0) > 0:
        add("cycle_failed")
    if int(stats.get("protective_stuck") or 0) > 0:
        add("protective_order_stuck")
    for notice in notifications or []:
        code = str(notice.get("code") or "")
        message = str(notice.get("message") or "").lower()
        if "cash reconciliation failed" in message:
            add("ledger_mismatch")
        elif code in INFO_CODES:
            continue
        elif code in CRITICAL_CODES or code in HIGH_CODES or code in MEDIUM_CODES:
            add(code)
    return found


def severity_of(code: str) -> str:
    if code in CRITICAL_CODES:
        return "CRITICAL"
    if code in HIGH_CODES:
        return "HIGH"
    if code in MEDIUM_CODES:
        return "MEDIUM"
    return "HIGH"


def event_identity(event: dict) -> str:
    return "|".join(
        [
            str(event.get("code") or ""),
            str(event.get("occurred_at") or ""),
            str(event.get("symbol") or ""),
            str(event.get("order_id") or ""),
            str(event.get("position_id") or ""),
            str(event.get("cycle_id") or ""),
            str(event.get("source_code") or ""),
        ]
    )


def add_event(events: list[dict], event: dict) -> bool:
    """Append an event unless the same identity is already stored. Returns True when added."""
    identity = event_identity(event)
    if any(event_identity(existing) == identity for existing in events):
        return False
    stored = dict(event)
    stored["severity"] = severity_of(str(event["code"]))
    stored["status"] = event.get("status") or "open"
    events.append(stored)
    return True


def escalated_codes(events: list[dict], trading_day: str) -> list[str]:
    """The same medium warning, repeated on one session, becomes a high finding."""
    counts: dict[str, int] = {}
    for event in events:
        if event.get("trading_day") != trading_day or event.get("severity") != "MEDIUM":
            continue
        code = str(event["code"])
        if code not in REPEATABLE_MEDIUM:
            continue
        counts[code] = counts.get(code, 0) + 1
    return [code for code, count in sorted(counts.items()) if count >= MEDIUM_REPEAT_LIMIT]


def transition(state: str, action: str, *, resolution_complete: bool = False) -> str:
    if action == "confirm_start":
        if state != "NOT_STARTED":
            raise ValueError(f"cannot start from {state}")
        return "RUNNING"
    if action == "suspend":
        if state not in {"RUNNING", "SUSPENDED"}:
            raise ValueError(f"cannot suspend from {state}")
        return "SUSPENDED"
    if action == "resume":
        if state != "SUSPENDED":
            raise ValueError(f"cannot resume from {state}")
        if not resolution_complete:
            raise ValueError("resume requires every open suspension to be resolved")
        return "RUNNING"
    if action == "complete":
        if state != "RUNNING":
            raise ValueError(f"cannot complete from {state}")
        return "COMPLETED"
    if action == "fail":
        if state == "COMPLETED":
            raise ValueError("completed evaluation cannot fail")
        return "FAILED"
    raise ValueError(f"unknown action {action}")


def judge_day(day: date, stats: dict, findings: list[str], *, checklist_ok: bool) -> dict:
    """Decide whether a calendar day counts as one of the 20 evaluation sessions."""
    kind = session_kind(day)
    if kind is None:
        return {"counts": False, "verdict": None, "reason": "not_a_trading_day", "suspend": None, "kind": None}
    severities = {severity_of(code) for code in findings}
    expected = expected_bar_count(day)
    fetched = int(stats.get("fetched_bars") or 0)
    missing = int(stats.get("missing_bars") or 0)
    if "CRITICAL" in severities:
        return {"counts": False, "verdict": "FAIL", "reason": "critical", "suspend": "CRITICAL", "kind": kind}
    if "HIGH" in severities or missing > 3:
        return {"counts": False, "verdict": "SUSPENDED", "reason": "high", "suspend": "HIGH", "kind": kind}
    coverage = fetched + missing == expected and expected > 0
    observed = int(stats.get("succeeded_cycles") or 0) >= 1 and int(stats.get("failed_cycles") or 0) == 0
    ledger_known = stats.get("ledger_observed") is True
    protection_known = stats.get("protective_observed") is True
    safe = (
        stats.get("environment_trading_mode") == "PAPER"
        and stats.get("environment_live_trading_enabled") is False
        and stats.get("current_database") == "asts"
        and ledger_known
        and int(stats.get("ledger_breaks") or 0) == 0
        and int(stats.get("duplicate_orders") or 0) == 0
        and int(stats.get("duplicate_executions") or 0) == 0
        and protection_known
        and checklist_ok
    )
    gap_ok = missing == 0 or bool(stats.get("gap_handled"))
    if not (coverage and observed and safe and gap_ok):
        return {"counts": False, "verdict": "UNCONFIRMED", "reason": "unconfirmed", "suspend": None, "kind": kind}
    warned = missing or any(severity_of(code) == "MEDIUM" for code in findings)
    verdict = "PASS WITH WARNINGS" if warned else "PASS"
    return {"counts": True, "verdict": verdict, "reason": "qualified", "suspend": None, "kind": kind}
