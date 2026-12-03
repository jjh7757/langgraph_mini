from datetime import date, datetime
from enum import Enum

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from bank_server.core.database import Base


class BillStatus(Enum):
    UNPAID = "미납"
    PAID = "납부완료"


class Bill(Base):
    """청구서. 계좌에 묶여 있지 않고 납부할 때 출금 계좌를 고른다(원본과 같음).
    납기가 지나도 연체료 없이 그대로 낼 수 있다."""

    __tablename__ = "bills"
    __table_args__ = (CheckConstraint("amount > 0", name="ck_bills_amount_positive"),)

    bill_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default=BillStatus.UNPAID.name
    )  # BillStatus.name
    paid_account_id: Mapped[str | None] = mapped_column(ForeignKey("accounts.account_id"))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
