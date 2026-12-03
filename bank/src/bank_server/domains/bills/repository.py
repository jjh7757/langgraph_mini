from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.domains.bills.models import Bill


class BillRepository:
    async def find_by_id(self, db: AsyncSession, bill_id: str) -> Bill | None:
        return await db.get(Bill, bill_id)

    async def find_by_user_id(
        self, db: AsyncSession, user_id: str, status: str | None = None
    ) -> list[Bill]:
        stmt = select(Bill).where(Bill.user_id == user_id)
        if status is not None:
            stmt = stmt.where(Bill.status == status)
        rows = await db.scalars(stmt.order_by(Bill.due_date, Bill.bill_id))
        return list(rows)

    async def find_many(self, db: AsyncSession, bill_ids: Iterable[str]) -> dict[str, Bill]:
        rows = await db.scalars(select(Bill).where(Bill.bill_id.in_(list(bill_ids))))
        return {b.bill_id: b for b in rows}

    async def lock_many(self, db: AsyncSession, bill_ids: Iterable[str]) -> dict[str, Bill]:
        """청구서는 계좌를 잠근 다음에, bill_id 정렬 순서로 잠근다(모든 납부가 같은 순서)."""
        locked: dict[str, Bill] = {}
        for bill_id in sorted(set(bill_ids)):
            bill = await db.scalar(
                select(Bill)
                .where(Bill.bill_id == bill_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if bill is not None:
                locked[bill_id] = bill
        return locked


bill_repository = BillRepository()
