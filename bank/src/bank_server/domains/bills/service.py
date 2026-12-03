"""청구서 서비스. 원본 규칙: langgraph_mini billing/services/{query,pay}.py.

단건(pay)과 일괄(pay-all)의 "이미 낸 건" 처리가 다른 것은 원본의 의도된 차이:
  - 단건: 이미 PAID 면 409 BILL_ALREADY_PAID (다시 처리하지 않음)
  - 일괄: 이미 PAID 인 건은 오류가 아니라 COMPLETED(already_paid) 로 보고 다음 건 계속
일괄 납부는 납기 빠른 순(같으면 bill_id 순), 잔액이 모자란 건은 FAILED 로 건너뛰고 계속.
잠금 순서: 출금 계좌 → 청구서들(bill_id 정렬). 이체와 같은 "계좌 먼저" 규칙이라 교착이 없다.
"""

from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.exceptions import (
    BadRequestException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from bank_server.core.responses import SuccessResponse
from bank_server.domains.accounts.models import Account, Transaction, TransactionType
from bank_server.domains.accounts.repository import account_repository
from bank_server.domains.accounts.service import ensure_owner
from bank_server.domains.bills.models import Bill, BillStatus
from bank_server.domains.bills.repository import bill_repository
from bank_server.domains.bills.schemas import (
    BillPay,
    BillPayAll,
    BillPayAllResponse,
    BillPayAttempt,
    BillPayResponse,
    BillResponse,
)


def _ensure_bill_owner(bill: Bill | None, bill_id: str, user_id: str) -> Bill:
    if bill is None:
        raise NotFoundException(f"청구서를 찾을 수 없습니다: {bill_id}", code="BILL_NOT_FOUND")
    if bill.user_id != user_id:
        raise ForbiddenException(f"본인 청구서가 아닙니다: {bill_id}", code="BILL_FORBIDDEN")
    return bill


class BillService:
    async def get_bills(self, db: AsyncSession, user_id: str, status: str | None) -> list[BillResponse]:
        bills = await bill_repository.find_by_user_id(db, user_id, status)
        return [BillResponse.from_model(b) for b in bills]

    async def get_bill(self, db: AsyncSession, bill_id: str, user_id: str) -> BillResponse:
        """청구서 한 건(없음 404 · 남의 것 403). 에이전트의 승인 전 소유권 확인용."""
        bill = _ensure_bill_owner(await bill_repository.find_by_id(db, bill_id), bill_id, user_id)
        return BillResponse.from_model(bill)

    async def pay(
        self, db: AsyncSession, bill_id: str, user_id: str, data: BillPay
    ) -> SuccessResponse[BillPayResponse]:
        _ensure_bill_owner(await bill_repository.find_by_id(db, bill_id), bill_id, user_id)
        account = ensure_owner(
            await account_repository.lock_one(db, data.account_id), data.account_id, user_id
        )
        bill = (await bill_repository.lock_many(db, [bill_id]))[bill_id]
        if bill.status == BillStatus.PAID.name:
            raise ConflictException(f"이미 납부한 청구서입니다: {bill_id}", code="BILL_ALREADY_PAID")
        if bill.amount > account.balance:
            raise BadRequestException(
                f"잔액이 부족합니다. (잔액 {account.balance:,}원, 청구 {bill.amount:,}원)",
                code="INSUFFICIENT_BALANCE",
            )
        transaction = await self._pay_one(db, account, bill)
        return SuccessResponse[BillPayResponse](
            data=BillPayResponse(
                bill=BillResponse.from_model(bill),
                account_id=account.account_id,
                balance_after=account.balance,
                transaction_id=transaction.transaction_id,
            ),
            message=f"{bill.name} {bill.amount:,}원을 납부했습니다.",
        )

    async def pay_all(
        self, db: AsyncSession, user_id: str, data: BillPayAll
    ) -> SuccessResponse[BillPayAllResponse]:
        # 1) 대상 청구서 확정 · 존재 · 소유권 검사 — 아직 아무것도 안 건드림
        if data.bill_ids is None:
            bill_ids = [
                b.bill_id
                for b in await bill_repository.find_by_user_id(db, user_id, BillStatus.UNPAID.name)
            ]
        else:
            bill_ids = list(dict.fromkeys(data.bill_ids))  # 순서 유지 중복 제거
            found = await bill_repository.find_many(db, bill_ids)
            for bill_id in bill_ids:
                _ensure_bill_owner(found.get(bill_id), bill_id, user_id)

        # 2) 잠금: 계좌 → 청구서
        account = ensure_owner(
            await account_repository.lock_one(db, data.account_id), data.account_id, user_id
        )
        locked = await bill_repository.lock_many(db, bill_ids)
        bills = sorted(
            (locked[b] for b in bill_ids if b in locked), key=lambda b: (b.due_date, b.bill_id)
        )

        # 3) 납기 빠른 순으로 한 건씩
        attempts: list[BillPayAttempt] = []
        for bill in bills:
            if bill.status == BillStatus.PAID.name:
                attempts.append(self._attempt(bill, "COMPLETED", already_paid=True))
                continue
            if bill.amount > account.balance:
                attempts.append(self._attempt(bill, "FAILED"))
                continue
            transaction = await self._pay_one(db, account, bill)
            attempts.append(self._attempt(bill, "COMPLETED", transaction=transaction))

        completed = sum(1 for a in attempts if a.outcome == "COMPLETED")
        failed = len(attempts) - completed
        return SuccessResponse[BillPayAllResponse](
            data=BillPayAllResponse(
                account_id=account.account_id,
                balance_after=account.balance,
                completed_count=completed,
                failed_count=failed,
                attempts=attempts,
            ),
            message=f"{len(attempts)}건 중 {completed}건 완료, {failed}건 잔액 부족으로 미납.",
        )

    @staticmethod
    def _attempt(
        bill: Bill,
        outcome: str,
        *,
        already_paid: bool = False,
        transaction: Transaction | None = None,
    ) -> BillPayAttempt:
        return BillPayAttempt(
            bill_id=bill.bill_id,
            name=bill.name,
            amount=bill.amount,
            due_date=bill.due_date,
            outcome=outcome,
            already_paid=already_paid,
            transaction_id=transaction.transaction_id if transaction else None,
        )

    @staticmethod
    async def _pay_one(db: AsyncSession, account: Account, bill: Bill) -> Transaction:
        """잠금 · 검사가 끝난 계좌와 청구서로 납부 처리(잔액 차감 + 상태 + 거래 내역)."""
        account.balance -= bill.amount
        bill.status = BillStatus.PAID.name
        bill.paid_account_id = account.account_id
        bill.paid_at = datetime.now(timezone.utc)
        transaction = Transaction(
            account_id=account.account_id,
            transaction_type=TransactionType.BILL_PAYMENT.name,
            amount=bill.amount,
            balance_after=account.balance,
            bill_id=bill.bill_id,
        )
        account_repository.add_transaction(db, transaction)
        await db.flush()
        return transaction


bill_service = BillService()
