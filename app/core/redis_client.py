from collections.abc import Generator
import json
import logging
import queue
import threading
import time
from typing import Any

import redis
from redis.exceptions import RedisError

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class InMemoryPubSub:
    """Thread-safe in-memory Pub/Sub subscription matching redis-py PubSub API."""

    def __init__(
        self,
        store: "InMemoryRedis",
        ignore_subscribe_messages: bool = True,
    ) -> None:
        self._store = store
        self._ignore_subscribe_messages = ignore_subscribe_messages
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._channels: set[str] = set()
        self._closed = False

    def subscribe(self, *channels: str) -> None:
        if self._closed:
            raise RuntimeError("PubSub connection is closed")
        for channel in channels:
            self._store._add_subscriber(channel, self._queue)
            self._channels.add(channel)
            if not self._ignore_subscribe_messages:
                self._queue.put(
                    {
                        "type": "subscribe",
                        "channel": channel,
                        "data": len(self._channels),
                    }
                )

    def unsubscribe(self, *channels: str) -> None:
        targets = channels if channels else tuple(self._channels)
        for channel in targets:
            self._store._remove_subscriber(channel, self._queue)
            self._channels.discard(channel)

    def get_message(
        self,
        ignore_subscribe_messages: bool = False,
        timeout: float | None = 0.0,
    ) -> dict[str, Any] | None:
        if self._closed:
            return None
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                msg = (
                    self._queue.get(block=True)
                    if remaining is None
                    else self._queue.get(timeout=remaining)
                )
            except queue.Empty:
                return None

            if (ignore_subscribe_messages or self._ignore_subscribe_messages) and msg.get(
                "type"
            ) == "subscribe":
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                continue
            return msg

    def close(self) -> None:
        if self._closed:
            return
        self.unsubscribe()
        self._closed = True


class InMemoryRedis:
    """Thread-safe in-memory Redis stub with TTL, ZSET, and Pub/Sub support for tests."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, tuple[str, float | None]] = {}
        self._zsets: dict[str, dict[str, float]] = {}
        self._subscribers: dict[str, list[queue.Queue[dict[str, Any]]]] = {}

    def ping(self) -> bool:
        return True

    def _purge_if_expired(self, key: str) -> bool:
        entry = self._data.get(key)
        if entry is None:
            return False
        _, expires_at = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            del self._data[key]
            return True
        return False

    def get(self, key: str) -> str | None:
        with self._lock:
            self._purge_if_expired(key)
            entry = self._data.get(key)
            return entry[0] if entry is not None else None

    def setex(self, key: str, ttl_seconds: int | float, value: str) -> bool:
        with self._lock:
            if ttl_seconds <= 0:
                self._data.pop(key, None)
                return True
            expires_at = time.monotonic() + float(ttl_seconds)
            self._data[key] = (value, expires_at)
            return True

    def delete(self, *keys: str) -> int:
        deleted = 0
        with self._lock:
            for key in keys:
                removed = False
                if key in self._data:
                    del self._data[key]
                    removed = True
                if key in self._zsets:
                    del self._zsets[key]
                    removed = True
                if removed:
                    deleted += 1
        return deleted

    def zadd(self, key: str, mapping: dict[str, float | int]) -> int:
        added = 0
        with self._lock:
            zset = self._zsets.setdefault(key, {})
            for member, score in mapping.items():
                if member not in zset:
                    added += 1
                zset[member] = float(score)
        return added

    def zrevrange(
        self,
        key: str,
        start: int,
        end: int,
        withscores: bool = False,
    ) -> list[Any]:
        with self._lock:
            zset = self._zsets.get(key)
            if not zset:
                return []
            ordered = sorted(
                zset.items(),
                key=lambda item: (item[1], item[0]),
                reverse=True,
            )
            length = len(ordered)
            if start < 0:
                start = max(0, length + start)
            if end < 0:
                end = length + end
            if start >= length or end < start:
                return []
            sliced = ordered[start : end + 1]
            if withscores:
                return [(member, score) for member, score in sliced]
            return [member for member, _ in sliced]

    def _add_subscriber(
        self, channel: str, subscriber_queue: queue.Queue[dict[str, Any]]
    ) -> None:
        with self._lock:
            queues = self._subscribers.setdefault(channel, [])
            if subscriber_queue not in queues:
                queues.append(subscriber_queue)

    def _remove_subscriber(
        self, channel: str, subscriber_queue: queue.Queue[dict[str, Any]]
    ) -> None:
        with self._lock:
            queues = self._subscribers.get(channel)
            if not queues:
                return
            if subscriber_queue in queues:
                queues.remove(subscriber_queue)
            if not queues:
                del self._subscribers[channel]

    def publish(self, channel: str, message: str) -> int:
        with self._lock:
            queues = list(self._subscribers.get(channel, []))
        payload = {"type": "message", "channel": channel, "data": message}
        for subscriber_queue in queues:
            subscriber_queue.put(payload)
        return len(queues)

    def pubsub(self, ignore_subscribe_messages: bool = True) -> InMemoryPubSub:
        return InMemoryPubSub(self, ignore_subscribe_messages=ignore_subscribe_messages)

    def subscribe(self, *channels: str) -> InMemoryPubSub:
        pubsub = self.pubsub(ignore_subscribe_messages=True)
        pubsub.subscribe(*channels)
        return pubsub

    def clear_cache_and_leaderboards(self) -> None:
        with self._lock:
            self._data.clear()
            self._zsets.clear()


class RedisService:
    """High-level Redis wrapper with automatic thread-safe InMemoryRedis fallback."""

    LEADERBOARD_KEY = "leaderboard:balance"

    def __init__(
        self,
        redis_url: str | None = None,
        client: Any | None = None,
        socket_timeout: float = 2.0,
        socket_connect_timeout: float = 2.0,
    ) -> None:
        if client is not None:
            self._client = client
        else:
            url = redis_url or get_settings().REDIS_URL
            self._client = redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_timeout=socket_timeout,
                socket_connect_timeout=socket_connect_timeout,
            )
        self._fallback = InMemoryRedis()
        self._state_lock = threading.Lock()
        self._degraded = False

    @property
    def client(self) -> Any:
        return self._client

    def _mark_degraded(self) -> None:
        with self._state_lock:
            self._degraded = True

    def _mark_recovered(self) -> None:
        with self._state_lock:
            was_degraded = self._degraded
            self._degraded = False
        if was_degraded:
            # Never migrate stale fallback state back into primary Redis.
            self._fallback.clear_cache_and_leaderboards()

    def ping(self) -> bool:
        try:
            ok = bool(self._client.ping())
            if ok:
                self._mark_recovered()
            return ok
        except (RedisError, OSError) as exc:
            self._mark_degraded()
            logger.warning("Redis ping failed: %s", exc)
            return False

    @staticmethod
    def _decode_json_dict(raw: Any, key: str) -> dict | None:
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("Invalid JSON stored in Redis for key '%s'", key)
            return None
        return data if isinstance(data, dict) else None

    def get_json(self, key: str) -> dict | None:
        try:
            raw = self._client.get(key)
            self._mark_recovered()
            return self._decode_json_dict(raw, key)
        except (RedisError, OSError) as exc:
            self._mark_degraded()
            logger.warning(
                "Redis get_json failed for key '%s', using in-memory fallback: %s",
                key,
                exc,
            )
            return self._decode_json_dict(self._fallback.get(key), key)

    def set_json(self, key: str, value: dict, ttl_seconds: int = 30) -> None:
        if ttl_seconds <= 0:
            self.delete(key)
            return
        payload = json.dumps(value, default=str)
        try:
            self._client.setex(key, ttl_seconds, payload)
            self._mark_recovered()
        except (RedisError, OSError) as exc:
            self._mark_degraded()
            logger.warning(
                "Redis set_json failed for key '%s', using in-memory fallback: %s",
                key,
                exc,
            )
            self._fallback.setex(key, ttl_seconds, payload)

    def delete(self, key: str) -> None:
        try:
            self._client.delete(key)
            self._mark_recovered()
            self._fallback.delete(key)
        except (RedisError, OSError) as exc:
            self._mark_degraded()
            logger.warning(
                "Redis delete failed for key '%s', using in-memory fallback: %s",
                key,
                exc,
            )
            self._fallback.delete(key)

    def update_leaderboard(
        self, user_id: str, username: str, balance_cents: int
    ) -> None:
        member = f"{user_id}:{username}"
        score = int(balance_cents)
        try:
            self._client.zadd(self.LEADERBOARD_KEY, {member: score})
            self._mark_recovered()
        except (RedisError, OSError) as exc:
            self._mark_degraded()
            logger.warning(
                "Redis update_leaderboard failed, using in-memory fallback: %s", exc
            )
            self._fallback.zadd(self.LEADERBOARD_KEY, {member: score})

    @staticmethod
    def _format_leaderboard(rows: list[Any]) -> list[dict]:
        items: list[dict] = []
        for member, score in rows:
            if isinstance(member, bytes):
                member = member.decode("utf-8")
            user_id, _, username = member.partition(":")
            items.append(
                {
                    "user_id": user_id,
                    "username": username,
                    "balance_cents": int(score),
                }
            )
        return items

    def get_leaderboard(self, limit: int = 10) -> list[dict]:
        if limit <= 0:
            return []
        try:
            rows = self._client.zrevrange(
                self.LEADERBOARD_KEY, 0, limit - 1, withscores=True
            )
            self._mark_recovered()
        except (RedisError, OSError) as exc:
            self._mark_degraded()
            logger.warning(
                "Redis get_leaderboard failed, using in-memory fallback: %s", exc
            )
            rows = self._fallback.zrevrange(
                self.LEADERBOARD_KEY, 0, limit - 1, withscores=True
            )
        return self._format_leaderboard(rows)

    def publish_market_event(self, market_id: str, payload: dict) -> None:
        channel = f"market:{market_id}"
        serialized = json.dumps(payload, default=str)
        try:
            self._client.publish(channel, serialized)
            self._mark_recovered()
        except (RedisError, OSError) as exc:
            self._mark_degraded()
            logger.warning(
                "Redis publish_market_event failed for '%s', using in-memory fallback: %s",
                channel,
                exc,
            )
            self._fallback.publish(channel, serialized)

    @staticmethod
    def _close_pubsub(pubsub: Any | None, channel: str) -> None:
        if pubsub is None:
            return
        try:
            pubsub.unsubscribe(channel)
        except (RedisError, OSError):
            pass
        try:
            pubsub.close()
        except (RedisError, OSError):
            pass

    @staticmethod
    def _extract_event(message: dict[str, Any]) -> dict | None:
        if message.get("type") != "message":
            return None
        raw_data = message.get("data")
        if isinstance(raw_data, dict):
            return raw_data
        if isinstance(raw_data, bytes):
            raw_data = raw_data.decode("utf-8")
        try:
            parsed = json.loads(raw_data)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def subscribe_market_events(
        self, market_id: str, timeout_seconds: float = 1.0
    ) -> Generator[dict | None, None, None]:
        channel = f"market:{market_id}"
        primary_pubsub = None
        fallback_pubsub = None
        try:
            while True:
                if primary_pubsub is None:
                    if fallback_pubsub is not None:
                        buffered = fallback_pubsub.get_message(
                            ignore_subscribe_messages=True, timeout=0.0
                        )
                        if buffered is not None:
                            parsed = self._extract_event(buffered)
                            if parsed is not None:
                                yield parsed
                            continue
                        if self.ping():
                            self._close_pubsub(fallback_pubsub, channel)
                            fallback_pubsub = None

                    if fallback_pubsub is None:
                        try:
                            primary_pubsub = self._client.pubsub(
                                ignore_subscribe_messages=True
                            )
                            primary_pubsub.subscribe(channel)
                            self._mark_recovered()
                        except (RedisError, OSError) as exc:
                            self._mark_degraded()
                            logger.warning(
                                "Redis subscribe failed for '%s', using in-memory fallback: %s",
                                channel,
                                exc,
                            )
                            self._close_pubsub(primary_pubsub, channel)
                            primary_pubsub = None
                            fallback_pubsub = self._fallback.pubsub(
                                ignore_subscribe_messages=True
                            )
                            fallback_pubsub.subscribe(channel)

                if primary_pubsub is not None:
                    try:
                        message = primary_pubsub.get_message(
                            ignore_subscribe_messages=True,
                            timeout=timeout_seconds,
                        )
                    except (RedisError, OSError) as exc:
                        self._mark_degraded()
                        logger.warning(
                            "Redis get_message failed for '%s', switching to in-memory fallback: %s",
                            channel,
                            exc,
                        )
                        self._close_pubsub(primary_pubsub, channel)
                        primary_pubsub = None
                        fallback_pubsub = self._fallback.pubsub(
                            ignore_subscribe_messages=True
                        )
                        fallback_pubsub.subscribe(channel)
                        message = fallback_pubsub.get_message(
                            ignore_subscribe_messages=True,
                            timeout=timeout_seconds,
                        )
                else:
                    message = fallback_pubsub.get_message(
                        ignore_subscribe_messages=True,
                        timeout=timeout_seconds,
                    )

                if message is None:
                    yield None
                    continue

                if message.get("type") != "message":
                    continue

                parsed = self._extract_event(message)
                if parsed is not None:
                    yield parsed
        finally:
            self._close_pubsub(primary_pubsub, channel)
            self._close_pubsub(fallback_pubsub, channel)


_service_lock = threading.Lock()
_redis_service: RedisService | None = None


def get_redis_service() -> RedisService:
    global _redis_service
    with _service_lock:
        if _redis_service is None:
            _redis_service = RedisService()
        return _redis_service


def set_redis_service(service: RedisService | None) -> None:
    global _redis_service
    with _service_lock:
        _redis_service = service
