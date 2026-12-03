from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field

# 금액은 원 단위 정수. strict 로 "100"·true 같은 값을 받지 않고, 0 이하는 422.
Amount = Annotated[int, Field(strict=True, gt=0, le=1_000_000_000_000)]
AccountId = Annotated[str, Field(min_length=1, max_length=64)]


class TransferCreate(BaseModel):
    """POST /transfers — 즉시 이체. expected_from_balance 를 주면 조건부 이체 실행:
    실행 시점 출금 계좌 잔액이 이 값과 다르면 409 BALANCE_CHANGED."""

    from_account_id: AccountId
    to_account_id: AccountId
    amount: Amount
    expected_from_balance: Annotated[int, Field(strict=True, ge=0)] | None = None


class SplitTarget(BaseModel):
    account_id: AccountId
    amount: Amount


class SplitTransferCreate(BaseModel):
    """POST /transfers/split — 한 계좌에서 여러 계좌로. 전부 되거나 하나도 안 된다."""

    from_account_id: AccountId
    targets: list[SplitTarget] = Field(min_length=1, max_length=50)


class TransferResponse(BaseModel):
    transfer_id: str
    from_account_id: str
    to_account_id: str
    amount: int
    status: str
    from_balance_after: int  # 받는 계좌 잔액은 남의 것일 수 있어 내보내지 않는다
    created_at: datetime


class SplitTransferItem(BaseModel):
    transfer_id: str
    to_account_id: str
    amount: int
    status: str


class SplitTransferResponse(BaseModel):
    split_group_id: str
    from_account_id: str
    total_amount: int
    from_balance_after: int
    transfers: list[SplitTransferItem]
    created_at: datetime


class RecipientInquiry(BaseModel):
    """POST /transfers/inquiry — 같은 은행 계좌번호 → 받는 사람(6단계). 돈은 움직이지 않는다. 남의 계좌 목록은 주지 않는다
    (번호를 알아야 그 한 계좌의 이름 · id 를 받는다 — 다른 은행 수취 조회와 같은 원칙)."""

    to_account: Annotated[str, Field(min_length=1, max_length=50)]


class RecipientResponse(BaseModel):
    account_id: str  # 같은 은행 이체(POST /transfers)의 to_account_id 에 넣을 값
    account_number: str
    holder_name: str
