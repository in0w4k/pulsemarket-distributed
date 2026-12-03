from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.redis_client import RedisService, get_redis_service


class _BrokenRedisClient:
    def ping(self):
        raise RedisConnectionError("Redis unavailable")


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] == "connected"
    assert body["redis"] == "connected"
    assert "X-Instance-Id" in resp.headers


def test_health_redis_degraded(test_env, client):
    app, _ = test_env
    degraded_service = RedisService(client=_BrokenRedisClient())
    app.dependency_overrides[get_redis_service] = lambda: degraded_service

    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] == "connected"
    assert body["redis"] == "degraded"
    assert "X-Instance-Id" in resp.headers


def test_metrics_endpoint(client):
    health_resp = client.get("/health")
    assert health_resp.status_code == 200

    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert metrics_resp.headers["content-type"].startswith("text/plain")
    assert "X-Instance-Id" in metrics_resp.headers

    text = metrics_resp.text
    assert 'pulsemarket_http_requests_total{instance_id="api-1"} 1' in text
    assert 'pulsemarket_trades_total{instance_id="api-1"} 0' in text
    assert 'pulsemarket_settlement_jobs_completed_total{instance_id="api-1"} 0' in text
    assert 'pulsemarket_http_request_duration_seconds_sum{instance_id="api-1"}' in text
    assert 'pulsemarket_http_request_duration_seconds_count{instance_id="api-1"} 1' in text

    second_metrics_resp = client.get("/metrics")
    assert second_metrics_resp.status_code == 200
    assert (
        'pulsemarket_http_requests_total{instance_id="api-1"} 2'
        in second_metrics_resp.text
    )
