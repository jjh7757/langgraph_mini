import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from bank_server.core.exceptions import ConflictException, UnauthorizedException
from bank_server.core.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from bank_server.domains.users.models import User
from bank_server.domains.users.repository import user_repository
from bank_server.domains.users.schemas import UserCreate, UserLogin

_LOGIN_ID_TAKEN = ConflictException("이미 사용 중인 아이디입니다.", code="LOGIN_ID_ALREADY_EXISTS")


class UserService:
    async def signup(self, db: AsyncSession, data: UserCreate) -> User:
        hashed_password = await run_in_threadpool(hash_password, data.password)
        try:
            async with db.begin():
                if await user_repository.find_by_login_id(db, data.login_id) is not None:
                    raise _LOGIN_ID_TAKEN
                user = User(
                    user_id=f"user-{uuid.uuid4().hex[:16]}",
                    login_id=data.login_id,
                    hashed_password=hashed_password,
                    name=data.name,
                )
                await user_repository.save(db, user)
                await db.refresh(user)
        except IntegrityError:
            # 같은 아이디로 동시에 가입한 경우: UNIQUE 가 막는다.
            raise _LOGIN_ID_TAKEN from None
        return user

    async def login(self, db: AsyncSession, data: UserLogin) -> str:
        async with db.begin():
            user = await user_repository.find_by_login_id(db, data.login_id)
            if user is None or not await run_in_threadpool(
                verify_password, data.password, user.hashed_password
            ):
                raise UnauthorizedException(
                    "아이디 또는 비밀번호가 올바르지 않습니다.", code="INVALID_CREDENTIALS"
                )
            user_id = user.user_id
        return create_access_token(user_id)

    async def get_current_user(self, db: AsyncSession, token: str) -> User:
        user_id = decode_access_token(token)
        user = await user_repository.find_by_id(db, user_id)
        if user is None:
            raise UnauthorizedException("유효하지 않거나 만료된 토큰입니다.", code="INVALID_TOKEN")
        return user


user_service = UserService()
