"""Host-produced Docker evidence.

The host script is the local trust boundary. The hash detects accidental edits
and a hand-written JSON object that does not match this schema. It is not a
third-party cryptographic attestation: anyone who can run the host script can
produce a new hash.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from app.evaluation.errors import VerificationError

SOURCE = "host-docker-inspect"
MAX_AGE = timedelta(minutes=10)
IDENTITY_FIELDS = (
    "container_id",
    "container_name",
    "started_at",
    "image_id",
    "restart_count",
    "trading_mode",
    "live_trading_enabled",
    "network",
)


def build_evidence(fact: dict, network: str, captured_at: datetime) -> dict:
    """Copy only the public runtime fields and hash them."""
    if captured_at.tzinfo is None:
        raise VerificationError("evidence time must be timezone-aware")
    database = fact.get("database") or {}
    payload = {
        "source": SOURCE,
        "captured_at": captured_at.astimezone(timezone.utc).isoformat(),
        "container_id": fact.get("container_id"),
        "container_name": fact.get("container_name"),
        "running": fact.get("running") is True,
        "started_at": fact.get("started_at"),
        "image_id": fact.get("image_id"),
        "restart_count": fact.get("restart_count"),
        "trading_mode": fact.get("trading_mode"),
        "live_trading_enabled": fact.get("live_trading_enabled"),
        "database": {
            "host": database.get("host"),
            "port": database.get("port"),
            "database": database.get("database"),
        },
        "network": network,
        "network_connected": True,
    }
    payload["evidence_hash"] = evidence_hash(payload)
    return payload


def validate_evidence(payload: dict, *, now: datetime) -> dict:
    """Reject a JSON object that was not produced in the host evidence form."""
    if not isinstance(payload, dict):
        raise VerificationError("runtime evidence must be an object")
    if _contains_secret(payload):
        raise VerificationError("runtime evidence contains a secret")
    if payload.get("source") != SOURCE:
        raise VerificationError("runtime evidence was not produced by host docker inspect")
    recorded = payload.get("evidence_hash")
    if not isinstance(recorded, str) or recorded != evidence_hash(payload):
        raise VerificationError("runtime evidence hash does not match its contents")
    captured = _time(payload.get("captured_at"))
    if now.tzinfo is None:
        raise VerificationError("evidence check time must be timezone-aware")
    if now - captured > MAX_AGE or captured - now > timedelta(minutes=5):
        raise VerificationError("runtime evidence is stale")
    if payload.get("running") is not True:
        raise VerificationError("runtime evidence does not show a running container")
    if not isinstance(payload.get("container_id"), str) or not payload["container_id"].strip():
        raise VerificationError("runtime evidence has no container id")
    if not isinstance(payload.get("container_name"), str) or not payload["container_name"].strip():
        raise VerificationError("runtime evidence has no container name")
    if not isinstance(payload.get("started_at"), str) or not payload["started_at"].strip():
        raise VerificationError("runtime evidence has no container start time")
    image_id = payload.get("image_id")
    if not isinstance(image_id, str) or not image_id.startswith("sha256:"):
        raise VerificationError("runtime evidence has no image id")
    if type(payload.get("restart_count")) is not int:
        raise VerificationError("runtime evidence has no restart count")
    if payload.get("trading_mode") != "PAPER":
        raise VerificationError("runtime evidence is not PAPER")
    if payload.get("live_trading_enabled") is not False:
        raise VerificationError("runtime evidence does not prove LIVE disabled")
    database = payload.get("database") or {}
    if database.get("host") != "db" or database.get("port") != 5432 or database.get("database") != "asts":
        raise VerificationError("runtime evidence database target is not db:5432/asts")
    if not isinstance(payload.get("network"), str) or not payload["network"].strip():
        raise VerificationError("runtime evidence has no compose network")
    if payload.get("network_connected") is not True:
        raise VerificationError("runtime evidence does not prove the compose network")
    return payload


def same_runtime(prepared: dict, current: dict) -> None:
    """The container identity must be unchanged between prepare and commit."""
    for field in IDENTITY_FIELDS:
        if prepared.get(field) != current.get(field):
            raise VerificationError(f"runtime {field} changed after baseline prepare")
    left = prepared.get("database") or {}
    right = current.get("database") or {}
    for field in ("host", "port", "database"):
        if left.get(field) != right.get(field):
            raise VerificationError("runtime database target changed after baseline prepare")


def evidence_hash(payload: dict) -> str:
    body = {key: value for key, value in payload.items() if key != "evidence_hash"}
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def identity(payload: dict) -> dict:
    return {field: payload.get(field) for field in (*IDENTITY_FIELDS, "database")}


def _time(value) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise VerificationError("runtime evidence has no capture time")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise VerificationError("runtime evidence capture time is invalid") from exc
    if parsed.tzinfo is None:
        raise VerificationError("runtime evidence capture time must be timezone-aware")
    return parsed


def _contains_secret(value) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if any(marker in str(key).upper() for marker in ("PASSWORD", "SECRET", "TOKEN", "DATABASE_URL")):
                return True
            if _contains_secret(item):
                return True
        return False
    if isinstance(value, list):
        return any(_contains_secret(item) for item in value)
    if isinstance(value, str) and "://" in value:
        return True
    return False
