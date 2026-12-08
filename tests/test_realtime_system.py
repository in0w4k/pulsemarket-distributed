from datetime import timedelta
from decimal import Decimal
import json
import threading
import time

from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.database import utc_now
from app.core.models import Market, Trade
from app.core.redis_client import RedisService, get_redis_service
from tests.conftest import create_user_with_token


class _BrokenRedisClient:
    def ping(self):
        raise RedisConnectionError("Redis unavailable")

    def get(self, key: str):
        raise RedisConnectionError("Redis unavailable")

    def setex(self, key: str, ttl_seconds: int | float, value: str):
        raise RedisConnectionError("Redis unavailable")

    def zrevrange(self, key: str, start: int, end: int, withscores: bool = False):
        raise RedisConnectionError("Redis unavailable")

    def zadd(self, key: str, mapping: dict):
        raise RedisConnectionError("Redis unavailable")


def _create_market(
    db_session,
    creator_id: str,
    title: str = "Will BTC reach 150k?",
    yes_reserve: Decimal = Decimal("5000.000000"),
    no_reserve: Decimal = Decimal("5000.000000"),
) -> Market:
    market = Market(
        creator_id=creator_id,
        title=title,
        description="Test market",
        category="crypto",
        status="open",
        yes_reserve=yes_reserve,
        no_reserve=no_reserve,
        k_invariant=(yes_reserve * no_reserve).quantize(Decimal("0.000001")),
        fee_bps=100,
        version=1,
        closes_at=utc_now() + timedelta(days=7),
    )
    db_session.add(market)
    db_session.commit()
    db_session.refresh(market)
    return market


def test_market_odds_miss_hit_fallback_and_404(test_env, client, db_session):
    app, _ = test_env
    user, _ = create_user_with_token(
        db_session, "odds@example.com", "odds_user", balance_cents=50_000
    )
    market = _create_market(
        db_session,
        user.id,
        yes_reserve=Decimal("3000.000000"),
        no_reserve=Decimal("7000.000000"),
    )

    missing = client.get("/api/v1/markets/non-existent-market/odds")
    assert missing.status_code == 404

    first = client.get(f"/api/v1/markets/{market.id}/odds")
    assert first.status_code == 200
    first_data = first.json()
    assert first_data["market_id"] == market.id
    assert first_data["cache_status"] == "miss"
    assert first_data["instance_id"] == "api-1"
    assert Decimal(first_data["yes_probability"]) == Decimal("0.700000")
    assert Decimal(first_data["no_probability"]) == Decimal("0.300000")
    assert Decimal(first_data["yes_reserve"]) == Decimal("3000.000000")
    assert Decimal(first_data["no_reserve"]) == Decimal("7000.000000")

    second = client.get(f"/api/v1/markets/{market.id}/odds")
    assert second.status_code == 200
    second_data = second.json()
    assert second_data["cache_status"] == "hit"
    assert Decimal(second_data["yes_probability"]) == Decimal("0.700000")

    broken_service = RedisService(client=_BrokenRedisClient())
    app.dependency_overrides[get_redis_service] = lambda: broken_service

    fallback = client.get(f"/api/v1/markets/{market.id}/odds")
    assert fallback.status_code == 200
    fallback_data = fallback.json()
    assert fallback_data["cache_status"] == "fallback"
    assert Decimal(fallback_data["yes_probability"]) == Decimal("0.700000")

    missing_fallback = client.get("/api/v1/markets/non-existent-market/odds")
    assert missing_fallback.status_code == 404


def test_market_history_initial_point_trades_and_404(client, db_session):
    user, _ = create_user_with_token(
        db_session, "hist@example.com", "hist_user", balance_cents=50_000
    )
    market = _create_market(db_session, user.id)

    t1 = Trade(
        market_id=market.id,
        user_id=user.id,
        side="BUY",
        outcome="YES",
        amount_cents=1000,
        fee_cents=10,
        shares_delta=Decimal("10.000000"),
        price_before_yes=Decimal("0.500000"),
        price_after_yes=Decimal("0.540000"),
        created_at=market.created_at + timedelta(seconds=10),
    )
    t2 = Trade(
        market_id=market.id,
        user_id=user.id,
        side="SELL",
        outcome="YES",
        amount_cents=500,
        fee_cents=5,
        shares_delta=Decimal("5.000000"),
        price_before_yes=Decimal("0.540000"),
        price_after_yes=Decimal("0.515000"),
        created_at=market.created_at + timedelta(seconds=20),
    )
    db_session.add_all([t2, t1])
    db_session.commit()

    resp = client.get(f"/api/v1/markets/{market.id}/history")
    assert resp.status_code == 200
    body = resp.json()
    assert body["market_id"] == market.id
    items = body["items"]
    assert len(items) == 3

    assert Decimal(items[0]["yes_probability"]) == Decimal("0.500000")
    assert items[0]["side"] is None
    assert items[0]["amount_cents"] is None

    assert Decimal(items[1]["yes_probability"]) == Decimal("0.540000")
    assert items[1]["side"] == "BUY"
    assert items[1]["amount_cents"] == 1000

    assert Decimal(items[2]["yes_probability"]) == Decimal("0.515000")
    assert items[2]["side"] == "SELL"
    assert items[2]["amount_cents"] == 500

    missing = client.get("/api/v1/markets/non-existent-market/history")
    assert missing.status_code == 404


def test_leaderboard_hydration_zset_and_validation(client, db_session):
    create_user_with_token(db_session, "u1@example.com", "alice", balance_cents=10_000)
    create_user_with_token(db_session, "u2@example.com", "bob", balance_cents=50_000)
    create_user_with_token(db_session, "u3@example.com", "carol", balance_cents=30_000)

    first = client.get("/api/v1/leaderboard", params={"limit": 2})
    assert first.status_code == 200
    first_data = first.json()
    assert first_data["source"] == "postgres_hydrated"
    assert first_data["items"] == [
        {
            "rank": 1,
            "user_id": first_data["items"][0]["user_id"],
            "username": "bob",
            "balance_cents": 50_000,
        },
        {
            "rank": 2,
            "user_id": first_data["items"][1]["user_id"],
            "username": "carol",
            "balance_cents": 30_000,
        },
    ]

    second = client.get("/api/v1/leaderboard", params={"limit": 3})
    assert second.status_code == 200
    second_data = second.json()
    assert second_data["source"] == "redis_zset"
    assert [item["username"] for item in second_data["items"]] == [
        "bob",
        "carol",
        "alice",
    ]
    assert [item["rank"] for item in second_data["items"]] == [1, 2, 3]

    assert client.get("/api/v1/leaderboard", params={"limit": 0}).status_code == 422
    assert client.get("/api/v1/leaderboard", params={"limit": 51}).status_code == 422


def test_leaderboard_hydrates_all_users_even_after_partial_zset_update(
    client, db_session, redis_service
):
    u1, _ = create_user_with_token(
        db_session, "partial1@example.com", "alice_p", balance_cents=15_000
    )
    create_user_with_token(
        db_session, "partial2@example.com", "bob_p", balance_cents=45_000
    )
    create_user_with_token(
        db_session, "partial3@example.com", "carol_p", balance_cents=30_000
    )

    redis_service.update_leaderboard(u1.id, u1.username, u1.balance_cents)

    first = client.get("/api/v1/leaderboard", params={"limit": 10})
    assert first.status_code == 200
    first_data = first.json()
    assert first_data["source"] == "postgres_hydrated"
    assert [item["username"] for item in first_data["items"]] == [
        "bob_p",
        "carol_p",
        "alice_p",
    ]
    assert [item["balance_cents"] for item in first_data["items"]] == [
        45_000,
        30_000,
        15_000,
    ]
    assert [item["rank"] for item in first_data["items"]] == [1, 2, 3]

    second = client.get("/api/v1/leaderboard", params={"limit": 10})
    assert second.status_code == 200
    second_data = second.json()
    assert second_data["source"] == "redis_zset"
    assert [item["username"] for item in second_data["items"]] == [
        "bob_p",
        "carol_p",
        "alice_p",
    ]
    assert [item["rank"] for item in second_data["items"]] == [1, 2, 3]


def test_sse_stream_max_events_pubsub_and_validation(client, db_session, redis_service):
    user, _ = create_user_with_token(
        db_session, "sse@example.com", "sse_user", balance_cents=25_000
    )
    market = _create_market(db_session, user.id)

    missing = client.get("/api/v1/markets/missing-market/stream", params={"max_events": 1})
    assert missing.status_code == 404

    invalid = client.get(f"/api/v1/markets/{market.id}/stream", params={"max_events": 0})
    assert invalid.status_code == 422

    with client.stream(
        "GET", f"/api/v1/markets/{market.id}/stream", params={"max_events": 1}
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        raw = "".join(resp.iter_text())

    assert "event: odds\n" in raw
    data_line = next(line for line in raw.splitlines() if line.startswith("data: "))
    payload = json.loads(data_line.removeprefix("data: "))
    assert payload["market_id"] == market.id
    assert Decimal(payload["yes_probability"]) == Decimal("0.500000")

    def publish_later() -> None:
        time.sleep(1.1)
        redis_service.publish_market_event(
            market.id,
            {
                "market_id": market.id,
                "yes_probability": "0.610000",
                "no_probability": "0.390000",
            },
        )

    publisher = threading.Thread(target=publish_later)
    publisher.start()
    with client.stream(
        "GET", f"/api/v1/markets/{market.id}/stream", params={"max_events": 2}
    ) as stream_resp:
        assert stream_resp.status_code == 200
        stream_body = "".join(stream_resp.iter_text())
    publisher.join()

    assert ": keepalive\n\n" in stream_body
    assert stream_body.count("event: odds\n") == 2
    assert '"yes_probability": "0.610000"' in stream_body
    assert f"market:{market.id}" not in redis_service.client._subscribers
