from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP, localcontext

PRECISION = Decimal("0.000001")
HUNDRED = Decimal("100")


@dataclass(frozen=True)
class BuyQuote:
    amount_cents: int
    fee_cents: int
    net_cents: int
    shares_out: Decimal
    new_yes_reserve: Decimal
    new_no_reserve: Decimal
    price_before_yes: Decimal
    price_after_yes: Decimal
    avg_price_cents: Decimal


@dataclass(frozen=True)
class SellQuote:
    shares_in: Decimal
    gross_cents: int
    fee_cents: int
    payout_cents: int
    new_yes_reserve: Decimal
    new_no_reserve: Decimal
    price_before_yes: Decimal
    price_after_yes: Decimal
    avg_price_cents: Decimal


def _q_down(val: Decimal) -> Decimal:
    return val.quantize(PRECISION, rounding=ROUND_DOWN)


def _q_up(val: Decimal) -> Decimal:
    return val.quantize(PRECISION, rounding=ROUND_UP)


def yes_probability(yes_reserve: Decimal, no_reserve: Decimal) -> Decimal:
    total = yes_reserve + no_reserve
    if total <= 0:
        raise ValueError("Pool reserves must be positive")
    with localcontext() as ctx:
        ctx.prec = 50
        return _q_down(no_reserve / total)


def quote_buy(
        yes_reserve: Decimal,
        no_reserve: Decimal,
        outcome: str,
        amount_cents: int,
        fee_bps: int = 100,
) -> BuyQuote:
    if outcome not in ("YES", "NO"):
        raise ValueError("outcome must be YES or NO")
    if amount_cents <= 0:
        raise ValueError("amount_cents must be positive")
    if yes_reserve <= 0 or no_reserve <= 0:
        raise ValueError("Pool reserves must be positive")

    fee_cents = (amount_cents * fee_bps) // 10_000
    net_cents = amount_cents - fee_cents
    if net_cents <= 0:
        raise ValueError("Trade amount too small after fee")

    with localcontext() as ctx:
        ctx.prec = 50
        price_before = yes_probability(yes_reserve, no_reserve)
        minted = Decimal(net_cents) / HUNDRED
        k = yes_reserve * no_reserve

        if outcome == "YES":
            new_no = _q_up(no_reserve + minted)
            new_yes = _q_up(k / new_no)
            swap_out = yes_reserve - new_yes
            shares_out = _q_down(minted + swap_out)
        else:
            new_yes = _q_up(yes_reserve + minted)
            new_no = _q_up(k / new_yes)
            swap_out = no_reserve - new_no
            shares_out = _q_down(minted + swap_out)

        if shares_out <= 0:
            raise ValueError("Output shares rounded to zero")

        price_after = yes_probability(new_yes, new_no)
        avg_price_cents = (Decimal(amount_cents) / shares_out).quantize(
            Decimal("0.01"), rounding=ROUND_UP
        )

    return BuyQuote(
        amount_cents=amount_cents,
        fee_cents=fee_cents,
        net_cents=net_cents,
        shares_out=shares_out,
        new_yes_reserve=new_yes,
        new_no_reserve=new_no,
        price_before_yes=price_before,
        price_after_yes=price_after,
        avg_price_cents=avg_price_cents,
    )


def quote_sell(
        yes_reserve: Decimal,
        no_reserve: Decimal,
        outcome: str,
        shares_in: Decimal,
        fee_bps: int = 100,
) -> SellQuote:
    if outcome not in ("YES", "NO"):
        raise ValueError("outcome must be YES or NO")
    shares = _q_down(shares_in)
    if shares <= 0:
        raise ValueError("shares_in must be positive")
    if yes_reserve <= 0 or no_reserve <= 0:
        raise ValueError("Pool reserves must be positive")

    with localcontext() as ctx:
        ctx.prec = 50
        price_before = yes_probability(yes_reserve, no_reserve)
        b = yes_reserve + no_reserve + shares
        other_reserve = no_reserve if outcome == "YES" else yes_reserve
        discriminant = b * b - Decimal(4) * shares * other_reserve
        if discriminant < 0:
            raise ValueError("Invalid pool state for sell quote")
        cash_units = (b - discriminant.sqrt()) / Decimal(2)

        if outcome == "YES":
            new_yes = _q_up(yes_reserve + shares - cash_units)
            new_no = _q_up(no_reserve - cash_units)
        else:
            new_no = _q_up(no_reserve + shares - cash_units)
            new_yes = _q_up(yes_reserve - cash_units)

        if new_yes <= 0 or new_no <= 0:
            raise ValueError("Sell would deplete pool reserve")

        gross_cents = int((cash_units * HUNDRED).to_integral_value(rounding=ROUND_DOWN))
        fee_cents = (gross_cents * fee_bps) // 10_000
        payout_cents = gross_cents - fee_cents
        if payout_cents <= 0:
            raise ValueError("Sell payout rounded to zero")

        price_after = yes_probability(new_yes, new_no)
        avg_price_cents = (Decimal(payout_cents) / shares).quantize(
            Decimal("0.01"), rounding=ROUND_DOWN
        )

    return SellQuote(
        shares_in=shares,
        gross_cents=gross_cents,
        fee_cents=fee_cents,
        payout_cents=payout_cents,
        new_yes_reserve=new_yes,
        new_no_reserve=new_no,
        price_before_yes=price_before,
        price_after_yes=price_after,
        avg_price_cents=avg_price_cents,
    )