import logging
import signal
import time

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.redis_client import get_redis_service
from app.modules.settlement.service import process_settlement_batch

logger = logging.getLogger(__name__)


def run_worker() -> None:
    settings = get_settings()
    redis_svc = get_redis_service()
    running = True

    def stop_handler(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)

    logger.info("Settlement worker '%s' started", settings.WORKER_ID)

    while running:
        processed = 0
        try:
            with SessionLocal() as db:
                processed = process_settlement_batch(
                    db=db,
                    redis_svc=redis_svc,
                    worker_id=settings.WORKER_ID,
                    lease_seconds=settings.WORKER_LEASE_SECONDS,
                )
        except Exception:
            logger.exception("Settlement worker '%s' batch error", settings.WORKER_ID)

        if processed == 0 and running:
            time.sleep(settings.WORKER_POLL_INTERVAL)

    logger.info("Settlement worker '%s' stopped", settings.WORKER_ID)


if __name__ == "__main__":
    run_worker()
