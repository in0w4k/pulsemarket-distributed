from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class WalletResponse(BaseModel):
    user_id: str
    balance_cents: int
    total_deposited_cents: int
    total_settled_cents: int
    updated_at: datetime


class DepositRequest(BaseModel):
    amount_cents: int = Field(gt=0, le=100_000_000)


class DepositResponse(BaseModel):
    user_id: str
    amount_cents: int
    balance_cents: int
    ledger_entry_id: str
    idempotency_key: str
    created_at: datetime


class LedgerEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    delta_cents: int
    balance_after_cents: int
    ref_type: str
    ref_id: str
    description: str
    created_at: datetime


class LedgerListResponse(BaseModel):
    items: list[LedgerEntryResponse]
    total: int
