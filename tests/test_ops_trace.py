"""운영자 추적 화면(5단계, D5) — 허브 없이: 토큰 401/403, 에이전트 쪽 사슬(대화의 말 → 승인 카드 → 결과), 비밀 가림.

은행 A · 허브까지 잇는 시험은 tests/test_ops_trace_hub.py(BANK_HUB_TEST=1).
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command

from langgraph_mini.account.domain import Account
from langgraph_mini.account.repository import MemoryAccountRepository
from langgraph_mini.account.transaction_repository import MemoryTransactionRepository
from langgraph_mini.agent.confirmation import ConfirmationDecision
from langgraph_mini.agent.graph import build_graph
from langgraph_mini.api.ops import TraceAssembler, build_ops_router, mask_secrets
from langgraph_mini.billing.repository import MemoryBillRepository
from langgraph_mini.card.repository import MemoryCardRepository
from langgraph_mini.card.reissue_request_repository import MemoryReissueRequestRepository
from langgraph_mini.orchestration.actions import Repos, build_actions
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository
from langgraph_mini.orchestration.service import OrchestrationService
from langgraph_mini.orchestration.trace import JsonTraceRepository, MemoryTraceRepository

TOKEN = "ops-token-for-tests"


def _orchestration(trace_repo):
    from langgraph_mini.agent.assembly import assemble_orchestration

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
        base._services, MemoryPendingRepository(), MemoryCompletedRequestRepository(), trace_repo=trace_repo,
    )


class _LLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


class _Decide:
    def __init__(self, *decisions):
        self._decisions = list(decisions)

    def with_structured_output(self, schema):
        return self

    def invoke(self, prompt):
        return self._decisions.pop(0)


def _client(assembler, token=TOKEN):
    app = FastAPI()
    app.include_router(build_ops_router(lambda: assembler, lambda: token))
    return TestClient(app)


def _run_transfer(orchestration, call_id="call-tr-1", thread="t-ops"):
    llm = _LLM([
        AIMessage(content="", tool_calls=[{"name": "transfer_money", "id": call_id,
                                           "args": {"from_id": "a1", "to_id": "a2", "amount": 30_000}}]),
        AIMessage(content="생활비에서 저축으로 3만 원 보냈어요."),
    ])
    # interrupt 재개마다 tool 이 처음부터 다시 돌아 앞의 답("아니 2만 원으로")도 다시 분류된다 — 실제 LLM 처럼 같은 답 revise
    revise = ConfirmationDecision(action="revise", new_params={"amount": 20_000})
    decide = _Decide(revise, revise, ConfirmationDecision(action="approve"))
    app = build_graph(llm, orchestration, decide, terms_search=object())
    config = {"configurable": {"thread_id": thread, "requester_id": "u1"}}
    app.invoke({"messages": [HumanMessage(content="생활비에서 저축으로 3만 원 보내 줘")]}, config=config)
    app.invoke(Command(resume="아니 2만 원으로"), config=config)
    app.invoke(Command(resume="응 그걸로"), config=config)
    return call_id


def test_token_401_403_and_page_closed_without_token():
    assembler = TraceAssembler(_orchestration(MemoryTraceRepository()), bank_base_url=None, bank_admin_token=None)
    client = _client(assembler)
    assert client.get("/ops/api/requests").status_code == 401
    assert client.get("/ops/api/requests", headers={"X-Ops-Token": "wrong"}).status_code == 403
    assert client.get("/ops/api/trace/x", headers={"X-Ops-Token": "wrong"}).status_code == 403
    assert client.get("/ops/api/requests", headers={"X-Ops-Token": TOKEN}).status_code == 200
    assert client.get("/ops/trace").status_code == 200
    closed = _client(assembler, token=None)
    assert closed.get("/ops/api/requests", headers={"X-Ops-Token": "anything"}).status_code == 403
    assert closed.get("/ops/trace").status_code == 403


def test_agent_side_chain_said_card_reply_result():
    orchestration = _orchestration(MemoryTraceRepository())
    call_id = _run_transfer(orchestration)
    client = _client(TraceAssembler(orchestration, bank_base_url=None, bank_admin_token=None))
    headers = {"X-Ops-Token": TOKEN}

    listed = client.get("/ops/api/requests", headers=headers).json()["requests"]
    assert [r["request_id"] for r in listed] == [call_id] and listed[0]["action"] == "account.transfer"
    trace = client.get(f"/ops/api/trace/{call_id}", headers=headers).json()
    assert trace["trace_keys"]["bank_idempotency_key"] == call_id
    assert trace["conversation"]["said"]["text"] == "생활비에서 저축으로 3만 원 보내 줘"
    assert [m["role"] for m in trace["conversation"]["messages"]] == ["user", "assistant"]
    a = trace["approval"]
    assert a["proposed"]["params"]["amount"] == 30_000 and a["params"]["amount"] == 20_000
    assert a["revisions"][0]["params_hash"] == a["params_hash"] != a["proposed"]["params_hash"]
    assert [(r["text"], r["decision"]) for r in a["replies"]] == [("아니 2만 원으로", "revise"), ("응 그걸로", "approve")]
    assert a["approved"]["hash_matches"] is True and a["approved"]["params_hash"] == a["params_hash"]
    o = trace["orchestration"]
    assert o["status"] == "완료" and o["first_result"]["status"] == "성공" and o["result"]["success"] is True
    assert trace["bank"]["available"] is False and trace["hub"]["source"] is None
    assert client.get("/ops/api/trace/nope", headers=headers).status_code == 404


def test_trace_survives_restart_with_json_repo(tmp_path):
    path = tmp_path / "trace.json"
    call_id = _run_transfer(_orchestration(JsonTraceRepository(path)))
    reloaded = JsonTraceRepository(path)  # 다른 프로세스(재시작 뒤)가 같은 파일을 읽음
    kinds = [e["kind"] for e in reloaded.events(call_id)]
    assert kinds == ["proposed", "reply", "revised", "reply", "approved", "result"]
    assert reloaded.recent()[0]["request_id"] == call_id


def test_mask_secrets_hides_keys_tokens_jwt_but_keeps_hashes_and_signatures():
    raw = {
        "request_headers": {"X-Api-Key": "chk_live_abcdef", "X-Signature": "sig==", "X-Bank-Code": "901"},
        "Authorization": "Bearer xyz",
        "idempotency_key": "call_1", "params_hash": "ab" * 32, "request_hash": "cd" * 32,
        "note": "token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkZW1vIn0.c2lnbmF0dXJlLXZhbHVl here",
        "nested": [{"admin_token": "t0ps3cret", "password": "pw"}],
    }
    out = mask_secrets(raw)
    assert out["request_headers"]["X-Api-Key"] == "chk_…(가림)" and out["request_headers"]["X-Signature"] == "sig=="
    assert out["Authorization"].endswith("(가림)") and "xyz" not in out["Authorization"]
    assert out["idempotency_key"] == "call_1" and out["params_hash"] == "ab" * 32 and out["request_hash"] == "cd" * 32
    assert "eyJzdWIi" not in out["note"] and "(가림)" in out["note"]
    assert out["nested"][0] == {"admin_token": "t0ps…(가림)", "password": "pw…(가림)"}
