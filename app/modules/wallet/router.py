import hashlib

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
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
from app.core.models import LedgerEntry, User
from app.core.redis_client import RedisService, get_redis_service
from app.core.security import get_current_user
from app.modules.wallet.schemas import (
    DepositRequest,
    DepositResponse,
    LedgerEntryResponse,
    LedgerListResponse,
    WalletResponse,
)

router = APIRouter(prefix="/api/v1/wallet", tags=["Wallet"])


@router.get("", status_code=status.HTTP_200_OK, response_model=WalletResponse)
def get_wallet(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    total_deposited_cents = (
        db.scalar(
            select(func.coalesce(func.sum(LedgerEntry.delta_cents), 0)).where(
                LedgerEntry.user_id == current_user.id,
                LedgerEntry.ref_type.in_(("deposit", "seed_deposit")),
            )
        )
        or 0
    )
    total_settled_cents = (
        db.scalar(
            select(func.coalesce(func.sum(LedgerEntry.delta_cents), 0)).where(
                LedgerEntry.user_id == current_user.id,
                LedgerEntry.ref_type == "settlement",
            )
        )
        or 0
    )
    return WalletResponse(
        user_id=current_user.id,
        balance_cents=current_user.balance_cents,
        total_deposited_cents=int(total_deposited_cents),
        total_settled_cents=int(total_settled_cents),
        updated_at=current_user.updated_at,
    )


@router.post("/deposit", status_code=status.HTTP_200_OK, response_model=DepositResponse)
def deposit(
    payload: DepositRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    redis_svc: RedisService = Depends(get_redis_service),
):
    key = require_idempotency_key(idempotency_key)
    endpoint = "POST:/api/v1/wallet/deposit"
    req_hash = hash_payload(payload.model_dump())

    user_id = current_user.id
    username = current_user.username

    cached = lookup_idempotency_record(db, user_id, endpoint, key, req_hash)
    if cached is not None:
        return DepositResponse.model_validate(cached[1])

    db.rollback()

    user = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    cached = lookup_idempotency_record(db, user_id, endpoint, key, req_hash)
    if cached is not None:
        db.rollback()
        return DepositResponse.model_validate(cached[1])

    user.balance_cents += payload.amount_cents
    user.updated_at = utc_now()

    ref_id = key if len(key) <= 64 else hashlib.sha256(key.encode("utf-8")).hexdigest()
    entry = LedgerEntry(
        user_id=user.id,
        delta_cents=payload.amount_cents,
        balance_after_cents=user.balance_cents,
        ref_type="deposit",
        ref_id=ref_id,
        description="Play-money wallet deposit",
    )
    db.add(entry)
    db.flush()

    resp = DepositResponse(
        user_id=user.id,
        amount_cents=payload.amount_cents,
        balance_cents=user.balance_cents,
        ledger_entry_id=entry.id,
        idempotency_key=key,
        created_at=entry.created_at,
    )
    save_idempotency_record(
        db,
        user_id=user.id,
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
            return DepositResponse.model_validate(cached[1])
        raise

    redis_svc.update_leaderboard(user_id, username, resp.balance_cents)
    return resp


@router.get("/ledger", status_code=status.HTTP_200_OK, response_model=LedgerListResponse)
def get_ledger(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    total = (
        db.scalar(
            select(func.count())
            .select_from(LedgerEntry)
            .where(LedgerEntry.user_id == current_user.id)
        )
        or 0
    )
    entries = db.scalars(
        select(LedgerEntry)
        .where(LedgerEntry.user_id == current_user.id)
        .order_by(LedgerEntry.created_at.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    return LedgerListResponse(
        items=[LedgerEntryResponse.model_validate(entry) for entry in entries],
        total=int(total),
    )
