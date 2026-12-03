from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field

from bank_server.domains.transfers.schemas import AccountId, Amount

BankCode = Annotated[str, Field(pattern=r"^\d{3}$")]
AccountNumber = Annotated[str, Field(min_length=1, max_length=50)]
HolderName = Annotated[str, Field(min_length=1, max_length=50)]


class InquiryRequest(BaseModel):
    """POST /v1/interbank/inquiry — 받는 사람 이름 조회(허브 3.2). 돈은 움직이지 않는다."""

    to_bank: BankCode
    to_account: AccountNumber


class InquiryResponse(BaseModel):
    to_bank: str
    to_account: str
    holder_name: str


class InterbankTransferCreate(BaseModel):
    """POST /v1/interbank/transfers — 다른 은행으로 보내기(SPEC 6절 순서).
    expected_holder_name: 승인 카드에 보인 받는 사람 이름(D3). 보내기 직전 수취 조회 결과와 다르면 409 HOLDER_CHANGED."""

    from_account_id: AccountId
    to_bank: BankCode
    to_account: AccountNumber
    amount: Amount
    expected_holder_name: HolderName
    memo: Annotated[str, Field(max_length=100)] = ""


class InterbankTransferResponse(BaseModel):
    transfer_id: str  # 허브 transfer_id(소문자 UUID v4)
    status: str  # SENDING · PENDING · COMPLETED · FAILED
    status_label: str  # 보내는 중 · 처리 중 · 완료 · 실패
    from_account_id: str
    to_bank: str
    to_account: str
    amount: int
    holder_name: str | None  # 허브가 알려 준 예금주(완료 때), 없으면 승인 때 이름
    expected_holder_name: str
    memo: str
    fail_code: str | None
    fail_message: str | None
    refunded: bool  # FAILED 면 True(출금을 사용자 계좌로 되돌림)
    needs_review: bool  # 30분 넘게 결과를 모름 — 허브 관리자 확인 필요
    created_at: datetime
    finished_at: datetime | None
