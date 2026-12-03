from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, build_engine, get_db
from app.core.models import LedgerEntry, User
from app.core.security import create_access_token, hash_password
from app.main import create_app


@pytest.fixture()
def test_env(tmp_path):
    engine = build_engine(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    app = create_app()

    def override_get_db():
        db = TestSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    yield app, TestSession

    app.dependency_overrides.clear()
    engine.dispose()


@pytest.fixture()
def client(test_env):
    app, _ = test_env
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def db_session(test_env):
    _, TestSession = test_env
    db = TestSession()
    try:
        yield db
    finally:
        db.close()


def create_user_with_token(
    session: Session,
    email: str,
    username: str,
    role: str = "user",
    balance_cents: int = 0,
    password: str = "TestPass123!",
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email.strip().lower(),
        username=username.strip(),
        password_hash=hash_password(password),
        role=role,
        balance_cents=balance_cents,
    )
    session.add(user)
    session.flush()
    if balance_cents > 0:
        session.add(
            LedgerEntry(
                user_id=user.id,
                delta_cents=balance_cents,
                balance_after_cents=balance_cents,
                ref_type="seed_deposit",
                ref_id=user.id,
                description="Initial test balance",
            )
        )
    session.commit()
    session.refresh(user)
    token = create_access_token(user.id, user.role, user.email)
    return user, {"Authorization": f"Bearer {token}"}
