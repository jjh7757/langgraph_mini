from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.database import get_db
from bank_server.core.dependencies import CurrentUser
from bank_server.core.idempotency import request_fingerprint, require_idempotency_key, run_idempotent
from bank_server.core.responses import SuccessResponse, error_responses
from bank_server.domains.transfers.schemas import (
    SplitTransferCreate,
    SplitTransferResponse,
    TransferCreate,
    TransferResponse,
)
from bank_server.domains.transfers.service import transfer_service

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
    return result.to_response()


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
