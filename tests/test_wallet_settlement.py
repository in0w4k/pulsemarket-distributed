from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.core.database import utc_now
from app.core.metrics import metrics
from app.core.models import LedgerEntry, Market, Position, SettlementJob, Trade, User
from app.modules.settlement.service import process_settlement_batch
from tests.conftest import create_user_with_token


def _create_market(db_session, creator_id: str, title: str, status: str = "open") -> Market:
    market = Market(
        creator_id=creator_id,
        title=title,
        description="Settlement test market",
        category="tech",
        status=status,
        yes_reserve=Decimal("1000.000000"),
        no_reserve=Decimal("1000.000000"),
        k_invariant=Decimal("1000000.000000"),
        fee_bps=100,
        version=1,
        closes_at=utc_now() + timedelta(days=7),
    )
    db_session.add(market)
    db_session.commit()
    db_session.refresh(market)
    return market


def test_idempotent_deposit_credits_once_and_creates_single_ledger_entry(client, db_session):
    user, headers = create_user_with_token(
        db_session, "ws_dep@pulsemarket.dev", "ws_dep", balance_cents=5_000
    )

    first = client.post(
        "/api/v1/wallet/deposit",
        headers={**headers, "Idempotency-Key": "ws-dep-key-1"},
        json={"amount_cents": 20_000},
    )
    assert first.status_code == 200
    assert first.json()["balance_cents"] == 25_000

    second = client.post(
        "/api/v1/wallet/deposit",
        headers={**headers, "Idempotency-Key": "ws-dep-key-1"},
        json={"amount_cents": 20_000},
    )
    assert second.status_code == 200
    assert second.json() == first.json()

    db_session.expire_all()
    refreshed = db_session.get(User, user.id)
    assert refreshed is not None
    assert refreshed.balance_cents == 25_000

    entries = db_session.scalars(
        select(LedgerEntry).where(
            LedgerEntry.user_id == user.id,
            LedgerEntry.ref_type == "deposit",
        )
    ).all()
    assert len(entries) == 1
    assert entries[0].delta_cents == 20_000
    assert entries[0].balance_after_cents == 25_000


def test_resolve_yes_and_void_with_batch_settlement(client, db_session, redis_service):
    _, user_headers = create_user_with_token(
        db_session, "ws_regular@pulsemarket.dev", "ws_regular", role="user"
    )
    admin, admin_headers = create_user_with_token(
        db_session, "ws_admin@pulsemarket.dev", "ws_admin", role="admin"
    )
    winner, _ = create_user_with_token(
        db_session, "ws_winner@pulsemarket.dev", "ws_winner", balance_cents=1_000
    )
    loser, _ = create_user_with_token(
        db_session, "ws_loser@pulsemarket.dev", "ws_loser", balance_cents=2_000
    )

    market_yes = _create_market(db_session, admin.id, "Resolve YES test market")
    pos_win = Position(
        user_id=winner.id,
        market_id=market_yes.id,
        outcome="YES",
        shares=Decimal("12.345000"),
        cost_basis_cents=600,
    )
    pos_lose = Position(
        user_id=loser.id,
        market_id=market_yes.id,
        outcome="NO",
        shares=Decimal("8.000000"),
        cost_basis_cents=400,
    )
    pos_zero = Position(
        user_id=admin.id,
        market_id=market_yes.id,
        outcome="YES",
        shares=Decimal("0"),
        cost_basis_cents=0,
    )
    db_session.add_all([pos_win, pos_lose, pos_zero])
    db_session.commit()

    forbidden = client.post(
        f"/api/v1/admin/markets/{market_yes.id}/resolve",
        headers={**user_headers, "Idempotency-Key": "res-unauth"},
        json={"outcome": "YES"},
    )
    assert forbidden.status_code == 403
    assert (
        client.get(
            f"/api/v1/admin/markets/{market_yes.id}/settlement", headers=user_headers
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/admin/markets/{market_yes.id}/reconcile", headers=user_headers
        ).status_code
        == 403
    )

    redis_service.set_json(f"market:odds:{market_yes.id}", {"yes_probability": "0.500000"})
    pubsub = redis_service.client.subscribe(f"market:{market_yes.id}")

    resolve_resp = client.post(
        f"/api/v1/admin/markets/{market_yes.id}/resolve",
        headers={**admin_headers, "Idempotency-Key": "res-yes-1"},
        json={"outcome": "YES"},
    )
    assert resolve_resp.status_code == 200
    resolve_data = resolve_resp.json()
    assert resolve_data["market_id"] == market_yes.id
    assert resolve_data["status"] == "resolved"
    assert resolve_data["resolution_outcome"] == "YES"
    assert resolve_data["enqueued_jobs"] == 2

    assert redis_service.get_json(f"market:odds:{market_yes.id}") is None
    msg = pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5)
    pubsub.close()
    assert msg is not None

    replay_resp = client.post(
        f"/api/v1/admin/markets/{market_yes.id}/resolve",
        headers={**admin_headers, "Idempotency-Key": "res-yes-1"},
        json={"outcome": "YES"},
    )
    assert replay_resp.status_code == 200
    assert replay_resp.json() == resolve_data

    conflict_resp = client.post(
        f"/api/v1/admin/markets/{market_yes.id}/resolve",
        headers={**admin_headers, "Idempotency-Key": "res-yes-2"},
        json={"outcome": "NO"},
    )
    assert conflict_resp.status_code == 409

    processed = process_settlement_batch(db_session, redis_service, worker_id="worker-1")
    assert processed == 2
    assert process_settlement_batch(db_session, redis_service, worker_id="worker-1") == 0

    db_session.expire_all()
    winner_db = db_session.get(User, winner.id)
    loser_db = db_session.get(User, loser.id)
    pos_win_db = db_session.get(Position, pos_win.id)
    pos_lose_db = db_session.get(Position, pos_lose.id)
    assert winner_db is not None and winner_db.balance_cents == 1_000 + 1_234
    assert loser_db is not None and loser_db.balance_cents == 2_000
    assert pos_win_db is not None and pos_win_db.settled_at is not None
    assert pos_lose_db is not None and pos_lose_db.settled_at is not None

    leaderboard = redis_service.get_leaderboard(limit=10)
    assert any(
        item["user_id"] == winner.id and item["balance_cents"] == 2_234
        for item in leaderboard
    )
    assert "pulsemarket_settlement_jobs_completed_total" in metrics.render_prometheus("worker-1")
    assert 'pulsemarket_settlement_jobs_completed_total{instance_id="worker-1"} 2' in metrics.render_prometheus("worker-1")

    status_resp = client.get(
        f"/api/v1/admin/markets/{market_yes.id}/settlement", headers=admin_headers
    )
    assert status_resp.status_code == 200
    assert status_resp.json() == {
        "market_id": market_yes.id,
        "market_status": "resolved",
        "resolution_outcome": "YES",
        "pending": 0,
        "processing": 0,
        "completed": 2,
        "failed": 0,
        "total_payout_cents": 1_234,
    }

    market_void = _create_market(db_session, admin.id, "Resolve VOID test market", status="closed")
    pos_void_yes = Position(
        user_id=winner.id,
        market_id=market_void.id,
        outcome="YES",
        shares=Decimal("3.050000"),
        cost_basis_cents=150,
    )
    pos_void_no = Position(
        user_id=loser.id,
        market_id=market_void.id,
        outcome="NO",
        shares=Decimal("4.000000"),
        cost_basis_cents=200,
    )
    db_session.add_all([pos_void_yes, pos_void_no])
    db_session.commit()

    void_resp = client.post(
        f"/api/v1/admin/markets/{market_void.id}/resolve",
        headers={**admin_headers, "Idempotency-Key": "res-void-1"},
        json={"outcome": "VOID"},
    )
    assert void_resp.status_code == 200
    assert void_resp.json()["enqueued_jobs"] == 2

    assert process_settlement_batch(db_session, redis_service, worker_id="worker-1") == 2

    db_session.expire_all()
    winner_after_void = db_session.get(User, winner.id)
    loser_after_void = db_session.get(User, loser.id)
    assert winner_after_void is not None and winner_after_void.balance_cents == 2_234 + 152
    assert loser_after_void is not None and loser_after_void.balance_cents == 2_000 + 200


def test_worker_crash_recovery_lease_reclaim(client, db_session, redis_service):
    admin, admin_headers = create_user_with_token(
        db_session, "crash_admin@pulsemarket.dev", "crash_admin", role="admin"
    )
    trader, _ = create_user_with_token(
        db_session, "crash_trader@pulsemarket.dev", "crash_trader", balance_cents=5_000
    )

    market = _create_market(db_session, admin.id, "Crash recovery market")
    pos = Position(
        user_id=trader.id,
        market_id=market.id,
        outcome="YES",
        shares=Decimal("10.000000"),
        cost_basis_cents=500,
    )
    db_session.add(pos)
    db_session.commit()

    resolve_resp = client.post(
        f"/api/v1/admin/markets/{market.id}/resolve",
        headers={**admin_headers, "Idempotency-Key": "res-crash-1"},
        json={"outcome": "YES"},
    )
    assert resolve_resp.status_code == 200

    job = db_session.scalar(
        select(SettlementJob).where(SettlementJob.market_id == market.id)
    )
    assert job is not None
    job.status = "processing"
    job.worker_id = "dead-worker"
    job.locked_until = utc_now() - timedelta(seconds=60)
    job.attempts = 1
    db_session.commit()

    reclaimed = process_settlement_batch(db_session, redis_service, worker_id="worker-2")
    assert reclaimed == 1

    again = process_settlement_batch(db_session, redis_service, worker_id="worker-2")
    assert again == 0

    db_session.expire_all()
    job_db = db_session.get(SettlementJob, job.id)
    trader_db = db_session.get(User, trader.id)
    assert job_db is not None
    assert job_db.status == "completed"
    assert job_db.worker_id == "worker-2"
    assert job_db.attempts == 2
    assert job_db.payout_cents == 1_000
    assert trader_db is not None and trader_db.balance_cents == 6_000

    settlement_entries = db_session.scalars(
        select(LedgerEntry).where(
            LedgerEntry.user_id == trader.id,
            LedgerEntry.ref_type == "settlement",
            LedgerEntry.ref_id == pos.id,
        )
    ).all()
    assert len(settlement_entries) == 1


def test_reconcile_reports_balanced_ledger_and_vault(client, db_session, redis_service):
    admin, admin_headers = create_user_with_token(
        db_session, "rec_admin@pulsemarket.dev", "rec_admin", role="admin"
    )
    trader, _ = create_user_with_token(
        db_session, "rec_trader@pulsemarket.dev", "rec_trader", balance_cents=10_000
    )

    market = _create_market(db_session, admin.id, "Reconcile market")
    pos = Position(
        user_id=trader.id,
        market_id=market.id,
        outcome="YES",
        shares=Decimal("20.000000"),
        cost_basis_cents=1_000,
    )
    db_session.add(pos)
    db_session.add_all(
        [
            Trade(
                market_id=market.id,
                user_id=trader.id,
                side="BUY",
                outcome="YES",
                amount_cents=1_500,
                fee_cents=15,
                shares_delta=Decimal("30.000000"),
                price_before_yes=Decimal("0.500000"),
                price_after_yes=Decimal("0.520000"),
            ),
            Trade(
                market_id=market.id,
                user_id=trader.id,
                side="SELL",
                outcome="YES",
                amount_cents=500,
                fee_cents=5,
                shares_delta=Decimal("10.000000"),
                price_before_yes=Decimal("0.520000"),
                price_after_yes=Decimal("0.500000"),
            ),
        ]
    )
    db_session.commit()

    resolve_resp = client.post(
        f"/api/v1/admin/markets/{market.id}/resolve",
        headers={**admin_headers, "Idempotency-Key": "res-rec-1"},
        json={"outcome": "YES"},
    )
    assert resolve_resp.status_code == 200
    assert process_settlement_batch(db_session, redis_service, worker_id="worker-1") == 1

    rec_resp = client.get(
        f"/api/v1/admin/markets/{market.id}/reconcile", headers=admin_headers
    )
    assert rec_resp.status_code == 200
    assert rec_resp.json() == {
        "market_id": market.id,
        "is_balanced": True,
        "wallet_discrepancy_cents": 0,
        "duplicate_payouts": 0,
        "unsettled_jobs": 0,
        "completed_jobs": 1,
        "total_trade_inflow_cents": 1_500,
        "total_trade_outflow_cents": 500,
        "total_payout_cents": 2_000,
        "vault_available_cents": 1_000,
    }

    total_ledger_rows = db_session.scalar(select(func.count()).select_from(LedgerEntry))
    assert total_ledger_rows == 2


def test_settlement_job_retries_up_to_three_attempts(
    client, db_session, redis_service, monkeypatch
):
    admin, admin_headers = create_user_with_token(
        db_session, "retry_admin@pulsemarket.dev", "retry_admin", role="admin"
    )
    trader, _ = create_user_with_token(
        db_session, "retry_trader@pulsemarket.dev", "retry_trader", balance_cents=5_000
    )

    market = _create_market(db_session, admin.id, "Retry limit market")
    pos = Position(
        user_id=trader.id,
        market_id=market.id,
        outcome="YES",
        shares=Decimal("5.000000"),
        cost_basis_cents=250,
    )
    db_session.add(pos)
    db_session.commit()

    resolve_resp = client.post(
        f"/api/v1/admin/markets/{market.id}/resolve",
        headers={**admin_headers, "Idempotency-Key": "res-retry-1"},
        json={"outcome": "YES"},
    )
    assert resolve_resp.status_code == 200

    def fail_payout(_position, _outcome):
        raise RuntimeError("Transient settlement error")

    monkeypatch.setattr("app.modules.settlement.service.calculate_payout_cents", fail_payout)

    for attempt, expected_status in ((1, "pending"), (2, "pending"), (3, "failed")):
        assert process_settlement_batch(db_session, redis_service, worker_id="worker-1") == 0
        db_session.expire_all()
        job = db_session.scalar(
            select(SettlementJob).where(SettlementJob.market_id == market.id)
        )
        assert job is not None
        assert job.attempts == attempt
        assert job.status == expected_status
        assert job.locked_until is None
        assert "Transient settlement error" in (job.last_error or "")

    assert process_settlement_batch(db_session, redis_service, worker_id="worker-1") == 0
    db_session.expire_all()
    final_job = db_session.scalar(
        select(SettlementJob).where(SettlementJob.market_id == market.id)
    )
    assert final_job is not None
    assert final_job.attempts == 3
    assert final_job.status == "failed"
