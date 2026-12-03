"""다른 은행 이체의 에이전트 쪽 값 · 예외 · 서비스 Protocol."""

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from ..orchestration.domain import ActionResult, InProgress


class InterbankTransferStatus(Enum):
    COMPLETED = "완료"
    PENDING = "처리중"  # 은행이 허브 결과를 아직 모름(은행 SENDING · PENDING) — 완료 아님
    FAILED = "실패"  # 받는 은행이 거절 → 출금 되돌림


@dataclass
class RecipientInfo:
    """받는 사람 조회 결과(허브 수취 조회)."""

    to_bank: str
    to_account: str
    holder_name: str


@dataclass
class SameBankRecipient:
    """같은 은행 계좌번호 수취 조회 결과(6단계) — 같은 은행 이체(account.transfer)의 to_id 와 승인 카드의 이름."""

    account_id: str
    to_account: str
    holder_name: str


@dataclass
class InterbankTransfer:
    transfer_id: str  # 허브 transfer_id(내부 식별자 — 사용자에게 보여 주지 않는다)
    from_id: str
    to_bank: str
    to_account: str
    holder_name: str
    amount: int
    status: InterbankTransferStatus
    fail_reason: str | None = None
    refunded: bool = False

    # ── 후속 메시지(orchestration/followups.py)가 쓰는 것 ──
    @property
    def is_final(self) -> bool:
        return self.status is not InterbankTransferStatus.PENDING

    def final_message(self) -> str:
        who = f"{self.to_bank}은행 {self.to_account} {self.holder_name}님께 보낸 {self.amount:,}원 이체"
        if self.status is InterbankTransferStatus.COMPLETED:
            return f"앞서 처리 중이던 {who}가 완료되었습니다."
        if not self.refunded and not self.transfer_id:
            # 결과를 몰라 처리 중으로 두었던 것을 같은 멱등 키로 다시 물었더니 은행이 처리하지 않았다고 답함(출금 전)
            return f"앞서 처리 중이던 {who}가 실패했습니다({self.fail_reason or '은행 거절'}). 돈은 출금되지 않았습니다."
        return (
            f"앞서 처리 중이던 {who}가 실패했습니다({self.fail_reason or '받는 은행 거절'}). "
            f"출금했던 {self.amount:,}원은 {self.from_id} 계좌로 되돌렸습니다."
        )

    def to_action_result(self) -> ActionResult:
        if self.status is InterbankTransferStatus.COMPLETED:
            return ActionResult(success=True, value=self)
        return ActionResult(
            success=False,
            value=self,
            error_type=InterbankTransferFailedError.__name__,
            error_message=self.final_message(),
        )


class InterbankNotSupportedError(Exception):
    """메모리 · JSON · SQL 백엔드: 다른 은행 이체는 은행 백엔드(LANGGRAPH_MINI_BACKEND=bank) 전용."""


class RecipientNotFoundError(Exception):
    """받는 은행에 그 계좌가 없음(허브 ACCOUNT_NOT_FOUND)."""


class InterbankSameBankError(Exception):
    """받는 은행이 내 은행 — 은행 안 이체(transfer_money)를 써야 함."""


class InvalidAccountNumberError(Exception):
    """계좌번호 형식이 아님(은행 422 INVALID_ACCOUNT_NUMBER, 6단계) — 받는 은행에 묻지 않았다."""


class RecipientHolderChangedError(Exception):
    """승인 카드에 보인 이름과 보내기 직전 조회한 예금주가 다름(은행 409 HOLDER_CHANGED) — 돈은 안 움직임(D3)."""


class RecipientNameMismatchError(Exception):
    """tool 에 넘긴 holder_name 이 조회한 예금주와 다름 — 승인 카드를 띄우기 전에 막는다."""


class InterbankTransferFailedError(Exception):
    """받는 은행 · 허브가 이체를 거절함(허브 본문 status FAILED) — 은행이 출금을 되돌렸다."""


INTERBANK_CHECK_ACTION = "interbank.get_transfer"
# 은행에 보냈는데 답을 못 받아(연결 끊김 · 재시도 끝까지 5xx) transfer_id 도 모를 때의 확인: 같은 Idempotency-Key 로
# 같은 요청을 다시 보내 그 키의 이체 상태를 받는다(4단계 — 장애 주입 3에서 찾은 D2 빈틈).
INTERBANK_RESUME_ACTION = "interbank.resume_transfer"


def in_progress(transfer: InterbankTransfer) -> InProgress:
    """은행이 처리 중으로 답한 이체 → Orchestration 의 "처리 중" 결과(D2) + 나중에 확인할 방법."""
    return InProgress(value=transfer, check_action=INTERBANK_CHECK_ACTION,
                      check_params={"transfer_id": transfer.transfer_id})


class InterbankService(Protocol):
    def inquire_recipient(self, to_bank: str, to_account: str) -> RecipientInfo: ...

    def inquire_same_bank(self, to_account: str) -> SameBankRecipient:
        """같은 은행 계좌번호 → 받는 사람 이름 · 계좌 id(6단계). 남의 계좌 목록은 주지 않는다."""
        ...

    def transfer(
        self, from_id: str, to_bank: str, to_account: str, amount: int, holder_name: str
    ) -> InterbankTransfer | InProgress: ...

    def get_transfer(self, transfer_id: str) -> InterbankTransfer: ...

    def resume_transfer(
        self, request_id: str, from_id: str, to_bank: str, to_account: str, amount: int, holder_name: str
    ) -> InterbankTransfer: ...


class UnsupportedInterbankService:
    """메모리 · JSON · SQL 백엔드용 — 모두 "지원 안 함"(구조화 실패로 LLM 에게 간다)."""

    MESSAGE = "다른 은행 이체는 은행 백엔드(LANGGRAPH_MINI_BACKEND=bank)에서만 지원합니다."

    def inquire_recipient(self, to_bank: str, to_account: str) -> RecipientInfo:
        raise InterbankNotSupportedError(self.MESSAGE)

    def inquire_same_bank(self, to_account: str) -> SameBankRecipient:
        raise InterbankNotSupportedError("계좌번호로 보내기는 은행 백엔드(LANGGRAPH_MINI_BACKEND=bank)에서만 지원합니다.")

    def transfer(self, from_id, to_bank, to_account, amount, holder_name):
        raise InterbankNotSupportedError(self.MESSAGE)

    def get_transfer(self, transfer_id: str) -> InterbankTransfer:
        raise InterbankNotSupportedError(self.MESSAGE)

    def resume_transfer(self, request_id, from_id, to_bank, to_account, amount, holder_name):
        raise InterbankNotSupportedError(self.MESSAGE)
