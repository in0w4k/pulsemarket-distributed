from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class TradeCreateRequest(BaseModel):
    side: Literal["BUY", "SELL"]
    outcome: Literal["YES", "NO"]
    amount_cents: int | None = Field(default=None, gt=0)
    shares: Decimal | None = Field(default=None, gt=Decimal("0"))
    min_shares_out: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    min_payout_cents: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_side_inputs(self):
        if self.side == "BUY" and self.amount_cents is None:
            raise ValueError("amount_cents is required for BUY trades")
        if self.side == "SELL" and self.shares is None:
            raise ValueError("shares is required for SELL trades")
        return self


class QuoteResponse(BaseModel):
    market_id: str
    side: Literal["BUY", "SELL"]
    outcome: Literal["YES", "NO"]
    input_value: str
    expected_output: str
    fee_cents: int
    price_before_yes: Decimal
    price_after_yes: Decimal
    avg_price_cents: Decimal


class TradeResponse(BaseModel):
    id: str
    market_id: str
    user_id: str
    side: str
    outcome: str
    amount_cents: int
    fee_cents: int
    shares_delta: Decimal
    price_before_yes: Decimal
    price_after_yes: Decimal
    wallet_balance_cents: int
    created_at: datetime


class TradeListResponse(BaseModel):
    items: list[TradeResponse]
    total: int


class PositionResponse(BaseModel):
    id: str
    market_id: str
    market_title: str
    market_status: str
    resolution_outcome: str | None = None
    outcome: str
    shares: Decimal
    cost_basis_cents: int
    current_probability: Decimal
    settled_at: datetime | None