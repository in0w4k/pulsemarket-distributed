from contextlib import contextmanager
from decimal import Decimal
import threading

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import ensure_utc, utc_now
from app.core.idempotency import (
    hash_payload,
    lookup_idempotency_record,
    save_idempotency_record,
)
from app.core.metrics import metrics
from app.core.models import LedgerEntry, Market, Position, Trade, User
from app.core.redis_client import RedisService
from app.modules.trading.amm import quote_buy, quote_sell, yes_probability
from app.modules.trading.schemas import TradeCreateRequest, TradeResponse

_sqlite_lock = threading.RLock()


@contextmanager
def _write_guard(db: Session):
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        with _sqlite_lock:
            yield
    else:
        yield


def execute_trade(
        db: Session,
        redis_svc: RedisService,
        user: User,
        market_id: str,
        payload: TradeCreateRequest,
        idempotency_key: str,
) -> TradeResponse:
    endpoint = f"POST:/api/v1/markets/{market_id}/trades"
    req_hash = hash_payload(payload.model_dump(mode="json"))
    now = utc_now()
    user_id = user.id
    username = user.username

    try:
        with _write_guard(db):
            db.rollback()
            cached = lookup_idempotency_record(db, user_id, endpoint, idempotency_key, req_hash)
            if cached is not None:
                return TradeResponse.model_validate(cached[1])

            locked_user = db.scalar(
                select(User)
                .where(User.id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if locked_user is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

            cached = lookup_idempotency_record(db, user_id, endpoint, idempotency_key, req_hash)
            if cached is not None:
                db.rollback()
                return TradeResponse.model_validate(cached[1])

            market = db.scalar(
                select(Market)
                .where(Market.id == market_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if market is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Market not found")

            if market.status != "open":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Market is not open for trading (status={market.status})",
                )
            if ensure_utc(market.closes_at) <= now:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Market trading window has closed",
                )

            position = db.scalar(
                select(Position)
                .where(
                    Position.user_id == user_id,
                    Position.market_id == market_id,
                    Position.outcome == payload.outcome,
                    )
                .with_for_update()
                .execution_options(populate_existing=True)
            )

            if payload.side == "BUY":
                if locked_user.balance_cents < payload.amount_cents:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Insufficient balance",
                    )
                try:
                    q = quote_buy(
                        market.yes_reserve,
                        market.no_reserve,
                        payload.outcome,
                        payload.amount_cents,
                        market.fee_bps,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

                if q.shares_out < payload.min_shares_out:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Slippage protection triggered: got {q.shares_out} < min {payload.min_shares_out}",
                    )

                locked_user.balance_cents -= payload.amount_cents
                delta_cents = -payload.amount_cents
                amount_cents = payload.amount_cents
                fee_cents = q.fee_cents
                shares_delta = q.shares_out
                ref_type = "trade_buy"
                price_before = q.price_before_yes
                price_after = q.price_after_yes
                market.yes_reserve = q.new_yes_reserve
                market.no_reserve = q.new_no_reserve

                if position is None:
                    position = Position(
                        user_id=user_id,
                        market_id=market_id,
                        outcome=payload.outcome,
                        shares=shares_delta,
                        cost_basis_cents=amount_cents,
                    )
                    db.add(position)
                else:
                    position.shares = (position.shares + shares_delta).quantize(Decimal("0.000001"))
                    position.cost_basis_cents += amount_cents
            else:
                if position is None or position.shares < payload.shares:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Insufficient shares to sell",
                    )
                try:
                    q_sell = quote_sell(
                        market.yes_reserve,
                        market.no_reserve,
                        payload.outcome,
                        payload.shares,
                        market.fee_bps,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

                if q_sell.payout_cents < payload.min_payout_cents:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Slippage protection triggered: payout {q_sell.payout_cents} < min {payload.min_payout_cents}",
                    )

                locked_user.balance_cents += q_sell.payout_cents
                delta_cents = q_sell.payout_cents
                amount_cents = q_sell.payout_cents
                fee_cents = q_sell.fee_cents
                shares_delta = q_sell.shares_in
                ref_type = "trade_sell"
                price_before = q_sell.price_before_yes
                price_after = q_sell.price_after_yes
                market.yes_reserve = q_sell.new_yes_reserve
                market.no_reserve = q_sell.new_no_reserve

                remaining = (position.shares - shares_delta).quantize(Decimal("0.000001"))
                if position.shares > 0:
                    position.cost_basis_cents = int(
                        Decimal(position.cost_basis_cents) * (remaining / position.shares)
                    )
                position.shares = remaining

            trade = Trade(
                market_id=market_id,
                user_id=user_id,
                side=payload.side,
                outcome=payload.outcome,
                amount_cents=amount_cents,
                fee_cents=fee_cents,
                shares_delta=shares_delta,
                price_before_yes=price_before,
                price_after_yes=price_after,
            )
            db.add(trade)
            db.flush()

            db.add(
                LedgerEntry(
                    user_id=locked_user.id,
                    delta_cents=delta_cents,
                    balance_after_cents=locked_user.balance_cents,
                    ref_type=ref_type,
                    ref_id=trade.id,
                    description=f"{payload.side} {shares_delta} {payload.outcome} on market {market_id}",
                )
            )

            resp = TradeResponse(
                id=trade.id,
                market_id=market_id,
                user_id=user_id,
                side=trade.side,
                outcome=trade.outcome,
                amount_cents=trade.amount_cents,
                fee_cents=trade.fee_cents,
                shares_delta=trade.shares_delta,
                price_before_yes=trade.price_before_yes,
                price_after_yes=trade.price_after_yes,
                wallet_balance_cents=locked_user.balance_cents,
                created_at=trade.created_at,
            )
            save_idempotency_record(
                db=db,
                user_id=user_id,
                endpoint=endpoint,
                idempotency_key=idempotency_key,
                request_hash=req_hash,
                status_code=status.HTTP_201_CREATED,
                response_payload=resp.model_dump(mode="json"),
            )
            db.commit()
    except IntegrityError:
        db.rollback()
        cached = lookup_idempotency_record(db, user_id, endpoint, idempotency_key, req_hash)
        if cached is not None:
            return TradeResponse.model_validate(cached[1])
        raise

    metrics.inc("pulsemarket_trades_total")
    _publish_trade_update(redis_svc, market_id, user_id, username, resp.wallet_balance_cents, market)
    return resp


def _publish_trade_update(
        redis_svc: RedisService,
        market_id: str,
        user_id: str,
        username: str,
        balance_cents: int,
        market: Market,
) -> None:
    yes_p = yes_probability(market.yes_reserve, market.no_reserve)
    no_p = Decimal("1.000000") - yes_p
    odds_payload = {
        "market_id": market_id,
        "yes_probability": f"{yes_p:.6f}",
        "no_probability": f"{no_p:.6f}",
        "yes_reserve": f"{market.yes_reserve:.6f}",
        "no_reserve": f"{market.no_reserve:.6f}",
        "instance_id": get_settings().INSTANCE_ID,
        "updated_at": utc_now().isoformat(),
    }
    redis_svc.set_json(f"market:odds:{market_id}", odds_payload, ttl_seconds=30)
    redis_svc.update_leaderboard(user_id, username, balance_cents)
    redis_svc.publish_market_event(market_id, odds_payload)