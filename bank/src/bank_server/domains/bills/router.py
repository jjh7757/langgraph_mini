from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.database import get_db
from bank_server.core.dependencies import CurrentUser
from bank_server.core.idempotency import request_fingerprint, require_idempotency_key, run_idempotent
from bank_server.core.responses import SuccessResponse, error_responses
from bank_server.domains.bills.schemas import (
    BillPay,
    BillPayAll,
    BillPayAllResponse,
    BillPayResponse,
    BillResponse,
)
from bank_server.domains.bills.service import bill_service

router = APIRouter(prefix="/bills", tags=["bills"], responses=error_responses(401, 403, 404, 422))
Db = Annotated[AsyncSession, Depends(get_db)]
IdemKey = Annotated[str, Depends(require_idempotency_key)]


@router.get("", response_model=SuccessResponse[list[BillResponse]])
async def get_bills(
    current_user: CurrentUser,
    db: Db,
    status: Annotated[Literal["unpaid", "paid"] | None, Query()] = None,
):
    """청구서 목록(납기 빠른 순). status=unpaid 면 미납만(에이전트 get_my_unpaid_bills)."""
    data = await bill_service.get_bills(
        db, current_user.user_id, status.upper() if status else None
    )
    return SuccessResponse[list[BillResponse]](data=data)


@router.get("/{bill_id}", response_model=SuccessResponse[BillResponse])
async def get_bill(bill_id: str, current_user: CurrentUser, db: Db):
    """청구서 한 건. 2단계에서 에이전트의 승인 전 소유권 확인(404 · 403)용으로 더함."""
    return SuccessResponse[BillResponse](
        data=await bill_service.get_bill(db, bill_id, current_user.user_id)
    )


# pay-all 을 {bill_id}/pay 보다 먼저 둘 필요는 없지만(경로 모양이 다름) 읽기 쉽게 위에 둔다.
@router.post(
    "/pay-all",
    response_model=SuccessResponse[BillPayAllResponse],
    responses=error_responses(400, 409),
)
async def pay_all(data: BillPayAll, request: Request, current_user: CurrentUser, key: IdemKey, db: Db):
    result = await run_idempotent(
        db,
        user_id=current_user.user_id,
        key=key,
        request_hash=request_fingerprint(request, data),
        work=lambda s: bill_service.pay_all(s, current_user.user_id, data),
    )
    return result.to_response()


@router.post(
    "/{bill_id}/pay",
    response_model=SuccessResponse[BillPayResponse],
    responses=error_responses(400, 409),
)
async def pay_bill(
    bill_id: str, data: BillPay, request: Request, current_user: CurrentUser, key: IdemKey, db: Db
):
    result = await run_idempotent(
        db,
        user_id=current_user.user_id,
        key=key,
        request_hash=request_fingerprint(request, data),
        work=lambda s: bill_service.pay(s, bill_id, current_user.user_id, data),
    )
    return result.to_response()
