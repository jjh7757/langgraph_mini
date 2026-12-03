"""사용자 API(/v1/interbank/*) — 다른 은행 받는 사람 조회 · 보내기 · 상태 조회. 모두 사용자 JWT.
보내기는 Idempotency-Key 필수(1단계 규칙 그대로). 흐름은 service.py 모듈 설명."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.database import get_db
from bank_server.core.dependencies import CurrentUser
from bank_server.core.idempotency import require_idempotency_key
from bank_server.core.responses import SuccessResponse, error_responses
from bank_server.domains.interbank.schemas import (
    InquiryRequest,
    InquiryResponse,
    InterbankTransferCreate,
    InterbankTransferResponse,
)
from bank_server.domains.interbank.service import interbank_service

router = APIRouter(
    prefix="/interbank",
    tags=["interbank"],
    responses=error_responses(400, 401, 403, 404, 409, 422),
)
Db = Annotated[AsyncSession, Depends(get_db)]
IdemKey = Annotated[str, Depends(require_idempotency_key)]


@router.post("/inquiry", response_model=SuccessResponse[InquiryResponse])
async def inquiry(data: InquiryRequest, current_user: CurrentUser):
    """받는 사람 이름(허브 3.2). 상태를 바꾸지 않아 Idempotency-Key 가 필요 없다. 자기 은행 코드면 400 SAME_BANK."""
    result = await interbank_service.inquiry(data.to_bank, data.to_account)
    return SuccessResponse[InquiryResponse](data=result)


@router.post(
    "/transfers",
    response_model=SuccessResponse[InterbankTransferResponse],
    responses={202: {"description": "처리 중(PENDING) — 완료가 아님"}},
)
async def create_transfer(
    data: InterbankTransferCreate, request: Request, current_user: CurrentUser, key: IdemKey, db: Db
):
    """다른 은행으로 보내기. 응답은 그 이체의 지금 상태: 200 COMPLETED · 200 FAILED(되돌림 완료) · 202 PENDING.
    같은 Idempotency-Key 로 다시 보내면 같은 transfer_id 의 지금 상태(새로 보내지 않음)."""
    return await interbank_service.create_transfer(db, data, request, current_user.user_id, key)


@router.get("/transfers/{transfer_id}", response_model=SuccessResponse[InterbankTransferResponse])
async def get_transfer(transfer_id: str, current_user: CurrentUser, db: Db):
    """본인 것만(남의 것 403)."""
    return SuccessResponse[InterbankTransferResponse](
        data=await interbank_service.get_for_user(db, transfer_id, current_user.user_id)
    )
