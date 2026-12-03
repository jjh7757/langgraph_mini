"""4단계(장애 주입 3에서 찾은 D2 빈틈): 다른 은행 이체를 은행에 보냈는데 답을 못 받으면(은행이 출금을 커밋한 직후
죽음 · 연결 끊김) 실패라고 하지 않고 처리 중 → 같은 Idempotency-Key 로 다시 물어 확정되면 후속 메시지.

은행은 httpx MockTransport 로 흉내 낸다(실제 은행 + 허브 + 프로세스 kill 은 evals/faults 장애 3).
"""

import json

import httpx
import pytest

from langgraph_mini.bankapi.assembly import assemble_bank_orchestration
from langgraph_mini.bankapi.client import BankClient
from langgraph_mini.bankapi.errors import BankApiError
from langgraph_mini.bankapi.session import BankCredentials
from langgraph_mini.interbank.domain import INTERBANK_RESUME_ACTION
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.domain import PendingStatus, ResultStatus
from langgraph_mini.orchestration.followups import FollowupService, MemoryFollowupRepository
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository

PARAMS = {"from_id": "acc-1", "to_bank": "902", "to_account": "110-123-0001", "amount": 50_000, "holder_name": "김철수"}


class FakeBank:
    """POST /v1/interbank/transfers 의 동작을 차례로: "drop"(연결 끊김 — 은행은 출금했을 수도), 또는 (상태 코드, 본문)."""

    def __init__(self, script):
        self.script = list(script)
        self.keys: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/accounts/acc-1":
            return httpx.Response(200, json={"data": {"account_id": "acc-1", "nickname": "생활비", "balance": 1}})
        if request.method == "POST" and path == "/v1/interbank/transfers":
            self.keys.append(request.headers["Idempotency-Key"])
            step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
            if step == "drop":
                raise httpx.ConnectError("은행 프로세스가 죽음")
            status, body = step
            return httpx.Response(status, json=body)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": path}})


def _state(status: str, **extra) -> dict:
    return {"data": {"transfer_id": "tid-1", "status": status, "from_account_id": "acc-1", "to_bank": "902",
                     "to_account": "110-123-0001", "amount": 50_000, "holder_name": "김철수",
                     "refunded": status == "FAILED", **extra}}


class _Provider:
    def credentials_for(self, requester_id):
        return BankCredentials(requester_id, "token")


def _setup(script):
    bank = FakeBank(script)
    client = BankClient("http://bank.test", transport=httpx.MockTransport(bank.handler), sleep=lambda _: None)
    repo = MemoryFollowupRepository()
    orchestration = assemble_bank_orchestration(
        client=client, session_provider=_Provider(), pending_repo=MemoryPendingRepository(),
        completed_repo=MemoryCompletedRequestRepository(), followup_repo=repo,
    )
    return bank, orchestration, FollowupService(orchestration, repo)


def _approve(orchestration, rid="req-1"):
    orchestration.propose("interbank.transfer", dict(PARAMS), "u1", "t1", rid)
    return orchestration.approve(rid)


def test_no_answer_after_sending_is_pending_not_failed_then_followup_completes():
    bank, orchestration, followups = _setup(["drop", "drop", "drop", "drop", (200, _state("COMPLETED"))])
    result = _approve(orchestration)
    assert result.status is ResultStatus.PENDING and result.success is False  # 실패라고 하지 않는다
    assert orchestration.get_history("t1")[0].status is PendingStatus.PROCESSING
    assert bank.keys == ["req-1"] * 4  # 같은 키로 재시도(D1)

    messages = followups.check("t1")  # 같은 키로 다시 물음 → 은행이 그 키의 이체 상태(완료)
    assert messages == ["[후속 안내] 앞서 처리 중이던 902은행 110-123-0001 김철수님께 보낸 50,000원 이체가 완료되었습니다."]
    assert bank.keys[-1] == "req-1"
    assert orchestration.get_history("t1")[0].status is PendingStatus.EXECUTED
    assert followups.check("t1") == []


def test_still_unreachable_keeps_waiting_and_retries_with_same_key():
    bank, orchestration, followups = _setup(["drop"])
    assert _approve(orchestration).pending
    assert followups.check("t1") == []  # 아직 모름 — 다음 확인 때 다시
    assert followups.check("t1") == []
    assert set(bank.keys) == {"req-1"}


def test_bank_says_not_executed_on_resume_is_failure_without_refund_wording():
    bank, orchestration, followups = _setup(
        ["drop", "drop", "drop", "drop",
         (400, {"error": {"code": "INSUFFICIENT_BALANCE", "message": "잔액이 부족합니다."}})]
    )
    assert _approve(orchestration).pending
    [message] = followups.check("t1")
    assert "실패했습니다" in message and "출금되지 않았습니다" in message and "되돌렸습니다" not in message
    assert orchestration.get_history("t1")[0].status is PendingStatus.FAILED


@pytest.mark.parametrize("code", ["HUB_UNAVAILABLE", "RECEIVER_UNAVAILABLE"])
def test_bank_explained_5xx_is_still_a_failure(code):
    """은행이 이유를 밝힌 502(수취 조회 단계 — 출금 전)는 결과를 모르는 것이 아니다."""
    _, orchestration, _ = _setup([(502, {"error": {"code": code, "message": "받는 은행이 응답하지 않습니다."}})])
    result = _approve(orchestration)
    assert result.status is ResultStatus.FAILED and result.error_type == "BankApiError"


def test_resume_check_is_registered_and_bound_to_the_original_key():
    bank, orchestration, _ = _setup(["drop"])
    _approve(orchestration)
    followup = orchestration.followup_repository.find_waiting("t1")[0]
    assert followup.check_action == INTERBANK_RESUME_ACTION
    assert followup.check_params == {"request_id": "req-1", **PARAMS}
    with pytest.raises(BankApiError):  # 아직 끊김 — 같은 키로 보냈다가 실패
        orchestration.query(followup.check_action, followup.check_params, "u1")
    assert json.dumps(bank.keys) == json.dumps(["req-1"] * 8)
