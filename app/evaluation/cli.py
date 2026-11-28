"""Local evaluation commands. They do not place orders or commit a database transaction."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.guard import database_name
from app.evaluation.errors import EvaluationError
from app.evaluation.integrity import verify
from app.evaluation.report import render_daily, render_final, render_progress
from app.evaluation.service import assert_final_ready, commit_baseline, confirm_running, observe_day, prepare_baseline
from app.evaluation.store import EvaluationStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.evaluation")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init")
    init.add_argument("--root", default="evaluation-records")
    init.add_argument("--id", default="phase5a-20d")
    init.add_argument("--symbols", nargs="+", required=True)

    prepare = commands.add_parser("prepare")
    prepare.add_argument("--root", default="evaluation-records")
    prepare.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    prepare.add_argument("--evidence", required=True)

    commit = commands.add_parser("commit-baseline")
    commit.add_argument("--root", default="evaluation-records")
    commit.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    commit.add_argument("--evidence", required=True)

    discard = commands.add_parser("discard-candidate")
    discard.add_argument("--root", default="evaluation-records")

    start = commands.add_parser("confirm-start")
    start.add_argument("--root", default="evaluation-records")
    start.add_argument("--at", required=True)
    start.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    start.add_argument("--evidence", required=True)

    observe = commands.add_parser("observe")
    observe.add_argument("--root", default="evaluation-records")
    observe.add_argument("--date", required=True)
    observe.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    observe.add_argument("--checklist")
    observe.add_argument("--evidence", required=True)

    resume = commands.add_parser("resume")
    resume.add_argument("--root", default="evaluation-records")
    resume.add_argument("--resolutions", required=True)

    progress = commands.add_parser("progress-report")
    progress.add_argument("--root", default="evaluation-records")

    final = commands.add_parser("final")
    final.add_argument("--root", default="evaluation-records")

    verify_command = commands.add_parser("verify")
    verify_command.add_argument("--root", default="evaluation-records")

    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            EvaluationStore(Path(args.root)).create(args.id, args.symbols)
        elif args.command == "prepare":
            evidence = _evidence(args.evidence)
            _with_database(args, lambda store, session: prepare_baseline(store, session, args.database_url, evidence))
        elif args.command == "commit-baseline":
            saved_before = EvaluationStore(Path(args.root)).load()
            try:
                _with_database(
                    args,
                    lambda store, session: commit_baseline(store, _evidence(args.evidence), session=session),
                )
            except EvaluationError:
                saved_after = EvaluationStore(Path(args.root)).load()
                if saved_before.get("baseline") is None and saved_after.get("baseline") is not None:
                    print("official baseline is saved; it will not be created again")
                    return 0
                raise
        elif args.command == "discard-candidate":
            EvaluationStore(Path(args.root)).discard_candidate()
        elif args.command == "confirm-start":
            started = datetime.fromisoformat(args.at)
            evidence = _evidence(args.evidence)
            _with_database(args, lambda store, session: confirm_running(store, session, started, evidence))
        elif args.command == "observe":
            checklist = json.loads(Path(args.checklist).read_text()) if args.checklist else None
            evidence = _evidence(args.evidence)
            entry = _with_database(
                args,
                lambda store, session: observe_day(
                    store,
                    session,
                    datetime.fromisoformat(args.date).date(),
                    checklist,
                    args.database_url,
                    evidence,
                ),
            )
            destination = Path(args.root) / "daily" / f"{args.date}.md"
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(render_daily(EvaluationStore(Path(args.root)).load(), entry))
        elif args.command == "resume":
            resolutions = json.loads(Path(args.resolutions).read_text())
            if not isinstance(resolutions, list):
                raise EvaluationError("resolutions must be a list")
            EvaluationStore(Path(args.root)).resume(resolutions)
        elif args.command == "progress-report":
            text = render_progress(EvaluationStore(Path(args.root)).load())
            _write_new(Path(args.root), "progress-report", text)
        elif args.command == "final":
            record = EvaluationStore(Path(args.root)).load()
            assert_final_ready(record)
            _write_new(Path(args.root), "final-report", render_final(record))
        elif args.command == "verify":
            verify(EvaluationStore(Path(args.root)).load())
    except (EvaluationError, ValueError, FileExistsError, FileNotFoundError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _evidence(path: str) -> dict:
    payload = json.loads(Path(path).read_text())
    if not isinstance(payload, dict):
        raise EvaluationError("runtime evidence must be an object")
    return payload


def _with_database(args, operation):
    url = args.database_url
    if database_name(url) != "asts":
        raise EvaluationError("evaluation commands refuse a database URL whose name is not asts")
    engine = create_engine(url, pool_pre_ping=True)
    store = EvaluationStore(Path(args.root))
    try:
        with Session(engine) as session:
            return operation(store, session)
    finally:
        engine.dispose()


def _write_new(root: Path, prefix: str, text: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = root / f"{prefix}-{stamp}.md"
    if destination.exists() or (prefix == "final-report" and (root / "final-report.md").exists()):
        raise EvaluationError("refusing to overwrite an existing report")
    destination.write_text(text)


if __name__ == "__main__":
    raise SystemExit(main())
