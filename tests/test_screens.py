"""6단계 다(화면) · 라(같은 문장 함수) — 승인 카드 사람 말 요약, 재시작 복구 안내, 운영자 추적의 "그 요청의 차례",
웹 화면(받는 사람 501 · 마크다운) 배선. LLM · DB 없음."""

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command

from langgraph_mini.account.domain import Account
from langgraph_mini.account.repository import MemoryAccountRepository
from langgraph_mini.account.services.transfer import ConditionalTransferQuote
from langgraph_mini.account.transaction_repository import MemoryTransactionRepository
from langgraph_mini.agent.assembly import assemble_orchestration
from langgraph_mini.agent.confirmation import ConfirmationDecision, _summarize
from langgraph_mini.agent.graph import RECOVERY_PREFIX, build_graph
from langgraph_mini.billing.repository import MemoryBillRepository
from langgraph_mini.card.reissue_request_repository import MemoryReissueRequestRepository
from langgraph_mini.card.repository import MemoryCardRepository
from langgraph_mini.orchestration.actions import Repos, build_actions
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.domain import ActionResult, PendingRequest, PendingStatus, ResultStatus
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository
from langgraph_mini.orchestration.sentences import STATUS_TEXT, build_receipt, followup_line, recovery_line
from langgraph_mini.orchestration.service import OrchestrationService
from langgraph_mini.orchestration.trace import MemoryTraceRepository

STATIC = Path(__file__).resolve().parents[1] / "src" / "langgraph_mini" / "api" / "static"
LABELS = {"a1": "생활비", "a2": "저축", "a5": "여행 자금"}


def _req(action, params, **kw):
    return PendingRequest("r1", "t1", "u1", action, params, labels=dict(LABELS), **kw)


# ── 다-2 승인 카드 ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "action, params, line",
    [
        ("account.transfer", {"from_id": "a1", "to_id": "a2", "amount": 100_000}, "계좌 이체 — 생활비 → 저축, 100,000원"),
        ("account.transfer", {"from_id": "a1", "to_id": "demo-acc-3", "amount": 30_000, "to_account": "901-0002-01",
                              "holder_name": "김철수"}, "계좌 이체 — 생활비 → 901-0002-01 받는 사람 김철수, 30,000원"),
        ("account.transfer_split", {"from_id": "a1", "targets": [("a2", 100_000), ("a5", 50_000)]},
         "나눠 이체 — 생활비 → 저축 100,000원, 여행 자금 50,000원 (합계 150,000원)"),
        ("account.confirm_conditional_transfer", {"quote": ConditionalTransferQuote("a1", "a2", 400_000, 500_000)},
         "조건부 이체 — 생활비 → 저축, 400,000원 (출금 계좌에 100,000원 남김)"),
        ("interbank.transfer", {"from_id": "a1", "to_bank": "902", "to_account": "110-123-0001", "amount": 50_000,
                                "holder_name": "김철수"},
         "다른 은행 이체 — 902은행 110-123-0001 받는 사람 김철수, 50,000원 (출금 계좌 생활비)"),
        ("billing.pay_bill", {"bill_id": "b1", "account_id": "a1"}, "청구서 납부 — b1, 생활비 계좌에서"),
        ("card.block_as_lost", {"card_id": "c1"}, "카드 분실 정지 — c1"),
        ("account.rename", {"account_id": "a2", "new_nickname": "비상금"}, "계좌 별명 변경 — 저축 → '비상금'"),
    ],
)
def test_approval_card_is_plain_words_without_internal_names(action, params, line):
    card = _summarize(_req(action, params))
    assert card["message"] == f"다음 내용을 진행할까요?\n{line}"
    assert action not in card["message"] and "{" not in card["message"]  # 내부 액션 이름 · 사전 없음
    assert card["action"] == action and card["params"] == params  # 운영자 · 시험용으로는 그대로


# ── 라: 같은 문장 함수 — 영수증 · 복구 안내 · 후속 메시지 · 틀린 안내 채점 ──────────────


def test_receipt_recovery_followup_share_one_sentence_and_grader_reads_same_status():
    from evals.evaluators import claims_in

    done = _req("account.transfer", {"from_id": "a1", "to_id": "a2", "amount": 20_000},
                status=PendingStatus.EXECUTED, result=ActionResult(success=True, value=[]))
    receipt = build_receipt(done)
    assert receipt == "[처리 결과] 계좌 이체 · a1 → a2 · 20,000원 · 완료"
    assert recovery_line(done) == "승인 대기 중이던 요청을 이어서 처리했습니다 — 계좌 이체 · a1 → a2 · 20,000원 · 완료"
    assert followup_line(done, done.result) == "앞서 처리 중이던 요청(계좌 이체 · a1 → a2 · 20,000원)이 완료되었습니다."
    expected = {PendingStatus.EXECUTED: {"완료"}, PendingStatus.FAILED: {"실패"},
                PendingStatus.PROCESSING: {"처리중"}, PendingStatus.REJECTED: {"실패"}}
    for status, claims in expected.items():
        request = _req("account.transfer", {"from_id": "a1", "to_id": "a2", "amount": 1},
                       status=status, result=ActionResult(success=status is PendingStatus.EXECUTED))
        assert claims_in(build_receipt(request)) == claims, (status, STATUS_TEXT[status])
        assert claims_in(recovery_line(request)) == claims, status


def _orchestration(trace=None):
    accounts = MemoryAccountRepository()
    accounts.save(Account(account_id="a1", owner_id="u1", nickname="생활비", balance=100_000))
    accounts.save(Account(account_id="a2", owner_id="u1", nickname="저축", balance=0))
    base = assemble_orchestration(
        account_repo=accounts, transaction_repo=MemoryTransactionRepository(), card_repo=MemoryCardRepository(),
        reissue_repo=MemoryReissueRequestRepository(), bill_repo=MemoryBillRepository(),
        pending_repo=MemoryPendingRepository(), completed_repo=MemoryCompletedRequestRepository(),
    )
    return OrchestrationService(
        build_actions(Repos(account=accounts, card=MemoryCardRepository(),
                            reissue_request=MemoryReissueRequestRepository(), bill=MemoryBillRepository())),
        base._services, MemoryPendingRepository(), MemoryCompletedRequestRepository(), trace_repo=trace,
    )


class _LLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


class _Decide:
    def __init__(self, action):
        self.action = action

    def with_structured_output(self, schema):
        return self

    def invoke(self, prompt):
        return ConfirmationDecision(action=self.action)


# ── 다-1 · 다-5 재시작 복구 안내 · 추적 ────────────────────────────────────


def test_recovery_message_is_receipt_sentence_and_is_traced():
    trace = MemoryTraceRepository()
    orchestration = _orchestration(trace)
    config = {"configurable": {"thread_id": "t1", "requester_id": "u1"}}
    call = AIMessage(content="", tool_calls=[{"name": "get_my_accounts", "args": {}, "id": "q"}])
    send = AIMessage(content="", tool_calls=[{"name": "transfer_money", "id": "tr",
                                              "args": {"from_id": "a1", "to_id": "a2", "amount": 20_000}}])
    app1 = build_graph(_LLM([call, send]), orchestration, _Decide("approve"), terms_search=object())
    first = app1.invoke({"messages": [HumanMessage(content="생활비에서 저축으로 2만 원 보내 줘")]}, config=config)
    assert first["__interrupt__"][0].value["message"] == "다음 내용을 진행할까요?\n계좌 이체 — 생활비 → 저축, 20,000원"

    app2 = build_graph(_LLM([]), orchestration, _Decide("approve"), terms_search=object())  # 재시작(새 그래프)
    result = app2.invoke({"messages": [HumanMessage(content="응 아까 그거 보내")]}, config=config)
    text = result["messages"][-1].content
    assert text == (f"{RECOVERY_PREFIX} 승인 대기 중이던 요청을 이어서 처리했습니다 — "
                    "계좌 이체 · a1 → a2 · 20,000원 · 완료")
    assert "ActionResult(" not in text

    from langgraph_mini.api.ops import TraceAssembler

    view = TraceAssembler(orchestration, bank_base_url=None, bank_admin_token=None).trace("tr")
    conversation = view["conversation"]
    assert [(m["role"], m["text"]) for m in conversation["turn"]] == [
        ("user", "생활비에서 저축으로 2만 원 보내 줘"), ("user", "응 아까 그거 보내"), ("assistant", text)]


def test_ops_trace_shows_that_requests_turn_first_and_folds_the_rest():
    from langgraph_mini.api.ops import TraceAssembler

    trace = MemoryTraceRepository()
    orchestration = _orchestration(trace)
    config = {"configurable": {"thread_id": "t1", "requester_id": "u1"}}
    llm = _LLM([
        AIMessage(content="", tool_calls=[{"name": "transfer_money", "id": "tr",
                                           "args": {"from_id": "a1", "to_id": "a2", "amount": 30_000}}]),
        AIMessage(content="3만 원 보냈어요."),
        AIMessage(content="오늘은 맑아요."),
    ])
    app = build_graph(llm, orchestration, _Decide("approve"), terms_search=object())
    app.invoke({"messages": [HumanMessage(content="생활비에서 저축으로 3만 원 보내 줘")]}, config=config)
    app.invoke(Command(resume="응"), config=config)
    app.invoke({"messages": [HumanMessage(content="오늘 날씨 어때?")]}, config=config)
    conversation = TraceAssembler(orchestration, bank_base_url=None, bank_admin_token=None).trace("tr")["conversation"]
    assert [m["text"] for m in conversation["turn"]] == ["생활비에서 저축으로 3만 원 보내 줘", "3만 원 보냈어요."]
    assert [m["text"] for m in conversation["others"]] == ["오늘 날씨 어때?", "오늘은 맑아요."]
    assert len(conversation["messages"]) == 4
    assert "같은 대화의 다른 말" in (STATIC / "ops.html").read_text(encoding="utf-8")


def test_unsourced_proposal_shows_in_ops_trace_without_card():
    from langgraph_mini.api.ops import TraceAssembler

    trace = MemoryTraceRepository()
    orchestration = _orchestration(trace)
    config = {"configurable": {"thread_id": "t1", "requester_id": "u1"}}
    llm = _LLM([
        AIMessage(content="", tool_calls=[{"name": "transfer_money", "id": "tr",
                                           "args": {"from_id": "a1", "to_id": "a2", "amount": 99_000}}]),
        AIMessage(content="얼마를 보낼까요?"),
    ])
    app = build_graph(llm, orchestration, _Decide("approve"), terms_search=object())
    result = app.invoke({"messages": [HumanMessage(content="저축으로 돈 좀 보내 줘")]}, config=config)
    assert not result.get("__interrupt__")
    tool_text = [m.content for m in result["messages"] if getattr(m, "tool_call_id", None) == "tr"][0]
    assert tool_text.startswith("확인 필요(UnsourcedValueError)") and "금액 99,000원" in tool_text
    view = TraceAssembler(orchestration, bank_base_url=None, bank_admin_token=None).trace("tr")
    assert view["approval"]["action"] == "account.transfer" and view["approval"]["proposed"] is None
    assert "금액 99,000원" in view["approval"]["unsourced"][0]["problems"][0]
    assert view["conversation"]["said"]["text"] == "저축으로 돈 좀 보내 줘"


# ── 다-3 · 다-4 웹 화면 배선(정적 파일) ─────────────────────────────────────


def test_chat_page_skips_501_recipients_and_renders_markdown_safely():
    html = (STATIC / "chat.html").read_text(encoding="utf-8")
    assert "err.status !== 501" in html  # 은행 백엔드의 받는 사람 목록 501 은 알림 없이
    assert "function renderMarkdown" in html and "escapeHtml(text).split" in html  # 이스케이프 먼저
    assert "q.textContent = question" in html  # 승인 카드는 글자 그대로(HTML 해석 안 함)


def test_pending_result_wording_is_generic():
    from langgraph_mini.agent.propose_tools import _format_result

    text = _format_result(ActionResult(success=False, status=ResultStatus.PENDING, error_type="BankOutcomeUnknownError"))
    assert text.startswith("처리 중 — 완료 아님") and "확정되면" in text
