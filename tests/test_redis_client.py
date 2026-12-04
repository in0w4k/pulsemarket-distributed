import threading
import time

from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

from app.core.redis_client import (
    InMemoryRedis,
    RedisService,
    get_redis_service,
    set_redis_service,
)


class _FlakyRedisClient:
    def __init__(self) -> None:
        self.fail = True
        self.delegate = InMemoryRedis()
        self.closed_pubsubs = 0

    def ping(self):
        if self.fail:
            raise RedisConnectionError("connection refused")
        return self.delegate.ping()

    def get(self, key: str):
        if self.fail:
            raise RedisTimeoutError("read timed out")
        return self.delegate.get(key)

    def setex(self, key: str, ttl_seconds: int | float, value: str):
        if self.fail:
            raise RedisConnectionError("connection refused")
        return self.delegate.setex(key, ttl_seconds, value)

    def delete(self, *keys: str):
        if self.fail:
            raise RedisConnectionError("connection refused")
        return self.delegate.delete(*keys)

    def zadd(self, key: str, mapping: dict):
        if self.fail:
            raise RedisConnectionError("connection refused")
        return self.delegate.zadd(key, mapping)

    def zrevrange(self, key: str, start: int, end: int, withscores: bool = False):
        if self.fail:
            raise RedisConnectionError("connection refused")
        return self.delegate.zrevrange(key, start, end, withscores=withscores)

    def publish(self, channel: str, message: str):
        if self.fail:
            raise RedisConnectionError("connection refused")
        return self.delegate.publish(channel, message)

    def pubsub(self, ignore_subscribe_messages: bool = True):
        if self.fail:
            raise RedisConnectionError("connection refused")
        inner = self.delegate.pubsub(
            ignore_subscribe_messages=ignore_subscribe_messages
        )
        parent = self

        class _TrackedPubSub:
            def subscribe(self, *channels: str):
                if parent.fail:
                    raise RedisConnectionError("subscribe failed")
                return inner.subscribe(*channels)

            def get_message(self, ignore_subscribe_messages: bool = False, timeout=0.0):
                if parent.fail:
                    raise RedisTimeoutError("pubsub timed out")
                return inner.get_message(
                    ignore_subscribe_messages=ignore_subscribe_messages,
                    timeout=timeout,
                )

            def unsubscribe(self, *channels: str):
                return inner.unsubscribe(*channels)

            def close(self):
                parent.closed_pubsubs += 1
                return inner.close()

        return _TrackedPubSub()


def test_in_memory_redis_ttl_and_delete(monkeypatch):
    now = 100.0
    monkeypatch.setattr("app.core.redis_client.time.monotonic", lambda: now)

    client = InMemoryRedis()
    assert client.ping() is True

    client.setex("key:1", 10, "value-1")
    assert client.get("key:1") == "value-1"

    now = 109.9
    assert client.get("key:1") == "value-1"

    now = 110.0
    assert client.get("key:1") is None

    client.setex("key:2", 30, "value-2")
    assert client.delete("key:2") == 1
    assert client.get("key:2") is None
    assert client.delete("key:missing") == 0


def test_in_memory_redis_zset_and_subscribe():
    client = InMemoryRedis()
    client.zadd("leaderboard:balance", {"u1:alice": 500, "u2:bob": 1200, "u3:carol": 800})
    client.zadd("leaderboard:balance", {"u1:alice": 1500})

    top = client.zrevrange("leaderboard:balance", 0, 1, withscores=True)
    assert top == [("u1:alice", 1500.0), ("u2:bob", 1200.0)]
    assert client.zrevrange("leaderboard:balance", 0, -1) == [
        "u1:alice",
        "u2:bob",
        "u3:carol",
    ]

    sub = client.subscribe("market:m1")
    assert client.publish("market:m1", '{"yes_probability":"0.600000"}') == 1
    msg = sub.get_message(timeout=0.1)
    assert msg is not None
    assert msg["data"] == '{"yes_probability":"0.600000"}'
    sub.close()
    assert client.publish("market:m1", "{}") == 0


def test_redis_service_json_cache_and_leaderboard(monkeypatch):
    now = 50.0
    monkeypatch.setattr("app.core.redis_client.time.monotonic", lambda: now)

    service = RedisService(client=InMemoryRedis())
    assert service.ping() is True
    assert service.get_json("market:odds:m1") is None

    payload = {"market_id": "m1", "yes_probability": "0.550000"}
    service.set_json("market:odds:m1", payload, ttl_seconds=30)
    assert service.get_json("market:odds:m1") == payload

    now = 81.0
    assert service.get_json("market:odds:m1") is None

    service.set_json("market:odds:m2", payload, ttl_seconds=30)
    service.delete("market:odds:m2")
    assert service.get_json("market:odds:m2") is None

    service.update_leaderboard("u1", "alice", 10_000)
    service.update_leaderboard("u2", "bob", 25_000)
    service.update_leaderboard("u3", "carol", 15_000)
    service.update_leaderboard("u1", "alice", 30_000)

    board = service.get_leaderboard(limit=2)
    assert board == [
        {"user_id": "u1", "username": "alice", "balance_cents": 30_000},
        {"user_id": "u2", "username": "bob", "balance_cents": 25_000},
    ]


def test_redis_service_pubsub_timeout_and_resource_cleanup():
    raw = InMemoryRedis()
    service = RedisService(client=raw)

    events = service.subscribe_market_events("m42", timeout_seconds=0.02)
    assert next(events) is None

    service.publish_market_event("m42", {"market_id": "m42", "yes_probability": "0.620000"})
    event = next(events)
    assert event == {"market_id": "m42", "yes_probability": "0.620000"}

    assert "market:m42" in raw._subscribers
    events.close()
    assert "market:m42" not in raw._subscribers


def test_redis_service_fallback_and_recovery():
    flaky = _FlakyRedisClient()
    service = RedisService(client=flaky)

    # Failure does not mask real Redis unavailability in ping(),
    # while cache, leaderboard, and Pub/Sub automatically use InMemoryRedis fallback.
    assert service.ping() is False

    service.set_json("k1", {"source": "fallback"}, ttl_seconds=10)
    assert service.get_json("k1") == {"source": "fallback"}
    service.delete("k1")
    assert service.get_json("k1") is None

    service.set_json("k_stale", {"stale": True}, ttl_seconds=10)
    assert service.get_json("k_stale") == {"stale": True}

    service.update_leaderboard("u1", "alice", 1000)
    service.update_leaderboard("u2", "bob", 2500)
    assert service.get_leaderboard(limit=10) == [
        {"user_id": "u2", "username": "bob", "balance_cents": 2500},
        {"user_id": "u1", "username": "alice", "balance_cents": 1000},
    ]

    events = service.subscribe_market_events("m1", timeout_seconds=0.01)
    assert next(events) is None
    service.publish_market_event("m1", {"source": "fallback"})
    assert next(events) == {"source": "fallback"}

    # Recovery when Redis becomes available again
    flaky.fail = False
    assert service.ping() is True

    # Stale fallback data must NOT be migrated into primary Redis
    assert service.get_json("k_stale") is None
    assert service.get_leaderboard(limit=10) == []

    service.set_json("k1", {"recovered": True}, ttl_seconds=10)
    assert service.get_json("k1") == {"recovered": True}
    service.update_leaderboard("u3", "carol", 5000)
    assert service.get_leaderboard(limit=10) == [
        {"user_id": "u3", "username": "carol", "balance_cents": 5000},
    ]

    # Subscription recovers to primary Redis and receives messages
    assert next(events) is None  # switches to primary, subscribes, and times out
    service.publish_market_event("m1", {"recovered": True})
    assert next(events) == {"recovered": True}

    # Mid-stream failure falls back cleanly to InMemoryRedis Pub/Sub
    flaky.fail = True
    assert next(events) is None
    service.publish_market_event("m1", {"midstream_fallback": True})
    assert next(events) == {"midstream_fallback": True}

    events.close()
    assert flaky.closed_pubsubs == 1


def test_in_memory_redis_thread_safety():
    client = InMemoryRedis()
    service = RedisService(client=client)
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for step in range(50):
                key = f"k:{idx}:{step}"
                service.set_json(key, {"idx": idx, "step": step}, ttl_seconds=5)
                val = service.get_json(key)
                assert val == {"idx": idx, "step": step}
                service.update_leaderboard(f"u{idx}", f"user{idx}", idx * 100 + step)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    board = service.get_leaderboard(limit=8)
    assert len(board) == 8
    assert board[0]["user_id"] == "u7"


def test_get_and_set_redis_service_singleton():
    original = get_redis_service()
    try:
        custom = RedisService(client=InMemoryRedis())
        set_redis_service(custom)
        assert get_redis_service() is custom

        set_redis_service(None)
        recreated = get_redis_service()
        assert recreated is not custom
        assert isinstance(recreated, RedisService)
    finally:
        set_redis_service(original)
