import signal

from app.core.config import get_settings
from app.worker import run_worker


def test_run_worker_processes_loop_and_stops_on_signal(monkeypatch):
    settings = get_settings()
    handlers = {}
    calls = []
    sleep_intervals = []
    fake_db = object()
    fake_redis = object()

    class DummySessionContext:
        def __enter__(self):
            return fake_db

        def __exit__(self, exc_type, exc, tb):
            return False

    def fake_signal(sig, handler):
        handlers[sig] = handler

    def fake_batch(db, redis_svc, worker_id, lease_seconds):
        calls.append((db, redis_svc, worker_id, lease_seconds))
        if len(calls) == 1:
            raise RuntimeError("boom")
        return 0

    def fake_sleep(seconds):
        sleep_intervals.append(seconds)
        if len(sleep_intervals) >= 2:
            handlers[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr("app.worker.signal.signal", fake_signal)
    monkeypatch.setattr("app.worker.SessionLocal", lambda: DummySessionContext())
    monkeypatch.setattr("app.worker.get_redis_service", lambda: fake_redis)
    monkeypatch.setattr("app.worker.process_settlement_batch", fake_batch)
    monkeypatch.setattr("app.worker.time.sleep", fake_sleep)

    run_worker()

    assert signal.SIGINT in handlers
    assert signal.SIGTERM in handlers
    assert calls == [
        (fake_db, fake_redis, settings.WORKER_ID, settings.WORKER_LEASE_SECONDS),
        (fake_db, fake_redis, settings.WORKER_ID, settings.WORKER_LEASE_SECONDS),
    ]
    assert sleep_intervals == [settings.WORKER_POLL_INTERVAL, settings.WORKER_POLL_INTERVAL]
