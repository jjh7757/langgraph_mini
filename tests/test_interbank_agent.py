"""3단계 에이전트 쪽(허브 없이): 결과 셋(D2) · "처리 중" 안내 · 후속 메시지 한 번 · 메모리 백엔드의 "지원 안 함" ·
다른 은행 승인 카드. 실제 은행 + 허브와 붙는 시험은 tests/test_bank_hub.py(BANK_HUB_TEST=1)."""

import json

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command

from langgraph_mini import json_codec
from langgraph_mini.account.domain import Account
from langgraph_mini.account.repository import MemoryAccountRepository
from langgraph_mini.account.transaction_repository import MemoryTransactionRepository
from langgraph_mini.agent.assembly import assemble_orchestration
from langgraph_mini.agent.confirmation import ConfirmationDecision, _summarize
from langgraph_mini.agent.graph import SYSTEM_PROMPT, build_graph, deliver_followups
from langgraph_mini.agent.propose_tools import _format_result, build_tools
from langgraph_mini.billing.repository import MemoryBillRepository
from langgraph_mini.card.repository import MemoryCardRepository
from langgraph_mini.card.reissue_request_repository import MemoryReissueRequestRepository
from langgraph_mini.interbank.domain import (
    InterbankTransfer,
    InterbankTransferStatus,
    RecipientInfo,
    in_progress,
)
from langgraph_mini.orchestration.actions import Repos, Services, build_actions
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.domain import ActionResult, PendingRequest, PendingStatus, ResultStatus
from langgraph_mini.orchestration.followups import (
    FollowupService,
    JsonFollowupRepository,
    MemoryFollowupRepository,
)
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository
from langgraph_mini.orchestration.service import OrchestrationService

CONFIG = {"configurable": {"thread_id": "t1", "requester_id": "u1"}}


def _memory_orchestration():
    account_repo = MemoryAccountRepository()
    account_repo.save(Account(account_id="a1", owner_id="u1", nickname="생활비", balance=100_000))
    return assemble_orchestration(
        account_repo=account_repo,
        transaction_repo=MemoryTransactionRepository(),
        card_repo=MemoryCardRepository(),
        reissue_repo=MemoryReissueRequestRepository(),
        bill_repo=MemoryBillRepository(),
        pending_repo=MemoryPendingRepository(),
        completed_repo=MemoryCompletedRequestRepository(),
    )


class FakeInterbank:
    """은행 백엔드 대역: 끝자리 0003 은 처리 중, 그 밖은 완료. finish() 뒤 get_transfer 가 확정을 준다."""

    def __init__(self):
        self.status = InterbankTransferStatus.PENDING
        self.sent = 0

    def inquire_recipient(self, to_bank, to_account):
        return RecipientInfo(to_bank, to_account, "김철수")

    def _transfer(self, status):
        return InterbankTransfer("tid-1", "a1", "902", "110-123-0003", "김철수", 50_000, status)

    def transfer(self, from_id, to_bank, to_account, amount, holder_name):
        self.sent += 1
        if to_account.endswith("0003"):
            return in_progress(self._transfer(InterbankTransferStatus.PENDING))
        return self._transfer(InterbankTransferStatus.COMPLETED)

    def get_transfer(self, transfer_id):
        return self._transfer(self.status)


def _fake_bank_orchestration(fake):
    account_repo = MemoryAccountRepository()
    account_repo.save(Account(account_id="a1", owner_id="u1", nickname="생활비", balance=100_000))
    memory = _memory_orchestration()
    services = Services(**{**memory._services.__dict__, "interbank": fake})
    repo = MemoryFollowupRepository()
    orchestration = OrchestrationService(
        build_actions(Repos(account=account_repo, card=MemoryCardRepository(),
                            reissue_request=MemoryReissueRequestRepository(), bill=MemoryBillRepository())),
        services,
        MemoryPendingRepository(),
        MemoryCompletedRequestRepository(),
        followup_repo=repo,
    )
    return orchestration, FollowupService(orchestration, repo)


class _FakeLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        self.tools = tools
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


class _Approve:
    def with_structured_output(self, schema):
        class _S:
            def invoke(self, prompt):
                return ConfirmationDecision(action="approve")

        return _S()


def test_action_result_status_defaults_and_old_records_decode():
    assert ActionResult(success=True).status is ResultStatus.SUCCEEDED
    assert ActionResult(success=False, error_type="X").status is ResultStatus.FAILED
    pending = ActionResult(success=False, value=1, status=ResultStatus.PENDING)
    assert pending.pending and not pending.success
    old = {"__dataclass__": "langgraph_mini.orchestration.domain.ActionResult",
           "fields": {"success": True, "value": 3, "error_type": None, "error_message": None}}
    decoded = json_codec.decode(old)  # status 칸이 생기기 전에 저장된 기록
    assert decoded == ActionResult(success=True, value=3) and decoded.status is ResultStatus.SUCCEEDED
    assert json_codec.decode(json_codec.encode(pending)) == pending


def test_pending_result_text_says_not_completed():
    transfer = InterbankTransfer("tid", "a1", "902", "110-123-0003", "김철수", 50_000, InterbankTransferStatus.PENDING)
    text = _format_result(ActionResult(success=False, value=transfer, status=ResultStatus.PENDING))
    assert text.startswith("처리 중 — 완료 아님") and "확정되면" in text and not text.startswith("완료")


def test_build_tools_default_stays_22_and_graph_adds_two_interbank_tools():
    orchestration = _memory_orchestration()
    assert len(build_tools(orchestration, object())) == 22
    llm = _FakeLLM([])
    build_graph(llm, orchestration, _Approve())
    names = [t.name for t in llm.tools]
    # 5단계: 약관 검색 search_terms 가 다른 은행 두 개 앞에 더해져 25개(예전 24개 그대로 + 1).
    assert len(names) == 25 and names[-2:] == ["inquire_recipient", "transfer_to_other_bank"]
    assert names[-3] == "search_terms"
    assert "다른 은행 이체 규칙" in SYSTEM_PROMPT and "완료라고 말하지 마세요" in SYSTEM_PROMPT


def test_memory_backend_interbank_tools_say_not_supported_without_approval():
    orchestration = _memory_orchestration()
    tools = {t.name: t for t in build_tools(orchestration, _Approve(), include_interbank=True)}
    out = tools["inquire_recipient"].invoke({"to_bank": "902", "to_account": "110-123-0001"}, config=CONFIG)
    assert out.startswith("실패(InterbankNotSupportedError)")
    msg = tools["transfer_to_other_bank"].invoke(
        {"type": "tool_call", "id": "c1", "name": "transfer_to_other_bank",
         "args": {"from_id": "a1", "to_bank": "902", "to_account": "110-123-0001", "amount": 1, "holder_name": "김철수"}},
        config=CONFIG,
    )
    assert msg.content.startswith("실패(InterbankNotSupportedError)")
    assert orchestration.get_pending("t1") == []


def test_approval_card_shows_bank_account_name_amount():
    request = PendingRequest("r", "t", "u1", "interbank.transfer",
                             {"from_id": "a1", "to_bank": "902", "to_account": "110-123-0001", "amount": 50_000,
                              "holder_name": "김철수"})
    card = _summarize(request)
    assert "902은행 110-123-0001 받는 사람 김철수, 50,000원" in card["message"]
    assert card["card"]["받는 사람"] == "김철수" and card["card"]["금액"] == 50_000


def test_in_progress_result_then_followup_once_and_in_graph_state():
    fake = FakeInterbank()
    orchestration, followups = _fake_bank_orchestration(fake)
    llm = _FakeLLM([
        AIMessage(content="", tool_calls=[{"name": "inquire_recipient", "id": "q1",
                                           "args": {"to_bank": "902", "to_account": "110-123-0003"}}]),
        AIMessage(content="", tool_calls=[{"name": "transfer_to_other_bank", "id": "t1",
                                           "args": {"from_id": "a1", "to_bank": "902", "to_account": "110-123-0003",
                                                    "amount": 50_000, "holder_name": "김철수"}}]),
        AIMessage(content="처리 중이에요."),
    ])
    app = build_graph(llm, orchestration, _Approve())
    # 6단계: 금액 · 은행 · 계좌번호는 사용자 말에 있어야 승인 카드가 뜬다(출처 검사)
    result = app.invoke({"messages": [HumanMessage(content="a1에서 902은행 110-123-0003 김철수님께 5만 원 보내 줘")]},
                        config=CONFIG)
    assert result["__interrupt__"][0].value["card"]["받는 사람"] == "김철수"
    result = app.invoke(Command(resume="응"), config=CONFIG)
    tool_text = [m.content for m in result["messages"] if getattr(m, "tool_call_id", None) == "t1"][0]
    assert tool_text.startswith("처리 중 — 완료 아님")
    request = orchestration.get_history("t1")[0]
    assert request.status is PendingStatus.PROCESSING and request.result.pending

    assert deliver_followups(app, CONFIG, followups) == []  # 아직 처리 중
    fake.status = InterbankTransferStatus.COMPLETED
    first = deliver_followups(app, CONFIG, followups)
    assert first == ["[후속 안내] 앞서 처리 중이던 902은행 110-123-0003 김철수님께 보낸 50,000원 이체가 완료되었습니다."]
    assert deliver_followups(app, CONFIG, followups) == [] and followups.check("t1") == []
    contents = [m.content for m in app.get_state(CONFIG).values["messages"]]
    assert contents.count(first[0]) == 1
    resolved = orchestration.get_history("t1")[0]
    assert resolved.status is PendingStatus.EXECUTED and resolved.result.success
    assert fake.sent == 1


def test_failed_followup_message_mentions_refund():
    fake = FakeInterbank()
    orchestration, followups = _fake_bank_orchestration(fake)
    orchestration.propose("interbank.transfer", {"from_id": "a1", "to_bank": "902", "to_account": "110-123-0003",
                                                 "amount": 50_000, "holder_name": "김철수"}, "u1", "t9", "r9")
    assert orchestration.approve("r9").pending
    fake.status = InterbankTransferStatus.FAILED
    messages = followups.check("t9")
    assert len(messages) == 1 and "실패" in messages[0] and "되돌렸습니다" in messages[0]
    resolved = orchestration.get_history("t9")[0]
    assert resolved.status is PendingStatus.FAILED and resolved.result.error_type == "InterbankTransferFailedError"


def test_json_followup_repository_marks_once(tmp_path):
    from langgraph_mini.orchestration.followups import Followup

    repo = JsonFollowupRepository(tmp_path / "followups.json")
    repo.save(Followup("r1", "t1", "u1", "interbank.get_transfer", {"transfer_id": "x"}))
    assert [f.request_id for f in repo.find_waiting("t1")] == ["r1"]
    assert repo.mark_delivered("r1", "끝") is True
    assert repo.mark_delivered("r1", "끝") is False
    again = JsonFollowupRepository(tmp_path / "followups.json")  # 다시 열어도(재시작) 알린 것으로 남음
    assert again.find_waiting("t1") == [] and again.mark_delivered("r1", "끝") is False
    raw = json.loads((tmp_path / "followups.json").read_text(encoding="utf-8"))
    assert raw["r1"]["fields"]["message"] == "끝"


def test_memory_backend_transfer_by_account_number_says_not_supported_without_card():
    """6단계 나-1: transfer_money 의 to_id 가 계좌번호면 같은 은행 수취 조회를 거친다 — 메모리 백엔드는 지원 안 함(카드 없음)."""
    orchestration = _memory_orchestration()
    tools = {t.name: t for t in build_tools(orchestration, _Approve(), include_interbank=True)}
    msg = tools["transfer_money"].invoke(
        {"type": "tool_call", "id": "c1", "name": "transfer_money",
         "args": {"from_id": "a1", "to_id": "901-0002-01", "amount": 1}},
        config=CONFIG,
    )
    assert msg.content.startswith("실패(InterbankNotSupportedError)")
    assert orchestration.get_pending("t1") == []
