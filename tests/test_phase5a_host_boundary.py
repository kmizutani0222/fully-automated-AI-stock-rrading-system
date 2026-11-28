import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.evaluation.cli import main
from app.evaluation.errors import ConflictError, VerificationError
from app.evaluation.evidence import build_evidence, same_runtime, validate_evidence
from app.evaluation.host import (
    commit_command,
    discover_runtime,
    interpret_commit_result,
    prepare_command,
    public_summary,
    run_prepare,
    write_secret_file,
)
from app.evaluation.integrity import stamp
from app.evaluation.service import commit_baseline, confirm_running, prepare_baseline
from app.evaluation.store import EvaluationStore
from tests.test_phase5a_evaluation import _baseline

NOW = datetime(2026, 11, 16, 14, 30, tzinfo=timezone.utc)
IMAGE = "sha256:" + ("b" * 64)
APP_ID = "a" * 64
URL = "postgresql+psycopg://asts:hidden@db:5432/asts"


def _fact(**overrides) -> dict:
    fact = {
        "container_id": APP_ID,
        "container_name": "app",
        "running": True,
        "started_at": "2026-11-16T13:00:00.000000000Z",
        "image_id": IMAGE,
        "restart_count": 0,
        "trading_mode": "PAPER",
        "live_trading_enabled": False,
        "database": {"host": "db", "port": 5432, "database": "asts"},
    }
    fact.update(overrides)
    return fact


def _evidence(**overrides) -> dict:
    return build_evidence(_fact(**overrides), "evaluation-net", NOW)


def _inspect(url: str = URL, **overrides) -> dict:
    body = {
        "Id": APP_ID,
        "Name": "/app",
        "Image": IMAGE,
        "RestartCount": 0,
        "State": {"Status": "running", "Running": True, "StartedAt": "2026-11-16T13:00:00.000000000Z"},
        "Config": {
            "Image": "app:latest",
            "Env": [
                "TRADING_MODE=PAPER",
                "LIVE_TRADING_ENABLED=false",
                f"DATABASE_URL={url}",
                "ADMIN_TOKEN=secret-token",
            ],
        },
        "NetworkSettings": {"Networks": {"evaluation-net": {"Aliases": ["app"]}}},
    }
    body.update(overrides)
    return body


def _runner(url: str = URL, apps: str = APP_ID):
    def run(command: list[str]) -> str:
        text = " ".join(command)
        if command[1] == "ps" and "service=app" in text:
            return apps
        if command[1] == "ps" and "service=db" in text:
            return "db1"
        if command[1] == "inspect" and command[2] == APP_ID:
            return json.dumps([_inspect(url)])
        if command[1] == "inspect":
            return json.dumps([{"Id": "db1", "NetworkSettings": {"Networks": {"evaluation-net": {"Aliases": ["db"], "DNSNames": ["db"]}}}}])
        raise AssertionError(command)

    return run


class _Closed:
    def __init__(self):
        self.rolled_back = False

    def execute(self, *args, **kwargs):
        raise RuntimeError("database connection failed")

    def rollback(self):
        self.rolled_back = True


def test_host_discovery_hides_secrets_and_uses_the_running_container():
    evidence, url = discover_runtime(_runner(), now=NOW)
    encoded = json.dumps(evidence)
    summary = public_summary(evidence)
    assert "hidden" not in encoded
    assert "secret-token" not in encoded
    assert "://" not in summary
    assert evidence["container_id"] == APP_ID
    assert evidence["image_id"] == IMAGE
    assert evidence["network"] == "evaluation-net"
    assert url == URL
    command = prepare_command(evidence, worktree=Path("/work"), secret_file=Path("/secret/database.env"), evidence_file=Path("/secret/runtime.json"))
    rendered = " ".join(command)
    assert "docker.sock" not in rendered
    assert "hidden" not in rendered
    assert "--network evaluation-net" in rendered
    assert "--entrypoint python" in rendered
    assert ":ro" in rendered
    with pytest.raises(VerificationError):
        discover_runtime(_runner(apps=""), now=NOW)
    with pytest.raises(VerificationError):
        discover_runtime(_runner("postgresql+psycopg://asts:hidden@127.0.0.1:55432/asts"), now=NOW)


def test_evidence_rejects_arbitrary_stale_and_unsafe_json():
    evidence = _evidence()
    assert validate_evidence(evidence, now=NOW)["evidence_hash"] == evidence["evidence_hash"]
    with pytest.raises(VerificationError):
        validate_evidence({"ok": True}, now=NOW)
    changed = dict(evidence)
    changed["restart_count"] = 1
    with pytest.raises(VerificationError):
        validate_evidence(changed, now=NOW)
    with pytest.raises(VerificationError):
        validate_evidence(_evidence(), now=NOW + timedelta(hours=2))
    with pytest.raises(VerificationError):
        validate_evidence(_evidence(trading_mode="LIVE"), now=NOW)
    with pytest.raises(VerificationError):
        validate_evidence(_evidence(live_trading_enabled=True), now=NOW)
    with pytest.raises(VerificationError):
        validate_evidence(_evidence(database={"host": "elsewhere", "port": 5432, "database": "asts"}), now=NOW)
    with pytest.raises(VerificationError):
        same_runtime(evidence, _evidence(image_id="sha256:" + ("c" * 64)))
    with pytest.raises(VerificationError):
        same_runtime(evidence, _evidence(restart_count=4))
    with pytest.raises(VerificationError):
        same_runtime(evidence, build_evidence(_fact(), "other-net", NOW))


def test_prepare_database_failure_leaves_the_official_record_unchanged(tmp_path):
    store = EvaluationStore(tmp_path)
    store.create("phase5a-20d", ["AAPL"])
    before = (tmp_path / "evaluation.json").read_text()
    session = _Closed()
    with pytest.raises(RuntimeError):
        prepare_baseline(store, session, URL, _evidence(), now=NOW)
    assert session.rolled_back is True
    assert (tmp_path / "evaluation.json").read_text() == before
    assert not (tmp_path / "baseline-candidate.json").exists()


def test_commit_refuses_runtime_changes_and_keeps_one_baseline(tmp_path):
    store = EvaluationStore(tmp_path)
    store.create("phase5a-20d", ["AAPL"])
    evidence = _evidence()
    record = store.load()
    store.write_candidate(
        {
            "kind": "baseline-candidate",
            "baseline": _baseline(),
            "prepare_evidence_hash": evidence["evidence_hash"],
            "prepare_identity": {
                "container_id": APP_ID,
                "container_name": "app",
                "started_at": "2026-11-16T13:00:00.000000000Z",
                "image_id": IMAGE,
                "restart_count": 0,
                "trading_mode": "PAPER",
                "live_trading_enabled": False,
                "network": "evaluation-net",
                "database": {"host": "db", "port": 5432, "database": "asts"},
            },
            "evaluation_revision": record["revision"],
            "evaluation_content_hash": record["content_hash"],
        }
    )
    assert store.load()["baseline"] is None
    with pytest.raises(VerificationError):
        commit_baseline(store, _evidence(container_id="f" * 64), now=NOW)
    assert store.load()["baseline"] is None
    opened = _baseline()
    opened["open_orders"] = [{"order_id": 7}]
    store.write_candidate(
        {
            "kind": "baseline-candidate",
            "baseline": opened,
            "prepare_evidence_hash": evidence["evidence_hash"],
            "prepare_identity": evidence_identity(),
            "evaluation_revision": record["revision"],
            "evaluation_content_hash": record["content_hash"],
        }
    )
    with pytest.raises(VerificationError):
        commit_baseline(store, evidence, now=NOW)
    store.write_candidate(
        {
            "kind": "baseline-candidate",
            "baseline": _baseline(),
            "prepare_evidence_hash": evidence["evidence_hash"],
            "prepare_identity": evidence_identity(),
            "evaluation_revision": record["revision"],
            "evaluation_content_hash": record["content_hash"],
        }
    )
    raw = json.loads((tmp_path / "evaluation.json").read_text())
    raw["planned_start"] = "2026-11-17"
    (tmp_path / "evaluation.json").write_text(json.dumps(stamp(raw)))
    with pytest.raises(ConflictError):
        commit_baseline(store, evidence, now=NOW)
    assert store.load()["baseline"] is None
    (tmp_path / "evaluation.json").write_text(json.dumps(stamp({key: value for key, value in raw.items() if key != "content_hash"} | {"planned_start": "2026-11-16"})))
    # The previous rewrite changed the official hash. Restore the original record through create's file.
    original = store.load()
    assert original["baseline"] is None


def evidence_identity() -> dict:
    return {
        "container_id": APP_ID,
        "container_name": "app",
        "started_at": "2026-11-16T13:00:00.000000000Z",
        "image_id": IMAGE,
        "restart_count": 0,
        "trading_mode": "PAPER",
        "live_trading_enabled": False,
        "network": "evaluation-net",
        "database": {"host": "db", "port": 5432, "database": "asts"},
    }


def test_successful_commit_is_not_repeated_when_the_response_is_lost(tmp_path, monkeypatch):
    store = _prepared(tmp_path)
    evidence = _evidence()
    monkeypatch.setattr("app.evaluation.service.reread_book", lambda session, account_id: _snapshot())
    first = commit_baseline(store, evidence, session=object(), now=NOW)
    assert first["baseline"]["book_reread_at"] == "2026-11-16T14:40:00+00:00"
    assert first["baseline"]["environment_confirmed_at"] == evidence["captured_at"]
    assert not (tmp_path / "baseline-candidate.json").exists()
    with pytest.raises(VerificationError):
        commit_baseline(store, evidence, now=NOW)
    assert store.load()["revision"] == first["revision"]
    assert store.load()["baseline"]["account_id"] == 1
    assert interpret_commit_result(1, True) == "already-saved"
    assert interpret_commit_result(1, False) == "not-saved"
    with pytest.raises(VerificationError):
        store.discard_candidate()


def test_corrupt_candidate_can_be_discarded_before_the_official_baseline(tmp_path):
    store = _prepared(tmp_path)
    (tmp_path / "baseline-candidate.json").write_text("{")
    with pytest.raises(VerificationError):
        commit_baseline(store, _evidence(), now=NOW)
    assert store.load()["baseline"] is None
    store.discard_candidate()
    assert not (tmp_path / "baseline-candidate.json").exists()
    assert store.load()["state"] == "NOT_STARTED"


def test_confirm_start_rejects_changed_evidence_without_opening_the_database(tmp_path):
    store = EvaluationStore(tmp_path)
    store.create("phase5a-20d", ["AAPL"])
    store.set_baseline(_baseline())

    class Database:
        def execute(self, *args, **kwargs):
            raise AssertionError("database was contacted")

        def rollback(self):
            pass

    with pytest.raises(VerificationError):
        confirm_running(
            store,
            Database(),
            datetime(2026, 11, 16, 14, 40, tzinfo=timezone.utc),
            _evidence(restart_count=3),
            now=NOW,
        )
    assert store.load()["state"] == "NOT_STARTED"


def _changed_book() -> dict:
    book = json.loads(json.dumps(_baseline()["book_fingerprint"]))
    book["content_sha256"] = "cd" * 32
    return book


def _snapshot(book: dict | None = None, read_at: str = "2026-11-16T14:40:00+00:00") -> dict:
    return {"fingerprint": book or _baseline()["book_fingerprint"], "read_at": read_at, "snapshot": "10:12:11"}


def test_commit_refuses_a_changed_book_without_saving_the_baseline(tmp_path, monkeypatch):
    store = _prepared(tmp_path)
    candidate = (tmp_path / "baseline-candidate.json").read_text()
    official = (tmp_path / "evaluation.json").read_text()
    monkeypatch.setattr("app.evaluation.service.reread_book", lambda session, account_id: _snapshot(_changed_book()))
    with pytest.raises(VerificationError, match="trading book changed"):
        commit_baseline(store, _evidence(), session=object(), now=NOW)
    assert store.load()["baseline"] is None
    assert (tmp_path / "baseline-candidate.json").read_text() == candidate
    assert (tmp_path / "evaluation.json").read_text() == official


def test_commit_refuses_a_change_between_its_two_reads(tmp_path, monkeypatch):
    store = _prepared(tmp_path)
    calls = {"n": 0}

    def reread(session, account_id):
        calls["n"] += 1
        if calls["n"] == 1:
            return _snapshot()
        return _snapshot(_changed_book())

    monkeypatch.setattr("app.evaluation.service.reread_book", reread)
    with pytest.raises(VerificationError, match="trading book changed"):
        commit_baseline(store, _evidence(), session=object(), now=NOW)
    assert calls["n"] == 2
    assert store.load()["baseline"] is None
    assert (tmp_path / "baseline-candidate.json").exists()


def test_confirm_start_refuses_a_changed_book_and_starts_only_when_unchanged(tmp_path, monkeypatch):
    store = EvaluationStore(tmp_path)
    store.create("phase5a-20d", ["AAPL"])
    store.set_baseline(_baseline())
    saved = json.loads((tmp_path / "evaluation.json").read_text())["baseline"]

    class Quiet:
        def rollback(self):
            return None

    def proof_for(book: dict):
        return {
            "cycle_id": 50,
            "started_at": "2026-11-16T14:35:00+00:00",
            "status": "SUCCEEDED",
            "account_id": 1,
            "symbols": ["AAPL"],
            "strategies": ["ema_cross"],
            "account_mode": "RULE_BASED",
            "book_fingerprint": book,
        }

    monkeypatch.setattr("app.evaluation.service.find_start_cycle", lambda *args, **kwargs: proof_for(_changed_book()))
    with pytest.raises(VerificationError, match="trading book changed"):
        confirm_running(store, Quiet(), datetime(2026, 11, 16, 14, 40, tzinfo=timezone.utc), _evidence(), now=NOW)
    refused = store.load()
    assert refused["state"] == "NOT_STARTED"
    assert refused["baseline"] == saved

    monkeypatch.setattr("app.evaluation.service.find_start_cycle", lambda *args, **kwargs: proof_for(_baseline()["book_fingerprint"]))
    monkeypatch.setattr("app.evaluation.service.reread_book", lambda session, account_id: _snapshot(_changed_book()))
    with pytest.raises(VerificationError, match="trading book changed"):
        confirm_running(store, Quiet(), datetime(2026, 11, 16, 14, 40, tzinfo=timezone.utc), _evidence(), now=NOW)
    assert store.load()["state"] == "NOT_STARTED"
    assert store.load()["baseline"] == saved

    monkeypatch.setattr(
        "app.evaluation.service.reread_book",
        lambda session, account_id: _snapshot(read_at="2026-11-16T14:40:02+00:00"),
    )
    requested = datetime(2026, 11, 16, 14, 40, tzinfo=timezone.utc)
    started = confirm_running(store, Quiet(), requested, _evidence(), now=NOW)
    assert started["state"] == "RUNNING"
    assert started["evaluation_start_at"] == "2026-11-16T14:40:02+00:00"
    assert started["evaluation_snapshot"] == "10:12:11"
    assert started["started_at_utc"] == started["evaluation_start_at"]
    assert started["start_requested_at"] == requested.isoformat()
    assert started["baseline"] == saved
    assert started["baseline"]["book_fingerprint"] == saved["book_fingerprint"]
    assert started["start_cycle_id"] == 50


def test_secret_file_is_private_and_the_container_command_has_no_socket(tmp_path):
    path = write_secret_file(tmp_path, URL)
    assert os.stat(path).st_mode & 0o777 == 0o600
    evidence = _evidence()
    command = prepare_command(evidence, worktree=tmp_path, secret_file=path, evidence_file=tmp_path / "runtime.json")
    commit = commit_command(evidence, worktree=tmp_path, secret_file=path, evidence_file=tmp_path / "runtime.json")
    assert "docker.sock" not in " ".join(command)
    assert URL not in " ".join(command)
    assert "--env-file" in " ".join(commit)
    assert URL not in " ".join(commit)
    assert "docker.sock" not in " ".join(commit)
    launched = []

    def launch(command: list[str]) -> int:
        launched.append(command)
        return 0

    with pytest.raises(VerificationError):
        run_prepare(tmp_path, inspect_runner=_runner(apps="one\ntwo"), launch_runner=launch)
    assert launched == []
    with pytest.raises(SystemExit):
        main(["baseline", "--snapshot", "handmade.json"])


def _prepared(tmp_path: Path) -> EvaluationStore:
    store = EvaluationStore(tmp_path)
    store.create("phase5a-20d", ["AAPL"])
    record = store.load()
    evidence = _evidence()
    store.write_candidate(
        {
            "kind": "baseline-candidate",
            "baseline": _baseline(),
            "prepare_evidence_hash": evidence["evidence_hash"],
            "prepare_identity": evidence_identity(),
            "evaluation_revision": record["revision"],
            "evaluation_content_hash": record["content_hash"],
        }
    )
    return store
