from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class ResolveMarketRequest(BaseModel):
    outcome: Literal["YES", "NO", "VOID"]


class ResolveMarketResponse(BaseModel):
    market_id: str
    status: str
    resolution_outcome: str
    enqueued_jobs: int
    resolved_at: datetime


class SettlementStatusResponse(BaseModel):
    market_id: str
    market_status: str
    resolution_outcome: str | None
    pending: int
    processing: int
    completed: int
    failed: int
    total_payout_cents: int


class ReconcileResponse(BaseModel):
    market_id: str
    is_balanced: bool
    wallet_discrepancy_cents: int
    duplicate_payouts: int
    unsettled_jobs: int
    completed_jobs: int
    total_trade_inflow_cents: int
    total_trade_outflow_cents: int
    total_payout_cents: int
    vault_available_cents: int
