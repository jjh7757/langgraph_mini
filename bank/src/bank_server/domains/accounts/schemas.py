from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from bank_server.domains.accounts.models import TransactionType

TransactionTypeName = Literal["TRANSFER_OUT", "TRANSFER_IN", "CARD_PAYMENT", "BILL_PAYMENT"]


class AccountResponse(BaseModel):
    account_id: str
    account_number: str  # 다른 은행에서 이 계좌로 보낼 때 쓰는 번호(3단계)
    nickname: str
    balance: int
    per_transfer_limit: int
    daily_transfer_limit: int
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AccountListResponse(BaseModel):
    accounts: list[AccountResponse]
    total_balance: int  # 에이전트 get_my_total_balance 대응


class AccountUpdate(BaseModel):
    """PATCH /accounts/{id} — 별명 변경. 앞뒤 공백을 뺀 뒤 1~20자(원본 Account.rename 규칙)."""

    nickname: str

    @field_validator("nickname")
    @classmethod
    def _strip_and_check(cls, value: str) -> str:
        value = value.strip()
        if not 1 <= len(value) <= 20:
            raise ValueError("별명은 앞뒤 공백을 뺀 뒤 1~20자여야 합니다.")
        return value


class TransactionResponse(BaseModel):
    transaction_id: int
    account_id: str
    transaction_type: TransactionTypeName
    transaction_type_label: str
    amount: int
    balance_after: int
    counterpart_account_id: str | None
    transfer_id: str | None
    card_id: str | None
    bill_id: str | None
    created_at: datetime

    @classmethod
    def from_model(cls, tx) -> "TransactionResponse":
        return cls(
            transaction_id=tx.transaction_id,
            account_id=tx.account_id,
            transaction_type=tx.transaction_type,
            transaction_type_label=TransactionType[tx.transaction_type].value,
            amount=tx.amount,
            balance_after=tx.balance_after,
            counterpart_account_id=tx.counterpart_account_id,
            transfer_id=tx.transfer_id,
            card_id=tx.card_id,
            bill_id=tx.bill_id,
            created_at=tx.created_at,
        )


class TransactionQuery(BaseModel):
    """GET /accounts/{id}/transactions 필터. 전부 선택, 날짜는 한국 시각 기준 포함 범위."""

    start_date: date | None = None
    end_date: date | None = None
    min_amount: int | None = Field(default=None, ge=0)
    max_amount: int | None = Field(default=None, ge=0)
    transaction_type: TransactionTypeName | None = None
