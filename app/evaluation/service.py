"""Orchestrate reads and local records. Trading orders are never submitted here."""

from __future__ import annotations

import platform
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.evaluation.attribution import attribute_closed, cumulative
from app.evaluation.checklist import automated_item, merge_checklist, qualifies
from app.evaluation.errors import ConflictError, VerificationError
from app.evaluation.evidence import identity, same_runtime, validate_evidence
from app.evaluation.reader import (
    attach_start_visibility,
    capture_baseline,
    collect_day,
    find_start_cycle,
    reread_book,
    require_same_book,
    require_snapshot_text,
    rollback,
)
from app.evaluation.rules import MEDIUM_REPEAT_LIMIT, REPEATABLE_MEDIUM, judge_day, safety_findings
from app.evaluation.store import EvaluationStore

NEW_YORK = ZoneInfo("America/New_York")


def prepare_baseline(store: EvaluationStore, session: Session, database_url: str, evidence: dict, now: datetime | None = None) -> dict:
    """Read the database snapshot into a candidate. The official record stays untouched."""
    checked = now or datetime.now(timezone.utc)
    validated = validate_evidence(evidence, now=checked)
    assessment = assessment_from_evidence(validated)
    record = store.load()
    if record.get("baseline") is not None or record.get("state") != "NOT_STARTED":
        raise VerificationError("baseline prepare requires a not-started evaluation without a baseline")
    try:
        payload = capture_baseline(session, record=record, environment=assessment, database_url=database_url)
        if payload.get("open_orders"):
            raise VerificationError("open orders block baseline prepare")
        payload["collector_python"] = platform.python_version()
        return store.write_candidate(
            {
                "kind": "baseline-candidate",
                "baseline": payload,
                "prepare_evidence_hash": validated["evidence_hash"],
                "prepare_identity": identity(validated),
                "evaluation_revision": record["revision"],
                "evaluation_content_hash": record["content_hash"],
            }
        )
    finally:
        rollback(session)


def commit_baseline(store: EvaluationStore, evidence: dict, now: datetime | None = None, *, session: Session | None = None) -> dict:
    """Save the candidate only when the host inspect and the paper book still match prepare."""
    validated = validate_evidence(evidence, now=now or datetime.now(timezone.utc))
    record = store.load()
    if record.get("baseline") is not None:
        raise VerificationError("baseline is already recorded")
    candidate = store.candidate()
    if record.get("revision") != candidate.get("evaluation_revision") or record.get("content_hash") != candidate.get("evaluation_content_hash"):
        raise ConflictError("evaluation record changed after baseline prepare")
    same_runtime(candidate.get("prepare_identity") or {}, validated)
    baseline = candidate["baseline"]
    if baseline.get("open_orders"):
        raise VerificationError("open orders block the official baseline")
    if session is None:
        raise VerificationError("commit requires a database snapshot")
    account_id = baseline.get("account_id")
    if type(account_id) is not int:
        raise VerificationError("baseline trading book fingerprint is missing")
    first = reread_book(session, account_id)
    require_same_book(baseline.get("book_fingerprint"), first["fingerprint"])
    second = reread_book(session, account_id)
    require_same_book(first["fingerprint"], second["fingerprint"])
    return store.commit_candidate(validated, book_reread_at=second["read_at"])


def confirm_running(store: EvaluationStore, session: Session, started_at: datetime, evidence: dict, now: datetime | None = None) -> dict:
    if started_at.tzinfo is None:
        raise VerificationError("start time must be timezone-aware")
    validated = validate_evidence(evidence, now=now or datetime.now(timezone.utc))
    assessment = assessment_from_evidence(validated)
    record = store.load()
    baseline = record.get("baseline") or {}
    _require_baseline_runtime(baseline, validated)
    try:
        proof = find_start_cycle(session, account_name="paper", started_at=started_at)
        require_same_book(baseline.get("book_fingerprint"), proof.get("book_fingerprint"))
    finally:
        rollback(session)
    account_id = baseline.get("account_id")
    if type(account_id) is not int:
        raise VerificationError("baseline trading book fingerprint is missing")
    last = reread_book(session, account_id)
    require_same_book(baseline.get("book_fingerprint"), last["fingerprint"])
    read_at = datetime.fromisoformat(last["read_at"])
    if read_at.tzinfo is None:
        raise VerificationError("database read time must be timezone-aware")
    if read_at.astimezone(NEW_YORK).date() != started_at.astimezone(NEW_YORK).date():
        raise VerificationError("database read is not on the requested New York session")
    cycle_started = datetime.fromisoformat(proof["started_at"])
    if cycle_started.tzinfo is None or cycle_started > read_at:
        raise VerificationError("start cycle is newer than the database snapshot")
    snapshot = require_snapshot_text(last.get("snapshot"))
    decide_start(record, assessment, proof, started_at)
    return store.confirm_start(
        started_at=read_at,
        eastern=read_at.astimezone(NEW_YORK).isoformat(),
        cycle_id=proof["cycle_id"],
        requested_at=started_at,
        snapshot=snapshot,
    )


def decide_start(record: dict, assessment: dict, proof: dict, started_at: datetime) -> None:
    session_day = started_at.astimezone(NEW_YORK).date()
    if session_day < datetime(2026, 11, 16, tzinfo=NEW_YORK).date():
        raise VerificationError("start is before the planned first New York session")
    from app.evaluation.calendar_rules import session_kind

    if session_kind(session_day) is None:
        raise VerificationError("start is not a New York cash session")
    baseline = record.get("baseline") or {}
    if baseline.get("environment", {}).get("status") != "VERIFIED" or not _baseline_database_verified(baseline):
        raise VerificationError("baseline is not a verified asts snapshot")
    if baseline.get("account_id") != proof.get("account_id"):
        raise VerificationError("start cycle account does not match the baseline account")
    if list(proof.get("symbols") or []) != list(record.get("symbols") or []):
        raise VerificationError("start cycle symbols do not match the evaluation")
    if proof.get("strategies") != ["ema_cross"] or record.get("strategy") != "ema_cross" or proof.get("account_mode") != "RULE_BASED":
        raise VerificationError("start cycle strategy does not match the evaluation")
    cycle_started = datetime.fromisoformat(proof["started_at"])
    if cycle_started.tzinfo is None or cycle_started > started_at or cycle_started.astimezone(NEW_YORK).date() != session_day:
        raise VerificationError("cycle timestamp contradicts the New York start")
    if assessment.get("status") != "VERIFIED":
        raise VerificationError("running environment is not verified")
    fact = assessment.get("fact") or {}
    if fact.get("trading_mode") != "PAPER" or fact.get("live_trading_enabled") is not False:
        raise VerificationError("running environment is not paper")
    if not _database_verified(fact.get("database"), "asts"):
        raise VerificationError("running database host is not verified")


def observe_day(
    store: EvaluationStore,
    session: Session,
    day,
    checklist: dict | None,
    database_url: str,
    evidence: dict,
    observed_at: datetime | None = None,
) -> dict:
    now = observed_at or datetime.now(timezone.utc)
    assessment = assessment_from_evidence(validate_evidence(evidence, now=now))
    snapshot = store.load().get("evaluation_snapshot")
    try:
        stats = collect_day(
            session,
            day=day,
            observed_at=now,
            database_url=database_url,
            container_database=(assessment.get("fact") or {}).get("database"),
        )
        if isinstance(snapshot, str) and snapshot:
            attach_start_visibility(session, snapshot, stats)
    finally:
        rollback(session)
    fact = assessment.get("fact") or {}
    stats["environment_trading_mode"] = fact.get("trading_mode")
    stats["environment_live_trading_enabled"] = fact.get("live_trading_enabled")
    stats["environment_status"] = assessment.get("status")
    stats["container_database"] = (fact.get("database") or {}).get("database")
    findings = safety_findings(stats, stats.get("notifications"))
    if assessment["status"] == "UNVERIFIED":
        findings = [*findings, "environment_unverified"]
    counts: dict[str, int] = {}
    for notice in stats.get("notifications") or []:
        code = str(notice.get("code") or "")
        if code in REPEATABLE_MEDIUM:
            counts[code] = counts.get(code, 0) + 1
    if any(count >= MEDIUM_REPEAT_LIMIT for count in counts.values()):
        findings.append("repeated_warning")
    record = store.load()
    baseline = record.get("baseline") or {}
    if baseline.get("account_id") != stats.get("account_id"):
        findings = [*findings, "database_unexpected"]
    automated = _automated_checklist(stats, assessment, now)
    try:
        merged = merge_checklist(automated, checklist, now=now, session_day=day)
        checklist_ok = qualifies(merged)
    except VerificationError:
        if any(code in {"live_enabled", "trading_mode_not_paper", "database_unexpected"} for code in findings):
            merged = {}
            checklist_ok = False
        else:
            raise
    pnl = _pnl(record, stats, baseline)
    stats["checklist"] = merged
    preview = judge_day(day, stats, list(dict.fromkeys(findings)), checklist_ok=checklist_ok)
    if preview["suspend"] is None and not preview["counts"]:
        raise VerificationError("the session is unconfirmed, so the evaluation record was not changed")
    for code in findings:
        store.add_finding(
            {
                "code": code,
                "occurred_at": stats["trading_day"],
                "trading_day": stats["trading_day"],
                "detected_at": now.isoformat(),
                "message": code,
                "status": "open",
            }
        )
    return store.record_day(day, stats, list(dict.fromkeys(findings)), checklist_ok=checklist_ok, pnl=pnl)


def assert_final_ready(record: dict) -> None:
    if record.get("state") != "COMPLETED":
        raise VerificationError("final report requires COMPLETED")
    qualified = [day for day in record.get("days") or [] if day.get("counts")]
    if len(qualified) != 20 or [day.get("number") for day in qualified] != list(range(1, 21)):
        raise VerificationError("final report requires twenty numbered sessions")
    if any(day.get("counts") is False for day in record.get("days") or []):
        raise VerificationError("an unconfirmed session is still recorded")
    if any(event.get("status") != "resolved" and event.get("severity") in {"HIGH", "CRITICAL"} for event in record.get("events") or []):
        raise VerificationError("an unresolved suspension is still open")
    baseline = record.get("baseline") or {}
    if not _baseline_database_verified(baseline):
        raise VerificationError("baseline is not a verified asts snapshot")


def _pnl(record: dict, stats: dict, baseline: dict) -> dict:
    if not baseline:
        return {
            "daily_evaluation_realized": None,
            "daily_excluded": None,
            "pre_existing_excluded": None,
            "uncalculated_positions": 1,
            "evaluation_mark_pnl": None,
            "cumulative_evaluation_realized": None,
            "pnl_after_costs": None,
        }
    viewed = dict(baseline)
    if record.get("evaluation_start_at"):
        viewed["captured_at"] = record["evaluation_start_at"]
    part = attribute_closed(
        stats.get("position_realized") or stats.get("closed_positions") or [],
        stats.get("buy_fills") or [],
        viewed,
        _prior_realized(record),
    )
    history = [day["pnl"] for day in record.get("days") or [] if day.get("pnl")]
    stacked = cumulative([*history, part])
    part.update(stacked)
    part["pnl_after_costs"] = stacked["cumulative_evaluation_realized"]
    part["disclosed_spread_cost"] = stats.get("spread_cost")
    part["disclosed_slippage_cost"] = stats.get("slippage_cost")
    part["disclosed_commission"] = stats.get("commission")
    return part


def _automated_checklist(stats: dict, assessment: dict, now: datetime) -> dict:
    fact = assessment.get("fact") or {}
    verified = assessment.get("status") == "VERIFIED"
    database_ok = verified and stats.get("database_host_verified") is True and _database_verified(fact.get("database"), stats.get("current_database"))
    return {
        "docker_ok": automated_item(verified and fact.get("running") is True, now),
        "scheduler_ok": automated_item(stats.get("scheduler_status") in {"IDLE", "RUNNING"} and stats.get("heartbeat_stale") is False, now),
        "heartbeat_ok": automated_item(stats.get("heartbeat_at") is not None and stats.get("heartbeat_stale") is False, now),
        "trading_mode_paper": automated_item(verified and fact.get("trading_mode") == "PAPER", now),
        "live_trading_disabled": automated_item(verified and fact.get("live_trading_enabled") is False, now),
        "database_asts": automated_item(database_ok, now),
        "ledger_consistent": automated_item(stats.get("ledger_observed") is True and stats.get("ledger_breaks") == 0, now),
        "position_protection_ok": automated_item(stats.get("protective_observed") is True and stats.get("protective_stuck") == 0, now),
        "market_data_ok": automated_item(stats.get("missing_bars") == 0 and stats.get("fetch_errors") == 0 and stats.get("expected_bars", 0) > 0, now),
    }


def assessment_from_evidence(evidence: dict) -> dict:
    return {
        "status": "VERIFIED",
        "reason": "host docker inspect evidence was validated",
        "fact": {
            "container_name": evidence["container_name"],
            "container_id": evidence["container_id"],
            "image": evidence["image_id"],
            "image_id": evidence["image_id"],
            "running": True,
            "started_at": evidence["started_at"],
            "restart_count": evidence["restart_count"],
            "trading_mode": evidence["trading_mode"],
            "live_trading_enabled": False,
            "database": dict(evidence["database"]),
            "network": evidence["network"],
        },
    }


def _require_baseline_runtime(baseline: dict, evidence: dict) -> None:
    environment = baseline.get("environment") or {}
    if environment.get("status") != "VERIFIED":
        raise VerificationError("a verified baseline is required before start")
    same_runtime(
        {
            "container_id": environment.get("container_id"),
            "container_name": environment.get("container_name"),
            "started_at": environment.get("started_at"),
            "image_id": environment.get("image_id"),
            "restart_count": environment.get("restart_count"),
            "trading_mode": environment.get("trading_mode"),
            "live_trading_enabled": environment.get("live_trading_enabled"),
            "network": environment.get("network"),
            "database": {
                "host": environment.get("database_host"),
                "port": environment.get("database_port"),
                "database": environment.get("database_name"),
            },
        },
        evidence,
    )


def _baseline_database_verified(baseline: dict) -> bool:
    database = baseline.get("database") or {}
    return _database_verified(database, baseline.get("current_database")) and database.get("host_verified") is True and bool(database.get("server_addr")) and database.get("server_port") == 5432 and bool(database.get("server_version"))


def _database_verified(database: dict | None, current: str | None) -> bool:
    database = database or {}
    return (
        current == "asts"
        and database.get("host") == "db"
        and database.get("port") == 5432
        and database.get("database") == "asts"
    )


def _prior_realized(record: dict) -> dict[int, Decimal]:
    prior: dict[int, Decimal] = {}
    for day in record.get("days") or []:
        for row in (day.get("stats") or {}).get("position_realized") or []:
            if row.get("position_id") is None or row.get("realized_pnl") is None:
                continue
            prior[int(row["position_id"])] = Decimal(str(row["realized_pnl"]))
    return prior
