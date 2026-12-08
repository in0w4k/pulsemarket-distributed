from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
import threading

from sqlalchemy import func, select

from app.core.database import utc_now
from app.core.models import LedgerEntry, Market, Trade, User
import app.modules.trading.service as trading_service
from tests.conftest import create_user_with_token


def _create_open_market(db_session, creator_id: str) -> Market:
    liq = Decimal("5000.000000")
    market = Market(
        creator_id=creator_id,
        title="Will concurrent trades keep ledger balanced?",
        description="Concurrency test market",
        category="tech",
        status="open",
        yes_reserve=liq,
        no_reserve=liq,
        k_invariant=liq * liq,
        fee_bps=100,
        version=1,
        closes_at=utc_now() + timedelta(days=7),
    )
    db_session.add(market)
    db_session.commit()
    db_session.refresh(market)
    return market


def test_quote_buy_sell_slippage_and_idempotency(client, db_session):
    user, headers = create_user_with_token(
        db_session, "trader1@pulsemarket.dev", "trader1", balance_cents=50_000
    )
    market = _create_open_market(db_session, user.id)

    quote_resp = client.get(
        f"/api/v1/markets/{market.id}/quote",
        params={"side": "BUY", "outcome": "YES", "amount_cents": 10_000},
    )
    assert quote_resp.status_code == 200
    expected_shares = Decimal(quote_resp.json()["expected_output"])

    slippage = client.post(
        f"/api/v1/markets/{market.id}/trades",
        headers={**headers, "Idempotency-Key": "slip-1"},
        json={
            "side": "BUY",
            "outcome": "YES",
            "amount_cents": 10_000,
            "min_shares_out": str(expected_shares + Decimal("10")),
        },
    )
    assert slippage.status_code == 409

    buy_payload = {"side": "BUY", "outcome": "YES", "amount_cents": 10_000}
    first = client.post(
        f"/api/v1/markets/{market.id}/trades",
        headers={**headers, "Idempotency-Key": "buy-key-1"},
        json=buy_payload,
    )
    assert first.status_code == 201
    assert first.json()["wallet_balance_cents"] == 40_000

    replay = client.post(
        f"/api/v1/markets/{market.id}/trades",
        headers={**headers, "Idempotency-Key": "buy-key-1"},
        json=buy_payload,
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == first.json()["id"]

    mismatch = client.post(
        f"/api/v1/markets/{market.id}/trades",
        headers={**headers, "Idempotency-Key": "buy-key-1"},
        json={"side": "BUY", "outcome": "NO", "amount_cents": 10_000},
    )
    assert mismatch.status_code == 409

    positions = client.get("/api/v1/users/me/positions", headers=headers)
    assert positions.status_code == 200
    assert len(positions.json()) == 1
    held_shares = positions.json()[0]["shares"]

    sell = client.post(
        f"/api/v1/markets/{market.id}/trades",
        headers={**headers, "Idempotency-Key": "sell-key-1"},
        json={"side": "SELL", "outcome": "YES", "shares": held_shares},
    )
    assert sell.status_code == 201
    assert sell.json()["wallet_balance_cents"] > 40_000

    trades = client.get(f"/api/v1/markets/{market.id}/trades")
    assert trades.status_code == 200
    assert trades.json()["total"] == 2


def test_concurrent_buys_prevent_negative_balance(client, db_session):
    user, headers = create_user_with_token(
        db_session, "racer@pulsemarket.dev", "racer", balance_cents=50_000
    )
    market = _create_open_market(db_session, user.id)

    threads = 12
    barrier = threading.Barrier(threads)

    def send_buy(idx: int) -> int:
        barrier.wait()
        resp = client.post(
            f"/api/v1/markets/{market.id}/trades",
            headers={**headers, "Idempotency-Key": f"race-key-{idx}"},
            json={"side": "BUY", "outcome": "YES", "amount_cents": 10_000},
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=threads) as pool:
        codes = list(pool.map(send_buy, range(threads)))

    assert codes.count(201) == 5
    assert codes.count(400) == 7

    db_session.expire_all()
    updated = db_session.get(User, user.id)
    assert updated.balance_cents == 0

    ledger_sum = db_session.scalar(
        select(func.coalesce(func.sum(LedgerEntry.delta_cents), 0)).where(
            LedgerEntry.user_id == user.id
        )
    )
    assert ledger_sum == 0


def test_post_lock_idempotency_replays_when_balance_exhausted(
    client, db_session, monkeypatch
):
    user, headers = create_user_with_token(
        db_session, "postlock@pulsemarket.dev", "postlock", balance_cents=10_000
    )
    market = _create_open_market(db_session, user.id)

    payload = {"side": "BUY", "outcome": "YES", "amount_cents": 10_000}
    first = client.post(
        f"/api/v1/markets/{market.id}/trades",
        headers={**headers, "Idempotency-Key": "exact-balance-key"},
        json=payload,
    )
    assert first.status_code == 201
    assert first.json()["wallet_balance_cents"] == 0

    real_lookup = trading_service.lookup_idempotency_record
    calls = 0

    def bypass_prelock_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return real_lookup(*args, **kwargs)

    monkeypatch.setattr(trading_service, "lookup_idempotency_record", bypass_prelock_once)

    replay = client.post(
        f"/api/v1/markets/{market.id}/trades",
        headers={**headers, "Idempotency-Key": "exact-balance-key"},
        json=payload,
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == first.json()["id"]
    assert calls == 2

    db_session.expire_all()
    refreshed = db_session.get(User, user.id)
    assert refreshed is not None and refreshed.balance_cents == 0
    trade_count = db_session.scalar(
        select(func.count()).select_from(Trade).where(Trade.market_id == market.id)
    )
    assert trade_count == 1


def test_list_trades_and_positions_batch_loading(client, db_session):
    u1, headers1 = create_user_with_token(
        db_session, "batch1@pulsemarket.dev", "batch1", balance_cents=50_000
    )
    u2, headers2 = create_user_with_token(
        db_session, "batch2@pulsemarket.dev", "batch2", balance_cents=30_000
    )
    m1 = _create_open_market(db_session, u1.id)
    m2 = _create_open_market(db_session, u1.id)

    empty_trades = client.get(f"/api/v1/markets/{m1.id}/trades")
    assert empty_trades.status_code == 200
    assert empty_trades.json() == {"items": [], "total": 0}

    empty_positions = client.get("/api/v1/users/me/positions", headers=headers1)
    assert empty_positions.status_code == 200
    assert empty_positions.json() == []

    t1 = client.post(
        f"/api/v1/markets/{m1.id}/trades",
        headers={**headers1, "Idempotency-Key": "batch-t1"},
        json={"side": "BUY", "outcome": "YES", "amount_cents": 5_000},
    )
    assert t1.status_code == 201
    t2 = client.post(
        f"/api/v1/markets/{m1.id}/trades",
        headers={**headers2, "Idempotency-Key": "batch-t2"},
        json={"side": "BUY", "outcome": "NO", "amount_cents": 4_000},
    )
    assert t2.status_code == 201
    t3 = client.post(
        f"/api/v1/markets/{m2.id}/trades",
        headers={**headers1, "Idempotency-Key": "batch-t3"},
        json={"side": "BUY", "outcome": "YES", "amount_cents": 2_000},
    )
    assert t3.status_code == 201

    trades_resp = client.get(f"/api/v1/markets/{m1.id}/trades")
    assert trades_resp.status_code == 200
    trades_data = trades_resp.json()
    assert trades_data["total"] == 2
    by_user = {item["user_id"]: item for item in trades_data["items"]}
    assert by_user[u1.id]["wallet_balance_cents"] == 43_000
    assert by_user[u2.id]["wallet_balance_cents"] == 26_000

    pos_resp = client.get("/api/v1/users/me/positions", headers=headers1)
    assert pos_resp.status_code == 200
    positions = pos_resp.json()
    assert len(positions) == 2
    pos_by_market = {item["market_id"]: item for item in positions}
    assert pos_by_market[m1.id]["market_title"] == m1.title
    assert pos_by_market[m2.id]["market_title"] == m2.title
    assert Decimal(pos_by_market[m1.id]["current_probability"]) > Decimal("0")
    assert Decimal(pos_by_market[m2.id]["current_probability"]) > Decimal("0.500000")