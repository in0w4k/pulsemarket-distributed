import time

from fastapi import Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.metrics import metrics
from app.core.redis_client import RedisService, get_redis_service
from app.modules.auth.router import router as auth_router
from app.modules.markets.router import router as markets_router
from app.modules.realtime.router import router as realtime_router
from app.modules.settlement.router import router as settlement_router
from app.modules.wallet.router import router as wallet_router
from app.modules.trading.router import router as trading_router


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="PulseMarket API", version="1.0.0")

    @app.middleware("http")
    async def add_instance_header(request: Request, call_next):
        start = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            elapsed = time.perf_counter() - start
            metrics.inc("pulsemarket_http_requests_total")
            metrics.observe_latency(elapsed)
        response.headers["X-Instance-Id"] = settings.INSTANCE_ID
        return response

    @app.get("/health")
    def health(
        db: Session = Depends(get_db),
        redis_service: RedisService = Depends(get_redis_service),
    ):
        db.execute(text("SELECT 1"))
        redis_ok = redis_service.ping()
        return {
            "status": "ok",
            "instance_id": settings.INSTANCE_ID,
            "database": "connected",
            "redis": "connected" if redis_ok else "degraded",
        }

    @app.get("/metrics", response_class=PlainTextResponse)
    def get_metrics():
        return PlainTextResponse(
            content=metrics.render_prometheus(settings.INSTANCE_ID),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    app.include_router(auth_router)
    app.include_router(markets_router)
    app.include_router(realtime_router)
    app.include_router(settlement_router)
    app.include_router(wallet_router)
    app.include_router(trading_router)

    return app


app = create_app()