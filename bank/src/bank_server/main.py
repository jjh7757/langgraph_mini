from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI

import bank_server.models  # noqa: F401  모든 테이블 등록
from bank_server.core.config import get_settings
from bank_server.core.database import engine
from bank_server.core.exception_handlers import register_exception_handlers
from bank_server.core.responses import SuccessResponse, error_responses
from bank_server.domains.accounts.router import router as account_router
from bank_server.domains.bills.router import router as bill_router
from bank_server.domains.cards.router import reissue_router
from bank_server.domains.cards.router import router as card_router
from bank_server.domains.transfers.router import router as transfer_router
from bank_server.domains.users.router import router as user_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        yield
    finally:
        await engine.dispose()


app = FastAPI(title="Bank A (901)", lifespan=lifespan, responses=error_responses(500))
register_exception_handlers(app)

v1 = APIRouter(prefix="/v1")
for r in (user_router, account_router, transfer_router, card_router, reissue_router, bill_router):
    v1.include_router(r)
app.include_router(v1)


@app.get("/", response_model=SuccessResponse[dict[str, str]])
async def get_root():
    return SuccessResponse[dict[str, str]](
        data={"bank": "Bank A", "bank_code": get_settings().bank_code}
    )
