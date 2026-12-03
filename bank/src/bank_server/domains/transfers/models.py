from datetime import datetime
from enum import Enum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from bank_server.core.database import Base


class TransferKind(Enum):
    INTERNAL = "INTERNAL"  # 같은 은행(901) 안 이체 — 지금 구현한 것
    INTERBANK = "INTERBANK"  # 다른 은행 이체 — 3단계(clearing-hub)에서 붙일 자리, 아직 없음


class TransferStatus(Enum):
    COMPLETED = "COMPLETED"  # 완료(은행 안 이체는 한 트랜잭션이라 바로 완료)
    # 아래는 3단계 다른 은행 이체용으로 열어 둔 값. 지금은 쓰지 않는다.
    SENT = "SENT"  # 허브로 보냄
    PENDING = "PENDING"  # 처리 중(허브 응답 대기 · 재확인)
    FAILED = "FAILED"  # 실패(출금 되돌림)


class Transfer(Base):
    """이체 한 건(은행 안 이체는 출금 · 입금이 같은 트랜잭션). 분할 이체는 받는 계좌마다 한 줄,
    같은 split_group_id 로 묶는다."""

    __tablename__ = "transfers"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_transfers_amount_positive"),
        CheckConstraint(
            "kind <> 'INTERNAL' OR to_account_id IS NOT NULL",
            name="ck_transfers_internal_has_to_account",
        ),
        Index("ix_transfers_from_created", "from_account_id", "created_at"),
    )

    transfer_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), nullable=False)  # 요청자
    kind: Mapped[str] = mapped_column(String(20), nullable=False, default=TransferKind.INTERNAL.value)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=TransferStatus.COMPLETED.value
    )
    from_account_id: Mapped[str] = mapped_column(ForeignKey("accounts.account_id"), nullable=False)
    # 은행 안 이체면 받는 계좌 FK. 다른 은행 이체면 NULL 이고 아래 두 칸을 쓴다(3단계).
    to_account_id: Mapped[str | None] = mapped_column(ForeignKey("accounts.account_id"))
    to_bank_code: Mapped[str] = mapped_column(String(3), nullable=False, default="901")
    to_account_number: Mapped[str | None] = mapped_column(String(32))
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    split_group_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
