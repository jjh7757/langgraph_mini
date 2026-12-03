"""운영자 추적 화면(5단계, D5 — 사용 장면 6)을 실제 은행 A + 로컬 허브 + SimBank 로(LLM 없음, 가짜 LLM).

한 요청이 화면 데이터(GET /ops/api/trace/{request_id})에서 끝까지 이어지는지:
  같은 은행 이체 · 다른 은행 이체(완료 · 처리 중 → 완료) · 재시작 복구 뒤 요청 하나. 비밀(API 키 · 토큰)은 가림.
BANK_HUB_TEST=1 일 때만 돈다(허브 시험 픽스처 evals/hubstack.py 재사용). DB 는 BANK_HUB_TEST_DATABASE_URL 의 이름 뒤에
_ops 를 붙인 것(다른 허브 시험과 겹치지 않게).
"""

import json
import os
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command

from evals.hubstack import start_hub_stack, wait_until

pytestmark = pytest.mark.skipif(
    not os.environ.get("BANK_HUB_TEST"), reason="BANK_HUB_TEST not set — 허브 연결 시험은 건너뜀"
)

BANK_DB_URL = os.environ.get(
    "BANK_HUB_TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:55432/bank_hub_test"
) + "_ops"
ADMIN = "bank-admin-token-" + uuid.uuid4().hex
OPS = "ops-token-" + uuid.uuid4().hex
OK_ACCOUNT, SLOW_ACCOUNT = "110-123-0001", "110-123-0003"


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    with start_hub_stack(tmp_path_factory.mktemp("ops_hub"), BANK_DB_URL, bank_env={"BANK_ADMIN_TOKEN": ADMIN},
                         proxy=False) as hub_env:
        yield hub_env


class _LLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


class _Approve:
    def with_structured_output(self, schema):
        from langgraph_mini.agent.confirmation import ConfirmationDecision

        class _A:
            def invoke(self, prompt):
                return ConfirmationDecision(action="approve")

        return _A()


def _client(orchestration, env, *, hub=True):
    from langgraph_mini.api.ops import TraceAssembler, build_ops_router

    assembler = TraceAssembler(
        orchestration, bank_base_url=env.bank_url, bank_admin_token=ADMIN,
        hub_url=env.hub_url if hub else None, hub_admin_token=env.admin_token if hub else None,
    )
    app = FastAPI()
    app.include_router(build_ops_router(lambda: assembler, lambda: OPS))
    return TestClient(app)


def _trace(client, request_id):
    r = client.get(f"/ops/api/trace/{request_id}", headers={"X-Ops-Token": OPS})
    assert r.status_code == 200, r.text
    return r.json()


def _no_secrets(env, trace):
    text = json.dumps(trace, ensure_ascii=False)
    for secret in (env.api_key, ADMIN, OPS, env.admin_token, env.signing_key):
        assert secret not in text


def _interbank_scene(call, to_account, amount, final):
    return [
        AIMessage(content="", tool_calls=[{"name": "inquire_recipient", "id": f"{call}-q",
                                           "args": {"to_bank": "902", "to_account": to_account}}]),
        AIMessage(content="", tool_calls=[{"name": "transfer_to_other_bank", "id": call,
                                           "args": {"from_id": "demo-acc-2", "to_bank": "902", "to_account": to_account,
                                                    "amount": amount, "holder_name": "김철수"}}]),
        AIMessage(content=final),
    ]


def _run(orchestration, responses, said, thread):
    from langgraph_mini.agent.graph import build_graph

    app = build_graph(_LLM(responses), orchestration, _Approve(), terms_search=object())
    config = {"configurable": {"thread_id": thread, "requester_id": "demo-user"}}
    first = app.invoke({"messages": [HumanMessage(content=said)]}, config=config)
    assert first.get("__interrupt__"), "승인 카드가 떠야 함"
    return app, config, app.invoke(Command(resume="응 보내 줘"), config=config)


def test_same_bank_transfer_chain(env):
    from langgraph_mini.orchestration.trace import MemoryTraceRepository

    orchestration, _ = env.agent(trace_repo=MemoryTraceRepository())
    call = f"ops-in-{uuid.uuid4().hex[:8]}"
    llm = [AIMessage(content="", tool_calls=[{"name": "transfer_money", "id": call,
                                              "args": {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": 10_000}}]),
           AIMessage(content="1만 원 보냈어요.")]
    _run(orchestration, llm, "생활비에서 저축으로 만 원 보내 줘", call)
    trace = _trace(_client(orchestration, env), call)
    assert trace["conversation"]["said"]["text"] == "생활비에서 저축으로 만 원 보내 줘"
    assert trace["approval"]["replies"][0]["text"] == "응 보내 줘" and trace["approval"]["approved"]["hash_matches"]
    assert trace["orchestration"]["status"] == "완료"
    bank = trace["bank"]["data"]
    assert bank["idempotency_key"] == call and bank["idempotency"][0]["status_code"] in (200, 201)
    assert [t["amount"] for t in bank["transfers"]] == [10_000] and len(bank["transactions"]) == 2
    assert trace["hub"]["source"] is None and bank["interbank_transfers"] == []
    _no_secrets(env, trace)


def test_interbank_completed_chain_with_hub_admin_and_bank_kept_raw(env):
    from langgraph_mini.orchestration.trace import MemoryTraceRepository

    orchestration, _ = env.agent(trace_repo=MemoryTraceRepository())
    call = f"ops-ok-{uuid.uuid4().hex[:8]}"
    # 6단계: 받는 은행 · 계좌번호 · 금액이 사용자 말에 있어야 승인 카드가 뜬다(출처 검사)
    _run(orchestration, _interbank_scene(call, OK_ACCOUNT, 20_000, "보냈어요."), f"철수한테 902은행 {OK_ACCOUNT}로 2만 원",
         call)
    trace = _trace(_client(orchestration, env), call)
    [ib] = trace["bank"]["data"]["interbank_transfers"]
    tid = ib["transfer_id"]
    assert trace["trace_keys"]["hub_transfer_ids"] == [tid]
    assert ib["status"] == "COMPLETED" and [e["to"] for e in ib["status_events"]] == ["SENDING", "COMPLETED"]
    assert ib["hub_exchanges"][0]["verified"] is True and ib["hub_exchanges"][0]["request_headers"]["X-Api-Key"].endswith("(가림)")
    hub = trace["hub"]
    assert hub["source"] == "hub_admin_api"
    [h] = hub["transfers"]
    assert h["transfer_id"] == tid and h["events"] and h["events"][-1]["to"] == "COMPLETED"
    assert any(e["direction"] == "REQUEST_IN" and tid in e["body"] for e in h["evidence"])
    _no_secrets(env, trace)
    # 허브 관리자 API 설정이 없으면 은행 A 가 보관한 서명 원문으로
    kept = _trace(_client(orchestration, env, hub=False), call)["hub"]
    assert kept["source"] == "bank_kept_raw" and kept["transfers"][0]["hub_exchanges"][0]["path"] == "/v1/transfers"


def test_interbank_pending_then_completed_chain(env):
    from langgraph_mini.agent.graph import deliver_followups
    from langgraph_mini.orchestration.trace import MemoryTraceRepository

    orchestration, followups = env.agent(trace_repo=MemoryTraceRepository())
    env.worker(False)  # 은행 확인 작업을 멈춰 처리 중을 붙잡아 둔다
    try:
        call = f"ops-slow-{uuid.uuid4().hex[:8]}"
        app, config, _ = _run(orchestration, _interbank_scene(call, SLOW_ACCOUNT, 30_000, "처리 중이에요."),
                              f"철수한테 902은행 {SLOW_ACCOUNT}로 3만 원(느린 계좌)", call)
        client = _client(orchestration, env)
        early = _trace(client, call)
        assert early["orchestration"]["status"] == "처리중" and early["orchestration"]["first_result"]["status"] == "처리중"
    finally:
        env.worker(True)
    wait_until(lambda: deliver_followups(app, config, followups), 60, 0.5, "후속 메시지")
    trace = _trace(client, call)
    o = trace["orchestration"]
    assert o["status"] == "완료" and o["resolved"]["status"] == "성공" and len(o["followups"]) == 1
    [ib] = trace["bank"]["data"]["interbank_transfers"]
    assert [e["to"] for e in ib["status_events"]] == ["SENDING", "PENDING", "COMPLETED"]
    assert {x["method"] for x in ib["hub_exchanges"]} >= {"POST", "GET"}
    assert trace["hub"]["transfers"][0]["events"][-1]["to"] == "COMPLETED"
    _no_secrets(env, trace)


def test_restart_recovery_request_chain(env, tmp_path):
    from langgraph_mini.agent.graph import build_graph
    from langgraph_mini.orchestration.completed_repository_json import JsonCompletedRequestRepository
    from langgraph_mini.orchestration.pending_repository_json import JsonPendingRepository
    from langgraph_mini.orchestration.trace import JsonTraceRepository

    def repos():
        return dict(trace_repo=JsonTraceRepository(tmp_path / "trace.json"),
                    pending_repo=JsonPendingRepository(tmp_path / "pending.json"),
                    completed_repo=JsonCompletedRequestRepository(tmp_path / "completed.json"))

    call = f"ops-rs-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": call, "requester_id": "demo-user"}}
    before, _ = env.agent(**repos())
    llm = [AIMessage(content="", tool_calls=[{"name": "transfer_money", "id": call,
                                              "args": {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": 7_000}}])]
    first = build_graph(_LLM(llm), before, _Approve(), terms_search=object()).invoke(
        {"messages": [HumanMessage(content="저축으로 7천 원")]}, config=config)
    assert first.get("__interrupt__")
    # 승인 카드가 뜬 채 에이전트가 죽었다 켜짐 — 저장소(JSON)만 이어받아 Orchestration · 그래프를 새로
    after, _ = env.agent(**repos())
    app2 = build_graph(_LLM([]), after, _Approve(), terms_search=object())
    result = app2.invoke({"messages": [HumanMessage(content="응 아까 그거 보내")]}, config=config)
    assert result["messages"][-1].content.startswith("(재시작 후 이어서 처리)")
    trace = _trace(_client(after, env), call)
    assert trace["conversation"]["said"]["text"] == "저축으로 7천 원"
    assert [m["text"] for m in trace["conversation"]["messages"] if m["role"] == "user"] == ["저축으로 7천 원", "응 아까 그거 보내"]
    assert [(r["text"], r["decision"]) for r in trace["approval"]["replies"]] == [("응 아까 그거 보내", "approve")]
    assert trace["orchestration"]["status"] == "완료"
    bank = trace["bank"]["data"]
    assert [t["amount"] for t in bank["transfers"]] == [7_000] and len(bank["idempotency"]) == 1
    _no_secrets(env, trace)
