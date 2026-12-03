from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.domains.transfers.models import Transfer, TransferStatus

# 1일 한도에 들어가는 상태: 실패(되돌림)만 뺀다.
_COUNTED_STATUSES = [s.value for s in TransferStatus if s is not TransferStatus.FAILED]


class TransferRepository:
    async def save(self, db: AsyncSession, transfer: Transfer) -> Transfer:
        db.add(transfer)
        await db.flush()
        return transfer

    async def sum_sent_since(self, db: AsyncSession, from_account_id: str, since: datetime) -> int:
        """1일 한도 검사용. 출금 계좌를 잠근 뒤 부르므로 같은 계좌의 동시 이체와 엇갈리지 않는다."""
        total = await db.scalar(
            select(func.coalesce(func.sum(Transfer.amount), 0)).where(
                Transfer.from_account_id == from_account_id,
                Transfer.created_at >= since,
                Transfer.status.in_(_COUNTED_STATUSES),
            )
        )
        return int(total or 0)


transfer_repository = TransferRepository()
