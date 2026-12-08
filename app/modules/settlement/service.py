from datetime import timedelta
from decimal import Decimal, ROUND_DOWN

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.database import ensure_utc, utc_now
from app.core.metrics import metrics
from app.core.models import LedgerEntry, Market, Position, SettlementJob, User
from app.core.redis_client import RedisService


def calculate_payout_cents(position: Position, resolution_outcome: str) -> int:
    if resolution_outcome == "VOID":
        return int((position.shares * Decimal("50")).to_integral_value(rounding=ROUND_DOWN))
    if position.outcome == resolution_outcome:
        return int((position.shares * Decimal("100")).to_integral_value(rounding=ROUND_DOWN))
    return 0


def process_settlement_batch(
    db: Session,
    redis_svc: RedisService | None,
    worker_id: str,
    batch_size: int = 20,
    lease_seconds: int = 30,
) -> int:
    now = utc_now()
    db.rollback()

    candidates = db.scalars(
        select(SettlementJob)
        .where(
            or_(
                SettlementJob.status == "pending",
                (SettlementJob.status == "processing")
                & (SettlementJob.locked_until.is_not(None))
                & (SettlementJob.locked_until < now),
            )
        )
        .order_by(SettlementJob.created_at.asc())
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    ).all()

    claimed_ids: list[str] = []
    lease_until = now + timedelta(seconds=lease_seconds)
    for job in candidates:
        if (
            job.status == "processing"
            and job.locked_until is not None
            and ensure_utc(job.locked_until) >= now
        ):
            continue
        job.status = "processing"
        job.worker_id = worker_id
        job.locked_until = lease_until
        job.attempts += 1
        claimed_ids.append(job.id)

    if not claimed_ids:
        db.rollback()
        return 0

    db.commit()

    processed = 0
    for job_id in claimed_ids:
        leaderboard_update: tuple[str, str, int] | None = None
        try:
            job = db.scalar(
                select(SettlementJob)
                .where(SettlementJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if job is None or job.status != "processing" or job.worker_id != worker_id:
                db.rollback()
                continue

            position = db.scalar(
                select(Position)
                .where(Position.id == job.position_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if position is None:
                raise ValueError(f"Position {job.position_id} not found")

            market = db.get(Market, job.market_id)
            if market is None or market.resolution_outcome is None:
                raise ValueError(f"Market {job.market_id} is not resolved")

            user = db.scalar(
                select(User)
                .where(User.id == position.user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if user is None:
                raise ValueError(f"User {position.user_id} not found")

            payout_cents = calculate_payout_cents(position, market.resolution_outcome)

            if position.settled_at is None:
                if payout_cents > 0:
                    existing_entry = db.scalar(
                        select(LedgerEntry).where(
                            LedgerEntry.user_id == user.id,
                            LedgerEntry.ref_type == "settlement",
                            LedgerEntry.ref_id == position.id,
                        )
                    )
                    if existing_entry is None:
                        user.balance_cents += payout_cents
                        user.updated_at = utc_now()
                        db.add(
                            LedgerEntry(
                                user_id=user.id,
                                delta_cents=payout_cents,
                                balance_after_cents=user.balance_cents,
                                ref_type="settlement",
                                ref_id=position.id,
                                description=f"Market settlement payout ({market.resolution_outcome})",
                            )
                        )
                        leaderboard_update = (user.id, user.username, user.balance_cents)
                position.settled_at = utc_now()

            job.status = "completed"
            job.payout_cents = payout_cents
            job.completed_at = utc_now()
            job.locked_until = None
            job.last_error = None
            db.commit()

            metrics.inc("pulsemarket_settlement_jobs_completed_total")
            processed += 1

            if leaderboard_update is not None and redis_svc is not None:
                redis_svc.update_leaderboard(*leaderboard_update)
        except Exception as exc:
            db.rollback()
            failed_job = db.scalar(
                select(SettlementJob)
                .where(SettlementJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if failed_job is not None:
                failed_job.status = "pending" if failed_job.attempts < 3 else "failed"
                failed_job.locked_until = None
                failed_job.last_error = str(exc)[:250]
                db.commit()

    return processed
