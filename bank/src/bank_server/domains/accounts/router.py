from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.database import get_db
from bank_server.core.dependencies import CurrentUser
from bank_server.core.idempotency import request_fingerprint, require_idempotency_key, run_idempotent
from bank_server.core.responses import SuccessResponse, error_responses
from bank_server.domains.accounts.schemas import (
    AccountListResponse,
    AccountResponse,
    AccountUpdate,
    TransactionQuery,
    TransactionResponse,
)
from bank_server.domains.accounts.service import account_service

router = APIRouter(
    prefix="/accounts", tags=["accounts"], responses=error_responses(401, 403, 404, 422)
)
Db = Annotated[AsyncSession, Depends(get_db)]


@router.get("", response_model=SuccessResponse[AccountListResponse])
async def get_my_accounts(current_user: CurrentUser, db: Db):
    data = await account_service.get_my_accounts(db, current_user.user_id)
    return SuccessResponse[AccountListResponse](data=data)


@router.get("/{account_id}", response_model=SuccessResponse[AccountResponse])
async def get_account(account_id: str, current_user: CurrentUser, db: Db):
    data = await account_service.get_account(db, account_id, current_user.user_id)
    return SuccessResponse[AccountResponse](data=data)


@router.get("/{account_id}/transactions", response_model=SuccessResponse[list[TransactionResponse]])
async def get_transactions(
    account_id: str,
    current_user: CurrentUser,
    db: Db,
    query: Annotated[TransactionQuery, Query()],
):
    data = await account_service.get_transactions(db, account_id, current_user.user_id, query)
    return SuccessResponse[list[TransactionResponse]](data=data)


@router.patch(
    "/{account_id}",
    response_model=SuccessResponse[AccountResponse],
    responses=error_responses(400, 409),
)
async def rename_account(
    account_id: str,
    data: AccountUpdate,
    request: Request,
    current_user: CurrentUser,
    key: Annotated[str, Depends(require_idempotency_key)],
    db: Db,
):
    result = await run_idempotent(
        db,
        user_id=current_user.user_id,
        key=key,
        request_hash=request_fingerprint(request, data),
        work=lambda s: account_service.rename(s, account_id, current_user.user_id, data),
    )
    return result.to_response()
