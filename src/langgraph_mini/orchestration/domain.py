"""Orchestration Service의 도메인 모델."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class PendingStatus(Enum):
    PENDING = "대기"
    REJECTED = "거절됨"
    EXECUTED = "완료"
    FAILED = "실패"  # execute가 도메인 예외를 던진 경우
    # 실행은 했지만 결과가 아직 확정되지 않음(다른 은행 이체가 허브에서 처리 중 — 설계서 D2).
    # 확정되면 OrchestrationService.resolve_in_progress 가 EXECUTED · FAILED 로 바꾼다.
    PROCESSING = "처리중"


class ResultStatus(Enum):
    """실행 결과 셋(설계서 D2). SUCCEEDED · FAILED 는 기존 success True · False 와 같고,
    PENDING 은 "처리 중 — 완료 아님, 확정되면 알림"이다."""

    SUCCEEDED = "성공"
    FAILED = "실패"
    PENDING = "처리중"


@dataclass
class ActionResult:
    """예외 → 구조화 변환 결과. approve()가 도메인 예외를 그대로 올리지 않고 여기 담아 반환.

    status(결과 셋, D2): 생략하면 success 에서 정한다(True → SUCCEEDED, False → FAILED) — 기존 코드 ·
    저장된 기록 그대로 동작. PENDING 은 success=False 와 함께 오지만 실패가 아니다: 처리 중이라는
    별도 상태이므로 success 만 보지 말고 status(또는 .pending)로 가른다."""

    success: bool
    value: Any = None
    error_type: str | None = None
    error_message: str | None = None
    status: ResultStatus | None = None

    def __post_init__(self) -> None:
        if self.status is None:
            self.status = ResultStatus.SUCCEEDED if self.success else ResultStatus.FAILED

    @property
    def pending(self) -> bool:
        return self.status is ResultStatus.PENDING


@dataclass
class InProgress:
    """도메인 서비스가 "접수는 됐지만 결과가 아직 확정되지 않음"을 알리는 반환값(D2).

    approve() 는 이것을 받으면 ActionResult(status=PENDING, value=value) 로 돌려주고 요청을 PROCESSING 으로
    두며, 후속 메시지 저장소(followups)에 check_action · check_params 를 남긴다 — 나중에
    orchestration.query(check_action, check_params) 로 다시 확인해 확정되면 대화에 후속 메시지를 붙인다."""

    value: Any
    check_action: str
    check_params: dict


RECHECK_ACTION = "orchestration.recheck"  # 결과 모름(OutcomeUnknownError)인 요청의 후속 확인 — 같은 키로 다시 실행


@dataclass
class Rechecked:
    """recheck 결과 — 후속 메시지(followups)가 보는 값(is_final · final_message() · to_action_result())."""

    is_final: bool
    result: ActionResult | None = None
    message: str = ""

    def final_message(self) -> str:
        return self.message

    def to_action_result(self) -> ActionResult:
        return self.result


@dataclass
class PendingRequest:
    """승인 대기(또는 이미 종결된) 요청 한 건.

    status 전이는 OrchestrationService(propose/revise/approve/reject)를 통해서만
    이뤄져야 함 — Account.balance/Card.status와 같은 원칙.
    """

    request_id: str  # 멱등성 키
    thread_id: str  # 대화 스레드 — 복구/자연어 승인/후속 조회 전부 이걸로 찾음
    requester_id: str
    action: str  # actions.ACTIONS의 key
    params: dict
    status: PendingStatus = PendingStatus.PENDING
    result: ActionResult | None = None  # 종결(EXECUTED/FAILED/REJECTED) 후 채워짐
    created_at: datetime = field(default_factory=datetime.now)
    resolved_at: datetime | None = None
    # 승인 내용 해시(params_hash.compute_params_hash — action + 정규화한 params 의 SHA-256).
    # params_hash 는 지금 params 의 해시(propose · revise 때 갱신) — approve() 가 실행 직전 다시
    # 계산해 다르면 실행하지 않는다(사용자가 본 내용과 실행할 내용이 같은지).
    # proposed_params_hash 는 처음 제안된 params 의 해시(revise 해도 그대로) — 같은 request_id 로
    # propose() 가 다시 불렸을 때(interrupt 재개로 tool 이 다시 실행됨) 같은 제안인지 비교한다.
    # 둘 다 None 이면 이 필드가 생기기 전에 저장된 요청(검사 생략).
    params_hash: str | None = None
    proposed_params_hash: str | None = None
    # 6단계: 승인 카드 · 영수증에 보일 이름표(내부 id → 사람이 아는 이름, 예: {"demo-acc-1": "생활비"}). 보여 주기
    # 전용이라 승인 내용 해시(D3)에 넣지 않는다 — 받는 사람 이름처럼 실행에 쓰이는 값은 params 에 있다(holder_name).
    labels: dict = field(default_factory=dict)


class NotOwnerError(Exception):
    """요청자가 대상 리소스의 소유자가 아닐 때."""


class ActionNotRegisteredError(Exception):
    """ACTIONS에 없는 action 이름일 때."""


class MissingParamsError(Exception):
    """params에 필수 필드가 빠졌을 때. args = (action, 빠진 필드 목록)."""


class PendingRequestNotFoundError(Exception):
    """request_id에 해당하는 PendingRequest가 없을 때."""


class PendingRequestNotPendingError(Exception):
    """이미 처리(승인/거절/완료)된 요청을 다시 approve/reject/revise하려 할 때."""


class IdempotencyConflictError(Exception):
    """같은 request_id(= 멱등 키)인데 내용이 다른 요청 — propose() 에 다른 params 가 오거나,
    은행이 409 IDEMPOTENCY_KEY_REUSED 를 줄 때. 조용히 앞의 것을 돌려주지 않고 거절한다."""


class OutcomeUnknownError(Exception):
    """실행형 호출을 보냈는데 결과를 모름(6단계 — D2 를 모든 실행형 액션으로): 연결 끊김 · 타임아웃 · 이유 없는 5xx 등
    으로 은행의 답을 못 받음. 은행이 이미 실행(커밋)했을 수도 있으므로 실패로 단정하지 않는다 — approve() 는 "처리 중"으로
    두고 같은 request_id(= Idempotency-Key)로 다시 물어(recheck) 확정한다. 도메인 서비스 구현(bankapi)이 낸다."""


class ApprovalMismatchError(Exception):
    """승인 대기 중에 params 가 바뀌어(저장된 params_hash 와 다름) 사용자가 본 내용과 실행할 내용이
    다를 때. approve() 는 실행하지 않고 이 이름으로 구조화된 실패를 돌려준다."""
