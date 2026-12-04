from datetime import timedelta

from sqlalchemy import func, select

from app.core.database import utc_now
from app.core.models import LedgerEntry, User
from tests.conftest import create_user_with_token


def test_wallet_summary_requires_auth_and_aggregates_ledger(client, db_session):
    unauth = client.get("/api/v1/wallet")
    assert unauth.status_code == 401

    user, headers = create_user_with_token(
        db_session,
        "wallet_sum@pulsemarket.dev",
        "wallet_sum",
        balance_cents=100_000,
    )
    db_session.add(
        LedgerEntry(
            user_id=user.id,
            delta_cents=25_000,
            balance_after_cents=125_000,
            ref_type="deposit",
            ref_id="manual-dep-1",
            description="Play-money wallet deposit",
        )
    )
    db_session.add(
        LedgerEntry(
            user_id=user.id,
            delta_cents=15_000,
            balance_after_cents=140_000,
            ref_type="settlement",
            ref_id="pos-1",
            description="Market settlement payout",
        )
    )
    user.balance_cents = 140_000
    db_session.commit()

    resp = client.get("/api/v1/wallet", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["user_id"] == user.id
    assert data["balance_cents"] == 140_000
    assert data["total_deposited_cents"] == 125_000
    assert data["total_settled_cents"] == 15_000
    assert data["updated_at"]


def test_deposit_idempotency_and_leaderboard(client, db_session, redis_service):
    user, headers = create_user_with_token(
        db_session,
        "dep_user@pulsemarket.dev",
        "dep_user",
        balance_cents=10_000,
    )

    missing_key = client.post(
        "/api/v1/wallet/deposit",
        headers=headers,
        json={"amount_cents": 5_000},
    )
    assert missing_key.status_code == 400

    zero_amount = client.post(
        "/api/v1/wallet/deposit",
        headers={**headers, "Idempotency-Key": "bad-amt-0"},
        json={"amount_cents": 0},
    )
    assert zero_amount.status_code == 422

    too_big = client.post(
        "/api/v1/wallet/deposit",
        headers={**headers, "Idempotency-Key": "bad-amt-max"},
        json={"amount_cents": 100_000_001},
    )
    assert too_big.status_code == 422

    first = client.post(
        "/api/v1/wallet/deposit",
        headers={**headers, "Idempotency-Key": "dep-key-1"},
        json={"amount_cents": 25_000},
    )
    assert first.status_code == 200
    first_body = first.json()
    assert first_body["user_id"] == user.id
    assert first_body["amount_cents"] == 25_000
    assert first_body["balance_cents"] == 35_000
    assert first_body["idempotency_key"] == "dep-key-1"

    leaderboard = redis_service.get_leaderboard(limit=5)
    assert any(
        item["user_id"] == user.id
        and item["username"] == "dep_user"
        and item["balance_cents"] == 35_000
        for item in leaderboard
    )

    replay = client.post(
        "/api/v1/wallet/deposit",
        headers={**headers, "Idempotency-Key": "dep-key-1"},
        json={"amount_cents": 25_000},
    )
    assert replay.status_code == 200
    assert replay.json() == first_body

    conflict = client.post(
        "/api/v1/wallet/deposit",
        headers={**headers, "Idempotency-Key": "dep-key-1"},
        json={"amount_cents": 50_000},
    )
    assert conflict.status_code == 409

    db_session.expire_all()
    refreshed_user = db_session.get(User, user.id)
    assert refreshed_user is not None
    assert refreshed_user.balance_cents == 35_000

    deposit_rows = db_session.scalars(
        select(LedgerEntry).where(
            LedgerEntry.user_id == user.id,
            LedgerEntry.ref_type == "deposit",
        )
    ).all()
    assert len(deposit_rows) == 1
    assert deposit_rows[0].ref_id == "dep-key-1"
    assert deposit_rows[0].delta_cents == 25_000
    assert deposit_rows[0].balance_after_cents == 35_000


def test_wallet_ledger_ordering_pagination_and_isolation(client, db_session):
    unauth = client.get("/api/v1/wallet/ledger")
    assert unauth.status_code == 401

    user_a, headers_a = create_user_with_token(
        db_session, "alice_ledger@pulsemarket.dev", "alice_ledger"
    )
    _, headers_b = create_user_with_token(
        db_session, "bob_ledger@pulsemarket.dev", "bob_ledger"
    )

    for idx, amt in enumerate((1_000, 2_000, 3_000), start=1):
        resp = client.post(
            "/api/v1/wallet/deposit",
            headers={**headers_a, "Idempotency-Key": f"alice-dep-{idx}"},
            json={"amount_cents": amt},
        )
        assert resp.status_code == 200

    bob_resp = client.post(
        "/api/v1/wallet/deposit",
        headers={**headers_b, "Idempotency-Key": "bob-dep-1"},
        json={"amount_cents": 9_999},
    )
    assert bob_resp.status_code == 200

    base_time = utc_now()
    alice_entries = db_session.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.user_id == user_a.id)
        .order_by(LedgerEntry.balance_after_cents.asc())
    ).all()
    assert len(alice_entries) == 3
    for idx, entry in enumerate(alice_entries):
        entry.created_at = base_time + timedelta(seconds=idx)
    db_session.commit()

    full_resp = client.get("/api/v1/wallet/ledger", headers=headers_a)
    assert full_resp.status_code == 200
    full_data = full_resp.json()
    assert full_data["total"] == 3
    assert [item["delta_cents"] for item in full_data["items"]] == [3_000, 2_000, 1_000]
    assert [item["balance_after_cents"] for item in full_data["items"]] == [6_000, 3_000, 1_000]
    assert all(item["user_id"] == user_a.id for item in full_data["items"])

    paged_resp = client.get(
        "/api/v1/wallet/ledger",
        headers=headers_a,
        params={"limit": 1, "offset": 1},
    )
    assert paged_resp.status_code == 200
    paged_data = paged_resp.json()
    assert paged_data["total"] == 3
    assert len(paged_data["items"]) == 1
    assert paged_data["items"][0]["delta_cents"] == 2_000

    bad_limit_low = client.get(
        "/api/v1/wallet/ledger", headers=headers_a, params={"limit": 0}
    )
    assert bad_limit_low.status_code == 422

    bad_limit_high = client.get(
        "/api/v1/wallet/ledger", headers=headers_a, params={"limit": 201}
    )
    assert bad_limit_high.status_code == 422

    total_alice_db = db_session.scalar(
        select(func.count()).select_from(LedgerEntry).where(LedgerEntry.user_id == user_a.id)
    )
    assert total_alice_db == 3
