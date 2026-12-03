import logging
import os
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.config import get_settings
from bank_server.core.database import get_db
from bank_server.core.exceptions import NotFoundException
from bank_server.core.dependencies import CurrentUser
from bank_server.core.idempotency import request_fingerprint, require_idempotency_key, run_idempotent
from bank_server.core.responses import SuccessResponse, error_responses
from bank_server.domains.accounts.models import Account
from bank_server.domains.interbank.schemas import is_account_number
from bank_server.domains.interbank.service import invalid_account_number
from bank_server.domains.transfers.schemas import (
    RecipientInquiry,
    RecipientResponse,
    SplitTransferCreate,
    SplitTransferResponse,
    TransferCreate,
    TransferResponse,
)
from bank_server.domains.transfers.service import transfer_service
from bank_server.domains.users.models import User

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/transfers",
    tags=["transfers"],
    responses=error_responses(400, 401, 403, 404, 409, 422),
)
Db = Annotated[AsyncSession, Depends(get_db)]
IdemKey = Annotated[str, Depends(require_idempotency_key)]


@router.post(
    "",
    response_model=SuccessResponse[TransferResponse],
    status_code=status.HTTP_201_CREATED,
)
async def create_transfer(
    data: TransferCreate, request: Request, current_user: CurrentUser, key: IdemKey, db: Db
):
    result = await run_idempotent(
        db,
        user_id=current_user.user_id,
        key=key,
        request_hash=request_fingerprint(request, data),
        work=lambda s: transfer_service.transfer(s, data, current_user.user_id),
        success_status=status.HTTP_201_CREATED,
    )
    settings = get_settings()
    if not result.replayed and settings.enable_test_endpoints and settings.test_crash_after_debit:
        # 시험 전용(6단계 — 장애 주입 3 의 같은 은행 판): 이체 · 멱등 키 행을 커밋한 직후 · 응답 전에 죽는다
        logger.error("시험: 이체 커밋 직후 · 응답 전에 프로세스를 끝낸다(BANK_TEST_CRASH_AFTER_DEBIT)")
        os._exit(17)
    return result.to_response()


@router.post("/inquiry", response_model=SuccessResponse[RecipientResponse])
async def inquiry(data: RecipientInquiry, current_user: CurrentUser, db: Db):
    """같은 은행 계좌번호 → 받는 사람 이름 · 계좌 id(6단계). 상태를 바꾸지 않아 Idempotency-Key 가 필요 없다.
    형식이 틀리면 422 INVALID_ACCOUNT_NUMBER, 없으면 404 ACCOUNT_NOT_FOUND. 남의 계좌 목록 · 잔액은 주지 않는다."""
    if not is_account_number(data.to_account):
        raise invalid_account_number(data.to_account)
    row = (
        await db.execute(
            select(Account.account_id, Account.account_number, User.name)
            .join(User, User.user_id == Account.user_id)
            .where(Account.account_number == data.to_account.strip())
        )
    ).first()
    if row is None:
        raise NotFoundException("이 은행에 그 계좌번호가 없습니다.", code="ACCOUNT_NOT_FOUND")
    return SuccessResponse[RecipientResponse](
        data=RecipientResponse(account_id=row[0], account_number=row[1], holder_name=row[2])
    )


@router.post(
    "/split",
    response_model=SuccessResponse[SplitTransferResponse],
    status_code=status.HTTP_201_CREATED,
)
async def create_split_transfer(
    data: SplitTransferCreate, request: Request, current_user: CurrentUser, key: IdemKey, db: Db
):
    result = await run_idempotent(
        db,
        user_id=current_user.user_id,
        key=key,
        request_hash=request_fingerprint(request, data),
        work=lambda s: transfer_service.transfer_split(s, data, current_user.user_id),
        success_status=status.HTTP_201_CREATED,
    )
    return result.to_response()
