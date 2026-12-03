import threading

COUNTER_HELP: dict[str, str] = {
    "pulsemarket_http_requests_total": "Total number of HTTP requests handled.",
    "pulsemarket_trades_total": "Total number of trades executed.",
    "pulsemarket_settlement_jobs_completed_total": "Total number of settlement jobs completed.",
}


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class MetricsRegistry:
    """Thread-safe in-memory Prometheus metrics collector."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, int] = {name: 0 for name in COUNTER_HELP}
        self._latency_sum: float = 0.0
        self._latency_count: int = 0

    def inc(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._counters[name] = self._counters.get(name, 0) + amount

    def observe_latency(self, seconds: float) -> None:
        duration = max(0.0, float(seconds))
        with self._lock:
            self._latency_sum += duration
            self._latency_count += 1

    def reset(self) -> None:
        with self._lock:
            self._counters = {name: 0 for name in COUNTER_HELP}
            self._latency_sum = 0.0
            self._latency_count = 0

    def render_prometheus(self, instance_id: str) -> str:
        label = _escape_label(instance_id)
        with self._lock:
            counters_snapshot = dict(self._counters)
            latency_sum = self._latency_sum
            latency_count = self._latency_count

        lines: list[str] = []
        for name, value in counters_snapshot.items():
            help_text = COUNTER_HELP.get(name, f"Counter for {name}.")
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} counter")
            lines.append(f'{name}{{instance_id="{label}"}} {value}')

        lines.append(
            "# HELP pulsemarket_http_request_duration_seconds HTTP request latency in seconds."
        )
        lines.append("# TYPE pulsemarket_http_request_duration_seconds summary")
        lines.append(
            f'pulsemarket_http_request_duration_seconds_sum{{instance_id="{label}"}} {latency_sum:.6f}'
        )
        lines.append(
            f'pulsemarket_http_request_duration_seconds_count{{instance_id="{label}"}} {latency_count}'
        )
        return "\n".join(lines) + "\n"


metrics = MetricsRegistry()
