from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.database import get_db
from bank_server.core.dependencies import CurrentUser
from bank_server.core.idempotency import request_fingerprint, require_idempotency_key, run_idempotent
from bank_server.core.responses import SuccessResponse, error_responses
from bank_server.domains.cards.schemas import (
    CardResponse,
    ReissueCreate,
    ReissueRequestResponse,
    ReissueUpdate,
)
from bank_server.domains.cards.service import card_service

router = APIRouter(prefix="/cards", tags=["cards"], responses=error_responses(401, 403, 404, 422))
reissue_router = APIRouter(
    prefix="/reissue-requests", tags=["cards"], responses=error_responses(401, 403, 404, 422)
)
Db = Annotated[AsyncSession, Depends(get_db)]
IdemKey = Annotated[str, Depends(require_idempotency_key)]
_MUTATION_ERRORS = error_responses(400, 409)


@router.get("", response_model=SuccessResponse[list[CardResponse]])
async def get_my_cards(current_user: CurrentUser, db: Db):
    return SuccessResponse[list[CardResponse]](
        data=await card_service.get_my_cards(db, current_user.user_id)
    )


@router.get("/{card_id}", response_model=SuccessResponse[CardResponse])
async def get_card(card_id: str, current_user: CurrentUser, db: Db):
    return SuccessResponse[CardResponse](
        data=await card_service.get_card(db, card_id, current_user.user_id)
    )


async def _status_change(method, card_id: str, request: Request, user_id: str, key: str, db):
    result = await run_idempotent(
        db,
        user_id=user_id,
        key=key,
        request_hash=request_fingerprint(request, None),
        work=lambda s: method(s, card_id, user_id),
    )
    return result.to_response()


@router.post("/{card_id}/lock", response_model=SuccessResponse[CardResponse], responses=_MUTATION_ERRORS)
async def lock_card(card_id: str, request: Request, current_user: CurrentUser, key: IdemKey, db: Db):
    return await _status_change(card_service.lock, card_id, request, current_user.user_id, key, db)


@router.post(
    "/{card_id}/unlock", response_model=SuccessResponse[CardResponse], responses=_MUTATION_ERRORS
)
async def unlock_card(card_id: str, request: Request, current_user: CurrentUser, key: IdemKey, db: Db):
    return await _status_change(card_service.unlock, card_id, request, current_user.user_id, key, db)


@router.post(
    "/{card_id}/report-lost",
    response_model=SuccessResponse[CardResponse],
    responses=_MUTATION_ERRORS,
)
async def report_lost(card_id: str, request: Request, current_user: CurrentUser, key: IdemKey, db: Db):
    return await _status_change(
        card_service.report_lost, card_id, request, current_user.user_id, key, db
    )


@router.post(
    "/{card_id}/reissue",
    response_model=SuccessResponse[ReissueRequestResponse],
    status_code=status.HTTP_201_CREATED,
    responses=_MUTATION_ERRORS,
)
async def request_reissue(
    card_id: str,
    data: ReissueCreate,
    request: Request,
    current_user: CurrentUser,
    key: IdemKey,
    db: Db,
):
    result = await run_idempotent(
        db,
        user_id=current_user.user_id,
        key=key,
        request_hash=request_fingerprint(request, data),
        work=lambda s: card_service.request_reissue(s, card_id, current_user.user_id, data),
        success_status=status.HTTP_201_CREATED,
    )
    return result.to_response()


@router.get(
    "/{card_id}/reissue-requests", response_model=SuccessResponse[list[ReissueRequestResponse]]
)
async def get_reissue_requests(card_id: str, current_user: CurrentUser, db: Db):
    return SuccessResponse[list[ReissueRequestResponse]](
        data=await card_service.get_reissue_requests_by_card(db, card_id, current_user.user_id)
    )


@reissue_router.get("/{request_id}", response_model=SuccessResponse[ReissueRequestResponse])
async def get_reissue_request(request_id: str, current_user: CurrentUser, db: Db):
    return SuccessResponse[ReissueRequestResponse](
        data=await card_service.get_reissue_request(db, request_id, current_user.user_id)
    )


@reissue_router.patch(
    "/{request_id}", response_model=SuccessResponse[ReissueRequestResponse], responses=_MUTATION_ERRORS
)
async def change_delivery_address(
    request_id: str,
    data: ReissueUpdate,
    request: Request,
    current_user: CurrentUser,
    key: IdemKey,
    db: Db,
):
    result = await run_idempotent(
        db,
        user_id=current_user.user_id,
        key=key,
        request_hash=request_fingerprint(request, data),
        work=lambda s: card_service.change_delivery_address(
            s, request_id, current_user.user_id, data
        ),
    )
    return result.to_response()


@reissue_router.post(
    "/{request_id}/cancel",
    response_model=SuccessResponse[ReissueRequestResponse],
    responses=_MUTATION_ERRORS,
)
async def cancel_reissue_request(
    request_id: str, request: Request, current_user: CurrentUser, key: IdemKey, db: Db
):
    result = await run_idempotent(
        db,
        user_id=current_user.user_id,
        key=key,
        request_hash=request_fingerprint(request, None),
        work=lambda s: card_service.cancel_reissue_request(s, request_id, current_user.user_id),
    )
    return result.to_response()
