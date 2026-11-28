"""Strict daily checklist. Operator text is not treated as a Boolean."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.evaluation.errors import VerificationError

NEW_YORK = ZoneInfo("America/New_York")
API_HEALTH_COMMAND = "curl -sS --max-time 10 -w '\\n%{http_code}' http://127.0.0.1:8088/health"

REQUIRED_ITEMS = (
    "api_ok",
    "docker_ok",
    "scheduler_ok",
    "heartbeat_ok",
    "trading_mode_paper",
    "live_trading_disabled",
    "database_asts",
    "ledger_consistent",
    "position_protection_ok",
    "market_data_ok",
)
AUTOMATED_SOURCES = frozenset({"AUTOMATED", "COMMAND_OUTPUT"})
KNOWN_SOURCES = AUTOMATED_SOURCES | {"OPERATOR_DECLARED", "UNVERIFIED"}
MAX_AGE = timedelta(hours=6)


def automated_item(value: bool, checked_at: datetime) -> dict:
    if not isinstance(value, bool):
        raise VerificationError("automated checklist value must be a Boolean")
    return {"value": value, "source": "AUTOMATED", "checked_at": _iso(checked_at)}


def validate_checklist(payload: dict, *, now: datetime, session_day) -> dict:
    """Accept only real Booleans, known sources, and fresh confirmation times."""
    if not isinstance(payload, dict):
        raise VerificationError("checklist must be an object")
    normalized = {}
    for name in REQUIRED_ITEMS:
        if name not in payload:
            raise VerificationError(f"checklist is missing {name}")
        item = payload[name]
        if not isinstance(item, dict):
            raise VerificationError(f"checklist {name} must be an object")
        if name == "api_ok":
            normalized[name] = _api_item(item, now=now, session_day=session_day)
            continue
        value = item.get("value")
        source = item.get("source")
        checked_at = item.get("checked_at")
        if type(value) is not bool:
            raise VerificationError(f"checklist {name} value must be a Boolean")
        if source not in KNOWN_SOURCES:
            raise VerificationError(f"checklist {name} source is unknown")
        stamp = _parse_time(checked_at, name)
        if now.tzinfo is None or stamp.tzinfo is None:
            raise VerificationError(f"checklist {name} time must be timezone-aware")
        if now - stamp > MAX_AGE or stamp - now > timedelta(minutes=5):
            source = "UNVERIFIED"
            value = False
        normalized[name] = {"value": value, "source": source, "checked_at": stamp.isoformat()}
    return normalized


def qualifies(checklist: dict) -> bool:
    return all(
        item["value"] is True and item["source"] in AUTOMATED_SOURCES
        for item in (checklist[name] for name in REQUIRED_ITEMS)
    )


def merge_checklist(automated: dict, operator: dict | None, *, now: datetime, session_day) -> dict:
    """Automated facts override an operator entry for the same item."""
    merged = dict(automated)
    if operator:
        supplied = validate_checklist({**_placeholders(now), **operator}, now=now, session_day=session_day)
        for name, item in supplied.items():
            if name in automated:
                continue
            merged[name] = item
    return validate_checklist(merged, now=now, session_day=session_day)


def _placeholders(now: datetime) -> dict:
    return {name: {"value": False, "source": "UNVERIFIED", "checked_at": _iso(now)} for name in REQUIRED_ITEMS}


def _parse_time(value, name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise VerificationError(f"checklist {name} checked_at is missing")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise VerificationError(f"checklist {name} checked_at is not a timestamp") from exc


def _iso(value: datetime) -> str:
    return value.isoformat()


def _api_item(item: dict, *, now: datetime, session_day) -> dict:
    """Derive API health from curl output. A typed Boolean is not evidence."""
    source = item.get("source")
    stamp = _parse_time(item.get("checked_at"), "api_ok")
    if now.tzinfo is None or stamp.tzinfo is None:
        raise VerificationError("checklist api_ok time must be timezone-aware")
    if source == "AUTOMATED":
        raise VerificationError("api_ok requires command output")
    if source not in KNOWN_SOURCES:
        raise VerificationError("checklist api_ok source is unknown")
    stale = now - stamp > MAX_AGE or stamp - now > timedelta(minutes=5)
    if source != "COMMAND_OUTPUT":
        value = item.get("value")
        if type(value) is not bool:
            raise VerificationError("checklist api_ok value must be a Boolean")
        if stale:
            source = "UNVERIFIED"
            value = False
        return {"value": value, "source": source, "checked_at": stamp.isoformat()}
    if stamp.astimezone(NEW_YORK).date() != session_day:
        raise VerificationError("api command output is from another New York session")
    if item.get("command") != API_HEALTH_COMMAND:
        raise VerificationError("api command is not the health check")
    exit_code = item.get("exit_code")
    output = item.get("output")
    if type(exit_code) is not int or not isinstance(output, str):
        raise VerificationError("api command exit code and output are required")
    if "://" in output or "password" in output.lower():
        raise VerificationError("api output contains connection details and was not stored")
    parsed, http_code = _api_body(output, exit_code)
    healthy = (
        exit_code == 0
        and http_code == 200
        and parsed.get("status") == "ok"
        and parsed.get("database") == "ok"
        and parsed.get("trading_mode") == "PAPER"
        and parsed.get("live_trading_enabled") is False
    )
    claimed = item.get("value")
    if type(claimed) is not bool:
        raise VerificationError("checklist api_ok value must be a Boolean")
    if claimed is not healthy:
        raise VerificationError("api checklist value does not match the command result")
    if stale:
        healthy = False
        source = "UNVERIFIED"
    return {
        "value": healthy,
        "source": source,
        "checked_at": stamp.isoformat(),
        "command": API_HEALTH_COMMAND,
        "exit_code": exit_code,
        "http_code": http_code,
        "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
        "status": parsed.get("status") if isinstance(parsed.get("status"), str) else None,
        "database_ok": parsed.get("database") == "ok",
        "trading_mode": parsed.get("trading_mode") if parsed.get("trading_mode") in {"PAPER", "LIVE"} else None,
        "live_trading_enabled": parsed.get("live_trading_enabled") if isinstance(parsed.get("live_trading_enabled"), bool) else None,
    }


def _api_body(output: str, exit_code: int) -> tuple[dict, int | None]:
    if exit_code != 0:
        return {}, None
    body, separator, trailer = output.rpartition("\n")
    if not separator or not trailer.strip().isdigit():
        raise VerificationError("api output has no HTTP status")
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise VerificationError("api output is not JSON") from exc
    if not isinstance(parsed, dict):
        raise VerificationError("api output is not an object")
    return parsed, int(trailer.strip())
