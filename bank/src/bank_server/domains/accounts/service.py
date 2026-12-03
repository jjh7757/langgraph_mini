from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.exceptions import ConflictException, ForbiddenException, NotFoundException
from bank_server.core.responses import SuccessResponse
from bank_server.domains.accounts.models import Account
from bank_server.domains.accounts.repository import account_repository
from bank_server.domains.accounts.schemas import (
    AccountListResponse,
    AccountResponse,
    AccountUpdate,
    TransactionQuery,
    TransactionResponse,
)


def account_not_found(account_id: str) -> NotFoundException:
    return NotFoundException(f"계좌를 찾을 수 없습니다: {account_id}", code="ACCOUNT_NOT_FOUND")


def account_forbidden(account_id: str) -> ForbiddenException:
    return ForbiddenException(f"본인 계좌가 아닙니다: {account_id}", code="ACCOUNT_FORBIDDEN")


def ensure_owner(account: Account | None, account_id: str, user_id: str) -> Account:
    if account is None:
        raise account_not_found(account_id)
    if account.user_id != user_id:
        raise account_forbidden(account_id)
    return account


class AccountService:
    async def get_my_accounts(self, db: AsyncSession, user_id: str) -> AccountListResponse:
        accounts = await account_repository.find_by_user_id(db, user_id)
        return AccountListResponse(
            accounts=[AccountResponse.model_validate(a) for a in accounts],
            total_balance=sum(a.balance for a in accounts),
        )

    async def get_account(self, db: AsyncSession, account_id: str, user_id: str) -> AccountResponse:
        account = await account_repository.find_by_id(db, account_id)
        return AccountResponse.model_validate(ensure_owner(account, account_id, user_id))

    async def get_transactions(
        self, db: AsyncSession, account_id: str, user_id: str, query: TransactionQuery
    ) -> list[TransactionResponse]:
        ensure_owner(await account_repository.find_by_id(db, account_id), account_id, user_id)
        rows = await account_repository.find_transactions(db, account_id, query)
        return [TransactionResponse.from_model(tx) for tx in rows]

    async def rename(
        self, db: AsyncSession, account_id: str, user_id: str, data: AccountUpdate
    ) -> SuccessResponse[AccountResponse]:
        """원본 DefaultAccountManageService.rename_account: 같은 소유자의 다른 계좌와 별명이
        같으면 거절. 이미 트랜잭션 안에서 불린다(run_idempotent)."""
        account = ensure_owner(
            await account_repository.lock_one(db, account_id), account_id, user_id
        )
        same = await account_repository.find_by_user_and_nickname(db, user_id, data.nickname)
        if same is not None and same.account_id != account.account_id:
            raise ConflictException(
                f"이미 같은 별명의 계좌가 있습니다: {data.nickname}", code="DUPLICATE_NICKNAME"
            )
        account.nickname = data.nickname
        await db.flush()
        return SuccessResponse[AccountResponse](
            data=AccountResponse.model_validate(account), message="계좌 별명을 바꿨습니다."
        )


account_service = AccountService()
