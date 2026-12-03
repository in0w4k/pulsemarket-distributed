from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class MarketCreateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=5, max_length=200)
    description: str = ""
    category: str = Field(min_length=2, max_length=64)
    closes_at: datetime
    initial_liquidity: Decimal = Field(default=Decimal("1000"), ge=Decimal("10"))
    fee_bps: int = Field(default=100, ge=0, le=1000)
    status: Literal["draft", "open"] = "open"


class MarketStatusUpdateRequest(BaseModel):
    status: Literal["open", "closed", "cancelled"]
    expected_version: int = Field(ge=1)


class MarketResponse(BaseModel):
    id: str
    creator_id: str
    title: str
    description: str
    category: str
    status: str
    resolution_outcome: str | None
    yes_reserve: Decimal
    no_reserve: Decimal
    k_invariant: Decimal
    fee_bps: int
    version: int
    yes_probability: Decimal
    no_probability: Decimal
    closes_at: datetime
    resolved_at: datetime | None
    created_at: datetime


class MarketListResponse(BaseModel):
    items: list[MarketResponse]
    total: int
    limit: int
    offset: int
