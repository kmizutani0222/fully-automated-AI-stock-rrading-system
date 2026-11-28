import json
import threading
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.db.guard import database_name
from app.evaluation.attribution import attribute_closed, cumulative
from app.evaluation.checklist import API_HEALTH_COMMAND, qualifies, validate_checklist
from app.evaluation.cli import main
from app.evaluation.environment import assess_environment, environment_signature, parse_container
from app.evaluation.errors import ConflictError, VerificationError
from app.evaluation.reader import begin_snapshot, prove_database_target, read_server_identity, validate_baseline
from app.evaluation.report import render_daily
from app.evaluation.rules import judge_day, safety_findings
from app.evaluation.service import assert_final_ready, decide_start
from app.evaluation.store import BASELINE_SHA, EvaluationStore, save_revision
from app.evaluation.calendar_rules import REGULAR_BARS, expected_bar_count, next_trading_days, session_kind

UTC = timezone.utc
NOW = datetime(2026, 11, 16, 21, 0, tzinfo=UTC)


def _baseline(store_symbols=None) -> dict:
    return {
        "captured_at": "2026-11-16T14:30:00+00:00",
        "captured_at_eastern": "2026-11-16T09:30:00-05:00",
        "current_database": "asts",
        "database": {
            "host": "db",
            "port": 5432,
            "database": "asts",
            "server_addr": "10.1.0.5",
            "server_port": 5432,
            "server_version": "16.4",
            "host_verified": True,
        },
        "environment_confirmed_at": "2026-11-16T14:30:05+00:00",
        "connection_ok": True,
        "account_id": 1,
        "account_name": "paper",
        "account_mode": "RULE_BASED",
        "symbols": store_symbols or ["AAPL"],
        "strategies": ["ema_cross"],
        "risk_settings": {},
        "balances": {
            "USD": {"ledger_id": 10, "balance": "9801.55736103"},
            "JPY": {"ledger_id": 11, "balance": "1000000.00000000"},
        },
        "positions": [],
        "open_orders": [],
        "environment": {
            "status": "VERIFIED",
            "container_name": "app",
            "container_id": "a" * 64,
            "image_id": "sha256:" + ("b" * 64),
            "running": True,
            "started_at": "2026-11-16T13:00:00.000000000Z",
            "restart_count": 0,
            "network": "evaluation-net",
            "trading_mode": "PAPER",
            "live_trading_enabled": False,
            "database_host": "db",
            "database_port": 5432,
            "database_name": "asts",
        },
        "evaluation_id": "phase5a-20d",
        "baseline_sha": BASELINE_SHA,
        "book_fingerprint": {
            "algorithm": "sha256-v1",
            "scope": ["accounts", "orders", "order_events", "executions", "positions", "cash_ledger"],
            "excluded": ["scheduler_jobs", "job_executions", "market_bars", "notifications", "portfolio_snapshots"],
            "counts": {"orders": 0, "order_events": 0, "executions": 0, "positions": 0, "ledger": 2},
            "max_ids": {"orders": None, "order_events": None, "executions": None, "positions": None, "ledger": 11},
            "content_sha256": "ab" * 32,
        },
    }


def _record():
    return {"evaluation_id": "phase5a-20d", "baseline_sha": BASELINE_SHA, "symbols": ["AAPL"], "strategy": "ema_cross"}


def _stats(day: date | None = None) -> dict:
    session = day or date(2026, 11, 16)
    bars = expected_bar_count(session)
    return {
        "fetched_bars": bars,
        "missing_bars": 0,
        "succeeded_cycles": 1,
        "failed_cycles": 0,
        "environment_trading_mode": "PAPER",
        "environment_live_trading_enabled": False,
        "current_database": "asts",
        "container_database": "asts",
        "ledger_observed": True,
        "ledger_breaks": 0,
        "duplicate_orders": 0,
        "duplicate_executions": 0,
        "protective_observed": True,
        "protective_stuck": 0,
        "gap_handled": True,
    }


def _pnl(amount: str = "0") -> dict:
    return {
        "daily_evaluation_realized": amount,
        "daily_excluded": "0",
        "pre_existing_excluded": "0",
        "uncalculated_positions": 0,
        "evaluation_mark_pnl": None,
        "cumulative_evaluation_realized": amount,
        "pnl_after_costs": amount,
    }


def _health_output(status: str = "ok", database: str = "ok", mode: str = "PAPER", live: bool = False, http: int = 200) -> str:
    body = json.dumps(
        {
            "status": status,
            "database": database,
            "trading_mode": mode,
            "live_trading_enabled": live,
            "trading_enabled": False,
        }
    )
    return f"{body}\n{http}"


def _api_evidence(**overrides) -> dict:
    item = {
        "value": True,
        "source": "COMMAND_OUTPUT",
        "checked_at": NOW.isoformat(),
        "command": API_HEALTH_COMMAND,
        "exit_code": 0,
        "output": _health_output(),
    }
    item.update(overrides)
    return item


def _checklist(**overrides) -> dict:
    item = {"value": True, "source": "AUTOMATED", "checked_at": NOW.isoformat()}
    payload = {
        name: dict(item)
        for name in (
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
    }
    payload["api_ok"] = _api_evidence()
    payload.update(overrides)
    return payload


def _running(root: Path) -> EvaluationStore:
    store = EvaluationStore(root)
    store.create("phase5a-20d", ["AAPL"])
    store.set_baseline(_baseline())
    store.confirm_start(started_at=datetime(2026, 11, 16, 14, 35, tzinfo=UTC), eastern="2026-11-16T09:35:00-05:00", cycle_id=50)
    return store


def _verified_fact(**overrides) -> dict:
    fact = {
        "container_name": "fully-automated-ai-stock-rrading-system-app-1",
        "container_id": "abc",
        "image": "app",
        "running": True,
        "status": "running",
        "trading_mode": "PAPER",
        "live_trading_enabled": False,
        "database": {"host": "db", "port": 5432, "database": "asts"},
    }
    fact.update(overrides)
    return fact


def test_start_boundary_keeps_pre_start_pnl_out_and_post_read_pnl_in():
    from app.evaluation.service import _pnl

    baseline = _baseline()
    baseline["positions"] = [
        {
            "position_id": 5,
            "symbol": "AAPL",
            "realized_pnl": "10",
            "opened_at": "2026-11-13T15:00:00+00:00",
        }
    ]
    record = {"evaluation_start_at": "2026-11-16T14:40:00+00:00", "days": [], "baseline": baseline}
    costs = {"spread_cost": "0", "slippage_cost": "0", "commission": "0", "buy_fills": []}
    pre_start = {
        **costs,
        "position_realized": [
            {
                "position_id": 8,
                "symbol": "AAPL",
                "opened_at": "2026-11-16T14:39:30+00:00",
                "realized_pnl": "7",
            }
        ],
    }
    blocked = _pnl(record, pre_start, baseline)
    assert blocked["daily_evaluation_realized"] is None
    assert blocked["uncalculated_positions"] == 1
    existing = {
        **costs,
        "position_realized": [
            {
                "position_id": 5,
                "symbol": "AAPL",
                "opened_at": "2026-11-13T15:00:00+00:00",
                "closed_at": "2026-11-16T14:40:01+00:00",
                "realized_pnl": "16",
            }
        ],
    }
    excluded = _pnl(record, existing, baseline)
    assert excluded["daily_evaluation_realized"] == "0"
    assert excluded["daily_excluded"] == "6"
    opened = {
        **costs,
        "position_realized": [
            {
                "position_id": 9,
                "symbol": "AAPL",
                "opened_at": "2026-11-16T14:40:01+00:00",
                "closed_at": "2026-11-16T14:40:03+00:00",
                "realized_pnl": "4",
            }
        ],
    }
    included = _pnl(record, opened, baseline)
    assert included["daily_evaluation_realized"] == "4"
    assert included["pnl_after_costs"] == "4"
    assert baseline["captured_at"] == "2026-11-16T14:30:00+00:00"
    spanning = _pnl(
        record,
        {
            **costs,
            "position_realized": [
                {
                    "position_id": 12,
                    "symbol": "AAPL",
                    "opened_at": "2026-11-16T14:10:00+00:00",
                    "realized_pnl": "4",
                    "visible_at_start": False,
                }
            ],
        },
        baseline,
    )
    assert spanning["daily_evaluation_realized"] == "4"
    addon = _pnl(
        record,
        {
            **costs,
            "position_realized": [
                {
                    "position_id": 5,
                    "symbol": "AAPL",
                    "opened_at": "2026-11-13T15:00:00+00:00",
                    "realized_pnl": "16",
                    "visible_at_start": False,
                }
            ],
            "buy_fills": [
                {
                    "execution_id": 3,
                    "symbol": "AAPL",
                    "side": "BUY",
                    "executed_at": "2026-11-16T14:10:00+00:00",
                    "visible_at_start": False,
                }
            ],
        },
        baseline,
    )
    assert addon["daily_evaluation_realized"] is None
    assert addon["uncalculated_positions"] == 1
    unknown_new = _pnl(
        record,
        {
            **costs,
            "position_realized": [
                {
                    "position_id": 13,
                    "symbol": "AAPL",
                    "opened_at": "2026-11-16T14:10:00+00:00",
                    "realized_pnl": "4",
                    "visible_at_start": None,
                }
            ],
        },
        baseline,
    )
    assert unknown_new["daily_evaluation_realized"] is None
    unknown_buy = _pnl(
        record,
        {
            **costs,
            "position_realized": [
                {
                    "position_id": 5,
                    "symbol": "AAPL",
                    "opened_at": "2026-11-13T15:00:00+00:00",
                    "realized_pnl": "16",
                }
            ],
            "buy_fills": [
                {
                    "symbol": "AAPL",
                    "side": "BUY",
                    "executed_at": "2026-11-13T15:00:00+00:00",
                    "visible_at_start": None,
                }
            ],
        },
        baseline,
    )
    assert unknown_buy["daily_evaluation_realized"] is None
    assert unknown_buy["uncalculated_positions"] == 1


def test_calendar_counts_early_close_and_skips_holidays():
    assert session_kind(date(2026, 11, 14)) is None
    assert session_kind(date(2026, 11, 26)) is None
    assert expected_bar_count(date(2026, 11, 16)) == REGULAR_BARS
    assert expected_bar_count(date(2026, 11, 27)) == 42
    assert expected_bar_count(date(2026, 12, 24)) == 42
    days = next_trading_days(date(2026, 11, 16), 20)
    assert days[-1] == date(2026, 12, 14)
    assert date(2026, 11, 26) not in days
    assert date(2026, 11, 27) in days


def test_baseline_rejects_incomplete_and_second_write(tmp_path):
    store = EvaluationStore(tmp_path)
    store.create("phase5a-20d", ["AAPL"])
    with pytest.raises(VerificationError):
        store.set_baseline({})
    store.set_baseline(_baseline())
    with pytest.raises(VerificationError):
        store.set_baseline(_baseline())


def test_open_orders_are_kept_and_block_start(tmp_path):
    store = EvaluationStore(tmp_path)
    store.create("phase5a-20d", ["AAPL"])
    payload = _baseline()
    payload["open_orders"] = [{"order_id": 7, "side": "SELL"}]
    with pytest.raises(VerificationError):
        store.set_baseline(payload)
    assert store.load()["baseline"] is None
    assert store.load()["state"] == "NOT_STARTED"


def test_direct_baseline_edit_breaks_the_hash(tmp_path):
    store = EvaluationStore(tmp_path)
    store.create("phase5a-20d", ["AAPL"])
    store.set_baseline(_baseline())
    payload = json.loads((tmp_path / "evaluation.json").read_text())
    payload["baseline"]["balances"]["USD"]["balance"] = "0"
    (tmp_path / "evaluation.json").write_text(json.dumps(payload))
    with pytest.raises(VerificationError):
        store.load()


def test_corrupt_record_is_rejected(tmp_path):
    store = EvaluationStore(tmp_path)
    store.create("phase5a-20d", ["AAPL"])
    (tmp_path / "evaluation.json").write_text("{")
    with pytest.raises(VerificationError):
        store.load()


def test_pre_existing_pnl_is_excluded_and_add_on_is_uncalculated():
    baseline = _baseline()
    baseline["positions"] = [
        {
            "position_id": 5,
            "symbol": "AAPL",
            "opened_at": "2026-11-13T15:00:00+00:00",
            "realized_pnl": "0",
        }
    ]
    closed = [
        {
            "position_id": 5,
            "symbol": "AAPL",
            "opened_at": "2026-11-13T15:00:00+00:00",
            "closed_at": "2026-11-16T16:00:00+00:00",
            "realized_pnl": "100",
        },
        {
            "position_id": 9,
            "symbol": "AAPL",
            "opened_at": "2026-11-16T15:00:00+00:00",
            "closed_at": "2026-11-16T18:00:00+00:00",
            "realized_pnl": "2",
        },
    ]
    plain = attribute_closed(closed, [], baseline)
    assert plain["daily_evaluation_realized"] == "2"
    assert plain["daily_excluded"] == "100"
    mixed = attribute_closed(
        closed[:1],
        [{"symbol": "AAPL", "side": "BUY", "executed_at": "2026-11-16T15:30:00+00:00"}],
        baseline,
    )
    assert mixed["daily_evaluation_realized"] is None
    assert mixed["uncalculated_positions"] == 1
    assert cumulative([plain, {"daily_evaluation_realized": "3", "uncalculated_positions": 0}])["cumulative_evaluation_realized"] == "5"
    assert cumulative([mixed])["cumulative_evaluation_realized"] is None
    partial_baseline = dict(baseline)
    partial_baseline["positions"] = [dict(baseline["positions"][0], realized_pnl="40")]
    partial = attribute_closed(closed[:1], [], partial_baseline)
    assert partial["daily_evaluation_realized"] == "0"
    assert partial["daily_excluded"] == "60"
    first = attribute_closed(closed[1:], [], baseline)
    assert first["daily_evaluation_realized"] == "2"
    again = attribute_closed(
        [dict(closed[1], realized_pnl="3.5")],
        [],
        baseline,
        {9: "2"},
    )
    assert again["daily_evaluation_realized"] == "1.5"
    assert cumulative([first, again])["cumulative_evaluation_realized"] == "3.5"
    unknown = dict(baseline)
    unknown["positions"] = [{"position_id": 5, "symbol": "AAPL", "opened_at": "2026-11-13T15:00:00+00:00"}]
    assert attribute_closed(closed[:1], [], unknown)["daily_evaluation_realized"] is None


def test_environment_parser_hides_secrets_and_distinguishes_unknown():
    parsed = parse_container(
        {
            "Name": "/fully-automated-ai-stock-rrading-system-app-1",
            "Id": "abc",
            "State": {"Status": "running", "Running": True},
            "Config": {
                "Image": "app",
                "Env": [
                    "TRADING_MODE=PAPER",
                    "LIVE_TRADING_ENABLED=false",
                    "DATABASE_URL=postgresql+psycopg://asts:asts@db:5432/asts",
                    "ADMIN_TOKEN=secret-token",
                ],
            },
        }
    )
    encoded = json.dumps(parsed)
    assert "secret-token" not in encoded
    assert "asts:asts" not in encoded
    assert parsed["database"] == {"host": "db", "port": 5432, "database": "asts"}
    assert assess_environment(parsed)["status"] == "VERIFIED"
    danger = dict(parsed)
    danger["live_trading_enabled"] = True
    assert assess_environment(danger)["status"] == "CRITICAL"
    assert assess_environment(None)["status"] == "UNVERIFIED"
    other_host = dict(parsed)
    other_host["database"] = {"host": "elsewhere", "port": 5432, "database": "asts"}
    assert assess_environment(other_host)["status"] == "UNVERIFIED"
    assert environment_signature(assess_environment(parsed)) != environment_signature(assess_environment(other_host))


def test_checklist_rejects_strings_and_operator_declarations():
    payload = _checklist()
    payload["api_ok"] = {"value": "true", "source": "COMMAND_OUTPUT", "checked_at": NOW.isoformat()}
    with pytest.raises(VerificationError):
        validate_checklist(payload, now=NOW, session_day=date(2026, 11, 16))
    declared = _checklist(api_ok={"value": True, "source": "OPERATOR_DECLARED", "checked_at": NOW.isoformat()})
    checked = validate_checklist(declared, now=NOW, session_day=date(2026, 11, 16))
    assert qualifies(checked) is False
    accepted = validate_checklist(_checklist(), now=NOW, session_day=date(2026, 11, 16))
    assert qualifies(accepted) is True
    assert "output" not in accepted["api_ok"]
    assert accepted["api_ok"]["exit_code"] == 0
    stale = _checklist(api_ok=_api_evidence(checked_at="2026-11-16T10:00:00+00:00"))
    assert qualifies(validate_checklist(stale, now=NOW, session_day=date(2026, 11, 16))) is False
    with pytest.raises(VerificationError):
        validate_checklist(
            _checklist(api_ok=_api_evidence(checked_at="2026-11-15T21:00:00+00:00")),
            now=NOW,
            session_day=date(2026, 11, 16),
        )
    with pytest.raises(VerificationError):
        validate_checklist(_checklist(api_ok=_api_evidence(exit_code=7)), now=NOW, session_day=date(2026, 11, 16))
    degraded = _api_evidence(output=_health_output(status="degraded", database="connection failed", http=503))
    with pytest.raises(VerificationError):
        validate_checklist(_checklist(api_ok=degraded), now=NOW, session_day=date(2026, 11, 16))


def test_missing_checklist_cannot_pass_a_day():
    verdict = judge_day(date(2026, 11, 16), _stats(), [], checklist_ok=False)
    assert verdict["counts"] is False
    assert verdict["verdict"] == "UNCONFIRMED"
    assert judge_day(date(2026, 11, 16), _stats(), [], checklist_ok=True)["verdict"] == "PASS"


def test_start_uses_new_york_date_and_requires_a_prior_cycle():
    record = {"baseline": _baseline(), "symbols": ["AAPL"], "strategy": "ema_cross"}
    proof = {
        "cycle_id": 50,
        "started_at": "2026-11-16T14:35:00+00:00",
        "account_id": 1,
        "symbols": ["AAPL"],
        "strategies": ["ema_cross"],
        "account_mode": "RULE_BASED",
    }
    environment = {"status": "VERIFIED", "fact": _verified_fact()}
    with pytest.raises(VerificationError):
        decide_start(record, environment, proof, datetime(2026, 11, 16, 4, 0, tzinfo=UTC))
    with pytest.raises(VerificationError):
        decide_start(record, {"status": "UNVERIFIED", "fact": None}, proof, datetime(2026, 11, 16, 14, 40, tzinfo=UTC))
    later = dict(proof)
    later["started_at"] = "2026-11-16T15:00:00+00:00"
    with pytest.raises(VerificationError):
        decide_start(record, environment, later, datetime(2026, 11, 16, 14, 40, tzinfo=UTC))
    paused = dict(proof)
    paused["account_mode"] = "PAUSED"
    with pytest.raises(VerificationError):
        decide_start(record, environment, paused, datetime(2026, 11, 16, 14, 40, tzinfo=UTC))
    decide_start(record, environment, proof, datetime(2026, 11, 16, 14, 40, tzinfo=UTC))
    other_database = {"status": "VERIFIED", "fact": _verified_fact(database={"host": "elsewhere", "port": 5432, "database": "asts"})}
    with pytest.raises(VerificationError):
        decide_start(record, other_database, proof, datetime(2026, 11, 16, 14, 40, tzinfo=UTC))
    unnamed = dict(record)
    unnamed["baseline"] = _baseline()
    unnamed["baseline"]["database"] = {"host": "db", "port": 5432, "database": "asts"}
    with pytest.raises(VerificationError):
        decide_start(unnamed, environment, proof, datetime(2026, 11, 16, 14, 40, tzinfo=UTC))


def test_resume_requires_evidence_and_a_critical_approver(tmp_path):
    store = _running(tmp_path)
    store.record_day(date(2026, 11, 16), _stats(), ["ledger_mismatch"], checklist_ok=True, pnl=_pnl())
    event_id = store.load()["events"][0]["event_id"]
    with pytest.raises(VerificationError):
        store.resume([{"event_id": event_id, "approval": True, "evidence": "x", "resolver": "a", "resolved_at": NOW.isoformat()}])
    with pytest.raises(VerificationError):
        store.resume([{"event_id": event_id, "evidence": "chain checked", "resolver": "operator", "resolved_at": NOW.isoformat()}])
    store.resume(
        [
            {
                "event_id": event_id,
                "evidence": "ledger chain reread",
                "resolver": "operator",
                "resolved_at": NOW.isoformat(),
                "approver": "reviewer",
                "approval_basis": "independent reread of cash_ledger",
            }
        ]
    )
    assert store.load()["state"] == "RUNNING"
    assert store.load()["days"][0]["counts"] is False


def test_high_resume_without_evidence_is_refused(tmp_path):
    store = _running(tmp_path)
    store.record_day(date(2026, 11, 16), _stats(), ["risk_unobservable"], checklist_ok=True, pnl=_pnl())
    event_id = store.load()["events"][0]["event_id"]
    with pytest.raises(VerificationError):
        store.resume([{"event_id": event_id, "resolver": "operator", "resolved_at": NOW.isoformat()}])
    assert store.load()["state"] == "SUSPENDED"


def test_final_requires_twenty_confirmed_days(tmp_path):
    store = _running(tmp_path)
    with pytest.raises(VerificationError):
        assert_final_ready(store.load())
    for day in next_trading_days(date(2026, 11, 16), 20):
        store.record_day(day, _stats(day), [], checklist_ok=True, pnl=_pnl("1"))
    record = store.load()
    assert record["state"] == "COMPLETED"
    assert_final_ready(record)


def test_concurrent_critical_suspend_survives(tmp_path):
    store = _running(tmp_path)
    barrier = threading.Barrier(2)

    def critical():
        barrier.wait()
        try:
            store.record_day(date(2026, 11, 16), _stats(), ["ledger_mismatch"], checklist_ok=True, pnl=_pnl())
        except VerificationError:
            pass

    def clean():
        barrier.wait()
        try:
            store.record_day(date(2026, 11, 17), _stats(date(2026, 11, 17)), [], checklist_ok=True, pnl=_pnl())
        except VerificationError:
            pass

    threads = [threading.Thread(target=critical), threading.Thread(target=clean)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    record = store.load()
    assert record["state"] == "SUSPENDED"
    assert any(day["trading_day"] == "2026-11-16" and day["counts"] is False for day in record["days"])


def test_stale_revision_is_rejected(tmp_path):
    store = EvaluationStore(tmp_path)
    created = store.create("phase5a-20d", ["AAPL"])
    store.set_baseline(_baseline())
    with pytest.raises(ConflictError):
        save_revision(store, created, expected_revision=created["revision"])


def test_daily_report_does_not_treat_unknowns_as_healthy(tmp_path):
    store = _running(tmp_path)
    stats = _stats()
    stats["ledger_observed"] = False
    stats["protective_observed"] = False
    entry = {
        "number": None,
        "trading_day": "2026-11-16",
        "stats": stats,
        "findings": [],
        "pnl": {"daily_evaluation_realized": "2", "cumulative_evaluation_realized": "5", "daily_excluded": "100", "uncalculated_positions": 0, "pnl_after_costs": "5"},
        "verdict": "UNCONFIRMED",
        "kind": "通常取引日",
        "counts": False,
    }
    report = render_daily(store.load(), entry)
    assert "累積実現損益：5" in report
    assert "当日実現損益：2" in report
    assert "当日評価対象外損益：100" in report
    assert "台帳整合性：未確認" in report
    assert "ポジション保護：未確認" in report
    assert "`UNCONFIRMED`" in report


def test_cli_has_no_json_baseline_import():
    with pytest.raises(SystemExit):
        main(["baseline", "--snapshot", "handmade.json"])


def test_repeatable_read_snapshot_is_confined_to_asts_test():
    url = __import__("os").environ.get("DATABASE_URL", "")
    name = database_name(url)
    if name != "asts_test":
        pytest.fail(f"refusing to open database {name or '(missing)'}")
    engine = create_engine(url, pool_pre_ping=True)
    try:
        with Session(engine) as session:
            begin_snapshot(session)
            current = session.execute(text("SELECT current_database()")).scalar()
            level = session.execute(text("SHOW transaction_isolation")).scalar()
            identity = read_server_identity(session)
            session.rollback()
    finally:
        engine.dispose()
    assert current == "asts_test"
    assert level == "repeatable read"
    assert identity["database"] == "asts_test"
    assert identity["server_port"] == 5432
    assert identity["server_addr"]
    assert identity["server_version"]


def test_validate_baseline_rejects_symbol_mismatch():
    payload = _baseline()
    payload["symbols"] = ["MSFT"]
    with pytest.raises(VerificationError):
        validate_baseline(payload, _record())


def test_database_name_alone_does_not_prove_the_server():
    url = "postgresql+psycopg://asts:hidden@db:5432/asts"
    identity = {"database": "asts", "server_addr": "10.1.0.5", "server_port": 5432, "server_version": "16.4"}
    container = {"host": "db", "port": 5432, "database": "asts"}
    proven = prove_database_target(url, identity, container, resolver=lambda host, port: {"10.1.0.5"})
    assert proven["host_verified"] is True
    assert "hidden" not in json.dumps(proven)
    with pytest.raises(VerificationError):
        prove_database_target(url, identity, container, resolver=lambda host, port: {"10.9.9.9"})
    with pytest.raises(VerificationError):
        prove_database_target(
            "postgresql+psycopg://asts:hidden@elsewhere:5432/asts",
            identity,
            {"host": "elsewhere", "port": 5432, "database": "asts"},
            resolver=lambda host, port: {"10.1.0.5"},
        )
    missing = dict(identity)
    missing["server_addr"] = None
    with pytest.raises(VerificationError):
        prove_database_target(url, missing, container, resolver=lambda host, port: {"10.1.0.5"})


def test_host_mismatch_is_not_a_pass():
    unverified = dict(_stats(), database_host_verified=False, database_host_mismatch=False)
    assert "environment_unverified" in safety_findings(unverified, [])
    mismatch = dict(_stats(), database_host_verified=False, database_host_mismatch=True)
    assert "database_unexpected" in safety_findings(mismatch, [])


def test_trading_modules_do_not_import_evaluation():
    root = Path(__file__).resolve().parents[1]
    for relative in ("app/runtime/cycle.py", "app/runtime/scheduler.py", "app/runtime/marketdata.py"):
        assert "app.evaluation" not in (root / relative).read_text()
