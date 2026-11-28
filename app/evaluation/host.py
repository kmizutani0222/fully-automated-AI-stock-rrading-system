"""Host-side Docker checks and one-off evaluation containers.

Docker inspect runs only in this process. The evaluation container joins the
existing Compose network and does not receive the Docker socket. The image
entrypoint is replaced with Python so the container does not run migrations.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from app.evaluation.environment import EXPECTED_DB_HOST, EXPECTED_DB_NAME, EXPECTED_DB_PORT, parse_container
from app.evaluation.errors import VerificationError
from app.evaluation.evidence import build_evidence, validate_evidence
from app.evaluation.integrity import verify

WORKTREE = Path(__file__).resolve().parents[2]
EVIDENCE_MOUNT = "/evidence/runtime.json"


def discover_runtime(runner=None, *, now: datetime | None = None) -> tuple[dict, str]:
    """Return secret-free evidence and the database URL. Callers must not print the URL."""
    command = runner or _run
    app_ids = _ids(command, "app")
    if len(app_ids) != 1:
        raise VerificationError(f"expected one running app container, found {len(app_ids)}")
    app = _inspect(command, app_ids[0])
    fact = parse_container(app)
    network = _database_network(command, app)
    evidence = build_evidence(fact, network, now or datetime.now(timezone.utc))
    validate_evidence(evidence, now=now or datetime.now(timezone.utc))
    url = _database_url(app)
    _require_operational_target(url)
    return evidence, url


def prepare_command(evidence: dict, *, worktree: Path, secret_file: Path, evidence_file: Path) -> list[str]:
    return _container_command(
        evidence,
        worktree=worktree,
        secret_file=secret_file,
        evidence_file=evidence_file,
        arguments=["-m", "app.evaluation", "prepare", "--evidence", EVIDENCE_MOUNT],
    )


def commit_command(evidence: dict, *, worktree: Path, secret_file: Path, evidence_file: Path) -> list[str]:
    return _container_command(
        evidence,
        worktree=worktree,
        secret_file=secret_file,
        evidence_file=evidence_file,
        arguments=["-m", "app.evaluation", "commit-baseline", "--evidence", EVIDENCE_MOUNT],
    )


def confirm_command(evidence: dict, *, worktree: Path, secret_file: Path, evidence_file: Path, started_at: str) -> list[str]:
    return _container_command(
        evidence,
        worktree=worktree,
        secret_file=secret_file,
        evidence_file=evidence_file,
        arguments=["-m", "app.evaluation", "confirm-start", "--evidence", EVIDENCE_MOUNT, "--at", started_at],
    )


def interpret_commit_result(returncode: int, baseline_saved: bool) -> str:
    """A lost success response must not start a second baseline."""
    if baseline_saved:
        return "already-saved"
    if returncode == 0:
        return "missing-baseline"
    return "not-saved"


def official_baseline_saved(root: Path) -> bool:
    path = root / "evaluation.json"
    if not path.exists():
        return False
    try:
        record = json.loads(path.read_text())
        verify(record)
    except (OSError, json.JSONDecodeError, VerificationError):
        return False
    return isinstance(record.get("baseline"), dict)


def write_secret_file(directory: Path, database_url: str) -> Path:
    """Store the URL where the shell history and process list do not show it."""
    _require_operational_target(database_url)
    path = directory / "database.env"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, f"DATABASE_URL={database_url}\n".encode())
    finally:
        os.close(fd)
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise VerificationError("database env file is not private")
    return path


def public_summary(evidence: dict) -> str:
    database = evidence.get("database") or {}
    return "\n".join(
        [
            f"source={evidence.get('source')}",
            f"container_id={evidence.get('container_id')}",
            f"container_name={evidence.get('container_name')}",
            f"image_id={evidence.get('image_id')}",
            f"started_at={evidence.get('started_at')}",
            f"restart_count={evidence.get('restart_count')}",
            f"network={evidence.get('network')}",
            f"database_host={database.get('host')}",
            f"database_port={database.get('port')}",
            f"database_name={database.get('database')}",
            f"trading_mode={evidence.get('trading_mode')}",
            f"live_trading_enabled={evidence.get('live_trading_enabled')}",
        ]
    )


def run_prepare(worktree: Path = WORKTREE, inspect_runner=None, launch_runner=None) -> int:
    now = datetime.now(timezone.utc)
    evidence, url = discover_runtime(inspect_runner, now=now)
    return _with_secret(evidence, url, lambda secret, evidence_file: _docker(prepare_command(
        evidence, worktree=worktree, secret_file=secret, evidence_file=evidence_file
    ), launch_runner))


def run_commit(worktree: Path = WORKTREE, inspect_runner=None, launch_runner=None) -> int:
    now = datetime.now(timezone.utc)
    evidence, url = discover_runtime(inspect_runner, now=now)
    completed = _with_secret(
        evidence,
        url,
        lambda secret, evidence_file: _docker(
            commit_command(evidence, worktree=worktree, secret_file=secret, evidence_file=evidence_file),
            launch_runner,
        ),
    )
    saved = official_baseline_saved(worktree / "evaluation-records")
    outcome = interpret_commit_result(completed, saved)
    if outcome == "already-saved":
        print("official baseline is saved; it will not be created again")
        return 0
    return completed


def _with_secret(evidence: dict, url: str, operation) -> int:
    directory = Path(tempfile.mkdtemp(prefix="asts-eval-"))
    try:
        secret = write_secret_file(directory, url)
        evidence_file = directory / "runtime.json"
        evidence_file.write_text(json.dumps(evidence))
        os.chmod(evidence_file, 0o600)
        return operation(secret, evidence_file)
    finally:
        _remove_tree(directory)


def _container_command(evidence: dict, *, worktree: Path, secret_file: Path | None, evidence_file: Path, arguments: list[str]) -> list[str]:
    command = [
        "docker",
        "run",
        "--rm",
        "--network",
        evidence["network"],
        "--entrypoint",
        "python",
        "-v",
        f"{worktree}:/work",
        "-w",
        "/work",
        "-e",
        "PYTHONPATH=/work",
        "-v",
        f"{evidence_file}:{EVIDENCE_MOUNT}:ro",
    ]
    if secret_file is not None:
        command.extend(["--env-file", str(secret_file)])
    command.extend([evidence["image_id"], *arguments])
    if any("docker.sock" in item for item in command):
        raise VerificationError("the evaluation container must not receive the Docker socket")
    return command


def _database_network(command, app: dict) -> str:
    app_networks = ((app.get("NetworkSettings") or {}).get("Networks") or {})
    matched = []
    for db_id in _ids(command, "db"):
        inspected = _inspect(command, db_id)
        for name, details in ((inspected.get("NetworkSettings") or {}).get("Networks") or {}).items():
            names = set(details.get("Aliases") or []) | set(details.get("DNSNames") or [])
            if name in app_networks and "db" in names:
                matched.append(name)
    unique = sorted(set(matched))
    if len(unique) != 1:
        raise VerificationError("the app and db containers do not share one db network")
    return unique[0]


def _database_url(app: dict) -> str:
    for item in ((app.get("Config") or {}).get("Env") or []):
        if isinstance(item, str) and item.startswith("DATABASE_URL="):
            return item.split("=", 1)[1]
    raise VerificationError("the running app container has no database URL")


def _require_operational_target(url: str) -> None:
    from app.evaluation.environment import database_endpoint

    endpoint = database_endpoint(url)
    if endpoint["host"] != EXPECTED_DB_HOST or endpoint["port"] != EXPECTED_DB_PORT or endpoint["database"] != EXPECTED_DB_NAME:
        raise VerificationError("database URL is not the in-network db:5432/asts target")
    if ":55432" in url or "@localhost" in url or "@127.0.0.1" in url:
        raise VerificationError("the host published port is not the evaluation database target")


def _ids(command, service: str) -> list[str]:
    text = command(["docker", "ps", "-q", "--filter", f"label=com.docker.compose.service={service}", "--filter", "status=running"])
    return [item for item in text.split() if item]


def _inspect(command, container_id: str) -> dict:
    listed = json.loads(command(["docker", "inspect", container_id]))
    if not isinstance(listed, list) or len(listed) != 1:
        raise VerificationError("docker inspect did not return the selected container")
    return listed[0]


def _docker(command: list[str], runner) -> int:
    if runner is not None:
        return int(runner(command))
    completed = subprocess.run(command, check=False)
    return completed.returncode


def _run(command: list[str]) -> str:
    completed = subprocess.run(command, check=True, capture_output=True, text=True)
    return completed.stdout


def _remove_tree(directory: Path) -> None:
    if not directory.exists():
        return
    for path in sorted(directory.rglob("*"), reverse=True):
        if path.is_file() or path.is_symlink():
            path.unlink()
    directory.rmdir()


def _unchanged(before: dict, after: dict) -> None:
    same_runtime(before, after)
