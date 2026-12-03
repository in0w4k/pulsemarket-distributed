from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal, utc_now
from app.core.models import LedgerEntry, Market, User
from app.core.security import hash_password

INITIAL_BALANCE_CENTS = 100_000
SEED_LIQUIDITY = Decimal("5000.000000")
SEED_K_INVARIANT = Decimal("25000000.000000")

SEED_USERS = [
    ("admin@pulsemarket.dev", "admin", "AdminPass123!", "admin"),
    ("ilya@pulsemarket.dev", "ilya", "UserPass123!", "moderator"),
    ("daniil@pulsemarket.dev", "daniil", "UserPass123!", "user"),
    ("ravil@pulsemarket.dev", "ravil", "UserPass123!", "user"),
    ("fatima@pulsemarket.dev", "fatima", "UserPass123!", "user"),
]

SEED_MARKETS = [
    (
        "Will Bitcoin exceed $120,000 before Q2 2027?",
        "Resolves YES if BTC/USD trades above $120,000 on major spot exchanges before April 1, 2027.",
        "crypto",
    ),
    (
        "Will NAVI reach the CS2 Major Grand Final?",
        "Resolves YES if Natus Vincere qualifies for the Grand Final match of the upcoming CS2 Major.",
        "esports",
    ),
    (
        "Will FC Barcelona win El Clasico this season?",
        "Resolves YES if FC Barcelona wins the next official La Liga El Clasico match in regulation time.",
        "sports",
    ),
    (
        "Will Python 3.15 ship a default-enabled JIT compiler?",
        "Resolves YES if the official Python 3.15 release enables the experimental JIT compiler by default.",
        "tech",
    ),
]


def run_seed(db: Session) -> None:
    admin_user: User | None = None

    for email, username, password, role in SEED_USERS:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(
                email=email,
                username=username,
                password_hash=hash_password(password),
                role=role,
                balance_cents=INITIAL_BALANCE_CENTS,
            )
            db.add(user)
            db.flush()
            db.add(
                LedgerEntry(
                    user_id=user.id,
                    delta_cents=INITIAL_BALANCE_CENTS,
                    balance_after_cents=INITIAL_BALANCE_CENTS,
                    ref_type="seed_deposit",
                    ref_id=user.id,
                    description="Initial seed balance",
                )
            )
        if role == "admin":
            admin_user = user

    if admin_user is None:
        admin_user = db.scalar(select(User).where(User.role == "admin"))

    closes_at = utc_now() + timedelta(days=30)
    for title, description, category in SEED_MARKETS:
        market = db.scalar(select(Market).where(Market.title == title))
        if market is None and admin_user is not None:
            db.add(
                Market(
                    creator_id=admin_user.id,
                    title=title,
                    description=description,
                    category=category,
                    status="open",
                    yes_reserve=SEED_LIQUIDITY,
                    no_reserve=SEED_LIQUIDITY,
                    k_invariant=SEED_K_INVARIANT,
                    fee_bps=100,
                    version=1,
                    closes_at=closes_at,
                )
            )

    db.commit()


def main() -> None:
    with SessionLocal() as db:
        run_seed(db)


if __name__ == "__main__":
    main()
