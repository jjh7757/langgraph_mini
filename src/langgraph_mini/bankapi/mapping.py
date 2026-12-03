"""은행 API 값 ↔ 에이전트 도메인 값 변환을 모은 한 파일(대응표는 bank/README.md).

- 상태 · 종류 값: API 는 영문 이름(USABLE, HOME, TRANSFER_OUT …), 도메인 Enum 은 같은 이름에 한국어 값
  (CardStatus.USABLE = "사용가능") — 이름으로 바로 대응한다(Enum[name], member.name).
- 응답 → 기존 도메인 객체(Account · Transaction · Card · ReissueRequest · Bill · 납부 결과).
  LLM 이 보는 결과 모양(propose_tools._to_plain)이 통합 전과 같도록 은행에만 있는 칸(balance_after,
  transfer_id, *_label …)은 버린다.
- 오류 코드 → 기존 도메인 예외(ERROR_CODE_EXCEPTIONS). OrchestrationService.approve() 의 구조화와
  LLM 이 보는 error_type 이 통합 전과 같게 하려는 것. 대응이 없으면 BankApiError(code, message).
- 시각: 은행은 시간대가 붙은 ISO 문자열, 도메인은 시간대 없는 한국 시각(datetime.now() 와 같은 꼴).
"""

from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..account.domain import (
    Account,
    AccountNotFoundError,
    DuplicateNicknameError,
    InsufficientBalanceError,
    Transaction,
    TransactionFilter,
    TransactionType,
)
from ..account.services.transfer import AccountSelfTransferError, StaleConditionalTransferError
from ..billing.domain import Bill, BillAlreadyPaidError, BillNotFoundError, BillStatus
from ..billing.services.pay import BillPaymentAttempt, BillPaymentOutcome, BillPaymentResult
from ..card.domain import (
    Card,
    CardAlreadyLostError,
    CardKind,
    CardNotFoundError,
    CardNotLockedError,
    CardNotLostError,
    CardNotUsableError,
    CardStatus,
    DeliveryAddress,
    ReissueRequest,
    ReissueRequestAlreadyExistsError,
    ReissueRequestNotFoundError,
    ReissueRequestNotModifiableError,
    ReissueStatus,
)
from ..interbank.domain import (
    InterbankSameBankError,
    InvalidAccountNumberError,
    InterbankTransfer,
    InterbankTransferStatus,
    RecipientHolderChangedError,
    RecipientNotFoundError,
)
from ..orchestration.domain import IdempotencyConflictError, NotOwnerError
from .errors import BankApiError

KST = timezone(timedelta(hours=9), name="KST")

# ── 오류 코드 → 도메인 예외 ────────────────────────────────────────────
ERROR_CODE_EXCEPTIONS: dict[str, type[Exception]] = {
    # 계좌 · 이체
    "ACCOUNT_NOT_FOUND": AccountNotFoundError,
    "ACCOUNT_FORBIDDEN": NotOwnerError,
    "INSUFFICIENT_BALANCE": InsufficientBalanceError,
    "DUPLICATE_NICKNAME": DuplicateNicknameError,
    "SELF_TRANSFER_NOT_ALLOWED": AccountSelfTransferError,
    "BALANCE_CHANGED": StaleConditionalTransferError,
    # 카드 · 재발급
    "CARD_NOT_FOUND": CardNotFoundError,
    "CARD_FORBIDDEN": NotOwnerError,
    "CARD_NOT_USABLE": CardNotUsableError,
    "CARD_NOT_LOCKED": CardNotLockedError,
    "CARD_ALREADY_LOST": CardAlreadyLostError,
    "CARD_NOT_LOST": CardNotLostError,
    "REISSUE_REQUEST_NOT_FOUND": ReissueRequestNotFoundError,
    "REISSUE_REQUEST_FORBIDDEN": NotOwnerError,
    "REISSUE_REQUEST_ALREADY_EXISTS": ReissueRequestAlreadyExistsError,
    "REISSUE_REQUEST_NOT_MODIFIABLE": ReissueRequestNotModifiableError,
    # 청구서
    "BILL_NOT_FOUND": BillNotFoundError,
    "BILL_FORBIDDEN": NotOwnerError,
    "BILL_ALREADY_PAID": BillAlreadyPaidError,
    # 다른 은행 이체(3단계)
    "SAME_BANK": InterbankSameBankError,
    "RECIPIENT_NOT_FOUND": RecipientNotFoundError,
    "HOLDER_CHANGED": RecipientHolderChangedError,
    "INTERBANK_TRANSFER_FORBIDDEN": NotOwnerError,
    "INVALID_ACCOUNT_NUMBER": InvalidAccountNumberError,  # 6단계: 계좌번호 형식(422)
    # 멱등 키
    "IDEMPOTENCY_KEY_REUSED": IdempotencyConflictError,
    # 형식(금액 0 이하 · 별명 길이 등) — 원본 도메인은 ValueError
    "VALIDATION_ERROR": ValueError,
}


def exception_for(status_code: int, code: str, message: str) -> Exception:
    """은행 오류 응답 → 던질 예외. 코드 표에 없으면 403 은 NotOwnerError, 나머지는 BankApiError."""
    exc_type = ERROR_CODE_EXCEPTIONS.get(code)
    if exc_type is None and status_code == 403:
        exc_type = NotOwnerError
    if exc_type is None:
        return BankApiError(code, message, status_code)
    return exc_type(message)


# ── 값 변환 ──────────────────────────────────────────────────────────


def to_local_datetime(value: str | None) -> datetime:
    if value is None:
        return datetime.now()
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(KST).replace(tzinfo=None)
    return parsed


def to_account(data: dict[str, Any], owner_id: str) -> Account:
    """은행 계좌 응답에는 소유자가 없다 — 남의 계좌는 403 이라 응답이 왔다면 요청자 본인 것."""
    return Account(
        account_id=data["account_id"], owner_id=owner_id, nickname=data["nickname"], balance=data["balance"]
    )


def to_transaction(data: dict[str, Any]) -> Transaction:
    return Transaction(
        account_id=data["account_id"],
        transaction_type=TransactionType[data["transaction_type"]],
        amount=data["amount"],
        counterpart_id=data.get("counterpart_account_id"),
        card_id=data.get("card_id"),
        bill_id=data.get("bill_id"),
        created_at=to_local_datetime(data.get("created_at")),
    )


def transfer_pair(from_id: str, to_id: str, amount: int, created_at: datetime) -> list[Transaction]:
    """이체 한 건 = 계좌별 TRANSFER_OUT / TRANSFER_IN 두 줄(원본 _record_transfer 와 같은 모양).
    은행 이체 응답에는 거래 내역 줄이 없어 응답 값으로 다시 만든다."""
    return [
        Transaction(
            account_id=from_id,
            transaction_type=TransactionType.TRANSFER_OUT,
            amount=amount,
            counterpart_id=to_id,
            created_at=created_at,
        ),
        Transaction(
            account_id=to_id,
            transaction_type=TransactionType.TRANSFER_IN,
            amount=amount,
            counterpart_id=from_id,
            created_at=created_at,
        ),
    ]


def transaction_query(filter: TransactionFilter | None) -> dict[str, Any]:
    if filter is None:
        return {}
    params: dict[str, Any] = {
        "start_date": filter.start_date.isoformat() if filter.start_date else None,
        "end_date": filter.end_date.isoformat() if filter.end_date else None,
        "min_amount": filter.min_amount,
        "max_amount": filter.max_amount,
        "transaction_type": filter.transaction_type.name if filter.transaction_type else None,
    }
    return {key: value for key, value in params.items() if value is not None}


def to_card(data: dict[str, Any]) -> Card:
    return Card(
        card_id=data["card_id"],
        account_id=data["account_id"],
        name=data["name"],
        kind=CardKind[data["kind"]],
        status=CardStatus[data["status"]],
    )


def delivery_address_name(address: DeliveryAddress) -> str:
    return address.name  # 집 → HOME, 회사 → WORK


def to_reissue_request(data: dict[str, Any]) -> ReissueRequest:
    return ReissueRequest(
        request_id=data["request_id"],
        card_id=data["card_id"],
        delivery_address=DeliveryAddress[data["delivery_address"]],
        status=ReissueStatus[data["status"]],
        created_at=to_local_datetime(data.get("created_at")),
    )


def to_bill(data: dict[str, Any], owner_id: str) -> Bill:
    """은행 청구서 응답에는 소유자가 없다 — 남의 청구서는 403 이라 응답이 왔다면 요청자 본인 것."""
    return Bill(
        bill_id=data["bill_id"],
        owner_id=owner_id,
        name=data["name"],
        amount=data["amount"],
        due_date=date.fromisoformat(data["due_date"]),
        status=BillStatus[data["status"]],
    )


def to_bill_payment_result(data: dict[str, Any], owner_id: str) -> BillPaymentResult:
    bill = to_bill(data["bill"], owner_id)
    transaction = Transaction(
        account_id=data["account_id"],
        transaction_type=TransactionType.BILL_PAYMENT,
        amount=bill.amount,
        bill_id=bill.bill_id,
        created_at=to_local_datetime(data["bill"].get("paid_at")),
    )
    return BillPaymentResult(bill=bill, transaction=transaction)


def to_bill_payment_attempts(data: dict[str, Any]) -> list[BillPaymentAttempt]:
    """은행 일괄 납부 결과 → 원본 BillPaymentAttempt 목록. 이미 낸 건은 원본처럼 COMPLETED + transaction None.
    은행은 한 트랜잭션이라 UNPROCESSED(저장 실패 뒤 건)가 없다 — 실패하면 전부 롤백되어 예외로 온다."""
    created_at = datetime.now()
    attempts = []
    for item in data["attempts"]:
        transaction = None
        if item["outcome"] == "COMPLETED" and not item["already_paid"]:
            transaction = Transaction(
                account_id=data["account_id"],
                transaction_type=TransactionType.BILL_PAYMENT,
                amount=item["amount"],
                bill_id=item["bill_id"],
                created_at=created_at,
            )
        attempts.append(
            BillPaymentAttempt(
                bill_id=item["bill_id"],
                outcome=BillPaymentOutcome[item["outcome"]],
                transaction=transaction,
            )
        )
    return attempts


# ── 다른 은행 이체(3단계) ─────────────────────────────────────────────

_INTERBANK_STATUS = {
    "COMPLETED": InterbankTransferStatus.COMPLETED,
    "FAILED": InterbankTransferStatus.FAILED,
    "PENDING": InterbankTransferStatus.PENDING,
    "SENDING": InterbankTransferStatus.PENDING,  # 은행이 허브에 보냈는지 아직 모름 — 에이전트에게는 똑같이 "처리 중"
}


def to_interbank_transfer(data: dict[str, Any]) -> InterbankTransfer:
    reason = None
    if data.get("fail_code") or data.get("fail_message"):
        reason = " ".join(part for part in (data.get("fail_message"), f"({data.get('fail_code')})") if part)
    return InterbankTransfer(
        transfer_id=data["transfer_id"],
        from_id=data["from_account_id"],
        to_bank=data["to_bank"],
        to_account=data["to_account"],
        holder_name=data.get("holder_name") or data.get("expected_holder_name") or "",
        amount=data["amount"],
        status=_INTERBANK_STATUS[data["status"]],
        fail_reason=reason,
        refunded=bool(data.get("refunded")),
    )
