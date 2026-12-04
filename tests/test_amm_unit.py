from decimal import Decimal
from fastapi import HTTPException
import pytest

from app.core.idempotency import (
    hash_payload,
    lookup_idempotency_record,
    require_idempotency_key,
    save_idempotency_record,
)
from app.modules.trading.amm import quote_buy, quote_sell, yes_probability
from tests.conftest import create_user_with_token


def test_buy_yes_moves_price_up_and_preserves_k():
    yes = Decimal("5000.000000")
    no = Decimal("5000.000000")
    assert yes_probability(yes, no) == Decimal("0.500000")

    q = quote_buy(yes, no, "YES", 10_000, fee_bps=100)
    assert q.fee_cents == 100
    assert q.net_cents == 9_900
    assert q.shares_out == Decimal("196.077858")
    assert q.price_after_yes > q.price_before_yes
    assert q.new_yes_reserve * q.new_no_reserve >= yes * no


def test_buy_and_sell_round_trip():
    yes = Decimal("1000.000000")
    no = Decimal("1000.000000")

    buy = quote_buy(yes, no, "NO", 50_000, fee_bps=100)
    assert buy.price_after_yes < buy.price_before_yes

    sell = quote_sell(buy.new_yes_reserve, buy.new_no_reserve, "NO", buy.shares_out, fee_bps=100)
    assert 0 < sell.payout_cents < 50_000
    assert sell.new_yes_reserve * sell.new_no_reserve >= buy.new_yes_reserve * buy.new_no_reserve


def test_amm_rejects_invalid_inputs():
    r = Decimal("1000.000000")
    with pytest.raises(ValueError):
        quote_buy(r, r, "MAYBE", 1000)
    with pytest.raises(ValueError):
        quote_buy(r, r, "YES", 0)
    with pytest.raises(ValueError):
        quote_sell(r, r, "YES", Decimal("0"))


def test_idempotency_replay_and_mismatch(db_session):
    user, _ = create_user_with_token(db_session, "idem@pulsemarket.dev", "idemuser")
    key = require_idempotency_key("  key-123  ")
    assert key == "key-123"

    req_hash = hash_payload({"side": "BUY", "amount_cents": 1000})
    assert lookup_idempotency_record(db_session, user.id, "POST:/trades", key, req_hash) is None

    save_idempotency_record(
        db_session, user.id, "POST:/trades", key, req_hash, 201, {"id": "t1"}
    )
    db_session.commit()

    status_code, body = lookup_idempotency_record(db_session, user.id, "POST:/trades", key, req_hash)
    assert status_code == 201
    assert body == {"id": "t1"}

    different_hash = hash_payload({"side": "BUY", "amount_cents": 2000})
    with pytest.raises(HTTPException) as exc:
        lookup_idempotency_record(db_session, user.id, "POST:/trades", key, different_hash)
    assert exc.value.status_code == 409