from decimal import Decimal, ROUND_DOWN

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import ensure_utc, get_db, utc_now
from app.core.idempotency import (
    hash_payload,
    lookup_idempotency_record,
    require_idempotency_key,
    save_idempotency_record,
)
from app.core.models import Market, Position, User
from app.core.redis_client import RedisService, get_redis_service
from app.core.security import get_current_user, require_moderator_or_admin
from app.modules.markets.schemas import (
    MarketCreateRequest,
    MarketListResponse,
    MarketResponse,
    MarketStatusUpdateRequest,
)
from app.modules.trading.amm import yes_probability as calc_yes_probability

router = APIRouter(prefix="/api/v1/markets", tags=["Markets"])

DECIMAL_QUANT = Decimal("0.000001")

ALLOWED_STATUS_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"open", "cancelled"},
    "open": {"closed", "cancelled"},
    "closed": {"cancelled"},
    "resolved": set(),
    "cancelled": set(),
}


def to_market_response(market: Market) -> MarketResponse:
    yes_probability = calc_yes_probability(market.yes_reserve, market.no_reserve)
    no_probability = Decimal("1.000000") - yes_probability
    return MarketResponse(
        id=market.id,
        creator_id=market.creator_id,
        title=market.title,
        description=market.description,
        category=market.category,
        status=market.status,
        resolution_outcome=market.resolution_outcome,
        yes_reserve=market.yes_reserve,
        no_reserve=market.no_reserve,
        k_invariant=market.k_invariant,
        fee_bps=market.fee_bps,
        version=market.version,
        yes_probability=yes_probability,
        no_probability=no_probability,
        closes_at=market.closes_at,
        resolved_at=market.resolved_at,
        created_at=market.created_at,
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=MarketResponse)
def create_market(
    payload: MarketCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    key: str | None = None
    endpoint = "POST:/api/v1/markets"
    req_hash = ""
    if idempotency_key is not None:
        key = require_idempotency_key(idempotency_key)
        req_hash = hash_payload(payload.model_dump(mode="json"))
        cached = lookup_idempotency_record(db, current_user.id, endpoint, key, req_hash)
        if cached is not None:
            return MarketResponse.model_validate(cached[1])

    closes_at_utc = ensure_utc(payload.closes_at)
    if closes_at_utc <= utc_now():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="closes_at must be in the future",
        )

    liq = payload.initial_liquidity.quantize(DECIMAL_QUANT, rounding=ROUND_DOWN)
    k_invariant = (liq * liq).quantize(DECIMAL_QUANT, rounding=ROUND_DOWN)

    market = Market(
        creator_id=current_user.id,
        title=payload.title,
        description=payload.description,
        category=payload.category.strip().lower(),
        status=payload.status,
        yes_reserve=liq,
        no_reserve=liq,
        k_invariant=k_invariant,
        fee_bps=payload.fee_bps,
        version=1,
        closes_at=closes_at_utc,
    )
    db.add(market)
    db.flush()
    resp = to_market_response(market)

    if key is not None:
        save_idempotency_record(
            db=db,
            user_id=current_user.id,
            endpoint=endpoint,
            idempotency_key=key,
            request_hash=req_hash,
            status_code=status.HTTP_201_CREATED,
            response_payload=resp.model_dump(mode="json"),
        )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if key is not None:
            cached = lookup_idempotency_record(db, current_user.id, endpoint, key, req_hash)
            if cached is not None:
                return MarketResponse.model_validate(cached[1])
        raise
    db.refresh(market)
    return to_market_response(market)


@router.get("", status_code=status.HTTP_200_OK, response_model=MarketListResponse)
def list_markets(
    status_filter: str | None = Query(default=None, alias="status"),
    category: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = select(Market)
    if status_filter:
        stmt = stmt.where(Market.status == status_filter.strip().lower())
    if category:
        stmt = stmt.where(Market.category == category.strip().lower())
    if q:
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(Market.title.ilike(pattern), Market.description.ilike(pattern))
        )

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    markets = db.scalars(
        stmt.order_by(Market.created_at.desc()).offset(offset).limit(limit)
    ).all()
    return MarketListResponse(
        items=[to_market_response(m) for m in markets],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{market_id}", status_code=status.HTTP_200_OK, response_model=MarketResponse)
def get_market(market_id: str, db: Session = Depends(get_db)):
    market = db.get(Market, market_id)
    if market is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Market not found",
        )
    return to_market_response(market)


@router.patch(
    "/{market_id}/status",
    status_code=status.HTTP_200_OK,
    response_model=MarketResponse,
)
def update_market_status(
    market_id: str,
    payload: MarketStatusUpdateRequest,
    _: User = Depends(require_moderator_or_admin),
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis_service),
):
    market = db.scalar(
        select(Market).where(Market.id == market_id).with_for_update()
    )
    if market is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Market not found",
        )

    if market.version != payload.expected_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Market version conflict",
        )

    allowed = ALLOWED_STATUS_TRANSITIONS.get(market.status, set())
    if payload.status not in allowed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot transition market from '{market.status}' to '{payload.status}'",
        )

    if payload.status == "cancelled":
        active_positions = (
            db.scalar(
                select(func.count())
                .select_from(Position)
                .where(Position.market_id == market_id, Position.shares > Decimal("0"))
            )
            or 0
        )
        if active_positions > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot cancel market with active positions; resolve with VOID instead",
            )

    market.status = payload.status
    market.version += 1
    db.commit()
    db.refresh(market)
    redis_svc.delete(f"market:odds:{market_id}")
    redis_svc.publish_market_event(
        market_id,
        {
            "market_id": market_id,
            "status": market.status,
            "version": market.version,
        },
    )
    return to_market_response(market)
