from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.idempotency import require_idempotency_key
from app.core.models import Market, Position, Trade, User
from app.core.redis_client import RedisService, get_redis_service
from app.core.security import get_current_user
from app.modules.trading.amm import quote_buy, quote_sell, yes_probability
from app.modules.trading.schemas import (
    PositionResponse,
    QuoteResponse,
    TradeCreateRequest,
    TradeListResponse,
    TradeResponse,
)
from app.modules.trading.service import execute_trade

router = APIRouter(prefix="/api/v1", tags=["Trading"])


@router.get("/markets/{market_id}/quote", response_model=QuoteResponse)
def get_trade_quote(
        market_id: str,
        side: Literal["BUY", "SELL"] = Query(...),
        outcome: Literal["YES", "NO"] = Query(...),
        amount_cents: int | None = Query(default=None, gt=0),
        shares: Decimal | None = Query(default=None, gt=Decimal("0")),
        db: Session = Depends(get_db),
):
    market = db.get(Market, market_id)
    if market is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Market not found")

    try:
        if side == "BUY":
            if amount_cents is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="amount_cents is required when side=BUY",
                )
            q = quote_buy(market.yes_reserve, market.no_reserve, outcome, amount_cents, market.fee_bps)
            return QuoteResponse(
                market_id=market_id,
                side="BUY",
                outcome=outcome,
                input_value=str(amount_cents),
                expected_output=str(q.shares_out),
                fee_cents=q.fee_cents,
                price_before_yes=q.price_before_yes,
                price_after_yes=q.price_after_yes,
                avg_price_cents=q.avg_price_cents,
            )

        if shares is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="shares is required when side=SELL",
            )
        q_s = quote_sell(market.yes_reserve, market.no_reserve, outcome, shares, market.fee_bps)
        return QuoteResponse(
            market_id=market_id,
            side="SELL",
            outcome=outcome,
            input_value=str(shares),
            expected_output=str(q_s.payout_cents),
            fee_cents=q_s.fee_cents,
            price_before_yes=q_s.price_before_yes,
            price_after_yes=q_s.price_after_yes,
            avg_price_cents=q_s.avg_price_cents,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post(
    "/markets/{market_id}/trades",
    response_model=TradeResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_trade(
        market_id: str,
        payload: TradeCreateRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        db: Session = Depends(get_db),
        redis_svc: RedisService = Depends(get_redis_service),
        current_user: User = Depends(get_current_user),
):
    key = require_idempotency_key(idempotency_key)
    return execute_trade(
        db=db,
        redis_svc=redis_svc,
        user=current_user,
        market_id=market_id,
        payload=payload,
        idempotency_key=key,
    )


@router.get("/markets/{market_id}/trades", response_model=TradeListResponse)
def list_market_trades(
        market_id: str,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        db: Session = Depends(get_db),
):
    market = db.get(Market, market_id)
    if market is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Market not found")

    total = db.scalar(select(func.count()).where(Trade.market_id == market_id)) or 0
    rows = db.scalars(
        select(Trade)
        .where(Trade.market_id == market_id)
        .order_by(Trade.created_at.desc())
        .offset(offset)
        .limit(limit)
    ).all()

    user_ids = {t.user_id for t in rows}
    users_by_id = (
        {
            u.id: u
            for u in db.scalars(select(User).where(User.id.in_(user_ids))).all()
        }
        if user_ids
        else {}
    )

    items = []
    for t in rows:
        trader = users_by_id.get(t.user_id)
        items.append(
            TradeResponse(
                id=t.id,
                market_id=t.market_id,
                user_id=t.user_id,
                side=t.side,
                outcome=t.outcome,
                amount_cents=t.amount_cents,
                fee_cents=t.fee_cents,
                shares_delta=t.shares_delta,
                price_before_yes=t.price_before_yes,
                price_after_yes=t.price_after_yes,
                wallet_balance_cents=trader.balance_cents if trader else 0,
                created_at=t.created_at,
            )
        )
    return TradeListResponse(items=items, total=total)


@router.get("/users/me/positions", response_model=list[PositionResponse])
def list_my_positions(
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
):
    positions = db.scalars(
        select(Position)
        .where(Position.user_id == current_user.id, Position.shares > 0)
        .order_by(Position.updated_at.desc())
    ).all()

    market_ids = {pos.market_id for pos in positions}
    markets_by_id = (
        {
            m.id: m
            for m in db.scalars(select(Market).where(Market.id.in_(market_ids))).all()
        }
        if market_ids
        else {}
    )

    results = []
    for pos in positions:
        market = markets_by_id.get(pos.market_id)
        if market is None:
            continue
        yes_p = yes_probability(market.yes_reserve, market.no_reserve)
        prob = yes_p if pos.outcome == "YES" else (Decimal("1.000000") - yes_p)
        results.append(
            PositionResponse(
                id=pos.id,
                market_id=pos.market_id,
                market_title=market.title,
                market_status=market.status,
                resolution_outcome=market.resolution_outcome,
                outcome=pos.outcome,
                shares=pos.shares,
                cost_basis_cents=pos.cost_basis_cents,
                current_probability=prob,
                settled_at=pos.settled_at,
            )
        )
    return results