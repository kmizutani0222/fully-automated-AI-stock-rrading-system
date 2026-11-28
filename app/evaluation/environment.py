"""Parse a Docker inspect document. This module does not run Docker or open a database."""

from __future__ import annotations

from urllib.parse import urlsplit

from app.db.guard import database_name
from app.evaluation.errors import VerificationError

EXPECTED_DB_HOST = "db"
EXPECTED_DB_PORT = 5432
EXPECTED_DB_NAME = "asts"
SECRET_MARKERS = ("PASSWORD", "TOKEN", "SECRET", "KEY")


def database_endpoint(url: str) -> dict:
    """Host and database name only. User, password, and the raw URL are omitted."""
    parsed = urlsplit(url)
    name = database_name(url)
    if not parsed.hostname or not name:
        raise VerificationError("database URL has no host or database name")
    return {"host": parsed.hostname, "port": parsed.port, "database": name}


def parse_container(inspect: dict) -> dict:
    """Turn one `docker inspect` object into a secret-free environment fact."""
    name = str(inspect.get("Name") or "").removeprefix("/")
    state = inspect.get("State") or {}
    config = inspect.get("Config") or {}
    values = _env(config.get("Env") or [])
    endpoint = database_endpoint(values["DATABASE_URL"]) if values.get("DATABASE_URL") else None
    networks = (inspect.get("NetworkSettings") or {}).get("Networks") or {}
    return {
        "container_name": name,
        "container_id": inspect.get("Id"),
        "image": config.get("Image"),
        "image_id": inspect.get("Image"),
        "running": state.get("Running") is True and state.get("Status") == "running",
        "status": state.get("Status"),
        "started_at": state.get("StartedAt"),
        "restart_count": inspect.get("RestartCount"),
        "trading_mode": values.get("TRADING_MODE"),
        "live_trading_enabled": _bool_env(values.get("LIVE_TRADING_ENABLED")),
        "database": endpoint,
        "networks": sorted(networks),
    }


def assess_environment(fact: dict | None) -> dict:
    """Separate a confirmed danger from a check that could not be completed."""
    if fact is None:
        return {"status": "UNVERIFIED", "reason": "container environment was not read", "fact": None}
    if fact.get("running") is not True:
        return {"status": "UNVERIFIED", "reason": "app container is not running", "fact": fact}
    mode = fact.get("trading_mode")
    live = fact.get("live_trading_enabled")
    database = fact.get("database") or {}
    name = database.get("database")
    host_known = database.get("host") == EXPECTED_DB_HOST and database.get("port") == EXPECTED_DB_PORT and name == EXPECTED_DB_NAME
    if mode == "LIVE" or live is True or (name not in (None, EXPECTED_DB_NAME)):
        return {"status": "CRITICAL", "reason": "running environment is not paper on asts", "fact": fact}
    if mode != "PAPER" or live is not False or not host_known:
        reason = "database host was not verified"
        if mode != "PAPER" or live is not False:
            reason = "running environment did not prove PAPER, LIVE disabled, and the operational database host"
        return {"status": "UNVERIFIED", "reason": reason, "fact": fact}
    return {"status": "VERIFIED", "reason": "running container is PAPER with LIVE disabled on the operational database host", "fact": fact}


def environment_signature(assessment: dict) -> tuple:
    """Identity used to detect a container change between two reads."""
    fact = assessment.get("fact") or {}
    database = fact.get("database") or {}
    return (
        assessment.get("status"),
        fact.get("container_id"),
        fact.get("running"),
        fact.get("trading_mode"),
        fact.get("live_trading_enabled"),
        database.get("host"),
        database.get("port"),
        database.get("database"),
    )


def _env(items: list) -> dict[str, str]:
    values = {}
    for item in items:
        if not isinstance(item, str) or "=" not in item:
            continue
        key, value = item.split("=", 1)
        if any(marker in key.upper() for marker in SECRET_MARKERS) and key != "DATABASE_URL":
            continue
        values[key] = value
    return values


def _bool_env(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return None
