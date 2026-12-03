from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.timeutil import kst_day_start
from bank_server.domains.accounts.models import Account, Transaction
from bank_server.domains.accounts.schemas import TransactionQuery


class AccountRepository:
    async def find_by_id(self, db: AsyncSession, account_id: str) -> Account | None:
        return await db.get(Account, account_id)

    async def find_by_user_id(self, db: AsyncSession, user_id: str) -> list[Account]:
        rows = await db.scalars(
            select(Account).where(Account.user_id == user_id).order_by(Account.account_id)
        )
        return list(rows)

    async def lock_many(self, db: AsyncSession, account_ids: Iterable[str]) -> dict[str, Account]:
        """계좌들을 SELECT ... FOR UPDATE 로 잠근다. 반드시 account_id 정렬 순서로 한 행씩 —
        모든 돈 이동이 같은 순서로 잠그므로 A→B 와 B→A 가 엇갈려 교착하지 않는다.
        없는 id 는 결과 dict 에 빠진다(호출한 쪽이 404 처리)."""
        locked: dict[str, Account] = {}
        for account_id in sorted(set(account_ids)):
            account = await db.scalar(
                select(Account)
                .where(Account.account_id == account_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if account is not None:
                locked[account_id] = account
        return locked

    async def lock_one(self, db: AsyncSession, account_id: str) -> Account | None:
        return (await self.lock_many(db, [account_id])).get(account_id)

    async def find_by_user_and_nickname(
        self, db: AsyncSession, user_id: str, nickname: str
    ) -> Account | None:
        return await db.scalar(
            select(Account).where(Account.user_id == user_id, Account.nickname == nickname)
        )

    def add_transaction(self, db: AsyncSession, transaction: Transaction) -> None:
        db.add(transaction)

    async def find_transactions(
        self, db: AsyncSession, account_id: str, query: TransactionQuery
    ) -> list[Transaction]:
        stmt = select(Transaction).where(Transaction.account_id == account_id)
        if query.start_date is not None:
            stmt = stmt.where(Transaction.created_at >= kst_day_start(query.start_date))
        if query.end_date is not None:
            end_exclusive: datetime = kst_day_start(query.end_date) + timedelta(days=1)
            stmt = stmt.where(Transaction.created_at < end_exclusive)
        if query.min_amount is not None:
            stmt = stmt.where(Transaction.amount >= query.min_amount)
        if query.max_amount is not None:
            stmt = stmt.where(Transaction.amount <= query.max_amount)
        if query.transaction_type is not None:
            stmt = stmt.where(Transaction.transaction_type == query.transaction_type)
        stmt = stmt.order_by(Transaction.created_at.desc(), Transaction.transaction_id.desc())
        return list(await db.scalars(stmt))

    async def count_transactions(self, db: AsyncSession, account_id: str) -> int:
        return await db.scalar(
            select(func.count()).select_from(Transaction).where(Transaction.account_id == account_id)
        ) or 0


account_repository = AccountRepository()
