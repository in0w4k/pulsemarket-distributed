from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.core.database import utc_now
from app.core.models import LedgerEntry, Market, User
from app.seed import run_seed
from tests.conftest import create_user_with_token


def test_register_login_and_me(client):
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": "Alice@Example.com",
            "username": "alice_dev",
            "password": "StrongPassword123!",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["token_type"] == "bearer"
    assert data["user"]["email"] == "alice@example.com"
    assert data["user"]["username"] == "alice_dev"
    assert data["user"]["role"] == "user"
    token = data["access_token"]

    dup_email = client.post(
        "/api/v1/auth/register",
        json={
            "email": "alice@example.com",
            "username": "alice_other",
            "password": "StrongPassword123!",
        },
    )
    assert dup_email.status_code == 409

    dup_username = client.post(
        "/api/v1/auth/register",
        json={
            "email": "other@example.com",
            "username": "alice_dev",
            "password": "StrongPassword123!",
        },
    )
    assert dup_username.status_code == 409

    bad_payload = client.post(
        "/api/v1/auth/register",
        json={
            "email": "not-an-email",
            "username": "x",
            "password": "123",
        },
    )
    assert bad_payload.status_code == 422

    login_ok = client.post(
        "/api/v1/auth/login",
        json={"email": "alice@example.com", "password": "StrongPassword123!"},
    )
    assert login_ok.status_code == 200
    assert login_ok.json()["user"]["username"] == "alice_dev"

    login_bad_pw = client.post(
        "/api/v1/auth/login",
        json={"email": "alice@example.com", "password": "WrongPassword!"},
    )
    assert login_bad_pw.status_code == 401

    login_missing = client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": "StrongPassword123!"},
    )
    assert login_missing.status_code == 401

    me_ok = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_ok.status_code == 200
    assert me_ok.json()["email"] == "alice@example.com"

    me_unauth = client.get("/api/v1/auth/me")
    assert me_unauth.status_code == 401

    me_bad_token = client.get(
        "/api/v1/auth/me", headers={"Authorization": "Bearer invalid.jwt.token"}
    )
    assert me_bad_token.status_code == 401


def test_markets_create_filter_and_get(client, db_session):
    _, headers = create_user_with_token(
        db_session, "creator@example.com", "creator1", balance_cents=100_000
    )
    future_dt = (utc_now() + timedelta(days=10)).isoformat()
    past_dt = (utc_now() - timedelta(days=1)).isoformat()

    unauth = client.post(
        "/api/v1/markets",
        json={
            "title": "Unauthenticated market test",
            "category": "tech",
            "closes_at": future_dt,
        },
    )
    assert unauth.status_code == 401

    past_resp = client.post(
        "/api/v1/markets",
        headers=headers,
        json={
            "title": "Expired market should fail",
            "category": "tech",
            "closes_at": past_dt,
        },
    )
    assert past_resp.status_code == 400

    m1 = client.post(
        "/api/v1/markets",
        headers=headers,
        json={
            "title": "Will Ethereum hit $8k in 2027?",
            "description": "Spot price milestone",
            "category": "Crypto",
            "closes_at": future_dt,
            "initial_liquidity": "2000",
            "fee_bps": 150,
            "status": "open",
        },
    )
    assert m1.status_code == 201
    m1_data = m1.json()
    assert Decimal(m1_data["yes_reserve"]) == Decimal("2000.000000")
    assert Decimal(m1_data["no_reserve"]) == Decimal("2000.000000")
    assert Decimal(m1_data["k_invariant"]) == Decimal("4000000.000000")
    assert Decimal(m1_data["yes_probability"]) == Decimal("0.500000")
    assert Decimal(m1_data["no_probability"]) == Decimal("0.500000")
    assert m1_data["category"] == "crypto"
    assert m1_data["version"] == 1

    m2 = client.post(
        "/api/v1/markets",
        headers=headers,
        json={
            "title": "Will Rust win language of the year?",
            "description": "Developer survey draft",
            "category": "tech",
            "closes_at": future_dt,
            "status": "draft",
        },
    )
    assert m2.status_code == 201

    by_cat = client.get("/api/v1/markets", params={"category": "CRYPTO"})
    assert by_cat.status_code == 200
    assert by_cat.json()["total"] == 1
    assert by_cat.json()["items"][0]["id"] == m1_data["id"]

    by_query = client.get("/api/v1/markets", params={"q": "survey"})
    assert by_query.status_code == 200
    assert by_query.json()["total"] == 1
    assert by_query.json()["items"][0]["id"] == m2.json()["id"]

    by_status = client.get("/api/v1/markets", params={"status": "open"})
    assert by_status.status_code == 200
    assert by_status.json()["total"] == 1

    paginated = client.get("/api/v1/markets", params={"limit": 1, "offset": 1})
    assert paginated.status_code == 200
    assert paginated.json()["total"] == 2
    assert len(paginated.json()["items"]) == 1

    get_one = client.get(f"/api/v1/markets/{m1_data['id']}")
    assert get_one.status_code == 200
    assert get_one.json()["title"] == "Will Ethereum hit $8k in 2027?"

    get_missing = client.get("/api/v1/markets/non-existent-id")
    assert get_missing.status_code == 404


def test_market_status_rbac_optimistic_locking_and_transitions(client, db_session):
    _, user_headers = create_user_with_token(db_session, "u@example.com", "regular_user")
    _, mod_headers = create_user_with_token(
        db_session, "m@example.com", "mod_user", role="moderator"
    )
    _, admin_headers = create_user_with_token(
        db_session, "a@example.com", "admin_user", role="admin"
    )

    future_dt = (utc_now() + timedelta(days=5)).isoformat()
    created = client.post(
        "/api/v1/markets",
        headers=user_headers,
        json={
            "title": "Draft market lifecycle test",
            "category": "sports",
            "closes_at": future_dt,
            "status": "draft",
        },
    )
    assert created.status_code == 201
    market_id = created.json()["id"]

    forbidden = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=user_headers,
        json={"status": "open", "expected_version": 1},
    )
    assert forbidden.status_code == 403

    missing = client.patch(
        "/api/v1/markets/missing-market/status",
        headers=admin_headers,
        json={"status": "open", "expected_version": 1},
    )
    assert missing.status_code == 404

    wrong_version = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=admin_headers,
        json={"status": "open", "expected_version": 99},
    )
    assert wrong_version.status_code == 409

    draft_to_open = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=mod_headers,
        json={"status": "open", "expected_version": 1},
    )
    assert draft_to_open.status_code == 200
    assert draft_to_open.json()["status"] == "open"
    assert draft_to_open.json()["version"] == 2

    stale_retry = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=admin_headers,
        json={"status": "closed", "expected_version": 1},
    )
    assert stale_retry.status_code == 409

    open_to_closed = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=admin_headers,
        json={"status": "closed", "expected_version": 2},
    )
    assert open_to_closed.status_code == 200
    assert open_to_closed.json()["status"] == "closed"
    assert open_to_closed.json()["version"] == 3

    invalid_reopen = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=admin_headers,
        json={"status": "open", "expected_version": 3},
    )
    assert invalid_reopen.status_code == 400

    closed_to_cancelled = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=admin_headers,
        json={"status": "cancelled", "expected_version": 3},
    )
    assert closed_to_cancelled.status_code == 200
    assert closed_to_cancelled.json()["status"] == "cancelled"
    assert closed_to_cancelled.json()["version"] == 4

    from_cancelled = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=admin_headers,
        json={"status": "open", "expected_version": 4},
    )
    assert from_cancelled.status_code == 400


def test_seed_idempotent_and_demo_login(client, db_session):
    run_seed(db_session)
    run_seed(db_session)

    user_count = db_session.scalar(select(func.count()).select_from(User))
    ledger_count = db_session.scalar(select(func.count()).select_from(LedgerEntry))
    market_count = db_session.scalar(select(func.count()).select_from(Market))

    assert user_count == 5
    assert ledger_count == 5
    assert market_count == 4

    balances = db_session.scalars(select(User.balance_cents)).all()
    assert all(b == 100_000 for b in balances)

    markets = db_session.scalars(select(Market)).all()
    assert all(m.yes_reserve == Decimal("5000.000000") for m in markets)
    assert all(m.no_reserve == Decimal("5000.000000") for m in markets)
    assert all(m.status == "open" for m in markets)

    daniil_login = client.post(
        "/api/v1/auth/login",
        json={"email": "daniil@pulsemarket.dev", "password": "UserPass123!"},
    )
    assert daniil_login.status_code == 200
    assert daniil_login.json()["user"]["username"] == "daniil"

    admin_login = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@pulsemarket.dev", "password": "AdminPass123!"},
    )
    assert admin_login.status_code == 200
    assert admin_login.json()["user"]["role"] == "admin"


def test_market_status_update_invalidates_redis_cache(client, db_session, redis_service):
    _, admin_headers = create_user_with_token(
        db_session, "cache_admin@example.com", "cache_admin", role="admin"
    )
    future_dt = (utc_now() + timedelta(days=5)).isoformat()
    created = client.post(
        "/api/v1/markets",
        headers=admin_headers,
        json={
            "title": "Cache invalidation market test",
            "category": "tech",
            "closes_at": future_dt,
            "status": "open",
        },
    )
    assert created.status_code == 201
    market_id = created.json()["id"]

    odds_miss = client.get(f"/api/v1/markets/{market_id}/odds")
    assert odds_miss.status_code == 200
    assert odds_miss.json()["cache_status"] == "miss"

    odds_hit = client.get(f"/api/v1/markets/{market_id}/odds")
    assert odds_hit.status_code == 200
    assert odds_hit.json()["cache_status"] == "hit"

    updated = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=admin_headers,
        json={"status": "closed", "expected_version": 1},
    )
    assert updated.status_code == 200
    assert redis_service.get_json(f"market:odds:{market_id}") is None

    odds_after = client.get(f"/api/v1/markets/{market_id}/odds")
    assert odds_after.status_code == 200
    assert odds_after.json()["cache_status"] == "miss"


def test_cannot_cancel_market_with_active_positions(client, db_session):
    _, trader_headers = create_user_with_token(
        db_session, "active_trader@example.com", "active_trader", balance_cents=50_000
    )
    _, admin_headers = create_user_with_token(
        db_session, "cancel_admin@example.com", "cancel_admin", role="admin"
    )
    future_dt = (utc_now() + timedelta(days=5)).isoformat()
    created = client.post(
        "/api/v1/markets",
        headers=admin_headers,
        json={
            "title": "Cancel guard market test",
            "category": "tech",
            "closes_at": future_dt,
            "status": "open",
        },
    )
    assert created.status_code == 201
    market_id = created.json()["id"]

    trade = client.post(
        f"/api/v1/markets/{market_id}/trades",
        headers={**trader_headers, "Idempotency-Key": "cancel-guard-buy-1"},
        json={"side": "BUY", "outcome": "YES", "amount_cents": 5_000},
    )
    assert trade.status_code == 201

    cancel_resp = client.patch(
        f"/api/v1/markets/{market_id}/status",
        headers=admin_headers,
        json={"status": "cancelled", "expected_version": 1},
    )
    assert cancel_resp.status_code == 409
    assert "VOID" in cancel_resp.json()["detail"]

    market_state = client.get(f"/api/v1/markets/{market_id}")
    assert market_state.status_code == 200
    assert market_state.json()["status"] == "open"
    assert market_state.json()["version"] == 1

    void_resp = client.post(
        f"/api/v1/admin/markets/{market_id}/resolve",
        headers={**admin_headers, "Idempotency-Key": "cancel-guard-void-1"},
        json={"outcome": "VOID"},
    )
    assert void_resp.status_code == 200
    assert void_resp.json()["resolution_outcome"] == "VOID"
    assert void_resp.json()["enqueued_jobs"] == 1


def test_create_market_optional_idempotency_key(client, db_session):
    _, headers = create_user_with_token(
        db_session, "idem_creator@example.com", "idem_creator"
    )
    future_dt = (utc_now() + timedelta(days=5)).isoformat()
    payload = {
        "title": "Idempotent market creation test",
        "category": "crypto",
        "closes_at": future_dt,
        "initial_liquidity": "1000",
        "status": "open",
    }

    first = client.post(
        "/api/v1/markets",
        headers={**headers, "Idempotency-Key": "mkt-create-1"},
        json=payload,
    )
    assert first.status_code == 201

    replay = client.post(
        "/api/v1/markets",
        headers={**headers, "Idempotency-Key": "mkt-create-1"},
        json=payload,
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == first.json()["id"]

    mismatch = client.post(
        "/api/v1/markets",
        headers={**headers, "Idempotency-Key": "mkt-create-1"},
        json={**payload, "title": "Different market title"},
    )
    assert mismatch.status_code == 409

    no_key = client.post(
        "/api/v1/markets",
        headers=headers,
        json={**payload, "title": "Market without idempotency key"},
    )
    assert no_key.status_code == 201
    assert db_session.scalar(select(func.count()).select_from(Market)) == 2
