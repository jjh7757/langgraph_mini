from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.database import get_db
from bank_server.core.dependencies import get_current_user
from bank_server.core.responses import SuccessResponse, error_responses
from bank_server.domains.users.schemas import TokenResponse, UserCreate, UserLogin, UserResponse
from bank_server.domains.users.service import user_service

router = APIRouter(prefix="/users", tags=["users"], responses=error_responses(422))


@router.post(
    "/signup",
    response_model=SuccessResponse[UserResponse],
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(409),
)
async def signup(data: UserCreate, db: Annotated[AsyncSession, Depends(get_db)]):
    user = await user_service.signup(db, data)
    return SuccessResponse[UserResponse](
        data=UserResponse.model_validate(user), message="회원가입이 완료되었습니다."
    )


@router.post(
    "/login", response_model=SuccessResponse[TokenResponse], responses=error_responses(401)
)
async def login(data: UserLogin, db: Annotated[AsyncSession, Depends(get_db)], response: Response):
    access_token = await user_service.login(db, data)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return SuccessResponse[TokenResponse](data=TokenResponse(access_token=access_token))


@router.get("/me", response_model=SuccessResponse[UserResponse], responses=error_responses(401))
async def get_me(current_user: Annotated[UserResponse, Depends(get_current_user)]):
    return SuccessResponse[UserResponse](data=current_user)
