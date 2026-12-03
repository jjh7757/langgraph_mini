from datetime import datetime
from enum import Enum

from sqlalchemy import DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from bank_server.core.database import Base


class CardKind(Enum):
    CREDIT = "신용"
    CHECK = "체크"


class CardStatus(Enum):
    USABLE = "사용가능"
    LOCKED = "일시잠금"
    LOST = "분실정지"


class DeliveryAddress(Enum):
    HOME = "집"
    WORK = "회사"


class ReissueStatus(Enum):
    RECEIVED = "접수"
    IN_PRODUCTION = "제작중"
    COMPLETED = "완료"
    CANCELLED = "취소"


class Card(Base):
    """카드는 출금 계좌 하나에 묶이고, 소유자는 그 계좌의 소유자다(원본과 같음)."""

    __tablename__ = "cards"

    card_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.account_id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)  # CardKind.name
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default=CardStatus.USABLE.name
    )  # CardStatus.name
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ReissueRequest(Base):
    __tablename__ = "reissue_requests"
    __table_args__ = (
        # "취소되지 않은 재발급 신청은 카드당 하나" 를 DB 에서도 보장(서비스는 카드 행을 잠그고 먼저 검사).
        Index(
            "uq_reissue_requests_active_per_card",
            "card_id",
            unique=True,
            postgresql_where=text("status <> 'CANCELLED'"),
        ),
    )

    request_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    card_id: Mapped[str] = mapped_column(ForeignKey("cards.card_id"), nullable=False, index=True)
    delivery_address: Mapped[str] = mapped_column(String(10), nullable=False)  # DeliveryAddress.name
    status: Mapped[str] = mapped_column(
        String(15), nullable=False, default=ReissueStatus.RECEIVED.name
    )  # ReissueStatus.name
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
