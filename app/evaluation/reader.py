"""Read one consistent database snapshot. The transaction is always rolled back."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.orm import Session

from app.ai.calendar import session_bar_starts
from app.evaluation.calendar_rules import expected_bar_count, session_kind
from app.evaluation.environment import EXPECTED_DB_HOST, EXPECTED_DB_NAME, EXPECTED_DB_PORT
from app.evaluation.errors import VerificationError
from app.evaluation.rules import KNOWN_LEDGER_REASONS
from app.models.instrument import Instrument
from app.models.market_bar import MarketBar
from app.models.runtime import JobExecution, MarketDataHealth, NotificationEvent, SchedulerJob
from app.models.trading import Account, CashLedgerEntry, ExecutionRecord, OrderEvent, OrderRecord, PositionRecord

ET = ZoneInfo("America/New_York")
LATE_AFTER_MINUTES = 10
OPEN_ORDER_STATUSES = {"CREATED", "SUBMITTED", "PARTIALLY_FILLED"}
_SNAPSHOT_TEXT = re.compile(r"^\d+:\d+:(?:\d+(?:,\d+)*)?$")
EXPECTED_STRATEGY = "ema_cross"
PAPER_ACCOUNT = "paper"


def begin_snapshot(session: Session) -> None:
    """The first statement fixes the snapshot. Later statements in this transaction see it."""
    session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))


def assert_connected_database(session: Session, expected: str = "asts") -> str:
    current = session.execute(text("SELECT current_database()")).scalar()
    if current != expected:
        raise VerificationError(f"connected database is {current}, expected {expected}")
    return str(current)


def read_server_identity(session: Session) -> dict:
    """Server address from the open connection. This does not read or store the URL."""
    row = session.execute(
        text(
            "SELECT current_database() AS database_name, "
            "inet_server_addr()::text AS server_addr, "
            "inet_server_port() AS server_port, "
            "current_setting('server_version') AS server_version"
        )
    ).mappings().one()
    port = row["server_port"]
    return {
        "database": row["database_name"],
        "server_addr": row["server_addr"],
        "server_port": int(port) if port is not None else None,
        "server_version": row["server_version"],
    }


def prove_database_target(url: str, identity: dict, container_database: dict, resolver=None) -> dict:
    """Require the URL, the container, the database name, and the server address to agree."""
    endpoint = _endpoint(url)
    expected = {
        "host": container_database.get("host"),
        "port": container_database.get("port"),
        "database": container_database.get("database"),
    }
    if endpoint != expected:
        raise VerificationError("connection target does not match the running container")
    if endpoint["host"] != EXPECTED_DB_HOST or endpoint["port"] != EXPECTED_DB_PORT or endpoint["database"] != EXPECTED_DB_NAME:
        raise VerificationError("database host is not the expected operational server")
    if identity.get("database") != EXPECTED_DB_NAME:
        raise VerificationError("connected database name is not asts")
    if not identity.get("server_addr") or identity.get("server_port") != EXPECTED_DB_PORT or not identity.get("server_version"):
        raise VerificationError("database server address was not observed")
    resolved = (resolver or resolve_host)(endpoint["host"], endpoint["port"])
    if identity["server_addr"] not in resolved:
        raise VerificationError("database server address does not match the configured host")
    return {
        "host": endpoint["host"],
        "port": endpoint["port"],
        "database": EXPECTED_DB_NAME,
        "server_addr": identity["server_addr"],
        "server_port": identity["server_port"],
        "server_version": identity["server_version"],
        "host_verified": True,
    }


def resolve_host(host: str, port: int) -> set[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise VerificationError("database host could not be resolved") from exc
    return {item[4][0] for item in infos}


def rollback(session: Session) -> None:
    session.rollback()


def book_fingerprint(session: Session, account_id: int) -> dict:
    """Hash the paper book inside the caller's snapshot. This issues no writes."""
    account = session.get(Account, account_id)
    if account is None:
        raise VerificationError("trading book account is missing")
    orders = session.scalars(
        select(OrderRecord)
        .where(OrderRecord.account_id == account_id, OrderRecord.backtest_run_id.is_(None))
        .order_by(OrderRecord.id)
    ).all()
    order_ids = [row.id for row in orders]
    events = []
    executions = []
    if order_ids:
        events = session.scalars(select(OrderEvent).where(OrderEvent.order_id.in_(order_ids)).order_by(OrderEvent.id)).all()
        executions = session.scalars(
            select(ExecutionRecord).where(ExecutionRecord.order_id.in_(order_ids)).order_by(ExecutionRecord.id)
        ).all()
    positions = session.scalars(
        select(PositionRecord)
        .where(PositionRecord.account_id == account_id, PositionRecord.backtest_run_id.is_(None))
        .order_by(PositionRecord.id)
    ).all()
    ledger = session.scalars(
        select(CashLedgerEntry)
        .where(CashLedgerEntry.account_id == account_id, CashLedgerEntry.backtest_run_id.is_(None))
        .order_by(CashLedgerEntry.id)
    ).all()
    body = {
        "version": "sha256-v1",
        "account": _account_row(account),
        "orders": [_order_row(row) for row in orders],
        "order_events": [_event_row(row) for row in events],
        "executions": [_execution_row(row) for row in executions],
        "positions": [_position_row(row) for row in positions],
        "ledger": [_ledger_row(row) for row in ledger],
        "open_order_ids": [row.id for row in orders if row.status in OPEN_ORDER_STATUSES],
    }
    return {
        "algorithm": "sha256-v1",
        "scope": ["accounts", "orders", "order_events", "executions", "positions", "cash_ledger"],
        "excluded": [
            "scheduler_jobs",
            "job_executions",
            "market_bars",
            "notifications",
            "portfolio_snapshots",
            "risk_events",
            "processing_checkpoints",
            "trading_sessions",
            "backtests",
        ],
        "counts": {
            "orders": len(orders),
            "order_events": len(events),
            "executions": len(executions),
            "positions": len(positions),
            "ledger": len(ledger),
        },
        "max_ids": {
            "orders": _max_id(orders),
            "order_events": _max_id(events),
            "executions": _max_id(executions),
            "positions": _max_id(positions),
            "ledger": _max_id(ledger),
        },
        "content_sha256": _digest(body),
    }


def reread_book(session: Session, account_id: int) -> dict:
    """Read the book and the snapshot clock. The transaction ends before any file is saved."""
    begin_snapshot(session)
    try:
        assert_connected_database(session, "asts")
        captured = session.execute(text("SELECT statement_timestamp()")).scalar()
        if not isinstance(captured, datetime):
            raise VerificationError("database did not return a snapshot time")
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=timezone.utc)
        snapshot = require_snapshot_text(session.execute(text("SELECT pg_current_snapshot()::text")).scalar())
        return {
            "fingerprint": book_fingerprint(session, account_id),
            "read_at": captured.isoformat(),
            "snapshot": snapshot,
        }
    finally:
        rollback(session)


def require_snapshot_text(snapshot: object) -> str:
    if not isinstance(snapshot, str) or _SNAPSHOT_TEXT.fullmatch(snapshot) is None:
        raise VerificationError("database snapshot identity is missing")
    return snapshot


def attach_start_visibility(
    session: Session,
    snapshot: str,
    stats: dict,
    *,
    subtransaction_position_ids: set[int] | None = None,
    subtransaction_execution_ids: set[int] | None = None,
) -> None:
    """Mark row versions that were already committed in the saved start snapshot.

    Ids confirmed to belong to a subtransaction stay unscored. The xmin number
    alone is not that confirmation.
    """
    if _SNAPSHOT_TEXT.fullmatch(snapshot or "") is None:
        raise VerificationError("database snapshot identity is missing")
    positions = stats.get("position_realized") or []
    buys = stats.get("buy_fills") or []
    blocked_positions = {int(item) for item in subtransaction_position_ids or ()}
    blocked_executions = {int(item) for item in subtransaction_execution_ids or ()}
    position_flags = _version_visible(
        session,
        snapshot,
        "positions",
        [int(row["position_id"]) for row in positions if row.get("position_id") is not None and int(row["position_id"]) not in blocked_positions],
    )
    execution_flags = _version_visible(
        session,
        snapshot,
        "executions",
        [int(row["execution_id"]) for row in buys if row.get("execution_id") is not None and int(row["execution_id"]) not in blocked_executions],
    )
    for row in positions:
        identity = row.get("position_id")
        if identity is not None and int(identity) in blocked_positions:
            row["visible_at_start"] = None
        elif identity is not None and int(identity) in position_flags:
            row["visible_at_start"] = position_flags[int(identity)]
    for row in buys:
        identity = row.get("execution_id")
        if identity is not None and int(identity) in blocked_executions:
            row["visible_at_start"] = None
        elif identity is not None and int(identity) in execution_flags:
            row["visible_at_start"] = execution_flags[int(identity)]


_XID_MOD = 1 << 32
_XID_HALF = 1 << 31


def widen_xid32(xmin: int, reference: int) -> int | None:
    """Place a 32-bit xmin in the epoch of a 64-bit snapshot xid.

    xid8 includes the epoch. The system column xmin does not. The signed
    distance must be within 2^31 of the reference. Exactly 2^31 is ambiguous.
    """
    if not isinstance(xmin, int) or not isinstance(reference, int):
        return None
    if xmin < 3 or xmin >= _XID_MOD or reference < 3:
        return None
    diff = (xmin - (reference % _XID_MOD)) % _XID_MOD
    if diff == _XID_HALF:
        return None
    if diff > _XID_HALF:
        diff -= _XID_MOD
    widened = reference + diff
    if widened < 3:
        return None
    return widened


def snapshot_bounds(snapshot: str) -> tuple[int, int, frozenset[int]]:
    require_snapshot_text(snapshot)
    xmin_text, xmax_text, xip_text = snapshot.split(":", 2)
    try:
        xmin = int(xmin_text)
        xmax = int(xmax_text)
        in_progress = frozenset(int(part) for part in xip_text.split(",") if part)
    except ValueError as exc:
        raise VerificationError("database snapshot identity is missing") from exc
    if xmin < 3 or xmax < xmin:
        raise VerificationError("database snapshot identity is missing")
    return xmin, xmax, in_progress


_ECONOMIC_WRITES = {"OrderRecord", "ExecutionRecord", "PositionRecord", "CashLedgerEntry"}


def trading_economic_writes_are_top_level(source: str | None = None) -> bool:
    """The trading cycle writes orders, fills, positions, and the ledger outside SAVEPOINT.

    A SAVEPOINT that can insert those rows makes this false. Callers then leave
    post-snapshot ids unscored instead of treating every large xmin as new.
    """
    supplied = source is not None
    if source is None:
        path = Path(__file__).resolve().parents[1] / "runtime" / "cycle.py"
        try:
            source = path.read_text()
        except OSError:
            return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    if _savepoint_writes_economic(tree):
        return False
    if supplied and _is_probe_source(source):
        return True
    return _sync_writes_economic_outside_savepoint(tree)


def _is_probe_source(source: str) -> bool:
    return "def _sync" not in source and "def _cycle_account" not in source


def _savepoint_writes_economic(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.With) and any(_is_begin_nested(item.context_expr) for item in node.items):
            if _contains_economic_write(node):
                return True
    return False


def _is_begin_nested(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _called_name(node.func) == "begin_nested"


def _called_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _contains_economic_write(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _ECONOMIC_WRITES:
            return True
        if isinstance(node, ast.Attribute) and node.attr in _ECONOMIC_WRITES:
            return True
        if isinstance(node, ast.Call) and _called_name(node.func) in _ECONOMIC_WRITES | {"_sync"}:
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text_value = node.value.lower()
            if any(table in text_value for table in ("into orders", "into executions", "into positions", "into cash_ledger")):
                return True
    return False


def _sync_writes_economic_outside_savepoint(tree: ast.AST) -> bool:
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    sync = functions.get("_sync")
    cycle = functions.get("_cycle_account")
    if sync is None or cycle is None:
        return False
    if any(isinstance(node, ast.With) and any(_is_begin_nested(item.context_expr) for item in node.items) for node in ast.walk(sync)):
        return False
    names = {node.id for node in ast.walk(sync) if isinstance(node, ast.Name)}
    if not _ECONOMIC_WRITES <= names:
        return False
    return any(_called_name(node.func) == "_sync" and not _inside_savepoint(cycle, node) for node in ast.walk(cycle) if isinstance(node, ast.Call))


def _inside_savepoint(function: ast.AST, target: ast.AST) -> bool:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(function):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    current = target
    while current in parents:
        current = parents[current]
        if isinstance(current, ast.With) and any(_is_begin_nested(item.context_expr) for item in current.items):
            return True
    return False


def xmin_visible(
    xmin: int,
    snapshot: str,
    *,
    confirmed_subtransaction: bool = False,
    top_level_economic_writes: bool | None = None,
) -> bool | None:
    """Whether this tuple xmin was committed before the saved snapshot.

    False means a top-level transaction that was open at the snapshot, or a
    post-snapshot economic row allowed by the trading write-order guarantee.
    A confirmed subtransaction is never that post-snapshot trade. None stays
    unscored when the epoch is ambiguous or the guarantee does not hold.
    """
    if confirmed_subtransaction:
        return None
    if xmin in (1, 2):
        return True
    snap_xmin, snap_xmax, in_progress = snapshot_bounds(snapshot)
    widened = widen_xid32(xmin, snap_xmax)
    if widened is None or widen_xid32(xmin, snap_xmin) != widened:
        return None
    if widened < snap_xmin:
        return True
    if widened in in_progress:
        return False
    if widened >= snap_xmax:
        guaranteed = trading_economic_writes_are_top_level() if top_level_economic_writes is None else top_level_economic_writes
        if not guaranteed:
            return None
        return False
    return None


def _version_visible(session: Session, snapshot: str, table: str, ids: list[int]) -> dict[int, bool | None]:
    if table not in {"positions", "executions"} or not ids:
        return {}
    snapshot_bounds(snapshot)
    rows = session.execute(
        text(f"SELECT id, xmin::text::bigint AS xmin FROM {table} WHERE id IN :ids").bindparams(bindparam("ids", expanding=True)),
        {"ids": [int(item) for item in ids]},
    ).all()
    return {int(row.id): xmin_visible(int(row.xmin), snapshot) for row in rows}


def require_same_book(expected: dict | None, actual: dict | None) -> None:
    """Compare content hashes. Max ids are not a substitute for this check."""
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        raise VerificationError("the trading book changed after the baseline snapshot")
    if expected.get("algorithm") != "sha256-v1" or actual.get("algorithm") != "sha256-v1":
        raise VerificationError("the trading book changed after the baseline snapshot")
    left = expected.get("content_sha256")
    right = actual.get("content_sha256")
    if not isinstance(left, str) or len(left) != 64 or left != right or expected.get("counts") != actual.get("counts"):
        raise VerificationError("the trading book changed after the baseline snapshot")


def _require_book_fingerprint(book: dict | None) -> None:
    if not isinstance(book, dict) or book.get("algorithm") != "sha256-v1":
        raise VerificationError("baseline trading book fingerprint is missing")
    digest = book.get("content_sha256")
    counts = book.get("counts")
    if not isinstance(digest, str) or len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise VerificationError("baseline trading book fingerprint is missing")
    if not isinstance(counts, dict) or any(name not in counts for name in ("orders", "executions", "positions", "ledger")):
        raise VerificationError("baseline trading book fingerprint is missing")


def _account_row(account: Account) -> dict:
    return {
        "id": account.id,
        "name": account.name,
        "base_currency": account.base_currency,
        "markets": account.markets,
        "mode": account.mode,
        "strategies": account.strategies,
        "symbols": account.symbols,
        "risk_settings": account.risk_settings,
        "fallback_to_rules": account.fallback_to_rules,
        "symbol_strategies": account.symbol_strategies,
    }


def _order_row(row: OrderRecord) -> dict:
    return {
        "id": row.id,
        "instrument_id": row.instrument_id,
        "side": row.side,
        "order_type": row.order_type,
        "quantity": row.quantity,
        "filled_quantity": row.filled_quantity,
        "limit_price": row.limit_price,
        "status": row.status,
        "reserved_cash": row.reserved_cash,
        "submitted_at": row.submitted_at,
        "execute_at": row.execute_at,
        "strategy_name": row.strategy_name,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "idempotency_sha256": _secret_hash(row.idempotency_key),
    }


def _event_row(row: OrderEvent) -> dict:
    return {"id": row.id, "order_id": row.order_id, "status": row.status, "message": row.message, "created_at": row.created_at}


def _execution_row(row: ExecutionRecord) -> dict:
    return {
        "id": row.id,
        "order_id": row.order_id,
        "sequence": row.sequence,
        "quantity": row.quantity,
        "price": row.price,
        "commission": row.commission,
        "slippage_cost": row.slippage_cost,
        "spread_cost": row.spread_cost,
        "executed_at": row.executed_at,
        "fill_observed_at": row.fill_observed_at,
        "filled_at": row.filled_at,
    }


def _position_row(row: PositionRecord) -> dict:
    return {
        "id": row.id,
        "instrument_id": row.instrument_id,
        "quantity": row.quantity,
        "average_price": row.average_price,
        "realized_pnl": row.realized_pnl,
        "status": row.status,
        "opened_at": row.opened_at,
        "closed_at": row.closed_at,
        "stop_price": row.stop_price,
        "take_profit": row.take_profit,
    }


def _ledger_row(row: CashLedgerEntry) -> dict:
    return {
        "id": row.id,
        "currency": row.currency,
        "amount": row.amount,
        "balance_after": row.balance_after,
        "reason": row.reason,
        "created_at": row.created_at,
        "idempotency_sha256": _secret_hash(row.idempotency_key),
    }


def _secret_hash(value: str | None) -> str | None:
    if value is None:
        return None
    return hashlib.sha256(str(value).encode()).hexdigest()


def _max_id(rows: list) -> int | None:
    if not rows:
        return None
    return max(row.id for row in rows)


def _digest(body: dict) -> str:
    encoded = json.dumps(_canonical(body), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _canonical(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise VerificationError("book fingerprint refused a naive timestamp")
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, dict):
        return {str(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    return value


def capture_baseline(session: Session, *, record: dict, environment: dict, database_url: str) -> dict:
    """Read the paper account. The caller rolls back, including when this raises."""
    begin_snapshot(session)
    current = assert_connected_database(session, "asts")
    captured = session.execute(text("SELECT statement_timestamp()")).scalar()
    if not isinstance(captured, datetime):
        raise VerificationError("database did not return a snapshot time")
    if captured.tzinfo is None:
        captured = captured.replace(tzinfo=timezone.utc)
    container_database = (environment.get("fact") or {}).get("database") or {}
    identity = read_server_identity(session)
    if identity["database"] != current:
        raise VerificationError("server identity does not match current_database()")
    endpoint = prove_database_target(database_url, identity, container_database)
    account = _one_account(session)
    _require_evaluation_match(account, record)
    instruments = _instruments(session, list(account.symbols or []))
    payload = {
        "captured_at": captured.isoformat(),
        "captured_at_eastern": captured.astimezone(ET).isoformat(),
        "current_database": current,
        "database": endpoint,
        "connection_ok": True,
        "account_id": account.id,
        "account_name": account.name,
        "account_mode": account.mode,
        "symbols": list(account.symbols or []),
        "strategies": list(account.strategies or []),
        "risk_settings": account.risk_settings,
        "balances": _balances(session, account.id),
        "positions": _positions(session, account.id, instruments),
        "open_orders": _open_orders(session, account.id, instruments),
        "environment": _environment_fact(environment),
        "evaluation_id": record["evaluation_id"],
        "baseline_sha": record["baseline_sha"],
        "book_fingerprint": book_fingerprint(session, account.id),
    }
    return payload


def find_start_cycle(session: Session, *, account_name: str, started_at: datetime) -> dict:
    begin_snapshot(session)
    assert_connected_database(session, "asts")
    if started_at.tzinfo is None:
        raise VerificationError("start time must be timezone-aware")
    et_day = started_at.astimezone(ET).date()
    start, end = _window(et_day)
    row = session.scalar(
        select(JobExecution)
        .join(SchedulerJob, SchedulerJob.id == JobExecution.job_id)
        .where(
            SchedulerJob.name == account_name,
            JobExecution.status == "SUCCEEDED",
            JobExecution.started_at >= start,
            JobExecution.started_at <= started_at,
            JobExecution.started_at < end,
        )
        .order_by(JobExecution.started_at.desc())
        .limit(1)
    )
    if row is None:
        raise VerificationError("no succeeded cycle exists at or before the start time on that New York session")
    if row.started_at > started_at or row.started_at.astimezone(ET).date() != et_day:
        raise VerificationError("cycle timestamp contradicts the evaluation start")
    account = _one_account(session, account_name)
    return {
        "cycle_id": row.id,
        "started_at": row.started_at.isoformat(),
        "status": row.status,
        "account_id": account.id,
        "symbols": list(account.symbols or []),
        "strategies": list(account.strategies or []),
        "account_mode": account.mode,
        "book_fingerprint": book_fingerprint(session, account.id),
    }


def collect_day(
    session: Session,
    *,
    day,
    database_url: str,
    container_database: dict | None,
    account_name: str = PAPER_ACCOUNT,
    observed_at: datetime | None = None,
) -> dict:
    begin_snapshot(session)
    current = assert_connected_database(session, "asts")
    identity = read_server_identity(session)
    host_verified = False
    host_mismatch = False
    container_database = container_database or {}
    if container_database.get("host") and container_database.get("database") and identity.get("server_addr"):
        try:
            prove_database_target(database_url, identity, container_database)
            host_verified = True
        except VerificationError as exc:
            message = str(exc)
            host_mismatch = "was not observed" not in message and "could not be resolved" not in message
    account = _one_account(session, account_name)
    start, end = _window(day)
    expected = session_bar_starts("US", day)
    instruments = _instruments(session, [str(symbol).upper() for symbol in account.symbols or []])
    instrument_ids = list(instruments)
    bars = []
    if instrument_ids:
        bars = session.scalars(
            select(MarketBar).where(
                MarketBar.instrument_id.in_(instrument_ids),
                MarketBar.timeframe == "5m",
                MarketBar.timestamp >= start,
                MarketBar.timestamp <= expected[-1],
            )
        ).all()
    present = {row.timestamp for row in bars}
    missing = [item for item in expected if item not in present]
    orders = session.scalars(
        select(OrderRecord).where(OrderRecord.account_id == account.id, OrderRecord.created_at >= start, OrderRecord.created_at < end)
    ).all()
    executions = session.scalars(
        select(ExecutionRecord)
        .join(OrderRecord, OrderRecord.id == ExecutionRecord.order_id)
        .where(OrderRecord.account_id == account.id, ExecutionRecord.executed_at >= start, ExecutionRecord.executed_at < end)
    ).all()
    jobs = session.scalars(
        select(JobExecution)
        .join(SchedulerJob, SchedulerJob.id == JobExecution.job_id)
        .where(SchedulerJob.name == account.name, JobExecution.started_at >= start, JobExecution.started_at < end)
    ).all()
    ledger = session.scalars(
        select(CashLedgerEntry).where(CashLedgerEntry.account_id == account.id).order_by(CashLedgerEntry.currency, CashLedgerEntry.id)
    ).all()
    notices = session.scalars(
        select(NotificationEvent).where(
            NotificationEvent.account_id == account.id,
            NotificationEvent.created_at >= start,
            NotificationEvent.created_at < end,
        )
    ).all()
    scheduler = session.scalar(select(SchedulerJob).where(SchedulerJob.name == account.name))
    now = observed_at or datetime.now(timezone.utc)
    heartbeat_at = scheduler.heartbeat_at if scheduler is not None else None
    stale = heartbeat_at is None or now - heartbeat_at > timedelta(minutes=15)
    closed = session.scalars(
        select(PositionRecord).where(
            PositionRecord.account_id == account.id,
            PositionRecord.status == "CLOSED",
            PositionRecord.closed_at >= start,
            PositionRecord.closed_at < end,
        )
    ).all()
    symbols = {row.id: row.symbol for row in session.scalars(select(Instrument).where(Instrument.id.in_(instrument_ids or [0]))).all()} if instrument_ids else {}
    buy_fills = []
    for execution in session.scalars(
        select(ExecutionRecord)
        .join(OrderRecord, OrderRecord.id == ExecutionRecord.order_id)
        .where(OrderRecord.account_id == account.id, OrderRecord.side == "BUY")
    ).all():
        order = session.get(OrderRecord, execution.order_id)
        if order is None:
            continue
        buy_fills.append(
            {
                "execution_id": execution.id,
                "symbol": symbols.get(order.instrument_id),
                "side": "BUY",
                "executed_at": execution.executed_at.isoformat(),
            }
        )
    seen: set[int] = set()
    position_realized = []
    for row in [*closed, *_open_positions(session, account.id)]:
        if row.id in seen:
            continue
        seen.add(row.id)
        position_realized.append(_position_view(row, symbols))
    return {
        "trading_day": day.isoformat(),
        "session_kind": session_kind(day),
        "expected_bars": expected_bar_count(day),
        "fetched_bars": len(present & set(expected)),
        "missing_bars": len(missing),
        "delayed_bars": sum(1 for row in bars if row.created_at is not None and row.created_at > row.timestamp + timedelta(minutes=LATE_AFTER_MINUTES)),
        "gap_handled": len(missing) == 0 or (len(missing) <= 3 and any(row.code == "data_gap" for row in notices)),
        "fetch_errors": _fetch_errors(session, list(account.symbols or []), start, end),
        "buy_orders": sum(1 for row in orders if row.side == "BUY"),
        "sell_orders": sum(1 for row in orders if row.side == "SELL"),
        "fills": len(executions),
        "open_orders": sum(1 for row in orders if row.status in OPEN_ORDER_STATUSES),
        "duplicate_orders": _duplicate_orders(session, account.id),
        "duplicate_executions": _duplicate_executions(session, account.id),
        "protective_stuck": _stuck(orders, end),
        "protective_observed": True,
        "positions_opened": _count_opened(session, account.id, start, end),
        "positions_closed": len(closed),
        "positions_open": _count_open(session, account.id),
        "closed_positions": [_closed_position(row, symbols) for row in closed],
        "position_realized": position_realized,
        "buy_fills": buy_fills,
        "ledger_breaks": _ledger_breaks(ledger),
        "ledger_observed": True,
        "unexpected_cash_movements": sum(1 for row in ledger if start <= row.created_at < end and row.reason not in KNOWN_LEDGER_REASONS),
        "succeeded_cycles": sum(1 for row in jobs if row.status == "SUCCEEDED"),
        "skipped_cycles": sum(1 for row in jobs if row.status == "SKIPPED"),
        "failed_cycles": sum(1 for row in jobs if row.status == "FAILED"),
        "scheduler_status": scheduler.status if scheduler is not None else None,
        "heartbeat_at": heartbeat_at.isoformat() if heartbeat_at is not None else None,
        "heartbeat_stale": stale,
        "current_database": current,
        "database_host_verified": host_verified,
        "database_host_mismatch": host_mismatch,
        "database_server_port": identity.get("server_port"),
        "account_id": account.id,
        "account_mode": account.mode,
        "symbols": list(account.symbols or []),
        "strategies": list(account.strategies or []),
        "usd_balance": _balances(session, account.id).get("USD", {}).get("balance"),
        "jpy_balance": _balances(session, account.id).get("JPY", {}).get("balance"),
        "spread_cost": format(sum((row.spread_cost for row in executions), Decimal(0)), "f"),
        "slippage_cost": format(sum((row.slippage_cost for row in executions), Decimal(0)), "f"),
        "commission": format(sum((row.commission for row in executions), Decimal(0)), "f"),
        "unrealized_pnl": None,
        "notifications": [{"code": row.code, "message": row.message, "created_at": row.created_at.isoformat()} for row in notices],
    }


def validate_baseline(payload: dict, record: dict) -> None:
    required = (
        "captured_at",
        "captured_at_eastern",
        "current_database",
        "account_id",
        "account_name",
        "account_mode",
        "symbols",
        "strategies",
        "risk_settings",
        "evaluation_id",
        "baseline_sha",
    )
    for name in required:
        missing = payload.get(name) in (None, "", []) or (name != "risk_settings" and payload.get(name) == {})
        if missing:
            raise VerificationError(f"baseline is missing {name}")
    if payload.get("risk_settings") is None:
        raise VerificationError("baseline is missing risk_settings")
    database = payload.get("database") or {}
    confirmed = payload.get("environment_confirmed_at")
    if (
        payload["current_database"] != "asts"
        or database.get("database") != "asts"
        or database.get("host") != EXPECTED_DB_HOST
        or database.get("port") != EXPECTED_DB_PORT
        or database.get("host_verified") is not True
        or not database.get("server_addr")
        or database.get("server_port") != EXPECTED_DB_PORT
        or not database.get("server_version")
        or payload["connection_ok"] is not True
        or not isinstance(confirmed, str)
    ):
        raise VerificationError("baseline database proof is incomplete")
    confirmed_at = datetime.fromisoformat(confirmed)
    captured_at = datetime.fromisoformat(payload["captured_at"])
    if confirmed_at.tzinfo is None or captured_at.tzinfo is None:
        raise VerificationError("baseline database proof is incomplete")
    balances = payload.get("balances")
    if not isinstance(balances, dict) or "USD" not in balances or "JPY" not in balances:
        raise VerificationError("baseline is missing USD or JPY")
    for currency in ("USD", "JPY"):
        entry = balances[currency]
        if not isinstance(entry, dict) or entry.get("ledger_id") in (None, "") or entry.get("balance") in (None, ""):
            raise VerificationError(f"baseline {currency} balance is incomplete")
    if not isinstance(payload.get("positions"), list) or not isinstance(payload.get("open_orders"), list):
        raise VerificationError("baseline positions and open orders must be lists")
    environment = payload.get("environment") or {}
    if environment.get("status") != "VERIFIED":
        raise VerificationError("baseline environment was not verified")
    if (
        not environment.get("container_id")
        or not str(environment.get("image_id") or "").startswith("sha256:")
        or not environment.get("started_at")
        or type(environment.get("restart_count")) is not int
        or not environment.get("network")
        or environment.get("trading_mode") != "PAPER"
        or environment.get("live_trading_enabled") is not False
        or environment.get("running") is not True
        or environment.get("database_host") != EXPECTED_DB_HOST
        or environment.get("database_port") != EXPECTED_DB_PORT
        or environment.get("database_name") != EXPECTED_DB_NAME
    ):
        raise VerificationError("baseline environment identity is incomplete")
    if payload["evaluation_id"] != record["evaluation_id"] or payload["baseline_sha"] != record["baseline_sha"]:
        raise VerificationError("baseline does not belong to this evaluation")
    if set(map(str, payload["symbols"])) != set(map(str, record["symbols"])):
        raise VerificationError("baseline symbols do not match the evaluation")
    if payload["strategies"] != [EXPECTED_STRATEGY] or record["strategy"] != EXPECTED_STRATEGY:
        raise VerificationError("baseline strategy does not match the evaluation")
    _require_book_fingerprint(payload.get("book_fingerprint"))
    if payload["open_orders"]:
        raise VerificationError("open orders block the official baseline")
    payload["evaluation_start_allowed"] = True
    payload["open_order_decision"] = "NO_OPEN_ORDERS"


def _one_account(session: Session, name: str = PAPER_ACCOUNT) -> Account:
    rows = session.scalars(select(Account).where(Account.name == name)).all()
    if len(rows) != 1:
        raise VerificationError(f"account {name} must match exactly one row")
    return rows[0]


def _require_evaluation_match(account: Account, record: dict) -> None:
    if list(account.symbols or []) != list(record["symbols"]) or list(account.strategies or []) != [record["strategy"]]:
        raise VerificationError("account symbols or strategy do not match the evaluation")


def _instruments(session: Session, symbols: list[str]) -> dict[int, Instrument]:
    if not symbols:
        return {}
    rows = session.scalars(select(Instrument).where(Instrument.market == "US", Instrument.symbol.in_(symbols))).all()
    return {row.id: row for row in rows}


def _balances(session: Session, account_id: int) -> dict:
    rows = session.scalars(select(CashLedgerEntry).where(CashLedgerEntry.account_id == account_id).order_by(CashLedgerEntry.id)).all()
    latest: dict[str, dict] = {}
    for row in rows:
        latest[row.currency] = {"ledger_id": row.id, "balance": format(row.balance_after, "f"), "captured_with_snapshot": True}
    return latest


def _positions(session: Session, account_id: int, instruments: dict[int, Instrument]) -> list[dict]:
    rows = session.scalars(
        select(PositionRecord).where(PositionRecord.account_id == account_id, PositionRecord.status == "OPEN")
    ).all()
    listed = []
    for row in rows:
        instrument = instruments.get(row.instrument_id)
        if instrument is None or row.opened_at is None:
            raise VerificationError("an open position has no symbol or opened_at")
        listed.append(
            {
                "position_id": row.id,
                "instrument_id": row.instrument_id,
                "symbol": instrument.symbol,
                "quantity": format(row.quantity, "f"),
                "average_price": format(row.average_price, "f"),
                "realized_pnl": format(row.realized_pnl, "f"),
                "opened_at": row.opened_at.isoformat(),
                "classification": "PRE_EXISTING",
            }
        )
    return listed


def _open_orders(session: Session, account_id: int, instruments: dict[int, Instrument]) -> list[dict]:
    rows = session.scalars(
        select(OrderRecord).where(OrderRecord.account_id == account_id, OrderRecord.status.in_(OPEN_ORDER_STATUSES))
    ).all()
    listed = []
    for row in rows:
        instrument = instruments.get(row.instrument_id)
        if instrument is None:
            raise VerificationError("an open order has no symbol")
        remaining = row.quantity - row.filled_quantity
        listed.append(
            {
                "order_id": row.id,
                "symbol": instrument.symbol,
                "side": row.side,
                "status": row.status,
                "quantity": format(row.quantity, "f"),
                "filled_quantity": format(row.filled_quantity, "f"),
                "remaining_quantity": format(remaining, "f"),
                "submitted_at": row.submitted_at.isoformat() if row.submitted_at is not None else None,
                "idempotency_sha256": hashlib.sha256(row.idempotency_key.encode()).hexdigest(),
            }
        )
    return listed


def _environment_fact(assessment: dict) -> dict:
    fact = assessment.get("fact") or {}
    database = fact.get("database") or {}
    return {
        "status": assessment.get("status"),
        "reason": assessment.get("reason"),
        "container_name": fact.get("container_name"),
        "container_id": fact.get("container_id"),
        "image": fact.get("image"),
        "image_id": fact.get("image_id"),
        "running": fact.get("running"),
        "started_at": fact.get("started_at"),
        "restart_count": fact.get("restart_count"),
        "network": fact.get("network"),
        "trading_mode": fact.get("trading_mode"),
        "live_trading_enabled": fact.get("live_trading_enabled"),
        "database_host": database.get("host"),
        "database_port": database.get("port"),
        "database_name": database.get("database"),
    }


def _endpoint(url: str) -> dict:
    from app.evaluation.environment import database_endpoint

    return database_endpoint(url)


def _window(day):
    starts = session_bar_starts("US", day)
    if not starts:
        raise VerificationError(f"{day.isoformat()} is not a US cash session")
    return starts[0], starts[-1] + timedelta(minutes=20)


def _ledger_breaks(rows: list[CashLedgerEntry]) -> int:
    previous: dict[str, Decimal] = {}
    breaks = 0
    for row in rows:
        prior = previous.get(row.currency)
        if prior is not None and row.balance_after != prior + row.amount:
            breaks += 1
        previous[row.currency] = row.balance_after
    return breaks


def _duplicate_orders(session: Session, account_id: int) -> int:
    grouped = (
        select(OrderRecord.idempotency_key)
        .where(OrderRecord.account_id == account_id, OrderRecord.idempotency_key.is_not(None))
        .group_by(OrderRecord.idempotency_key)
        .having(func.count() > 1)
        .subquery()
    )
    return int(session.scalar(select(func.count()).select_from(grouped)) or 0)


def _duplicate_executions(session: Session, account_id: int) -> int:
    grouped = (
        select(ExecutionRecord.order_id, ExecutionRecord.sequence)
        .join(OrderRecord, OrderRecord.id == ExecutionRecord.order_id)
        .where(OrderRecord.account_id == account_id)
        .group_by(ExecutionRecord.order_id, ExecutionRecord.sequence)
        .having(func.count() > 1)
        .subquery()
    )
    return int(session.scalar(select(func.count()).select_from(grouped)) or 0)


def _stuck(orders: list[OrderRecord], end: datetime) -> int:
    return sum(
        1
        for row in orders
        if row.side == "SELL" and row.status in OPEN_ORDER_STATUSES and row.submitted_at is not None and end - row.submitted_at > timedelta(minutes=30)
    )


def _count_opened(session: Session, account_id: int, start: datetime, end: datetime) -> int:
    return int(
        session.scalar(
            select(func.count()).select_from(PositionRecord).where(
                PositionRecord.account_id == account_id,
                PositionRecord.opened_at >= start,
                PositionRecord.opened_at < end,
            )
        )
        or 0
    )


def _count_open(session: Session, account_id: int) -> int:
    return int(
        session.scalar(
            select(func.count()).select_from(PositionRecord).where(PositionRecord.account_id == account_id, PositionRecord.status == "OPEN")
        )
        or 0
    )


def _open_positions(session: Session, account_id: int) -> list[PositionRecord]:
    return session.scalars(
        select(PositionRecord).where(PositionRecord.account_id == account_id, PositionRecord.status == "OPEN")
    ).all()


def _position_view(row: PositionRecord, symbols: dict[int, str]) -> dict:
    return {
        "position_id": row.id,
        "symbol": symbols.get(row.instrument_id),
        "status": row.status,
        "opened_at": row.opened_at.isoformat() if row.opened_at is not None else None,
        "closed_at": row.closed_at.isoformat() if row.closed_at is not None else None,
        "realized_pnl": format(row.realized_pnl, "f"),
    }


def _closed_position(row: PositionRecord, symbols: dict[int, str]) -> dict:
    return _position_view(row, symbols)


def _fetch_errors(session: Session, symbols: list, start: datetime, end: datetime) -> int:
    if not symbols:
        return 0
    return int(
        session.scalar(
            select(func.count()).select_from(MarketDataHealth).where(
                MarketDataHealth.symbol.in_([str(symbol).upper() for symbol in symbols]),
                MarketDataHealth.status == "failed",
                MarketDataHealth.fetched_at >= start,
                MarketDataHealth.fetched_at < end,
            )
        )
        or 0
    )
