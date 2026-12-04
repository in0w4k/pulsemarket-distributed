from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, build_engine, get_db
from app.core.metrics import metrics
from app.core.models import LedgerEntry, User
from app.core.redis_client import (
    InMemoryRedis,
    RedisService,
    get_redis_service,
    set_redis_service,
)
from app.core.security import create_access_token, hash_password
from app.main import create_app


@pytest.fixture()
def test_env(tmp_path):
    engine = build_engine(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    metrics.reset()
    redis_service = RedisService(client=InMemoryRedis())
    set_redis_service(redis_service)

    app = create_app()

    def override_get_db():
        db = TestSession()
        try:
            yield db
        finally:
            db.close()

    def override_get_redis_service():
        return redis_service

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis_service] = override_get_redis_service

    yield app, TestSession

    app.dependency_overrides.clear()
    set_redis_service(None)
    metrics.reset()
    engine.dispose()


@pytest.fixture()
def redis_service(test_env):
    return get_redis_service()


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
