"""다른 은행 이체(허브 경유) 테이블 셋.

- internal_accounts: 은행 내부 계정(사용자에게 안 보임). 지금은 "타행 송금 중간 계정" 하나.
  사용자 계좌에서 출금한 돈은 허브 결과가 나올 때까지 여기 머문다(SPEC 6절 3).
  accounts 표와 따로 둔 이유: 사용자 계좌 목록 · 시험 스냅숏(모든 계좌 잔액)에 섞이지 않게.
- interbank_transfers: 이 은행이 보낸 다른 은행 이체 한 건 = 허브 transfer_id 한 개.
- interbank_received: 허브가 보낸 입금(SPEC 4.2). transfer_id UNIQUE 로 입금 멱등.

잠금 순서(교착 없음): 사용자 계좌(account_id 정렬) → 중간 계정 → interbank_transfers 행.
"""

from datetime import datetime
from enum import Enum

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from bank_server.core.database import Base

SUSPENSE_CODE = "INTERBANK_SUSPENSE"  # 타행 송금 중간 계정
SUSPENSE_NAME = "타행 송금 중간 계정"


class InterbankStatus(Enum):
    """보내는 쪽 상태. 넘어가는 조건은 bank/README.md "상태 표"."""

    SENDING = "보내는 중"  # 출금 커밋됨, 허브에 보냈는지 아직 모름(보내기 직전 · 보내는 중 · 그 사이 죽음)
    PENDING = "처리 중"  # 허브에 보냈지만 결과를 모름(202 · status 없는 4xx · 5xx · 타임아웃 · 서명 틀림)
    COMPLETED = "완료"  # 허브 COMPLETED → 중간 계정 차감
    FAILED = "실패"  # 허브 본문 status FAILED → 사용자 계좌로 되돌림

    @property
    def is_open(self) -> bool:
        return self in (InterbankStatus.SENDING, InterbankStatus.PENDING)


OPEN_STATUSES = [InterbankStatus.SENDING.name, InterbankStatus.PENDING.name]


class InternalAccount(Base):
    __tablename__ = "internal_accounts"
    __table_args__ = (CheckConstraint("balance >= 0", name="ck_internal_accounts_balance_non_negative"),)

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    balance: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class InterbankTransfer(Base):
    __tablename__ = "interbank_transfers"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_interbank_transfers_amount_positive"),
        Index("ix_interbank_transfers_open", "status", "next_check_at"),
        Index("ix_interbank_transfers_from_created", "from_account_id", "created_at"),
    )

    transfer_id: Mapped[str] = mapped_column(String(36), primary_key=True)  # 소문자 UUID v4 = 허브 transfer_id
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)  # 이 이체를 만든 요청의 키(D1)
    from_account_id: Mapped[str] = mapped_column(ForeignKey("accounts.account_id"), nullable=False)
    from_account_number: Mapped[str] = mapped_column(String(20), nullable=False)
    sender_name: Mapped[str] = mapped_column(String(50), nullable=False)
    to_bank: Mapped[str] = mapped_column(String(3), nullable=False)
    to_account: Mapped[str] = mapped_column(String(50), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    memo: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    expected_holder_name: Mapped[str] = mapped_column(String(50), nullable=False)  # 승인 카드에 보인 이름(D3)
    holder_name: Mapped[str | None] = mapped_column(String(50))  # 허브가 알려 준 실제 예금주
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=InterbankStatus.SENDING.name)
    fail_code: Mapped[str | None] = mapped_column(String(40))
    fail_message: Mapped[str | None] = mapped_column(String(300))
    hub_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 허브 POST 보낸 횟수
    needs_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # 30분 넘게 모름
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InterbankReceived(Base):
    __tablename__ = "interbank_received"
    __table_args__ = (CheckConstraint("amount > 0", name="ck_interbank_received_amount_positive"),)

    transfer_id: Mapped[str] = mapped_column(String(64), primary_key=True)  # 허브 transfer_id (UNIQUE = 입금 멱등)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.account_id"), nullable=False)
    to_account: Mapped[str] = mapped_column(String(50), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    from_bank: Mapped[str] = mapped_column(String(3), nullable=False)
    from_bank_name: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    from_account: Mapped[str] = mapped_column(String(50), nullable=False)
    sender_name: Mapped[str] = mapped_column(String(50), nullable=False)
    memo: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    holder_name: Mapped[str] = mapped_column(String(50), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
