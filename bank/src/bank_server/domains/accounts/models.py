from datetime import datetime
from enum import Enum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from bank_server.core.database import Base

DEFAULT_PER_TRANSFER_LIMIT = 10_000_000  # 1회 1천만 원
DEFAULT_DAILY_TRANSFER_LIMIT = 50_000_000  # 1일 5천만 원
# 계좌번호(허브 · 다른 은행이 쓰는 식별자). 시드 계좌는 seed.py 가 `901-0001-01` 꼴로 정해 넣고,
# 그 밖(가입 · 시험이 만든 계좌)은 DB 시퀀스로 `901-9xxxxxxx` 를 받는다(마이그레이션 0002).
ACCOUNT_NUMBER_DEFAULT = text("'901-9' || lpad(nextval('account_number_seq')::text, 7, '0')")


class TransactionType(Enum):
    """langgraph_mini account.domain.TransactionType 과 같은 네 가지. 값은 한국어 표시."""

    TRANSFER_OUT = "이체출금"
    TRANSFER_IN = "이체입금"
    CARD_PAYMENT = "카드결제"
    BILL_PAYMENT = "청구서납부"


class Account(Base):
    """입출금 계좌. 잔액은 원 단위 정수, DB CHECK 로도 음수를 막는다."""

    __tablename__ = "accounts"
    __table_args__ = (
        CheckConstraint("balance >= 0", name="ck_accounts_balance_non_negative"),
        CheckConstraint("per_transfer_limit > 0", name="ck_accounts_per_transfer_limit_positive"),
        CheckConstraint("daily_transfer_limit > 0", name="ck_accounts_daily_limit_positive"),
        UniqueConstraint("user_id", "nickname", name="uq_accounts_user_nickname"),
    )

    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 허브 · 다른 은행이 부르는 계좌번호(UNIQUE). 내부 식별자 account_id 는 그대로 둔다.
    account_number: Mapped[str] = mapped_column(
        String(20), unique=True, nullable=False, server_default=ACCOUNT_NUMBER_DEFAULT
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), nullable=False, index=True)
    nickname: Mapped[str] = mapped_column(String(20), nullable=False)
    balance: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    per_transfer_limit: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=DEFAULT_PER_TRANSFER_LIMIT
    )
    daily_transfer_limit: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=DEFAULT_DAILY_TRANSFER_LIMIT
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Transaction(Base):
    """거래 내역 한 줄. 이체 한 건은 계좌별로 TRANSFER_OUT / TRANSFER_IN 두 줄."""

    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_transactions_amount_positive"),
        CheckConstraint("balance_after >= 0", name="ck_transactions_balance_after_non_negative"),
        Index("ix_transactions_account_created", "account_id", "created_at"),
    )

    transaction_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.account_id"), nullable=False)
    transaction_type: Mapped[str] = mapped_column(String(20), nullable=False)  # TransactionType.name
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_after: Mapped[int] = mapped_column(BigInteger, nullable=False)  # 이 거래 직후 잔액
    counterpart_account_id: Mapped[str | None] = mapped_column(String(64))
    transfer_id: Mapped[str | None] = mapped_column(ForeignKey("transfers.transfer_id"))
    # 다른 은행 이체(보냄 · 되돌림 · 받음)의 허브 transfer_id. 은행 안 이체는 NULL.
    interbank_transfer_id: Mapped[str | None] = mapped_column(String(36), index=True)
    card_id: Mapped[str | None] = mapped_column(String(64))
    bill_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
