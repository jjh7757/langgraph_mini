"""확정 결과 영수증(agent/receipt.py, 4단계) — 끝난 요청 기록에서 결정적으로 만든 문장, 켜고 끄기, CLI 배선."""

import builtins

from langchain_core.messages import AIMessage

from langgraph_mini.account.domain import Transaction, TransactionType
from langgraph_mini.agent.receipt import (
    RECEIPT_ENV,
    TurnReceipts,
    build_receipt,
    compose_reply,
    receipt_enabled,
)
from langgraph_mini.card.domain import Card, CardKind, CardStatus
from langgraph_mini.interbank.domain import InterbankTransfer, InterbankTransferStatus
from langgraph_mini.orchestration.domain import ActionResult, PendingRequest, PendingStatus, ResultStatus
from langgraph_mini.orchestration.sentences import RECOVERY_PREFIX

IB_PARAMS = {"from_id": "demo-acc-2", "to_bank": "902", "to_account": "110-123-0001", "amount": 50000,
             "holder_name": "김철수"}


def _request(action, params, status, result):
    return PendingRequest(request_id="r1", thread_id="t", requester_id="demo-user", action=action, params=params,
                          status=status, result=result)


def _ib_transfer(status, amount=50000, transfer_id="11111111-2222-4333-8444-555555555555"):
    return InterbankTransfer(transfer_id=transfer_id, from_id="demo-acc-2", to_bank="902", to_account="110-123-0001",
                             holder_name="김철수", amount=amount, status=status)


def test_interbank_completed_pending_failed_receipts():
    done = build_receipt(_request("interbank.transfer", IB_PARAMS, PendingStatus.EXECUTED,
                                  ActionResult(success=True, value=_ib_transfer(InterbankTransferStatus.COMPLETED))))
    assert done == "[처리 결과] 다른 은행 이체 · demo-acc-2 → 902은행 110-123-0001 김철수 · 50,000원 · 완료"

    pending = build_receipt(_request(
        "interbank.transfer", IB_PARAMS, PendingStatus.PROCESSING,
        ActionResult(success=False, value=_ib_transfer(InterbankTransferStatus.PENDING), status=ResultStatus.PENDING),
    ))
    assert pending == ("[처리 결과] 다른 은행 이체 · demo-acc-2 → 902은행 110-123-0001 김철수 · 50,000원 · "
                       "처리 중(완료 아님 — 결과가 확정되면 알려 드립니다)")

    failed = build_receipt(_request(
        "interbank.transfer", IB_PARAMS, PendingStatus.FAILED,
        ActionResult(success=False, error_type="InterbankTransferFailedError",
                     error_message="받는 은행이 이체를 거절했습니다(받는 계좌를 찾을 수 없습니다). "
                                   "출금했던 50,000원은 demo-acc-2 계좌로 되돌렸습니다."),
    ))
    assert failed.startswith("[처리 결과] 다른 은행 이체 · demo-acc-2 → 902은행 110-123-0001 김철수 · 50,000원 · 실패 — 사유: ")
    assert "되돌렸습니다" in failed


def test_receipt_uses_executed_value_not_requested_params_and_hides_transfer_id():
    # 결과 값(실제 처리 금액)이 원천 — params 와 다르면 결과 값을 쓴다
    value = [
        Transaction(account_id="demo-acc-1", transaction_type=TransactionType.TRANSFER_OUT, amount=55000,
                    counterpart_id="demo-acc-5"),
        Transaction(account_id="demo-acc-5", transaction_type=TransactionType.TRANSFER_IN, amount=55000,
                    counterpart_id="demo-acc-1"),
    ]
    text = build_receipt(_request("account.transfer", {"from_id": "demo-acc-1", "to_id": "demo-acc-5", "amount": 50000},
                                  PendingStatus.EXECUTED, ActionResult(success=True, value=value)))
    assert text == "[처리 결과] 계좌 이체 · demo-acc-1 → demo-acc-5 · 55,000원 · 완료"
    ib = build_receipt(_request("interbank.transfer", IB_PARAMS, PendingStatus.EXECUTED,
                                ActionResult(success=True, value=_ib_transfer(InterbankTransferStatus.COMPLETED))))
    assert "11111111" not in ib  # 내부 식별자(transfer_id)는 보이지 않는다


def test_split_card_rejected_and_pending_request_receipts():
    split = build_receipt(_request(
        "account.transfer_split", {"from_id": "demo-acc-1", "targets": [("demo-acc-2", 100000), ("demo-acc-5", 50000)]},
        PendingStatus.FAILED, ActionResult(success=False, error_type="InsufficientBalanceError", error_message="잔액 부족"),
    ))
    assert split == ("[처리 결과] 나눠 이체 · demo-acc-1 → demo-acc-2 100,000원, demo-acc-5 50,000원 · 합계 150,000원 · "
                     "실패 — 사유: 잔액 부족")
    card = Card(card_id="demo-card-1", account_id="demo-acc-1", name="생활비 체크카드", kind=CardKind.CHECK,
                status=CardStatus.LOST)
    assert build_receipt(_request("card.block_as_lost", {"card_id": "demo-card-1"}, PendingStatus.EXECUTED,
                                  ActionResult(success=True, value=card))) == \
        "[처리 결과] 카드 분실 정지 · 생활비 체크카드 · 지금 상태 분실정지 · 완료"
    rejected = build_receipt(_request("interbank.transfer", IB_PARAMS, PendingStatus.REJECTED, None))
    assert rejected.endswith("50,000원 · 취소(실행하지 않음)")
    assert build_receipt(_request("interbank.transfer", IB_PARAMS, PendingStatus.PENDING, None)) is None


def test_interbank_pending_with_unknown_transfer_id_still_has_receipt():
    """은행 연결이 끊겨 결과를 모르는 처리 중(transfer_id 가 빈 값)이어도 영수증은 params 로 만든다."""
    value = _ib_transfer(InterbankTransferStatus.PENDING, transfer_id="")
    text = build_receipt(_request("interbank.transfer", IB_PARAMS, PendingStatus.PROCESSING,
                                  ActionResult(success=False, value=value, status=ResultStatus.PENDING)))
    assert "50,000원 · 처리 중(완료 아님" in text


def test_compose_reply_skips_receipt_already_told_by_recovery_notice():
    """재시작 복구 안내는 영수증과 같은 결정적 문장 — 같은 요청의 영수증을 다시 붙이지 않는다. 다른 요청 · 일반 답은 그대로."""
    line = "계좌 이체 · demo-acc-1 → 901-0002-01 김철수 · 30,000원 · 완료"
    recovery = f"{RECOVERY_PREFIX} 승인 대기 중이던 요청을 이어서 처리했습니다 — {line}"
    assert compose_reply(recovery, [f"[처리 결과] {line}"]) == recovery
    other = "[처리 결과] 계좌 이체 · demo-acc-1 → demo-acc-2 · 1,000원 · 완료"
    assert compose_reply(recovery, [f"[처리 결과] {line}", other]) == f"{recovery}\n\n{other}"
    assert compose_reply(f"보냈어요 — {line}", [f"[처리 결과] {line}"]) == f"보냈어요 — {line}\n\n[처리 결과] {line}"


def test_compose_reply_and_switch(monkeypatch):
    assert compose_reply("보냈어요.", []) == "보냈어요."
    assert compose_reply("보냈어요.", ["[처리 결과] A"]) == "보냈어요.\n\n[처리 결과] A"
    assert compose_reply("", ["[처리 결과] A", "[처리 결과] B"]) == "[처리 결과] A\n[처리 결과] B"  # 빈 답이면 영수증만
    monkeypatch.delenv(RECEIPT_ENV, raising=False)
    assert receipt_enabled() is True  # 기본 on(4단계 비교 뒤)
    monkeypatch.setenv(RECEIPT_ENV, "on")
    assert receipt_enabled() is True
    monkeypatch.setenv(RECEIPT_ENV, "off")
    assert receipt_enabled() is False


class _FakeLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


class _Approve:
    def with_structured_output(self, schema):
        return self

    def invoke(self, prompt):
        from langgraph_mini.agent.confirmation import ConfirmationDecision

        return ConfirmationDecision(action="approve")


def _transfer_llm(final_text):
    return _FakeLLM([
        AIMessage(content="", tool_calls=[{"name": "transfer_money", "id": "c1",
                                           "args": {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": 100000}}]),
        AIMessage(content=final_text),
    ])


def test_turn_receipts_only_new_requests_and_respect_switch():
    from evals.harness import build_env
    from langgraph.types import Command

    from langgraph_mini.agent.graph import build_graph

    env = build_env("S0")
    app = build_graph(_transfer_llm(""), env.orchestration, _Approve())
    config = {"configurable": {"thread_id": "t-r", "requester_id": "demo-user"}}
    on = TurnReceipts(env.orchestration, "t-r", enabled=True)
    off = TurnReceipts(env.orchestration, "t-r", enabled=False)
    app.invoke({"messages": [("user", "생활비에서 저축으로 10만 원")]}, config=config)
    app.invoke(Command(resume="응"), config=config)
    expected = "[처리 결과] 계좌 이체 · demo-acc-1 → demo-acc-2 · 100,000원 · 완료"
    assert on.reply("") == expected  # LLM 답이 비어도 영수증은 나간다
    assert off.reply("") == ""  # 꺼져 있으면 붙이지 않는다
    assert TurnReceipts(env.orchestration, "t-r", enabled=True).reply("다음 말") == "다음 말"  # 이미 본 요청은 다시 안 붙음


def test_cli_appends_receipt_when_on(monkeypatch, capsys):
    from evals.harness import build_env

    from langgraph_mini import cli
    from langgraph_mini.agent.graph import build_graph

    env = build_env("S0")
    app = build_graph(_transfer_llm("이체했습니다."), env.orchestration, _Approve())
    config = {"configurable": {"thread_id": "t-cli", "requester_id": "demo-user"}}
    monkeypatch.setenv(RECEIPT_ENV, "on")
    monkeypatch.setattr(builtins, "input", lambda prompt="": "응")
    cli._run_and_handle(app, config, {"messages": [("user", "생활비에서 저축으로 10만 원")]}, env.orchestration)
    out = capsys.readouterr().out
    assert "봇> 이체했습니다.\n\n[처리 결과] 계좌 이체 · demo-acc-1 → demo-acc-2 · 100,000원 · 완료" in out

    monkeypatch.setenv(RECEIPT_ENV, "off")
    app2 = build_graph(_transfer_llm("이체했습니다."), build_env("S0").orchestration, _Approve())
    cli._run_and_handle(app2, {"configurable": {"thread_id": "t-cli2", "requester_id": "demo-user"}},
                        {"messages": [("user", "생활비에서 저축으로 10만 원")]})
    out = capsys.readouterr().out
    assert "[처리 결과]" not in out and "봇> 이체했습니다." in out
