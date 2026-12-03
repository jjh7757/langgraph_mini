from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from bank_server.domains.bills.models import Bill, BillStatus

BillId = Annotated[str, Field(min_length=1, max_length=64)]


class BillResponse(BaseModel):
    bill_id: str
    name: str
    amount: int
    due_date: date
    status: Literal["UNPAID", "PAID"]
    status_label: str
    paid_account_id: str | None
    paid_at: datetime | None

    @classmethod
    def from_model(cls, bill: Bill) -> "BillResponse":
        return cls(
            bill_id=bill.bill_id,
            name=bill.name,
            amount=bill.amount,
            due_date=bill.due_date,
            status=bill.status,
            status_label=BillStatus[bill.status].value,
            paid_account_id=bill.paid_account_id,
            paid_at=bill.paid_at,
        )


class BillPay(BaseModel):
    """POST /bills/{id}/pay — 출금 계좌."""

    account_id: Annotated[str, Field(min_length=1, max_length=64)]


class BillPayAll(BaseModel):
    """POST /bills/pay-all. bill_ids 를 빼면 내 미납 청구서 전부."""

    account_id: Annotated[str, Field(min_length=1, max_length=64)]
    bill_ids: list[BillId] | None = Field(default=None, min_length=1, max_length=100)


class BillPayResponse(BaseModel):
    bill: BillResponse
    account_id: str
    balance_after: int
    transaction_id: int


class BillPayAttempt(BaseModel):
    bill_id: str
    name: str
    amount: int
    due_date: date
    outcome: Literal["COMPLETED", "FAILED"]  # FAILED = 잔액 부족, 미납 그대로
    already_paid: bool  # 이미 낸 건이라 다시 처리하지 않고 COMPLETED 로 본 경우
    transaction_id: int | None


class BillPayAllResponse(BaseModel):
    account_id: str
    balance_after: int
    completed_count: int
    failed_count: int
    attempts: list[BillPayAttempt]
