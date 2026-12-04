from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
import threading

from sqlalchemy import func, select

from app.core.database import utc_now
from app.core.models import LedgerEntry, Market, User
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