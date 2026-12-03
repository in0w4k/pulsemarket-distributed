from fastapi import Depends, FastAPI, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.modules.auth.router import router as auth_router
from app.modules.markets.router import router as markets_router

def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="PulseMarket API", version="1.0.0")

    @app.middleware("http")
    async def add_instance_header(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Instance-Id"] = settings.INSTANCE_ID
        return response

    @app.get("/health")
    def health(db: Session = Depends(get_db)):
        db.execute(text("SELECT 1"))
        return {
            "status": "ok",
            "instance_id": settings.INSTANCE_ID,
            "database": "connected",
        }

    app.include_router(auth_router)
    app.include_router(markets_router)

    return app


app = create_app()