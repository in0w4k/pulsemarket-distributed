from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    DATABASE_URL: str = "sqlite:///./dev.db"
    REDIS_URL: str = "redis://localhost:6379/0"
    JWT_SECRET: str = "secret-key-pulsemarket-ds-2026-12"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 1440
    INSTANCE_ID: str = "api-1"
    WORKER_ID: str = "worker-1"
    WORKER_POLL_INTERVAL: float = 1.0
    WORKER_LEASE_SECONDS: int = 30


@lru_cache
def get_settings() -> Settings:
    return Settings()