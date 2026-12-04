from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db, utc_now
from app.core.idempotency import (
    hash_payload,
    lookup_idempotency_record,
    require_idempotency_key,
    save_idempotency_record,
)
from app.core.models import LedgerEntry, Market, Position, SettlementJob, Trade, User
from app.core.redis_client import RedisService, get_redis_service
from app.core.security import require_moderator_or_admin
from app.modules.settlement.schemas import (
    ReconcileResponse,
    ResolveMarketRequest,
    ResolveMarketResponse,
    SettlementStatusResponse,
)

router = APIRouter(prefix="/api/v1/admin/markets", tags=["Settlement"])


@router.post(
    "/{market_id}/resolve",
    status_code=status.HTTP_200_OK,
    response_model=ResolveMarketResponse,
)
def resolve_market(
    market_id: str,
    payload: ResolveMarketRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(require_moderator_or_admin),
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis_service),
):
    key = require_idempotency_key(idempotency_key)
    endpoint = f"POST:/api/v1/admin/markets/{market_id}/resolve"
    req_hash = hash_payload(payload.model_dump())

    user_id = current_user.id

    cached = lookup_idempotency_record(db, user_id, endpoint, key, req_hash)
    if cached is not None:
        return ResolveMarketResponse.model_validate(cached[1])

    db.rollback()

    market = db.scalar(
        select(Market)
        .where(Market.id == market_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if market is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Market not found",
        )

    cached = lookup_idempotency_record(db, user_id, endpoint, key, req_hash)
    if cached is not None:
        db.rollback()
        return ResolveMarketResponse.model_validate(cached[1])

    if market.status not in ("open", "closed"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot resolve market with status '{market.status}'",
        )

    resolved_at = utc_now()
    market.status = "resolved"
    market.resolution_outcome = payload.outcome
    market.resolved_at = resolved_at
    market.version += 1

    positions = db.scalars(
        select(Position).where(
            Position.market_id == market_id,
            Position.shares > Decimal("0"),
        )
    ).all()
    existing_job_position_ids = set(
        db.scalars(
            select(SettlementJob.position_id).where(SettlementJob.market_id == market_id)
        ).all()
    )

    enqueued_jobs = 0
    for pos in positions:
        if pos.id not in existing_job_position_ids:
            db.add(
                SettlementJob(
                    market_id=market_id,
                    position_id=pos.id,
                    status="pending",
                )
            )
            enqueued_jobs += 1

    resp = ResolveMarketResponse(
        market_id=market.id,
        status=market.status,
        resolution_outcome=payload.outcome,
        enqueued_jobs=enqueued_jobs,
        resolved_at=resolved_at,
    )
    save_idempotency_record(
        db,
        user_id=user_id,
        endpoint=endpoint,
        idempotency_key=key,
        request_hash=req_hash,
        status_code=status.HTTP_200_OK,
        response_payload=resp.model_dump(mode="json"),
    )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        cached = lookup_idempotency_record(db, user_id, endpoint, key, req_hash)
        if cached is not None:
            return ResolveMarketResponse.model_validate(cached[1])
        raise

    redis_svc.delete(f"market:odds:{market_id}")
    redis_svc.publish_market_event(
        market_id,
        {
            "market_id": market_id,
            "status": "resolved",
            "resolution_outcome": payload.outcome,
        },
    )
    return resp


@router.get(
    "/{market_id}/settlement",
    status_code=status.HTTP_200_OK,
    response_model=SettlementStatusResponse,
)
def get_settlement_status(
    market_id: str,
    _: User = Depends(require_moderator_or_admin),
    db: Session = Depends(get_db),
):
    market = db.get(Market, market_id)
    if market is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Market not found",
        )

    jobs = db.scalars(
        select(SettlementJob).where(SettlementJob.market_id == market_id)
    ).all()
    counts = {"pending": 0, "processing": 0, "completed": 0, "failed": 0}
    total_payout_cents = 0
    for job in jobs:
        if job.status in counts:
            counts[job.status] += 1
        if job.status == "completed":
            total_payout_cents += int(job.payout_cents)

    return SettlementStatusResponse(
        market_id=market.id,
        market_status=market.status,
        resolution_outcome=market.resolution_outcome,
        pending=counts["pending"],
        processing=counts["processing"],
        completed=counts["completed"],
        failed=counts["failed"],
        total_payout_cents=total_payout_cents,
    )


@router.get(
    "/{market_id}/reconcile",
    status_code=status.HTTP_200_OK,
    response_model=ReconcileResponse,
)
def reconcile_market(
    market_id: str,
    _: User = Depends(require_moderator_or_admin),
    db: Session = Depends(get_db),
):
    market = db.get(Market, market_id)
    if market is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Market not found",
        )

    users = db.scalars(select(User)).all()
    ledger_sums = dict(
        db.execute(
            select(
                LedgerEntry.user_id,
                func.coalesce(func.sum(LedgerEntry.delta_cents), 0),
            ).group_by(LedgerEntry.user_id)
        ).all()
    )
    wallet_discrepancy_cents = sum(
        abs(int(user.balance_cents) - int(ledger_sums.get(user.id, 0)))
        for user in users
    )

    dup_counts = db.scalars(
        select(func.count())
        .select_from(LedgerEntry)
        .where(LedgerEntry.ref_type == "settlement")
        .group_by(LedgerEntry.ref_id)
        .having(func.count() > 1)
    ).all()
    duplicate_payouts = sum(int(count) - 1 for count in dup_counts)

    unsettled_jobs = (
        db.scalar(
            select(func.count())
            .select_from(SettlementJob)
            .where(
                SettlementJob.market_id == market_id,
                SettlementJob.status != "completed",
            )
        )
        or 0
    )
    completed_jobs = (
        db.scalar(
            select(func.count())
            .select_from(SettlementJob)
            .where(
                SettlementJob.market_id == market_id,
                SettlementJob.status == "completed",
            )
        )
        or 0
    )
    total_payout_cents = (
        db.scalar(
            select(func.coalesce(func.sum(SettlementJob.payout_cents), 0)).where(
                SettlementJob.market_id == market_id,
                SettlementJob.status == "completed",
            )
        )
        or 0
    )
    total_trade_inflow_cents = (
        db.scalar(
            select(func.coalesce(func.sum(Trade.amount_cents), 0)).where(
                Trade.market_id == market_id,
                Trade.side == "BUY",
            )
        )
        or 0
    )
    total_trade_outflow_cents = (
        db.scalar(
            select(func.coalesce(func.sum(Trade.amount_cents), 0)).where(
                Trade.market_id == market_id,
                Trade.side == "SELL",
            )
        )
        or 0
    )
    vault_available_cents = int(total_trade_inflow_cents) - int(total_trade_outflow_cents)
    is_balanced = wallet_discrepancy_cents == 0 and duplicate_payouts == 0

    return ReconcileResponse(
        market_id=market.id,
        is_balanced=is_balanced,
        wallet_discrepancy_cents=int(wallet_discrepancy_cents),
        duplicate_payouts=int(duplicate_payouts),
        unsettled_jobs=int(unsettled_jobs),
        completed_jobs=int(completed_jobs),
        total_trade_inflow_cents=int(total_trade_inflow_cents),
        total_trade_outflow_cents=int(total_trade_outflow_cents),
        total_payout_cents=int(total_payout_cents),
        vault_available_cents=vault_available_cents,
    )
