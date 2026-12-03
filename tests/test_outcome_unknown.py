"""6단계 나-2: 같은 은행 이체 · 납부 · 카드 등 모든 실행형 은행 호출도 "답 못 받음 = 처리 중" — 같은 Idempotency-Key 로
다시 물어(orchestration.recheck) 확정되면 후속 메시지. 액션마다 따로가 아니라 공통 경로(BankClient.execute →
BankOutcomeUnknownError → OrchestrationService.approve → RECHECK_ACTION 후속 확인)다.

은행은 httpx MockTransport 로 흉내 낸다(실제 은행 프로세스 kill 은 evals/faults 장애 3 의 같은 은행 판).
"""

import httpx
import pytest

from langgraph_mini.bankapi.assembly import assemble_bank_orchestration
from langgraph_mini.bankapi.client import BankClient
from langgraph_mini.bankapi.session import BankCredentials
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.domain import RECHECK_ACTION, PendingStatus, ResultStatus
from langgraph_mini.orchestration.followups import FollowupService, MemoryFollowupRepository
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository

TRANSFER = {"from_id": "acc-1", "to_id": "acc-2", "amount": 30_000}
DONE = (201, {"data": {"transfer_id": "t-1", "from_account_id": "acc-1", "to_account_id": "acc-2", "amount": 30_000,
                       "status": "COMPLETED", "from_balance_after": 70_000, "created_at": "2026-12-03T10:00:00+09:00"}})
BILL_DONE = (200, {"data": {"bill": {"bill_id": "bill-1", "name": "전기요금", "amount": 45_000, "due_date": "2026-12-13",
                                     "status": "PAID"}, "account_id": "acc-1", "account_balance_after": 55_000}})
CARD_DONE = (200, {"data": {"card_id": "card-1", "account_id": "acc-1", "name": "생활비 체크카드", "kind": "CHECK",
                            "status": "LOCKED"}})


class FakeBank:
    """실행형 POST 의 동작을 차례로: "drop"(연결 끊김 — 은행은 커밋했을 수도), 또는 (상태 코드, 본문). 마지막 것은 계속."""

    def __init__(self, script):
        self.script = list(script)
        self.keys: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.startswith("/v1/accounts/"):
            account_id = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"data": {"account_id": account_id, "nickname": "생활비", "balance": 1}})
        if request.method == "GET" and path.startswith("/v1/bills/"):
            return httpx.Response(200, json={"data": {"bill_id": "bill-1", "name": "전기요금", "amount": 45_000,
                                                      "due_date": "2026-12-13", "status": "UNPAID"}})
        if request.method == "GET" and path.startswith("/v1/cards/"):
            return httpx.Response(200, json=CARD_DONE[1])
        if request.method in ("POST", "PATCH"):
            self.keys.append(request.headers["Idempotency-Key"])
            step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
            if step == "drop":
                raise httpx.ConnectError("은행 프로세스가 죽음")
            status, body = step
            return httpx.Response(status, json=body)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": path}})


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


def _approve(orchestration, action="account.transfer", params=TRANSFER, rid="req-1"):
    orchestration.propose(action, dict(params), "u1", "t1", rid)
    return orchestration.approve(rid)


def test_same_bank_transfer_committed_then_dropped_is_pending_then_same_key_completes():
    bank, orchestration, followups = _setup(["drop", "drop", "drop", "drop", DONE])
    result = _approve(orchestration)
    assert result.status is ResultStatus.PENDING and result.success is False  # 실패라고 하지 않는다
    assert result.error_type == "BankOutcomeUnknownError"
    assert orchestration.get_history("t1")[0].status is PendingStatus.PROCESSING
    followup = orchestration.followup_repository.find_waiting("t1")[0]
    assert followup.check_action == RECHECK_ACTION and followup.check_params == {"request_id": "req-1"}

    messages = followups.check("t1")  # 같은 키로 다시 — 은행은 그 키의 처음 결과(커밋된 이체)를 돌려줌
    assert messages == ["[후속 안내] 앞서 처리 중이던 요청(계좌 이체 · acc-1 → acc-2 · 30,000원)이 완료되었습니다."]
    assert bank.keys == ["req-1"] * 5  # 재시도 · 다시 묻기 모두 같은 키(D1)
    done = orchestration.get_history("t1")[0]
    assert done.status is PendingStatus.EXECUTED and done.result.success
    assert followups.check("t1") == []


def test_same_bank_recheck_says_not_executed_is_failure():
    bank, orchestration, followups = _setup(
        ["drop", "drop", "drop", "drop",
         (400, {"error": {"code": "INSUFFICIENT_BALANCE", "message": "잔액이 부족합니다."}})]
    )
    assert _approve(orchestration).pending
    [message] = followups.check("t1")
    assert "실패했습니다" in message and "잔액이 부족합니다" in message and "실행되지 않았습니다" in message
    assert orchestration.get_history("t1")[0].status is PendingStatus.FAILED
    assert set(bank.keys) == {"req-1"}


def test_still_unknown_keeps_waiting_with_same_key_then_completes():
    bank, orchestration, followups = _setup(["drop"] * 4 + [(500, {"error": {"code": "INTERNAL", "message": "x"}})] * 4
                                            + ["drop"] * 4 + [DONE])
    assert _approve(orchestration).pending
    assert followups.check("t1") == []  # 이유 없는 5xx — 아직 모름
    assert followups.check("t1") == []  # 끊김 — 아직 모름
    assert len(followups.check("t1")) == 1
    assert set(bank.keys) == {"req-1"} and len(bank.keys) == 13


def test_idempotency_key_in_progress_is_not_a_failure():
    """재시도가 같은 키의 첫 요청을 앞질러 409 IDEMPOTENCY_KEY_IN_PROGRESS — 첫 요청이 처리 중이므로 결과 모름."""
    _, orchestration, followups = _setup(
        [(409, {"error": {"code": "IDEMPOTENCY_KEY_IN_PROGRESS", "message": "처리 중"}}), DONE])
    assert _approve(orchestration).pending
    assert len(followups.check("t1")) == 1
    assert orchestration.get_history("t1")[0].status is PendingStatus.EXECUTED


@pytest.mark.parametrize(
    "action, params, done, words",
    [
        ("billing.pay_bill", {"bill_id": "bill-1", "account_id": "acc-1"}, BILL_DONE, "청구서 납부 · 전기요금"),
        ("card.lock_temporarily", {"card_id": "card-1"}, CARD_DONE, "카드 일시 잠금"),
        ("account.transfer_split", {"from_id": "acc-1", "targets": [("acc-2", 10_000)]},
         (201, {"data": {"split_group_id": "g", "from_account_id": "acc-1", "total_amount": 10_000,
                         "from_balance_after": 1, "created_at": "2026-12-03T10:00:00+09:00",
                         "transfers": [{"transfer_id": "t", "to_account_id": "acc-2", "amount": 10_000,
                                        "status": "COMPLETED"}]}}), "나눠 이체"),
    ],
)
def test_every_executing_action_goes_through_the_same_path(action, params, done, words):
    bank, orchestration, followups = _setup(["drop", "drop", "drop", "drop", done])
    assert _approve(orchestration, action, params).pending
    [message] = followups.check("t1")
    assert words in message and "완료되었습니다" in message
    assert set(bank.keys) == {"req-1"}


def test_explained_4xx_is_still_a_failure_not_pending():
    _, orchestration, _ = _setup([(400, {"error": {"code": "INSUFFICIENT_BALANCE", "message": "잔액이 부족합니다."}})])
    result = _approve(orchestration)
    assert result.status is ResultStatus.FAILED and result.error_type == "InsufficientBalanceError"


def test_rest_screen_says_unknown_not_crash(monkeypatch):
    """화면(REST)의 실행이 결과 모름이면 500 이 아니라 503 "결과를 아직 모릅니다"(두 번 처리되지 않음)."""
    from fastapi import HTTPException

    from langgraph_mini.api import app as web

    _, orchestration, _ = _setup(["drop"])
    monkeypatch.setitem(web._state, "orchestration", orchestration)
    with pytest.raises(HTTPException) as exc:
        web._run_action("card.lock_temporarily", {"card_id": "card-1"})
    assert exc.value.status_code == 503 and "결과를 아직 모릅니다" in exc.value.detail
