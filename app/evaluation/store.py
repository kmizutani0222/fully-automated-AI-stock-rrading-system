"""Local evaluation file. A POSIX lock and a revision stop two writers from losing a suspend."""

from __future__ import annotations

import fcntl
import json
import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

from app.evaluation.errors import ConflictError, VerificationError
from app.evaluation.evidence import same_runtime
from app.evaluation.integrity import stamp, verify
from app.evaluation.reader import validate_baseline
from app.evaluation.rules import add_event, escalated_codes, judge_day, transition

BASELINE_SHA = "c212a9e69f4d9dca58ede45466da1d038e84f468"


def new_evaluation(evaluation_id: str, symbols: list[str]) -> dict:
    return {
        "evaluation_id": evaluation_id,
        "name": "Phase 5A 20営業日評価",
        "baseline_sha": BASELINE_SHA,
        "state": "NOT_STARTED",
        "revision": 0,
        "planned_start": "2026-11-16",
        "started_at_utc": None,
        "started_at_eastern": None,
        "start_cycle_id": None,
        "market": "US",
        "symbols": list(symbols),
        "strategy": "ema_cross",
        "parameters": {"ema_fast": 9, "ema_slow": 21},
        "timeframe": "5m",
        "trading_mode": "PAPER",
        "baseline": None,
        "days": [],
        "events": [],
        "transitions": [],
    }


class EvaluationStore:
    """Writers on the local APFS disk take an exclusive flock. NFS locks are not supported."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "evaluation.json"
        self.candidate_path = root / "baseline-candidate.json"
        self.lock_path = root / "evaluation.lock"

    def load(self) -> dict:
        with self._locked():
            return self._read()

    def create(self, evaluation_id: str, symbols: list[str]) -> dict:
        if not symbols:
            raise VerificationError("evaluation symbols are required")
        with self._locked():
            if self.path.exists():
                raise FileExistsError(self.path)
            record = stamp(new_evaluation(evaluation_id, symbols))
            self._write(record)
            return record

    def set_baseline(self, baseline: dict) -> dict:
        with self._locked():
            record = self._read()
            if record["baseline"] is not None:
                raise VerificationError("baseline is already recorded")
            if record["state"] != "NOT_STARTED":
                raise VerificationError("baseline can be recorded only before the evaluation starts")
            if not isinstance(baseline, dict):
                raise VerificationError("baseline proof is incomplete")
            validate_baseline(baseline, record)
            record["baseline"] = baseline
            return self._commit(record)

    def write_candidate(self, candidate: dict) -> dict:
        """Persist a baseline candidate without changing the official record."""
        with self._locked():
            record = self._read()
            if record.get("baseline") is not None or record.get("state") != "NOT_STARTED":
                raise VerificationError("a candidate cannot be written after the official baseline")
            if record.get("revision") != candidate.get("evaluation_revision") or record.get("content_hash") != candidate.get("evaluation_content_hash"):
                raise ConflictError("evaluation record changed before the candidate was saved")
            stamped = stamp(candidate)
            self._write_path(self.candidate_path, stamped)
            current = self._read()
            if current.get("content_hash") != record.get("content_hash") or current.get("baseline") is not None:
                raise ConflictError("writing the candidate changed the official evaluation record")
            return stamped

    def candidate(self) -> dict:
        with self._locked():
            return self._read_candidate()

    def commit_candidate(self, evidence: dict, *, book_reread_at: str | None = None) -> dict:
        """Atomically promote a candidate after the host inspect still matches."""
        with self._locked():
            record = self._read()
            if record.get("baseline") is not None:
                raise VerificationError("baseline is already recorded")
            candidate = self._read_candidate()
            if record.get("revision") != candidate.get("evaluation_revision") or record.get("content_hash") != candidate.get("evaluation_content_hash"):
                raise ConflictError("evaluation record changed after baseline prepare")
            same_runtime(candidate.get("prepare_identity") or {}, evidence)
            baseline = dict(candidate["baseline"])
            baseline["environment_confirmed_at"] = evidence["captured_at"]
            if book_reread_at is not None:
                baseline["book_reread_at"] = book_reread_at
            if baseline.get("database", {}).get("host") != (evidence.get("database") or {}).get("host"):
                raise VerificationError("baseline database target does not match the host evidence")
            if baseline.get("open_orders"):
                raise VerificationError("open orders block the official baseline")
            validate_baseline(baseline, record)
            record["baseline"] = baseline
            saved = self._commit(record)
            verify(saved)
            self.candidate_path.unlink(missing_ok=True)
            return saved

    def discard_candidate(self) -> None:
        """Remove only a candidate left by a failed prepare. A saved baseline stays in place."""
        with self._locked():
            record = self._read()
            if record.get("baseline") is not None or record.get("state") != "NOT_STARTED":
                raise VerificationError("a saved baseline cannot be discarded")
            self.candidate_path.unlink(missing_ok=True)
            temporary = self.candidate_path.with_suffix(".json.tmp")
            temporary.unlink(missing_ok=True)

    def confirm_start(
        self,
        *,
        started_at: datetime,
        eastern: str,
        cycle_id: int,
        requested_at: datetime | None = None,
        snapshot: str | None = None,
    ) -> dict:
        with self._locked():
            record = self._read()
            if record["baseline"] is None or record["baseline"].get("environment", {}).get("status") != "VERIFIED":
                raise VerificationError("a verified baseline is required before start")
            if record["baseline"].get("evaluation_start_allowed") is not True:
                raise VerificationError("open orders block the evaluation start")
            official = started_at.astimezone(timezone.utc).isoformat()
            record["state"] = transition(record["state"], "confirm_start")
            record["started_at_utc"] = official
            record["started_at_eastern"] = eastern
            record["evaluation_start_at"] = official
            record["evaluation_snapshot"] = snapshot
            record["start_requested_at"] = requested_at.astimezone(timezone.utc).isoformat() if requested_at is not None else official
            record["start_cycle_id"] = cycle_id
            saved_baseline = record["baseline"]
            record["transitions"].append(
                {
                    "at": official,
                    "action": "confirm_start",
                    "reason": "database snapshot matched the baseline",
                    "cycle_id": cycle_id,
                }
            )
            saved = self._commit(record)
            if saved["baseline"] != saved_baseline:
                raise VerificationError("confirm-start changed the saved baseline")
            return saved

    def add_finding(self, event: dict) -> bool:
        with self._locked():
            record = self._read()
            event = dict(event)
            event.setdefault("event_id", _event_id())
            event.setdefault("status", "open")
            added = add_event(record["events"], event)
            if added:
                repeated = escalated_codes(record["events"], str(event.get("trading_day") or ""))
                for code in repeated:
                    add_event(
                        record["events"],
                        {
                            "event_id": _event_id(),
                            "code": "repeated_warning",
                            "occurred_at": event.get("trading_day"),
                            "trading_day": event.get("trading_day"),
                            "symbol": event.get("symbol"),
                            "message": f"{code} が同じ営業日に3件以上あります。",
                            "source_code": code,
                            "status": "open",
                        },
                    )
            if added:
                self._commit(record)
            return added

    def record_day(self, day: date, stats: dict, findings: list[str], *, checklist_ok: bool, pnl: dict) -> dict:
        with self._locked():
            record = self._read()
            if record["state"] != "RUNNING":
                raise VerificationError(f"cannot record a day while {record['state']}")
            if any(item["trading_day"] == day.isoformat() for item in record["days"]):
                raise VerificationError("an existing day is not rewritten")
            judgment = judge_day(day, stats, findings, checklist_ok=checklist_ok)
            if judgment["suspend"]:
                record["state"] = transition(record["state"], "suspend")
                record["events"].append(_suspension_event(judgment["suspend"], day, findings))
                record["transitions"].append(
                    {
                        "at": datetime.now(timezone.utc).isoformat(),
                        "action": "suspend",
                        "reason": judgment["suspend"],
                        "trading_day": day.isoformat(),
                    }
                )
            number = None
            if judgment["counts"]:
                number = 1 + sum(1 for item in record["days"] if item["counts"])
            entry = {"number": number, "trading_day": day.isoformat(), "stats": stats, "findings": list(findings), "pnl": pnl, **judgment}
            record["days"].append(entry)
            qualified = [item for item in record["days"] if item["counts"]]
            unresolved_day = any(item["counts"] is False for item in record["days"])
            if (
                len(qualified) == 20
                and not unresolved_day
                and record["state"] == "RUNNING"
                and [item["number"] for item in qualified] == list(range(1, 21))
            ):
                record["state"] = transition(record["state"], "complete")
                record["transitions"].append(
                    {"at": datetime.now(timezone.utc).isoformat(), "action": "complete", "reason": "20 qualified sessions"}
                )
            self._commit(record)
            return entry

    def resume(self, resolutions: list[dict]) -> dict:
        with self._locked():
            record = self._read()
            if record["state"] != "SUSPENDED":
                raise VerificationError(f"cannot resume from {record['state']}")
            updated = _resolve(record["events"], resolutions)
            open_blocking = [event for event in updated if event.get("status") != "resolved" and event.get("severity") in {"HIGH", "CRITICAL"}]
            if open_blocking:
                raise VerificationError("unresolved events remain")
            record["events"] = updated
            record["state"] = transition(record["state"], "resume", resolution_complete=True)
            record["transitions"].append(
                {
                    "at": datetime.now(timezone.utc).isoformat(),
                    "action": "resume",
                    "reason": "resolved events",
                    "event_ids": [item["event_id"] for item in resolutions],
                }
            )
            return self._commit(record)

    def _commit(self, record: dict) -> dict:
        record["revision"] = int(record.get("revision") or 0) + 1
        stamped = stamp(record)
        self._write(stamped)
        return stamped

    def _read(self) -> dict:
        if not self.path.exists():
            raise FileNotFoundError(self.path)
        try:
            record = json.loads(self.path.read_text())
        except json.JSONDecodeError as exc:
            raise VerificationError("evaluation record is corrupt") from exc
        verify(record)
        return record

    def _read_candidate(self) -> dict:
        if not self.candidate_path.exists():
            raise FileNotFoundError(self.candidate_path)
        try:
            candidate = json.loads(self.candidate_path.read_text())
        except json.JSONDecodeError as exc:
            raise VerificationError("baseline candidate is corrupt") from exc
        verify(candidate)
        if candidate.get("kind") != "baseline-candidate" or not isinstance(candidate.get("baseline"), dict):
            raise VerificationError("baseline candidate is incomplete")
        return candidate

    def _write(self, record: dict) -> None:
        self._write_path(self.path, record)

    def _write_path(self, path: Path, record: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        payload = json.dumps(record, ensure_ascii=False, indent=2, default=str) + "\n"
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)

    def _locked(self):
        return _FileLock(self.root, self.lock_path)


class _FileLock:
    def __init__(self, root: Path, path: Path) -> None:
        self.root = root
        self.path = path
        self.handle = None

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+")
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self.handle is not None:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()


def save_revision(store: EvaluationStore, record: dict, expected_revision: int) -> dict:
    """Write only when the caller still holds the revision it read."""
    with store._locked():
        current = store._read()
        if int(current.get("revision") or 0) != expected_revision:
            raise ConflictError("evaluation record changed; reload it before writing")
        record["revision"] = expected_revision
        return store._commit(record)


def _event_id() -> str:
    return f"evt-{uuid.uuid4().hex}"


def _suspension_event(severity: str, day: date, findings: list[str]) -> dict:
    return {
        "event_id": _event_id(),
        "code": "evaluation_suspended",
        "severity": severity,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "trading_day": day.isoformat(),
        "subject": day.isoformat(),
        "cause": ", ".join(findings) or severity,
        "status": "open",
        "resolved_at": None,
        "evidence": None,
        "resolver": None,
        "approver": None,
        "approval_basis": None,
        "resume_allowed": False,
    }


def _resolve(events: list[dict], resolutions: list[dict]) -> list[dict]:
    if not resolutions:
        raise VerificationError("resume requires a resolution for every open suspension")
    by_id = {item.get("event_id"): item for item in resolutions}
    if len(by_id) != len(resolutions) or None in by_id:
        raise VerificationError("each resolution needs its own event_id")
    updated = []
    open_ids = [event.get("event_id") for event in events if event.get("status") == "open" and event.get("severity") in {"HIGH", "CRITICAL"}]
    if set(open_ids) != set(by_id):
        raise VerificationError("every open HIGH or CRITICAL event must be resolved together")
    for event in events:
        if event.get("event_id") not in by_id:
            updated.append(event)
            continue
        resolution = by_id[event["event_id"]]
        updated.append(_apply_resolution(event, resolution))
    return updated


def _apply_resolution(event: dict, resolution: dict) -> dict:
    if event.get("status") != "open":
        raise VerificationError("a resolved event cannot be changed")
    evidence = _text(resolution.get("evidence"))
    resolver = _text(resolution.get("resolver"))
    resolved_at = _text(resolution.get("resolved_at"))
    if not evidence or not resolver or not resolved_at:
        raise VerificationError("resolution requires evidence, resolver, and resolved_at")
    if "approval" in resolution:
        raise VerificationError("a Boolean approval is not a resolution")
    severity = event.get("severity")
    approver = _text(resolution.get("approver"))
    basis = _text(resolution.get("approval_basis"))
    if severity == "CRITICAL" and (not approver or not basis):
        raise VerificationError("critical resolution requires an approver and an approval basis")
    changed = dict(event)
    changed.update(
        {
            "status": "resolved",
            "resolved_at": resolved_at,
            "evidence": evidence,
            "resolver": resolver,
            "approver": approver,
            "approval_basis": basis,
            "resume_allowed": True,
        }
    )
    return changed


def _text(value) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()
