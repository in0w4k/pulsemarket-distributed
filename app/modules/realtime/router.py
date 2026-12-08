from collections.abc import AsyncGenerator
from contextlib import contextmanager
from decimal import Decimal, ROUND_DOWN
import json
from typing import Iterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.database import get_db
from app.core.models import Market, Trade, User
from app.core.redis_client import RedisService, get_redis_service
from app.modules.realtime.schemas import (
    LeaderboardItemResponse,
    LeaderboardResponse,
    MarketHistoryPoint,
    MarketHistoryResponse,
    MarketOddsResponse,
)

# Optional dependency on teammate's trading AMM module (app/modules/trading/amm.py).
# Falls back to the standard CPMM probability formula if trading is not merged yet.
try:
    from app.modules.trading.amm import yes_probability as _amm_yes_probability
except ImportError:
    _amm_yes_probability = None

router = APIRouter(prefix="/api/v1", tags=["Realtime"])

DECIMAL_QUANT = Decimal("0.000001")
ODDS_CACHE_TTL_SECONDS = 30
LEADERBOARD_HYDRATED_KEY = "leaderboard:hydrated"
LEADERBOARD_HYDRATION_TTL_SECONDS = 300
_STREAM_END = object()


def _compute_probabilities(
    yes_reserve: Decimal, no_reserve: Decimal
) -> tuple[Decimal, Decimal]:
    if _amm_yes_probability is not None:
        yes_prob = Decimal(_amm_yes_probability(yes_reserve, no_reserve)).quantize(
            DECIMAL_QUANT, rounding=ROUND_DOWN
        )
    else:
        total_reserve = yes_reserve + no_reserve
        yes_prob = (no_reserve / total_reserve).quantize(
            DECIMAL_QUANT, rounding=ROUND_DOWN
        )
    no_prob = Decimal("1.000000") - yes_prob
    return yes_prob, no_prob


def _build_odds_payload(market: Market) -> dict[str, str]:
    yes_prob, no_prob = _compute_probabilities(market.yes_reserve, market.no_reserve)
    return {
        "market_id": market.id,
        "yes_probability": f"{yes_prob:.6f}",
        "no_probability": f"{no_prob:.6f}",
        "yes_reserve": f"{Decimal(market.yes_reserve):.6f}",
        "no_reserve": f"{Decimal(market.no_reserve):.6f}",
    }


@contextmanager
def _short_lived_db_session(request: Request) -> Iterator[Session]:
    """Open a DB session using FastAPI dependency overrides and close it immediately."""
    db_provider = request.app.dependency_overrides.get(get_db, get_db)
    db_gen = db_provider()
    db = next(db_gen)
    try:
        yield db
    finally:
        db_gen.close()


@router.get(
    "/markets/{market_id}/odds",
    status_code=status.HTTP_200_OK,
    response_model=MarketOddsResponse,
)
def get_market_odds(
    market_id: str,
    db: Session = Depends(get_db),
    redis_service: RedisService = Depends(get_redis_service),
):
    settings = get_settings()
    cache_key = f"market:odds:{market_id}"
    redis_available = redis_service.ping()

    if redis_available:
        cached = redis_service.get_json(cache_key)
        if cached is not None:
            return MarketOddsResponse(
                market_id=cached["market_id"],
                yes_probability=Decimal(cached["yes_probability"]),
                no_probability=Decimal(cached["no_probability"]),
                yes_reserve=Decimal(cached["yes_reserve"]),
                no_reserve=Decimal(cached["no_reserve"]),
                cache_status="hit",
                instance_id=settings.INSTANCE_ID,
            )

    market = db.get(Market, market_id)
    if market is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Market not found",
        )

    payload = _build_odds_payload(market)
    if redis_available:
        redis_service.set_json(cache_key, payload, ttl_seconds=ODDS_CACHE_TTL_SECONDS)

    is_degraded = not redis_available or getattr(redis_service, "_degraded", False)
    cache_status = "fallback" if is_degraded else "miss"
    return MarketOddsResponse(
        market_id=payload["market_id"],
        yes_probability=Decimal(payload["yes_probability"]),
        no_probability=Decimal(payload["no_probability"]),
        yes_reserve=Decimal(payload["yes_reserve"]),
        no_reserve=Decimal(payload["no_reserve"]),
        cache_status=cache_status,
        instance_id=settings.INSTANCE_ID,
    )


@router.get(
    "/markets/{market_id}/history",
    status_code=status.HTTP_200_OK,
    response_model=MarketHistoryResponse,
)
def get_market_history(
    market_id: str,
    db: Session = Depends(get_db),
):
    market = db.get(Market, market_id)
    if market is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Market not found",
        )

    trades = db.scalars(
        select(Trade)
        .where(Trade.market_id == market_id)
        .order_by(Trade.created_at.asc(), Trade.id.asc())
    ).all()

    items: list[MarketHistoryPoint] = [
        MarketHistoryPoint(
            timestamp=market.created_at,
            yes_probability=Decimal("0.500000"),
            side=None,
            amount_cents=None,
        )
    ]
    for trade in trades:
        items.append(
            MarketHistoryPoint(
                timestamp=trade.created_at,
                yes_probability=Decimal(trade.price_after_yes).quantize(
                    DECIMAL_QUANT, rounding=ROUND_DOWN
                ),
                side=trade.side,
                amount_cents=trade.amount_cents,
            )
        )

    return MarketHistoryResponse(market_id=market_id, items=items)


@router.get(
    "/leaderboard",
    status_code=status.HTTP_200_OK,
    response_model=LeaderboardResponse,
)
def get_leaderboard(
    limit: int = Query(default=10, ge=1, le=50),
    db: Session = Depends(get_db),
    redis_service: RedisService = Depends(get_redis_service),
):
    redis_available = redis_service.ping()
    if redis_available:
        # Only serve from Redis ZSET once a full DB hydration has populated it.
        hydrated = redis_service.get_json(LEADERBOARD_HYDRATED_KEY)
        if hydrated is not None:
            cached = redis_service.get_leaderboard(limit=limit)
            if cached:
                items = [
                    LeaderboardItemResponse(
                        rank=idx,
                        user_id=entry["user_id"],
                        username=entry["username"],
                        balance_cents=entry["balance_cents"],
                    )
                    for idx, entry in enumerate(cached, start=1)
                ]
                return LeaderboardResponse(items=items, source="redis_zset")

    users = db.scalars(
        select(User).order_by(User.balance_cents.desc(), User.username.asc())
    ).all()
    if redis_available:
        for user in users:
            redis_service.update_leaderboard(user.id, user.username, user.balance_cents)
        redis_service.set_json(
            LEADERBOARD_HYDRATED_KEY,
            {"hydrated": True},
            ttl_seconds=LEADERBOARD_HYDRATION_TTL_SECONDS,
        )

    top_users = users[:limit]
    items = [
        LeaderboardItemResponse(
            rank=idx,
            user_id=user.id,
            username=user.username,
            balance_cents=user.balance_cents,
        )
        for idx, user in enumerate(top_users, start=1)
    ]
    return LeaderboardResponse(items=items, source="postgres_hydrated")


@router.get("/markets/{market_id}/stream")
async def stream_market_odds(
    market_id: str,
    request: Request,
    max_events: int | None = Query(default=None, ge=1),
    redis_service: RedisService = Depends(get_redis_service),
):
    # Fetch initial snapshot and release the DB session before starting the SSE stream.
    with _short_lived_db_session(request) as db:
        market = db.get(Market, market_id)
        if market is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Market not found",
            )
        initial_payload = _build_odds_payload(market)

    async def event_generator() -> AsyncGenerator[str, None]:
        events_sent = 0
        yield f"event: odds\ndata: {json.dumps(initial_payload, default=str)}\n\n"
        events_sent += 1
        if max_events is not None and events_sent >= max_events:
            return

        subscription = redis_service.subscribe_market_events(
            market_id, timeout_seconds=1.0
        )
        try:
            while True:
                if await request.is_disconnected():
                    break
                event = await run_in_threadpool(next, subscription, _STREAM_END)
                if event is _STREAM_END:
                    break
                if event is None:
                    yield ": keepalive\n\n"
                    continue
                yield f"event: odds\ndata: {json.dumps(event, default=str)}\n\n"
                events_sent += 1
                if max_events is not None and events_sent >= max_events:
                    break
        finally:
            subscription.close()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
