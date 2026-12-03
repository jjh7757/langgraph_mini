"""Services Protocol 8개를 은행 API 로 구현(orchestration/actions.py 의 Services 자리에 끼운다).

저장소(find_by_id/save) 단위가 아니라 서비스 단위로 바꾼다 — 이체 · 납부 같은 "읽고-바꾸고-저장"을
에이전트 쪽에서 하면 은행의 한 트랜잭션 · 잠금 · 한도 검사를 건너뛰기 때문. 그래서 실행형은 은행 호출
한 번이고, 검증 · 실행은 은행이 한다(실패는 mapping 이 기존 도메인 예외로 되돌린다).

누구로 부르는지는 session.current_credentials(), 실행형의 Idempotency-Key 는 call_context 의 request_id
— 둘 다 OrchestrationService 가 건다. 반환값은 기존 도메인 객체(LLM 이 보는 결과 모양이 같도록).
"""

from ..account.domain import Account, Transaction, TransactionFilter, TransferCondition
from ..account.services.query import TransactionView
from ..account.services.transfer import ConditionalTransferNotNeededError, ConditionalTransferQuote
from ..billing.domain import Bill
from ..billing.services.pay import BillPaymentAttempt, BillPaymentResult
from ..card.domain import Card, DeliveryAddress, ReissueRequest
from ..interbank.domain import (
    INTERBANK_RESUME_ACTION,
    InterbankTransfer,
    InterbankTransferFailedError,
    InterbankTransferStatus,
    RecipientInfo,
    SameBankRecipient,
    in_progress,
)
from ..orchestration.call_context import bind_request_id, current_request_id
from ..orchestration.domain import InProgress
from ..orchestration.domain import NotOwnerError
from . import mapping
from .client import BankClient
from .errors import BankApiError
from .session import current_credentials


def _ensure_self(owner_id: str) -> str:
    """owner_id 로 받는 조회(get_accounts 등)는 은행에선 "토큰 사용자 것" 이다 — 다른 owner_id 로
    부르면 남의 목록 대신 내 목록이 나가므로 막는다(Orchestration 의 verify_is_self 와 같은 뜻)."""
    user_id = current_credentials().user_id
    if owner_id != user_id:
        raise NotOwnerError(owner_id)
    return user_id


class BankAccountQueryService:
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def get_account(self, account_id: str) -> Account:
        data = self._client.get(f"/v1/accounts/{account_id}")
        return mapping.to_account(data, current_credentials().user_id)

    def get_accounts(self, owner_id: str) -> list[Account]:
        user_id = _ensure_self(owner_id)
        data = self._client.get("/v1/accounts")
        return [mapping.to_account(item, user_id) for item in data["accounts"]]

    def get_total_balance(self, owner_id: str) -> int:
        _ensure_self(owner_id)
        return self._client.get("/v1/accounts")["total_balance"]

    def get_transactions(
        self, account_id: str, filter: TransactionFilter | None = None
    ) -> list[TransactionView]:
        rows = self._client.get(
            f"/v1/accounts/{account_id}/transactions", params=mapping.transaction_query(filter)
        )
        views = []
        for row in rows:
            transaction = mapping.to_transaction(row)
            card = None
            if transaction.card_id is not None and transaction.transaction_type.name == "CARD_PAYMENT":
                card = mapping.to_card(self._client.get(f"/v1/cards/{transaction.card_id}"))
            views.append(TransactionView(transaction=transaction, card=card))
        return views

    def list_recipients(self, exclude_owner_id: str) -> list[Account]:
        # 은행은 남의 계좌 목록을 주지 않는다(챗봇 tool 에도 없는 REST 전용 기능).
        raise BankApiError("UNSUPPORTED", "은행 백엔드는 받는 사람 후보 목록을 제공하지 않습니다.")


class BankAccountTransferService:
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def transfer(self, from_id: str, to_id: str, amount: int) -> list[Transaction]:
        data = self._client.execute(
            "POST", "/v1/transfers", {"from_account_id": from_id, "to_account_id": to_id, "amount": amount}
        )
        return mapping.transfer_pair(
            from_id, to_id, data["amount"], mapping.to_local_datetime(data["created_at"])
        )

    def calculate_conditional_transfer(
        self, from_id: str, to_id: str, condition: TransferCondition
    ) -> ConditionalTransferQuote:
        """계산은 은행 잔액 조회로(서버 엔드포인트 없음). 0 이하면 원본처럼 ConditionalTransferNotNeededError."""
        balance = self._client.get(f"/v1/accounts/{from_id}")["balance"]
        amount = balance - condition.remaining_balance
        if amount <= 0:
            raise ConditionalTransferNotNeededError(amount)
        return ConditionalTransferQuote(
            from_id=from_id, to_id=to_id, amount=amount, balance_snapshot=balance
        )

    def confirm_conditional_transfer(self, quote: ConditionalTransferQuote) -> list[Transaction]:
        """실행은 POST /transfers + expected_from_balance=계산 때 잔액. 그 사이 잔액이 바뀌었으면 은행이
        409 BALANCE_CHANGED → StaleConditionalTransferError(원본과 같은 이름)."""
        data = self._client.execute(
            "POST",
            "/v1/transfers",
            {
                "from_account_id": quote.from_id,
                "to_account_id": quote.to_id,
                "amount": quote.amount,
                "expected_from_balance": quote.balance_snapshot,
            },
        )
        return mapping.transfer_pair(
            quote.from_id, quote.to_id, data["amount"], mapping.to_local_datetime(data["created_at"])
        )

    def transfer_split(self, from_id: str, targets: list[tuple[str, int]]) -> list[Transaction]:
        data = self._client.execute(
            "POST",
            "/v1/transfers/split",
            {
                "from_account_id": from_id,
                "targets": [{"account_id": target_id, "amount": amount} for target_id, amount in targets],
            },
        )
        created_at = mapping.to_local_datetime(data["created_at"])
        transactions: list[Transaction] = []
        for item in data["transfers"]:
            transactions.extend(mapping.transfer_pair(from_id, item["to_account_id"], item["amount"], created_at))
        return transactions


class BankAccountManageService:
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def rename_account(self, account_id: str, new_nickname: str) -> Account:
        data = self._client.execute("PATCH", f"/v1/accounts/{account_id}", {"nickname": new_nickname})
        return mapping.to_account(data, current_credentials().user_id)


class BankCardQueryService:
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def get_card(self, card_id: str) -> Card:
        return mapping.to_card(self._client.get(f"/v1/cards/{card_id}"))

    def get_cards(self, owner_id: str) -> list[Card]:
        _ensure_self(owner_id)
        return [mapping.to_card(item) for item in self._client.get("/v1/cards")]


class BankCardStatusService:
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def block_as_lost(self, card_id: str) -> Card:
        return mapping.to_card(self._client.execute("POST", f"/v1/cards/{card_id}/report-lost"))

    def lock_temporarily(self, card_id: str) -> Card:
        return mapping.to_card(self._client.execute("POST", f"/v1/cards/{card_id}/lock"))

    def unlock(self, card_id: str) -> Card:
        return mapping.to_card(self._client.execute("POST", f"/v1/cards/{card_id}/unlock"))


class BankCardReissueService:
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def request_reissue(
        self, card_id: str, delivery_address: DeliveryAddress, request_id: str
    ) -> ReissueRequest:
        """신청 id 는 은행이 발급한다(원본은 호출자가 넘긴 request_id). 중복 방지는 Idempotency-Key
        (= Orchestration request_id = 이 request_id 와 같은 tool_call_id)가 맡는다."""
        data = self._client.execute(
            "POST",
            f"/v1/cards/{card_id}/reissue",
            {"delivery_address": mapping.delivery_address_name(delivery_address)},
        )
        return mapping.to_reissue_request(data)

    def get_reissue_request(self, request_id: str) -> ReissueRequest:
        return mapping.to_reissue_request(self._client.get(f"/v1/reissue-requests/{request_id}"))

    def get_reissue_requests_by_card(self, card_id: str) -> list[ReissueRequest]:
        rows = self._client.get(f"/v1/cards/{card_id}/reissue-requests")
        return [mapping.to_reissue_request(row) for row in rows]

    def change_delivery_address(self, request_id: str, new_address: DeliveryAddress) -> ReissueRequest:
        data = self._client.execute(
            "PATCH",
            f"/v1/reissue-requests/{request_id}",
            {"delivery_address": mapping.delivery_address_name(new_address)},
        )
        return mapping.to_reissue_request(data)

    def cancel_reissue_request(self, request_id: str) -> ReissueRequest:
        return mapping.to_reissue_request(
            self._client.execute("POST", f"/v1/reissue-requests/{request_id}/cancel")
        )


class BankBillingQueryService:
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def get_unpaid_bills(self, owner_id: str) -> list[Bill]:
        user_id = _ensure_self(owner_id)
        rows = self._client.get("/v1/bills", params={"status": "unpaid"})
        return [mapping.to_bill(row, user_id) for row in rows]


class BankBillPaymentService:
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def pay_bill(self, bill_id: str, account_id: str) -> BillPaymentResult:
        data = self._client.execute("POST", f"/v1/bills/{bill_id}/pay", {"account_id": account_id})
        return mapping.to_bill_payment_result(data, current_credentials().user_id)

    def pay_bills(self, account_id: str, bill_ids: list[str]) -> list[BillPaymentAttempt]:
        if not bill_ids:  # 원본: 빈 목록이면 아무것도 안 하고 빈 결과(은행은 생략 = "내 미납 전부"라 보내지 않음)
            return []
        data = self._client.execute(
            "POST", "/v1/bills/pay-all", {"account_id": account_id, "bill_ids": list(bill_ids)}
        )
        return mapping.to_bill_payment_attempts(data)


# 은행이 이유를 밝힌 5xx — 돈을 움직이기 전에 멈췄다는 뜻(수취 조회 단계 · 설정 없음)이라 "결과 모름"이 아니다.
_NOT_EXECUTED_5XX = {"HUB_UNAVAILABLE", "RECEIVER_UNAVAILABLE", "HUB_REJECTED", "INTERBANK_NOT_CONFIGURED"}
# 은행이 처리하지 않았다고 답한 업무 오류(잔액 부족 · 이름 바뀜 · 남의 계좌 등) — mapping 이 돌려주는 도메인 예외들.
_BUSINESS_ERRORS = tuple({*mapping.ERROR_CODE_EXCEPTIONS.values(), NotOwnerError})


def outcome_unknown(exc: BankApiError) -> bool:
    """실행형 호출을 보냈는데 결과를 모름: 연결 끊김 · 타임아웃(BANK_UNAVAILABLE) 또는 재시도 끝까지 이유 없는 5xx.
    은행이 출금을 커밋한 뒤 죽었을 수도 있으므로 실패로 단정하지 않는다(D2)."""
    if exc.code == "BANK_UNAVAILABLE":
        return True
    return (exc.status_code or 0) >= 500 and exc.code not in _NOT_EXECUTED_5XX


class BankInterbankService:
    """다른 은행 이체(3단계). 허브는 은행 A 가 부른다 — 에이전트는 은행 A 의 /v1/interbank/* 만 부른다(SPEC 6절).

    transfer 의 결과: COMPLETED → InterbankTransfer(성공), 은행이 처리 중(202 PENDING · SENDING) → InProgress
    (Orchestration 이 "처리 중" 결과로 · 후속 확인 거리로), FAILED(받는 은행 거절, 은행이 되돌림 완료) →
    InterbankTransferFailedError. Idempotency-Key 는 다른 실행형처럼 Orchestration request_id(D1).

    보냈는데 답을 못 받으면(은행이 출금 커밋 직후 죽음 · 연결 끊김 — outcome_unknown) 실패라고 하지 않고 처리 중으로
    둔다(4단계, 장애 주입 3에서 찾은 D2 빈틈). 이때는 transfer_id 를 모르므로 후속 확인은 resume_transfer — 같은
    Idempotency-Key 로 같은 요청을 다시 보내 그 키의 이체 상태를 받는다(은행은 같은 키면 같은 transfer_id 의 지금
    상태를 주고, SENDING 이면 같은 id 로 허브에 보낸다. 출금 전에 끊겼으면 그때 한 번 처리한다)."""

    TRANSFER_TIMEOUT = 30.0  # 은행이 수취 조회 + 허브 POST 를 마친 뒤 답하므로 기본(10초)보다 길게

    def __init__(self, client: BankClient) -> None:
        self._client = client

    def inquire_recipient(self, to_bank: str, to_account: str) -> RecipientInfo:
        data = self._client.query_post("/v1/interbank/inquiry", {"to_bank": to_bank, "to_account": to_account})
        return RecipientInfo(to_bank=data["to_bank"], to_account=data["to_account"], holder_name=data["holder_name"])

    def inquire_same_bank(self, to_account: str) -> SameBankRecipient:
        """같은 은행 계좌번호 수취 조회(6단계, POST /v1/transfers/inquiry) — 이름 · 계좌 id. 상태를 바꾸지 않는다."""
        data = self._client.query_post("/v1/transfers/inquiry", {"to_account": to_account})
        return SameBankRecipient(account_id=data["account_id"], to_account=data["account_number"],
                                 holder_name=data["holder_name"])

    def _post(self, from_id: str, to_bank: str, to_account: str, amount: int, holder_name: str):
        return self._client.execute(
            "POST",
            "/v1/interbank/transfers",
            {
                "from_account_id": from_id,
                "to_bank": to_bank,
                "to_account": to_account,
                "amount": amount,
                "expected_holder_name": holder_name,
            },
            timeout=self.TRANSFER_TIMEOUT,
        )

    def transfer(
        self, from_id: str, to_bank: str, to_account: str, amount: int, holder_name: str
    ) -> InterbankTransfer | InProgress:
        try:
            data = self._post(from_id, to_bank, to_account, amount, holder_name)
        except BankApiError as exc:
            if not outcome_unknown(exc):
                raise
            return self._outcome_unknown(
                exc, from_id=from_id, to_bank=to_bank, to_account=to_account, amount=amount, holder_name=holder_name
            )
        transfer = mapping.to_interbank_transfer(data)
        if transfer.status is InterbankTransferStatus.COMPLETED:
            return transfer
        if transfer.status is InterbankTransferStatus.FAILED:
            raise InterbankTransferFailedError(
                f"받는 은행이 이체를 거절했습니다({transfer.fail_reason or '사유 없음'}). "
                f"출금했던 {transfer.amount:,}원은 {transfer.from_id} 계좌로 되돌렸습니다."
            )
        return in_progress(transfer)

    def _outcome_unknown(self, exc: BankApiError, **params) -> InProgress:
        request_id = current_request_id()
        if request_id is None:  # approve 밖(키 없음)이면 다시 물을 방법이 없다 — 그대로 실패
            raise exc
        transfer = InterbankTransfer(
            transfer_id="",
            from_id=params["from_id"],
            to_bank=params["to_bank"],
            to_account=params["to_account"],
            holder_name=params["holder_name"],
            amount=params["amount"],
            status=InterbankTransferStatus.PENDING,
        )
        return InProgress(value=transfer, check_action=INTERBANK_RESUME_ACTION,
                          check_params={"request_id": request_id, **params})

    def resume_transfer(
        self, request_id: str, from_id: str, to_bank: str, to_account: str, amount: int, holder_name: str
    ) -> InterbankTransfer:
        """후속 확인: 같은 키(request_id)로 같은 요청을 다시 보낸다. 결과를 또 모르면 BankApiError(다음 확인 때 다시)."""

        def not_executed(reason: str) -> InterbankTransfer:
            return InterbankTransfer(transfer_id="", from_id=from_id, to_bank=to_bank, to_account=to_account,
                                     holder_name=holder_name, amount=amount, status=InterbankTransferStatus.FAILED,
                                     fail_reason=reason, refunded=False)

        try:
            with bind_request_id(request_id):
                data = self._post(from_id, to_bank, to_account, amount, holder_name)
        except BankApiError as exc:
            if outcome_unknown(exc):
                raise
            return not_executed(exc.message)
        except _BUSINESS_ERRORS as exc:
            return not_executed(str(exc) or type(exc).__name__)
        return mapping.to_interbank_transfer(data)

    def get_transfer(self, transfer_id: str) -> InterbankTransfer:
        return mapping.to_interbank_transfer(self._client.get(f"/v1/interbank/transfers/{transfer_id}"))
