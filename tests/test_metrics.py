import threading

from app.core.metrics import MetricsRegistry


def test_metrics_counters_latency_and_prometheus_format():
    registry = MetricsRegistry()
    registry.inc("pulsemarket_http_requests_total")
    registry.inc("pulsemarket_http_requests_total")
    registry.inc("pulsemarket_trades_total")
    registry.inc("pulsemarket_settlement_jobs_completed_total", amount=3)
    registry.observe_latency(0.125)
    registry.observe_latency(0.375)

    output = registry.render_prometheus("api-1")
    assert "# TYPE pulsemarket_http_requests_total counter" in output
    assert 'pulsemarket_http_requests_total{instance_id="api-1"} 2' in output
    assert 'pulsemarket_trades_total{instance_id="api-1"} 1' in output
    assert 'pulsemarket_settlement_jobs_completed_total{instance_id="api-1"} 3' in output
    assert "# TYPE pulsemarket_http_request_duration_seconds summary" in output
    assert (
        'pulsemarket_http_request_duration_seconds_sum{instance_id="api-1"} 0.500000'
        in output
    )
    assert (
        'pulsemarket_http_request_duration_seconds_count{instance_id="api-1"} 2'
        in output
    )


def test_metrics_thread_safety():
    registry = MetricsRegistry()

    def worker() -> None:
        for _ in range(500):
            registry.inc("pulsemarket_http_requests_total")
            registry.inc("pulsemarket_trades_total")
            registry.observe_latency(0.01)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    output = registry.render_prometheus("api-2")
    assert 'pulsemarket_http_requests_total{instance_id="api-2"} 5000' in output
    assert 'pulsemarket_trades_total{instance_id="api-2"} 5000' in output
    assert (
        'pulsemarket_http_request_duration_seconds_sum{instance_id="api-2"} 50.000000'
        in output
    )
    assert (
        'pulsemarket_http_request_duration_seconds_count{instance_id="api-2"} 5000'
        in output
    )
