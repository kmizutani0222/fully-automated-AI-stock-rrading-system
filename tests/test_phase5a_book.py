"""Book fingerprint checks on asts_test. Each case rolls back and never touches asts."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.evaluation.reader import book_fingerprint
from app.models.instrument import Instrument
from app.models.runtime import JobExecution, NotificationEvent, ProcessingCheckpoint, SchedulerJob
from app.models.trading import Account, CashLedgerEntry, ExecutionRecord, OrderRecord, PortfolioSnapshot, PositionRecord, RiskEvent

WHEN = datetime(2026, 11, 14, 15, 0, tzinfo=timezone.utc)


@contextmanager
def _book():
    from app.db.session import engine

    session = Session(engine)
    try:
        current = session.execute(text("SELECT current_database()")).scalar()
        if current != "asts_test":
            raise AssertionError("refusing to touch a database that is not asts_test")
        session.rollback()
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        seeded = _seed(session)
        before = book_fingerprint(session, seeded["account"].id)
        yield session, seeded, before
    finally:
        session.rollback()
        session.close()


def _seed(session: Session) -> dict:
    account = Account(
        name=f"book-{uuid4().hex[:12]}",
        base_currency="JPY",
        markets=["US"],
        mode="RULE_BASED",
        strategies=["ema_cross"],
        symbols=["AAPL"],
        risk_settings={},
        fallback_to_rules=False,
        symbol_strategies={},
    )
    instrument = Instrument(market="US", symbol=f"B{uuid4().hex[:8]}", currency="USD", active=True, name="book")
    session.add_all([account, instrument])
    session.flush()
    order = OrderRecord(
        account_id=account.id,
        instrument_id=instrument.id,
        side="BUY",
        order_type="MARKET",
        quantity=Decimal("1.00000000"),
        filled_quantity=Decimal("1.00000000"),
        status="FILLED",
        idempotency_key=uuid4().hex,
        created_at=WHEN,
        updated_at=WHEN,
    )
    session.add(order)
    session.flush()
    execution = ExecutionRecord(
        order_id=order.id,
        sequence=1,
        quantity=Decimal("1.00000000"),
        price=Decimal("100.00000000"),
        commission=Decimal("0.00000000"),
        slippage_cost=Decimal("0.05000000"),
        spread_cost=Decimal("0.05000000"),
        executed_at=WHEN,
    )
    position = PositionRecord(
        account_id=account.id,
        instrument_id=instrument.id,
        quantity=Decimal("1.00000000"),
        average_price=Decimal("100.00000000"),
        realized_pnl=Decimal("0.00000000"),
        status="OPEN",
        opened_at=WHEN,
    )
    first = CashLedgerEntry(
        account_id=account.id,
        currency="USD",
        amount=Decimal("-100.00000000"),
        balance_after=Decimal("9900.00000000"),
        reason="BUY",
        idempotency_key=uuid4().hex,
        created_at=WHEN,
    )
    second = CashLedgerEntry(
        account_id=account.id,
        currency="USD",
        amount=Decimal("-1.00000000"),
        balance_after=Decimal("9899.00000000"),
        reason="BUY",
        idempotency_key=uuid4().hex,
        created_at=WHEN,
    )
    session.add_all([execution, position, first, second])
    session.flush()
    return {
        "account": account,
        "instrument": instrument,
        "order": order,
        "execution": execution,
        "position": position,
        "ledger": [first, second],
    }


def test_new_execution_changes_the_book_fingerprint():
    with _book() as (session, seeded, before):
        session.add(
            ExecutionRecord(
                order_id=seeded["order"].id,
                sequence=2,
                quantity=Decimal("1.00000000"),
                price=Decimal("101.00000000"),
                commission=Decimal("0.00000000"),
                slippage_cost=Decimal("0.00000000"),
                spread_cost=Decimal("0.00000000"),
                executed_at=WHEN,
            )
        )
        session.flush()
        after = book_fingerprint(session, seeded["account"].id)
        assert after["content_sha256"] != before["content_sha256"]
        assert after["counts"]["executions"] == before["counts"]["executions"] + 1


def test_order_status_change_is_detected_without_a_new_id():
    with _book() as (session, seeded, before):
        seeded["order"].status = "CANCELED"
        seeded["order"].updated_at = WHEN + timedelta(minutes=1)
        session.flush()
        after = book_fingerprint(session, seeded["account"].id)
        assert after["max_ids"]["orders"] == before["max_ids"]["orders"]
        assert after["content_sha256"] != before["content_sha256"]


def test_position_quantity_and_realized_pnl_change_the_fingerprint():
    with _book() as (session, seeded, before):
        seeded["position"].quantity = Decimal("0.40000000")
        seeded["position"].realized_pnl = Decimal("3.25000000")
        seeded["position"].status = "OPEN"
        session.flush()
        after = book_fingerprint(session, seeded["account"].id)
        assert after["max_ids"]["positions"] == before["max_ids"]["positions"]
        assert after["content_sha256"] != before["content_sha256"]


def test_ledger_insert_changes_the_fingerprint():
    with _book() as (session, seeded, before):
        session.add(
            CashLedgerEntry(
                account_id=seeded["account"].id,
                currency="USD",
                amount=Decimal("5.00000000"),
                balance_after=Decimal("9904.00000000"),
                reason="SELL",
                idempotency_key=uuid4().hex,
                created_at=WHEN + timedelta(minutes=1),
            )
        )
        session.flush()
        after = book_fingerprint(session, seeded["account"].id)
        assert after["counts"]["ledger"] == before["counts"]["ledger"] + 1
        assert after["content_sha256"] != before["content_sha256"]


def test_existing_execution_update_is_detected_without_a_new_id():
    with _book() as (session, seeded, before):
        seeded["execution"].price = Decimal("123.45000000")
        session.flush()
        after = book_fingerprint(session, seeded["account"].id)
        assert after["max_ids"]["executions"] == before["max_ids"]["executions"]
        assert after["counts"] == before["counts"]
        assert after["content_sha256"] != before["content_sha256"]


def test_delete_is_detected_when_the_max_id_does_not_change():
    with _book() as (session, seeded, before):
        smaller = min(seeded["ledger"], key=lambda row: row.id)
        session.delete(smaller)
        session.flush()
        after = book_fingerprint(session, seeded["account"].id)
        assert after["max_ids"]["ledger"] == before["max_ids"]["ledger"]
        assert after["content_sha256"] != before["content_sha256"]


def test_new_open_order_changes_the_fingerprint():
    with _book() as (session, seeded, before):
        session.add(
            OrderRecord(
                account_id=seeded["account"].id,
                instrument_id=seeded["instrument"].id,
                side="SELL",
                order_type="MARKET",
                quantity=Decimal("1.00000000"),
                filled_quantity=Decimal("0.00000000"),
                status="SUBMITTED",
                idempotency_key=uuid4().hex,
                submitted_at=WHEN,
                created_at=WHEN,
                updated_at=WHEN,
            )
        )
        session.flush()
        after = book_fingerprint(session, seeded["account"].id)
        assert after["content_sha256"] != before["content_sha256"]


def test_scheduler_notification_and_snapshot_are_outside_the_book_hash():
    with _book() as (session, seeded, before):
        job = SchedulerJob(name=f"job-{uuid4().hex[:12]}", status="RUNNING", heartbeat_at=WHEN)
        session.add(job)
        session.flush()
        session.add(JobExecution(job_id=job.id, status="SUCCEEDED", started_at=WHEN, finished_at=WHEN))
        session.add(
            NotificationEvent(account_id=seeded["account"].id, level="INFO", code="FILL", message="filled", created_at=WHEN)
        )
        session.add(
            PortfolioSnapshot(
                account_id=seeded["account"].id,
                timestamp=WHEN,
                currency="USD",
                cash=Decimal("1.00000000"),
                market_value=Decimal("1.00000000"),
            )
        )
        session.flush()
        after = book_fingerprint(session, seeded["account"].id)
        assert after["content_sha256"] == before["content_sha256"]


def test_decision_reason_and_signal_times_are_outside_the_book_fingerprint():
    with _book() as (session, seeded, before):
        seeded["order"].decision_reason = "comment only"
        seeded["order"].signal_generated_at = WHEN
        seeded["order"].bar_close_time = WHEN
        seeded["order"].data_received_at = WHEN
        session.add(
            RiskEvent(code="limit", message="pre-start", details={"account_id": seeded["account"].id}, created_at=WHEN)
        )
        session.add(
            ProcessingCheckpoint(
                account_id=seeded["account"].id,
                market="US",
                symbol="AAPL",
                bar_timestamp=WHEN,
            )
        )
        session.flush()
        after = book_fingerprint(session, seeded["account"].id)
        assert after["max_ids"] == before["max_ids"]
        assert after["content_sha256"] == before["content_sha256"]


def test_spanning_commit_is_invisible_in_the_start_snapshot_and_is_not_mixed_by_bar_time():
    from app.db.session import engine
    from app.evaluation.attribution import attribute_closed
    from app.evaluation.reader import attach_start_visibility

    created = {"account": None, "instrument": None}
    admin = engine.connect()
    admin.execution_options(isolation_level="AUTOCOMMIT")
    writer = reader = side = None
    try:
        current = admin.execute(text("SELECT current_database()")).scalar()
        assert current == "asts_test"
        suffix = uuid4().hex[:12]
        account_id = admin.execute(
            text(
                "INSERT INTO accounts (name, base_currency, markets, mode, strategies, symbols, risk_settings, fallback_to_rules, symbol_strategies) "
                "VALUES (:name, 'JPY', CAST(:markets AS json), 'RULE_BASED', CAST(:strategies AS json), CAST(:symbols AS json), CAST('{}' AS json), false, CAST('{}' AS json)) "
                "RETURNING id"
            ),
            {"name": f"span-{suffix}", "markets": '["US"]', "strategies": '["ema_cross"]', "symbols": '["AAPL"]'},
        ).scalar()
        created["account"] = account_id
        instrument_id = admin.execute(
            text("INSERT INTO instruments (market, symbol, currency, active) VALUES ('US', :symbol, 'USD', true) RETURNING id"),
            {"symbol": f"S{suffix[:8]}"},
        ).scalar()
        created["instrument"] = instrument_id
        opened = datetime(2026, 11, 14, 14, 0, tzinfo=timezone.utc)
        old_id = admin.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 2, 100, 10, 'OPEN', :opened) RETURNING id"
            ),
            {"account": account_id, "instrument": instrument_id, "opened": opened},
        ).scalar()

        writer = engine.connect()
        pending = writer.begin()
        writer.execute(text("UPDATE positions SET quantity = 1, realized_pnl = 16 WHERE id = :id"), {"id": old_id})
        order_id = writer.execute(
            text(
                "INSERT INTO orders (instrument_id, side, order_type, quantity, filled_quantity, status, idempotency_key, account_id, created_at, updated_at, submitted_at) "
                "VALUES (:instrument, 'BUY', 'MARKET', 1, 1, 'FILLED', :key, :account, :at, :at, :at) RETURNING id"
            ),
            {"instrument": instrument_id, "key": uuid4().hex, "account": account_id, "at": opened},
        ).scalar()
        execution_id = writer.execute(
            text(
                "INSERT INTO executions (order_id, sequence, quantity, price, commission, slippage_cost, spread_cost, executed_at) "
                "VALUES (:order, 1, 1, 101, 0, 0, 0, :at) RETURNING id"
            ),
            {"order": order_id, "at": opened},
        ).scalar()
        new_id = writer.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 1, 101, 4, 'OPEN', clock_timestamp() - interval '30 minutes') RETURNING id"
            ),
            {"account": account_id, "instrument": instrument_id},
        ).scalar()
        ledger_id = writer.execute(
            text(
                "INSERT INTO cash_ledger (account_id, currency, amount, balance_after, reason, idempotency_key, created_at) "
                "VALUES (:account, 'USD', -101, 1000, 'BUY', :key, :at) RETURNING id"
            ),
            {"account": account_id, "key": uuid4().hex, "at": opened},
        ).scalar()
        writer_xid = writer.execute(text("SELECT pg_current_xact_id()::text")).scalar()

        side = engine.connect()
        side_txn = side.begin()
        side.execute(
            text(
                "INSERT INTO cash_ledger (account_id, currency, amount, balance_after, reason, idempotency_key, created_at) "
                "VALUES (:account, 'USD', 1, 1001, 'SELL', :key, clock_timestamp())"
            ),
            {"account": account_id, "key": uuid4().hex},
        )
        side_txn.commit()

        reader = engine.connect()
        reader.execute(text("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        snap = reader.execute(text("SELECT pg_current_snapshot()::text")).scalar()
        xips = reader.execute(text("SELECT x::text FROM pg_snapshot_xip(pg_current_snapshot()) AS x")).scalars().all()
        hidden = reader.execute(text("SELECT count(*) FROM positions WHERE id = :id"), {"id": new_id}).scalar()
        seen_realized = reader.execute(text("SELECT realized_pnl FROM positions WHERE id = :id"), {"id": old_id}).scalar()
        reader.execute(text("ROLLBACK"))
        assert writer_xid in xips
        assert hidden == 0
        assert Decimal(str(seen_realized)) == Decimal("10")
        pending.commit()

        check = Session(engine)
        try:
            stats = {
                "position_realized": [{"position_id": new_id}, {"position_id": old_id}],
                "buy_fills": [{"execution_id": execution_id}],
            }
            attach_start_visibility(check, snap, stats)
            assert stats["position_realized"][0]["visible_at_start"] is False
            assert stats["position_realized"][1]["visible_at_start"] is False
            assert stats["buy_fills"][0]["visible_at_start"] is False
            for table, row_id in (("orders", order_id), ("cash_ledger", ledger_id)):
                visible = check.execute(
                    text(
                        f"SELECT pg_visible_in_snapshot(CAST(xmin AS text)::xid8, CAST(:snap AS pg_snapshot)) FROM {table} WHERE id = :id"
                    ),
                    {"snap": snap, "id": row_id},
                ).scalar()
                assert visible is False
            already = check.execute(
                text("SELECT pg_visible_in_snapshot(CAST(xmin AS text)::xid8, CAST(:snap AS pg_snapshot)) FROM instruments WHERE id = :id"),
                {"snap": snap, "id": instrument_id},
            ).scalar()
            assert already is True
        finally:
            check.close()

        boundary = {"captured_at": "2026-11-14T15:00:00+00:00", "positions": [{"position_id": old_id, "symbol": "AAPL", "realized_pnl": "10"}]}
        included = attribute_closed(
            [{"position_id": new_id, "symbol": "AAPL", "opened_at": "2026-11-14T14:10:00+00:00", "realized_pnl": "4", "visible_at_start": False}],
            [],
            boundary,
        )
        assert included["daily_evaluation_realized"] == "4"
        mixed = attribute_closed(
            [{"position_id": old_id, "symbol": "AAPL", "opened_at": opened.isoformat(), "realized_pnl": "16"}],
            [{"symbol": "AAPL", "side": "BUY", "executed_at": opened.isoformat(), "visible_at_start": False}],
            boundary,
        )
        assert mixed["daily_evaluation_realized"] is None
        excluded = attribute_closed(
            [{"position_id": old_id, "symbol": "AAPL", "opened_at": opened.isoformat(), "realized_pnl": "16"}],
            [],
            boundary,
        )
        assert excluded["daily_evaluation_realized"] == "0"
        assert excluded["daily_excluded"] == "6"
    finally:
        for connection in (reader, side, writer):
            if connection is not None:
                connection.rollback()
                connection.close()
        if created["account"] is not None:
            admin.execute(text("DELETE FROM executions WHERE order_id IN (SELECT id FROM orders WHERE account_id = :id)"), {"id": created["account"]})
            admin.execute(text("DELETE FROM orders WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM positions WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM cash_ledger WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": created["account"]})
        if created["instrument"] is not None:
            admin.execute(text("DELETE FROM instruments WHERE id = :id"), {"id": created["instrument"]})
        admin.close()


def test_xid32_is_placed_in_the_snapshot_epoch_or_left_unscored():
    from app.evaluation.reader import trading_economic_writes_are_top_level, widen_xid32, xmin_visible

    epoch = 1 << 32
    assert widen_xid32(90, epoch + 100) == epoch + 90
    assert widen_xid32(epoch - 3, epoch + 5) == epoch - 3
    assert widen_xid32(50, 100) == 50
    assert widen_xid32((1000 + (1 << 31)) % (1 << 32), 1000) is None
    assert widen_xid32(2, epoch + 100) is None
    snapshot = f"{epoch + 100}:{epoch + 200}:{epoch + 150}"
    assert xmin_visible(90, snapshot) is True
    assert xmin_visible(150, snapshot) is False
    assert xmin_visible(180, snapshot) is None
    assert xmin_visible(250, snapshot) is False
    assert xmin_visible(250, snapshot, confirmed_subtransaction=True) is None
    assert xmin_visible(2, snapshot) is True
    idle = f"{epoch + 300}:{epoch + 300}:"
    assert xmin_visible(300, idle) is False
    assert xmin_visible(301, idle) is False
    assert xmin_visible(300, idle, top_level_economic_writes=False) is None
    assert trading_economic_writes_are_top_level() is True
    assert trading_economic_writes_are_top_level("def _notify(session):\n    with session.begin_nested():\n        session.add(PositionRecord())\n") is False


def test_subtransaction_and_frozen_xmin_are_not_scored_as_evaluation_new():
    from app.db.session import engine
    from app.evaluation.attribution import attribute_closed
    from app.evaluation.reader import attach_start_visibility, xmin_visible

    created = {"account": None, "instrument": None}
    admin = engine.connect()
    admin.execution_options(isolation_level="AUTOCOMMIT")
    writer = reader = side = None
    try:
        assert admin.execute(text("SELECT current_database()")).scalar() == "asts_test"
        admin.execute(text("DROP TABLE IF EXISTS eval_xid_probe"))
        admin.execute(text("DROP TABLE IF EXISTS eval_freeze_probe"))
        epoch_text, _counter = admin.execute(text("SELECT next_xid::text FROM pg_control_checkpoint()")).scalar().split(":")
        assert int(epoch_text) >= 0
        suffix = uuid4().hex[:12]
        account_id = admin.execute(
            text(
                "INSERT INTO accounts (name, base_currency, markets, mode, strategies, symbols, risk_settings, fallback_to_rules, symbol_strategies) "
                "VALUES (:name, 'JPY', CAST(:markets AS json), 'RULE_BASED', CAST(:strategies AS json), CAST(:symbols AS json), CAST('{}' AS json), false, CAST('{}' AS json)) "
                "RETURNING id"
            ),
            {"name": f"sub-{suffix}", "markets": '["US"]', "strategies": '["ema_cross"]', "symbols": '["AAPL"]'},
        ).scalar()
        created["account"] = account_id
        instrument_id = admin.execute(
            text("INSERT INTO instruments (market, symbol, currency, active) VALUES ('US', :symbol, 'USD', true) RETURNING id"),
            {"symbol": f"U{suffix[:8]}"},
        ).scalar()
        created["instrument"] = instrument_id
        opened = datetime(2026, 11, 14, 14, 0, tzinfo=timezone.utc)
        old_id = admin.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 2, 100, 10, 'OPEN', :opened) RETURNING id"
            ),
            {"account": account_id, "instrument": instrument_id, "opened": opened},
        ).scalar()
        writer = engine.connect()
        pending = writer.begin()
        parent_id = writer.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 1, 100, 7, 'OPEN', :opened) RETURNING id"
            ),
            {"account": account_id, "instrument": instrument_id, "opened": opened},
        ).scalar()
        top_xid = writer.execute(text("SELECT pg_current_xact_id()::text")).scalar()
        writer.execute(text("SAVEPOINT sub_write"))
        writer.execute(text("UPDATE positions SET quantity = 1, realized_pnl = 16 WHERE id = :id"), {"id": old_id})
        sub_id = writer.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 1, 101, 4, 'OPEN', clock_timestamp() - interval '30 minutes') RETURNING id"
            ),
            {"account": account_id, "instrument": instrument_id},
        ).scalar()
        order_id = writer.execute(
            text(
                "INSERT INTO orders (instrument_id, side, order_type, quantity, filled_quantity, status, idempotency_key, account_id, created_at, updated_at, submitted_at) "
                "VALUES (:instrument, 'BUY', 'MARKET', 1, 1, 'FILLED', :key, :account, :at, :at, :at) RETURNING id"
            ),
            {"instrument": instrument_id, "key": uuid4().hex, "account": account_id, "at": opened},
        ).scalar()
        execution_id = writer.execute(
            text(
                "INSERT INTO executions (order_id, sequence, quantity, price, commission, slippage_cost, spread_cost, executed_at) "
                "VALUES (:order, 1, 1, 101, 0, 0, 0, :at) RETURNING id"
            ),
            {"order": order_id, "at": opened},
        ).scalar()
        writer.execute(
            text(
                "INSERT INTO cash_ledger (account_id, currency, amount, balance_after, reason, idempotency_key, created_at) "
                "VALUES (:account, 'USD', -101, 1000, 'BUY', :key, :at)"
            ),
            {"account": account_id, "key": uuid4().hex, "at": opened},
        )
        inside = writer.execute(text("SELECT pg_current_xact_id()::text")).scalar()
        sub_xmin = writer.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": sub_id}).scalar()
        parent_xmin = writer.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": parent_id}).scalar()
        assert inside == top_xid
        assert parent_xmin == str(int(top_xid) % (1 << 32))
        assert sub_xmin != parent_xmin
        writer.execute(text("RELEASE SAVEPOINT sub_write"))
        side = engine.connect()
        side_txn = side.begin()
        side.execute(
            text(
                "INSERT INTO cash_ledger (account_id, currency, amount, balance_after, reason, idempotency_key, created_at) "
                "VALUES (:account, 'USD', 1, 1001, 'SELL', :key, clock_timestamp())"
            ),
            {"account": account_id, "key": uuid4().hex},
        )
        side_txn.commit()
        reader = engine.connect()
        reader.execute(text("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        snap = reader.execute(text("SELECT pg_current_snapshot()::text")).scalar()
        hidden = reader.execute(text("SELECT count(*) FROM positions WHERE id IN (:parent, :sub)"), {"parent": parent_id, "sub": sub_id}).scalar()
        seen_realized = reader.execute(text("SELECT realized_pnl FROM positions WHERE id = :id"), {"id": old_id}).scalar()
        reader.execute(text("ROLLBACK"))
        assert hidden == 0
        assert Decimal(str(seen_realized)) == Decimal("10")
        pending.commit()

        def server_visible(xmin: str) -> bool:
            return admin.execute(
                text("SELECT pg_visible_in_snapshot(CAST(:xmin AS text)::xid8, CAST(:snap AS pg_snapshot))"),
                {"xmin": xmin, "snap": snap},
            ).scalar()

        stored_sub = admin.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": sub_id}).scalar()
        stored_parent = admin.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": parent_id}).scalar()
        stored_old = admin.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": old_id}).scalar()
        stored_fill = admin.execute(text("SELECT xmin::text FROM executions WHERE id = :id"), {"id": execution_id}).scalar()
        assert server_visible(stored_sub) is True
        assert xmin_visible(int(stored_sub), snap) is None
        assert server_visible(stored_parent) is False
        assert xmin_visible(int(stored_parent), snap) is False
        assert stored_old == stored_sub
        assert xmin_visible(int(stored_fill), snap) is None
        epoch = 1 << 32
        wrapped = f"{epoch + 100}:{epoch + 200}:{epoch + 150}"
        assert admin.execute(
            text("SELECT pg_visible_in_snapshot(CAST(:xmin AS text)::xid8, CAST(:snap AS pg_snapshot))"),
            {"xmin": "150", "snap": wrapped},
        ).scalar() is True
        assert admin.execute(
            text("SELECT pg_visible_in_snapshot(CAST(:xmin AS text)::xid8, CAST(:snap AS pg_snapshot))"),
            {"xmin": str(epoch + 150), "snap": wrapped},
        ).scalar() is False
        assert xmin_visible(150, wrapped) is False

        check = Session(engine)
        try:
            stats = {
                "position_realized": [{"position_id": parent_id}, {"position_id": sub_id}, {"position_id": old_id}],
                "buy_fills": [{"execution_id": execution_id}],
            }
            attach_start_visibility(check, snap, stats)
            assert stats["position_realized"][0]["visible_at_start"] is False
            assert stats["position_realized"][1]["visible_at_start"] is None
            assert stats["position_realized"][2]["visible_at_start"] is None
            assert stats["buy_fills"][0]["visible_at_start"] is None
        finally:
            check.close()

        boundary = {"captured_at": "2026-11-14T15:00:00+00:00", "positions": [{"position_id": old_id, "symbol": "AAPL", "realized_pnl": "10"}]}
        included = attribute_closed(
            [{"position_id": parent_id, "symbol": "AAPL", "opened_at": opened.isoformat(), "realized_pnl": "7", "visible_at_start": False}],
            [],
            boundary,
        )
        assert included["daily_evaluation_realized"] == "7"
        blocked = attribute_closed(
            [{"position_id": sub_id, "symbol": "AAPL", "opened_at": "2026-11-14T14:10:00+00:00", "realized_pnl": "4", "visible_at_start": None}],
            [],
            boundary,
        )
        assert blocked["daily_evaluation_realized"] is None
        mixed = attribute_closed(
            [{"position_id": old_id, "symbol": "AAPL", "opened_at": opened.isoformat(), "realized_pnl": "16"}],
            [{"symbol": "AAPL", "side": "BUY", "executed_at": opened.isoformat(), "visible_at_start": None}],
            boundary,
        )
        assert mixed["daily_evaluation_realized"] is None
        excluded = attribute_closed(
            [{"position_id": old_id, "symbol": "AAPL", "opened_at": opened.isoformat(), "realized_pnl": "16", "visible_at_start": None}],
            [],
            boundary,
        )
        assert excluded["daily_evaluation_realized"] == "0"
        assert excluded["daily_excluded"] == "6"

        admin.execute(text("CREATE TABLE eval_freeze_probe (id integer PRIMARY KEY)"))
        admin.execute(text("INSERT INTO eval_freeze_probe (id) VALUES (1)"))
        frozen_before = admin.execute(text("SELECT xmin::text FROM eval_freeze_probe")).scalar()
        freeze_snap = admin.execute(text("SELECT pg_current_snapshot()::text")).scalar()
        admin.execute(text("VACUUM (FREEZE) eval_freeze_probe"))
        frozen_after = admin.execute(text("SELECT xmin::text FROM eval_freeze_probe")).scalar()
        assert frozen_before == frozen_after
        assert frozen_before != "2"
        assert admin.execute(
            text("SELECT pg_visible_in_snapshot(CAST(xmin AS text)::xid8, CAST(:snap AS pg_snapshot)) FROM eval_freeze_probe"),
            {"snap": freeze_snap},
        ).scalar() is True
        assert xmin_visible(int(frozen_after), freeze_snap) is True

        orm = Session(engine)
        try:
            pending_position = PositionRecord(
                account_id=account_id,
                instrument_id=instrument_id,
                quantity=Decimal(1),
                average_price=Decimal(100),
                realized_pnl=Decimal(1),
                status="OPEN",
                opened_at=opened,
            )
            orm.add(pending_position)
            with orm.begin_nested():
                orm.add(NotificationEvent(account_id=account_id, level="INFO", code=f"sub-{suffix}", message="nested"))
            orm.flush()
            nested_top = orm.execute(text("SELECT pg_current_xact_id()::text")).scalar()
            pending_xmin = orm.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": pending_position.id}).scalar()
            note_xmin = orm.execute(
                text("SELECT xmin::text FROM notification_events WHERE account_id = :id AND code = :code"),
                {"id": account_id, "code": f"sub-{suffix}"},
            ).scalar()
            assert pending_xmin == str(int(nested_top) % (1 << 32))
            assert note_xmin != pending_xmin
        finally:
            orm.rollback()
            orm.close()
    finally:
        for connection in (reader, side, writer):
            if connection is not None:
                connection.rollback()
                connection.close()
        admin.execute(text("DROP TABLE IF EXISTS eval_freeze_probe"))
        admin.execute(text("DROP TABLE IF EXISTS eval_xid_probe"))
        if created["account"] is not None:
            admin.execute(text("DELETE FROM executions WHERE order_id IN (SELECT id FROM orders WHERE account_id = :id)"), {"id": created["account"]})
            admin.execute(text("DELETE FROM orders WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM positions WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM cash_ledger WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM notification_events WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": created["account"]})
        if created["instrument"] is not None:
            admin.execute(text("DELETE FROM instruments WHERE id = :id"), {"id": created["instrument"]})
        admin.close()


def test_subxid_assigned_after_the_snapshot_is_not_a_post_start_trade():
    from app.db.session import engine
    from app.evaluation.attribution import attribute_closed
    from app.evaluation.reader import attach_start_visibility, snapshot_bounds, xmin_visible

    created = {"account": None, "instrument": None}
    admin = engine.connect()
    admin.execution_options(isolation_level="AUTOCOMMIT")
    writer = reader = side = None
    try:
        assert admin.execute(text("SELECT current_database()")).scalar() == "asts_test"
        suffix = uuid4().hex[:12]
        account_id = admin.execute(
            text(
                "INSERT INTO accounts (name, base_currency, markets, mode, strategies, symbols, risk_settings, fallback_to_rules, symbol_strategies) "
                "VALUES (:name, 'JPY', CAST(:markets AS json), 'RULE_BASED', CAST(:strategies AS json), CAST(:symbols AS json), CAST('{}' AS json), false, CAST('{}' AS json)) "
                "RETURNING id"
            ),
            {"name": f"late-{suffix}", "markets": '["US"]', "strategies": '["ema_cross"]', "symbols": '["AAPL"]'},
        ).scalar()
        created["account"] = account_id
        instrument_id = admin.execute(
            text("INSERT INTO instruments (market, symbol, currency, active) VALUES ('US', :symbol, 'USD', true) RETURNING id"),
            {"symbol": f"L{suffix[:8]}"},
        ).scalar()
        created["instrument"] = instrument_id
        opened = datetime(2026, 11, 14, 14, 0, tzinfo=timezone.utc)
        writer = engine.connect()
        pending = writer.begin()
        updated_id = writer.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 2, 100, 3, 'OPEN', :opened) RETURNING id"
            ),
            {"account": account_id, "instrument": instrument_id, "opened": opened},
        ).scalar()
        parent_xid = int(writer.execute(text("SELECT pg_current_xact_id()::text")).scalar())
        side = engine.connect()
        side_txn = side.begin()
        side.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 1, 100, 1, 'OPEN', :opened)"
            ),
            {"account": account_id, "instrument": instrument_id, "opened": opened},
        )
        side_txn.commit()
        reader = engine.connect()
        reader.execute(text("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        snap = reader.execute(text("SELECT pg_current_snapshot()::text")).scalar()
        xips = [int(item) for item in reader.execute(text("SELECT x::text FROM pg_snapshot_xip(pg_current_snapshot()) AS x")).scalars().all()]
        hidden = reader.execute(text("SELECT count(*) FROM positions WHERE id = :id"), {"id": updated_id}).scalar()
        reader.execute(text("ROLLBACK"))
        assert parent_xid in xips
        assert hidden == 0
        writer.execute(text("SAVEPOINT after_snapshot"))
        writer.execute(text("UPDATE positions SET quantity = 1, realized_pnl = 9 WHERE id = :id"), {"id": updated_id})
        inserted_id = writer.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 1, 101, 4, 'OPEN', :opened) RETURNING id"
            ),
            {"account": account_id, "instrument": instrument_id, "opened": opened},
        ).scalar()
        still_parent = int(writer.execute(text("SELECT pg_current_xact_id()::text")).scalar())
        update_xmin = int(writer.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": updated_id}).scalar())
        insert_xmin = int(writer.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": inserted_id}).scalar())
        _snap_xmin, snap_xmax, _listed = snapshot_bounds(snap)
        assert still_parent == parent_xid
        assert update_xmin != parent_xid
        assert insert_xmin != parent_xid
        assert update_xmin >= snap_xmax
        assert insert_xmin >= snap_xmax
        writer.execute(text("RELEASE SAVEPOINT after_snapshot"))
        pending.commit()
        stored_update = int(admin.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": updated_id}).scalar())
        stored_insert = int(admin.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": inserted_id}).scalar())
        parent_low = parent_xid % (1 << 32)
        assert stored_update != parent_low
        assert stored_insert != parent_low
        assert xmin_visible(stored_update, snap, confirmed_subtransaction=True) is None
        assert xmin_visible(stored_insert, snap, confirmed_subtransaction=True) is None
        assert xmin_visible(stored_update, snap) is False
        assert xmin_visible(stored_insert, snap) is False
        assert xmin_visible(stored_update, snap, top_level_economic_writes=False) is None
        assert xmin_visible(stored_insert, snap, top_level_economic_writes=False) is None
        check = Session(engine)
        try:
            stats = {"position_realized": [{"position_id": updated_id}, {"position_id": inserted_id}], "buy_fills": []}
            attach_start_visibility(check, snap, stats, subtransaction_position_ids={updated_id, inserted_id})
            assert stats["position_realized"][0]["visible_at_start"] is None
            assert stats["position_realized"][1]["visible_at_start"] is None
        finally:
            check.close()
        boundary = {"captured_at": "2026-11-14T15:00:00+00:00", "positions": []}
        for row_id, realized in ((updated_id, "9"), (inserted_id, "4")):
            scored = attribute_closed(
                [{"position_id": row_id, "symbol": "AAPL", "opened_at": opened.isoformat(), "realized_pnl": realized, "visible_at_start": None}],
                [],
                boundary,
            )
            assert scored["daily_evaluation_realized"] is None
    finally:
        for connection in (reader, side, writer):
            if connection is not None:
                connection.rollback()
                connection.close()
        if created["account"] is not None:
            admin.execute(text("DELETE FROM positions WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": created["account"]})
        if created["instrument"] is not None:
            admin.execute(text("DELETE FROM instruments WHERE id = :id"), {"id": created["instrument"]})
        admin.close()


def test_economic_rows_after_the_notification_savepoint_keep_the_top_level_xid():
    from app.db.session import engine

    created = {"account": None, "instrument": None}
    admin = engine.connect()
    admin.execution_options(isolation_level="AUTOCOMMIT")
    orm = None
    try:
        assert admin.execute(text("SELECT current_database()")).scalar() == "asts_test"
        suffix = uuid4().hex[:12]
        account_id = admin.execute(
            text(
                "INSERT INTO accounts (name, base_currency, markets, mode, strategies, symbols, risk_settings, fallback_to_rules, symbol_strategies) "
                "VALUES (:name, 'JPY', CAST(:markets AS json), 'RULE_BASED', CAST(:strategies AS json), CAST(:symbols AS json), CAST('{}' AS json), false, CAST('{}' AS json)) "
                "RETURNING id"
            ),
            {"name": f"top-{suffix}", "markets": '["US"]', "strategies": '["ema_cross"]', "symbols": '["AAPL"]'},
        ).scalar()
        created["account"] = account_id
        instrument_id = admin.execute(
            text("INSERT INTO instruments (market, symbol, currency, active) VALUES ('US', :symbol, 'USD', true) RETURNING id"),
            {"symbol": f"T{suffix[:8]}"},
        ).scalar()
        created["instrument"] = instrument_id
        opened = datetime(2026, 11, 14, 14, 0, tzinfo=timezone.utc)
        orm = Session(engine)
        with orm.begin_nested():
            orm.add(NotificationEvent(account_id=account_id, level="INFO", code=f"top-{suffix}", message="nested"))
        orm.flush()
        order_id = orm.execute(
            text(
                "INSERT INTO orders (instrument_id, side, order_type, quantity, filled_quantity, status, idempotency_key, account_id, created_at, updated_at) "
                "VALUES (:instrument, 'BUY', 'MARKET', 1, 1, 'FILLED', :key, :account, :at, :at) RETURNING id"
            ),
            {"instrument": instrument_id, "key": uuid4().hex, "account": account_id, "at": opened},
        ).scalar()
        execution_id = orm.execute(
            text(
                "INSERT INTO executions (order_id, sequence, quantity, price, commission, slippage_cost, spread_cost, executed_at) "
                "VALUES (:order, 1, 1, 101, 0, 0, 0, :at) RETURNING id"
            ),
            {"order": order_id, "at": opened},
        ).scalar()
        position_id = orm.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 1, 101, 4, 'OPEN', :at) RETURNING id"
            ),
            {"account": account_id, "instrument": instrument_id, "at": opened},
        ).scalar()
        ledger_id = orm.execute(
            text(
                "INSERT INTO cash_ledger (account_id, currency, amount, balance_after, reason, idempotency_key, created_at) "
                "VALUES (:account, 'USD', -101, 1000, 'BUY', :key, :at) RETURNING id"
            ),
            {"account": account_id, "key": uuid4().hex, "at": opened},
        ).scalar()
        top_level = int(orm.execute(text("SELECT pg_current_xact_id()::text")).scalar()) % (1 << 32)
        note_xmin = int(
            orm.execute(
                text("SELECT xmin::text FROM notification_events WHERE account_id = :id AND code = :code"),
                {"id": account_id, "code": f"top-{suffix}"},
            ).scalar()
        )
        economic = {
            "orders": orm.execute(text("SELECT xmin::text FROM orders WHERE id = :id"), {"id": order_id}).scalar(),
            "executions": orm.execute(text("SELECT xmin::text FROM executions WHERE id = :id"), {"id": execution_id}).scalar(),
            "positions": orm.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": position_id}).scalar(),
            "cash_ledger": orm.execute(text("SELECT xmin::text FROM cash_ledger WHERE id = :id"), {"id": ledger_id}).scalar(),
        }
        assert note_xmin != top_level
        assert {int(value) for value in economic.values()} == {top_level}
    finally:
        if orm is not None:
            orm.rollback()
            orm.close()
        if created["account"] is not None:
            admin.execute(text("DELETE FROM executions WHERE order_id IN (SELECT id FROM orders WHERE account_id = :id)"), {"id": created["account"]})
            admin.execute(text("DELETE FROM orders WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM positions WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM cash_ledger WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM notification_events WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": created["account"]})
        if created["instrument"] is not None:
            admin.execute(text("DELETE FROM instruments WHERE id = :id"), {"id": created["instrument"]})
        admin.close()


def test_top_level_transaction_started_after_the_snapshot_is_an_evaluation_target():
    from app.db.session import engine
    from app.evaluation.attribution import attribute_closed
    from app.evaluation.reader import attach_start_visibility, snapshot_bounds, xmin_visible

    created = {"account": None, "instrument": None}
    admin = engine.connect()
    admin.execution_options(isolation_level="AUTOCOMMIT")
    writer = reader = None
    try:
        assert admin.execute(text("SELECT current_database()")).scalar() == "asts_test"
        suffix = uuid4().hex[:12]
        account_id = admin.execute(
            text(
                "INSERT INTO accounts (name, base_currency, markets, mode, strategies, symbols, risk_settings, fallback_to_rules, symbol_strategies) "
                "VALUES (:name, 'JPY', CAST(:markets AS json), 'RULE_BASED', CAST(:strategies AS json), CAST(:symbols AS json), CAST('{}' AS json), false, CAST('{}' AS json)) "
                "RETURNING id"
            ),
            {"name": f"after-{suffix}", "markets": '["US"]', "strategies": '["ema_cross"]', "symbols": '["AAPL"]'},
        ).scalar()
        created["account"] = account_id
        instrument_id = admin.execute(
            text("INSERT INTO instruments (market, symbol, currency, active) VALUES ('US', :symbol, 'USD', true) RETURNING id"),
            {"symbol": f"A{suffix[:8]}"},
        ).scalar()
        created["instrument"] = instrument_id
        reader = engine.connect()
        reader.execute(text("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        snap = reader.execute(text("SELECT pg_current_snapshot()::text")).scalar()
        reader.execute(text("ROLLBACK"))
        _snap_xmin, snap_xmax, in_progress = snapshot_bounds(snap)
        opened = datetime(2026, 11, 14, 14, 0, tzinfo=timezone.utc)
        writer = engine.connect()
        pending = writer.begin()
        position_id = writer.execute(
            text(
                "INSERT INTO positions (account_id, instrument_id, quantity, average_price, realized_pnl, status, opened_at) "
                "VALUES (:account, :instrument, 1, 101, 4, 'OPEN', :opened) RETURNING id"
            ),
            {"account": account_id, "instrument": instrument_id, "opened": opened},
        ).scalar()
        top_level = int(writer.execute(text("SELECT pg_current_xact_id()::text")).scalar())
        row_xmin = int(writer.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": position_id}).scalar())
        assert row_xmin == top_level % (1 << 32)
        assert row_xmin >= snap_xmax
        assert row_xmin not in in_progress
        pending.commit()
        stored = int(admin.execute(text("SELECT xmin::text FROM positions WHERE id = :id"), {"id": position_id}).scalar())
        assert xmin_visible(stored, snap) is False
        check = Session(engine)
        try:
            stats = {"position_realized": [{"position_id": position_id}], "buy_fills": []}
            attach_start_visibility(check, snap, stats)
            assert stats["position_realized"][0]["visible_at_start"] is False
        finally:
            check.close()
        scored = attribute_closed(
            [{"position_id": position_id, "symbol": "AAPL", "opened_at": opened.isoformat(), "realized_pnl": "4", "visible_at_start": False}],
            [],
            {"captured_at": "2026-11-14T13:00:00+00:00", "positions": []},
        )
        assert scored["daily_evaluation_realized"] == "4"
    finally:
        for connection in (reader, writer):
            if connection is not None:
                connection.rollback()
                connection.close()
        if created["account"] is not None:
            admin.execute(text("DELETE FROM positions WHERE account_id = :id"), {"id": created["account"]})
            admin.execute(text("DELETE FROM accounts WHERE id = :id"), {"id": created["account"]})
        if created["instrument"] is not None:
            admin.execute(text("DELETE FROM instruments WHERE id = :id"), {"id": created["instrument"]})
        admin.close()
