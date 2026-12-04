from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel


class MarketOddsResponse(BaseModel):
    market_id: str
    yes_probability: Decimal
    no_probability: Decimal
    yes_reserve: Decimal
    no_reserve: Decimal
    cache_status: Literal["hit", "miss", "fallback"]
    instance_id: str


class MarketHistoryPoint(BaseModel):
    timestamp: datetime
    yes_probability: Decimal
    side: str | None = None
    amount_cents: int | None = None


class MarketHistoryResponse(BaseModel):
    market_id: str
    items: list[MarketHistoryPoint]


class LeaderboardItemResponse(BaseModel):
    rank: int
    user_id: str
    username: str
    balance_cents: int


class LeaderboardResponse(BaseModel):
    items: list[LeaderboardItemResponse]
    source: Literal["redis_zset", "postgres_hydrated"]
