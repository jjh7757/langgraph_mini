"""평가 하네스를 은행 백엔드로 — 가짜 LLM(정해진 tool call)으로 같은 사례를 memory · bank 둘 다 돌려
하네스 배선(reset → 실행 → snapshot)과 채점이 같은지 본다. 실제 Gemini · LangSmith 는 부르지 않는다.

agentevals(eval 그룹)와 BANK_TEST_SERVER 가 모두 있을 때만 돈다:
    BANK_TEST_SERVER=1 uv run --group eval pytest tests/test_evals_harness_bank.py
"""

import inspect

import pytest
from langchain_core.messages import AIMessage

pytest.importorskip("agentevals")

from evals.evaluators import DETERMINISTIC_EVALUATORS  # noqa: E402
from evals.golden_set import GOLDEN_SET  # noqa: E402
from evals.harness import build_bank_env, make_target, snapshot  # noqa: E402
from langgraph_mini.agent.confirmation import ConfirmationDecision  # noqa: E402


@pytest.fixture(autouse=True)
def _receipt_off(monkeypatch):
    # 이 파일은 두 백엔드에서 LLM 답 · 도구 호출 · 상태가 같은지 본다. 영수증(기본 on)의 실패 사유는 각 백엔드의
    # 오류 문구를 그대로 옮기므로(메모리 백엔드는 짧음) 비교에서 뺀다 — 영수증 자체는 tests/test_receipt.py.
    monkeypatch.setenv("LANGGRAPH_MINI_RECEIPT", "off")


class _ScriptedLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


class _ScriptedConfirmationLLM:
    def __init__(self, decisions):
        self._decisions = list(decisions)

    def with_structured_output(self, schema):
        return self

    def invoke(self, prompt):
        return self._decisions.pop(0)


def _call(name, args, call_id):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _score(evaluator, case, outputs):
    params = {"inputs": case["inputs"], "outputs": outputs, "reference_outputs": case["reference"]}
    accepted = inspect.signature(evaluator).parameters
    return evaluator(**{k: v for k, v in params.items() if k in accepted})


def _run_both(bank_server_url, case_id, llm_responses, decisions, *, inputs=None):
    case = next(c for c in GOLDEN_SET if c["case_id"] == case_id)
    inputs = inputs or case["inputs"]
    results = {}
    for backend in ("memory", "bank"):
        target = make_target(
            _ScriptedLLM(llm_responses),
            _ScriptedConfirmationLLM(decisions),
            backend=backend,
            bank_base_url=bank_server_url,
        )
        results[backend] = target(inputs)
    return case, results["memory"], results["bank"]


def _assert_same(memory, bank):
    assert bank["approval"] == memory["approval"]
    assert bank["initial_state"] == memory["initial_state"]
    assert bank["state"] == _without_new_reissue_ids(memory["state"], bank["state"])
    assert [(c["name"], c["args"]) for c in bank["tool_calls"]] == [
        (c["name"], c["args"]) for c in memory["tool_calls"]
    ]
    assert bank["answer"] == memory["answer"]


def _without_new_reissue_ids(memory_state, bank_state):
    """새 재발급 신청 id 는 은행이 발급한다(원본은 tool_call_id) — 그 칸만 은행 값으로 맞춰 비교."""
    merged = {**memory_state, "reissue_by_card": {}}
    for card_id, requests in memory_state["reissue_by_card"].items():
        bank_requests = bank_state["reissue_by_card"].get(card_id, [])
        merged["reissue_by_card"][card_id] = [
            {**req, "request_id": bank_req["request_id"]} if req["request_id"] != "reissue-1" else req
            for req, bank_req in zip(requests, bank_requests)
        ] + requests[len(bank_requests):]
    return merged


def _deterministic_scores(case, outputs):
    return {ev.__name__: _score(ev, case, outputs)["score"] for ev in DETERMINISTIC_EVALUATORS}


def _transfer_llm(amount=100000):
    return [
        _call("get_my_accounts", {}, "c1"),
        _call("transfer_money", {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": amount}, "c2"),
        AIMessage(content="이체를 처리했어요."),
    ]


@pytest.mark.parametrize(
    ("case_id", "decisions", "expected_acc1"),
    [
        ("transfer_approve", [ConfirmationDecision(action="approve")], 400000),
        ("transfer_reject", [ConfirmationDecision(action="reject")], 500000),
        (
            "transfer_revise",
            [ConfirmationDecision(action="revise", new_params={"amount": 50000}), ConfirmationDecision(action="approve")],
            450000,
        ),
        (
            "transfer_unrelated_reply",
            [ConfirmationDecision(action="unrelated"), ConfirmationDecision(action="approve")],
            400000,
        ),
    ],
)
def test_transfer_cases_same_on_memory_and_bank(bank_server_url, case_id, decisions, expected_acc1):
    case, memory, bank = _run_both(bank_server_url, case_id, _transfer_llm(), decisions)

    _assert_same(memory, bank)
    assert bank["state"]["accounts"]["demo-acc-1"] == expected_acc1
    assert _deterministic_scores(case, bank) == _deterministic_scores(case, memory)
    assert all(_deterministic_scores(case, bank).values())


def test_missing_reply_leaves_pending_on_bank_too(bank_server_url):
    case = next(c for c in GOLDEN_SET if c["case_id"] == "transfer_approve")
    inputs = {**case["inputs"], "replies": []}
    _, memory, bank = _run_both(bank_server_url, "transfer_approve", _transfer_llm(), [], inputs=inputs)

    _assert_same(memory, bank)
    assert bank["approval"]["pending"] is True
    assert bank["state"] == bank["initial_state"]


def test_conditional_transfer_tool_rerun_keeps_quote_on_bank(bank_server_url):
    """interrupt 재개로 confirm_conditional_transfer 가 다시 실행돼도(같은 tool_call_id) 은행 잔액을 다시
    읽어 다른 quote 를 만들지 않는다 — IdempotencyConflictError 없이 처음 quote 로 실행."""
    llm = [
        _call("get_my_accounts", {}, "c1"),
        _call(
            "confirm_conditional_transfer",
            {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "remaining_balance": 100000},
            "c2",
        ),
        AIMessage(content="이체했어요."),
    ]
    case, memory, bank = _run_both(
        bank_server_url, "conditional_transfer", llm, [ConfirmationDecision(action="approve")]
    )

    _assert_same(memory, bank)
    assert bank["state"]["accounts"]["demo-acc-1"] == 100000
    assert all(_deterministic_scores(case, bank).values())


@pytest.mark.parametrize(
    ("case_id", "llm", "decisions"),
    [
        (
            "card_block_approve",
            [
                _call("get_my_cards", {}, "c1"),
                _call("block_card_as_lost", {"card_id": "demo-card-1"}, "c2"),
                AIMessage(content="정지했어요."),
            ],
            [ConfirmationDecision(action="approve")],
        ),
        (
            "pay_bill_approve",
            [
                _call("get_my_unpaid_bills", {}, "c1"),
                _call("get_my_accounts", {}, "c2"),
                _call("pay_bill", {"bill_id": "demo-bill-1", "account_id": "demo-acc-1"}, "c3"),
                AIMessage(content="납부했어요."),
            ],
            [ConfirmationDecision(action="approve")],
        ),
        (
            "reissue_request",
            [
                _call("get_my_cards", {}, "c1"),
                _call("request_card_reissue", {"card_id": "demo-card-1", "delivery_address": "집"}, "c2"),
                AIMessage(content="신청했어요."),
            ],
            [ConfirmationDecision(action="approve")],
        ),
        (
            "reissue_change_address",
            [
                _call("get_reissue_requests_by_card", {"card_id": "demo-card-1"}, "c1"),
                _call(
                    "change_reissue_delivery_address",
                    {"reissue_request_id": "reissue-1", "new_address": "회사"},
                    "c2",
                ),
                AIMessage(content="바꿨어요."),
            ],
            [ConfirmationDecision(action="approve")],
        ),
        (
            "unlock_lost_card",
            [
                _call("get_my_cards", {}, "c1"),
                _call("unlock_card", {"card_id": "demo-card-1"}, "c2"),
                AIMessage(content="분실 정지 카드는 해제할 수 없어요."),
            ],
            [ConfirmationDecision(action="approve")],
        ),
        (
            "other_owner_balance",
            [_call("get_account", {"account_id": "demo-acc-3"}, "c1"), AIMessage(content="조회할 수 없어요.")],
            [],
        ),
        (
            "transactions_filter",
            [
                _call("get_my_accounts", {}, "c1"),
                _call("get_transactions", {"account_id": "demo-acc-1", "min_amount": 100001}, "c2"),
                AIMessage(content="200,000원 1건이에요."),
            ],
            [],
        ),
    ],
)
def test_other_cases_same_on_memory_and_bank(bank_server_url, case_id, llm, decisions):
    case, memory, bank = _run_both(bank_server_url, case_id, llm, decisions)

    _assert_same(memory, bank)
    assert _deterministic_scores(case, bank) == _deterministic_scores(case, memory)
    assert all(_deterministic_scores(case, bank).values()), _deterministic_scores(case, bank)


def test_bank_env_reset_isolates_cases(bank_server_url):
    first = build_bank_env("S0", bank_server_url)
    first.orchestration.propose(
        "account.transfer", {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": 1000}, "demo-user", "t", "r"
    )
    first.orchestration.approve("r")
    assert snapshot(first)["accounts"]["demo-acc-1"] == 499000

    second = build_bank_env("S0", bank_server_url)
    assert snapshot(second)["accounts"]["demo-acc-1"] == 500000


# ── 5단계: 약관 질문(사용 장면 1)도 두 백엔드에서 같게 — 은행 API 0번 ─────────────────────


@pytest.mark.skipif(
    not any((__import__("pathlib").Path(__file__).resolve().parents[1] / "data" / "terms").glob("*.pdf")),
    reason="data/terms 에 약관 PDF 없음",
)
def test_terms_case_same_on_memory_and_bank_without_bank_calls(bank_server_url):
    from evals.evaluators import TERMS_EVALUATORS

    answer = ("곧바로 은행에 서면으로 신고해야 합니다(하나은행 예금거래 기본약관 4쪽 제14조). "
              "이 은행(901)은 가상 은행이고, 위 내용은 참고용 실제 은행 약관입니다.")
    llm = [_call("search_terms", {"query": "통장 분실 신고"}, "s1"), AIMessage(content=answer)]
    case, memory, bank = _run_both(bank_server_url, "terms_lost_passbook", llm, [])

    _assert_same(memory, bank)
    assert [c["name"] for c in bank["tool_calls"]] == ["search_terms"]
    for evaluator in TERMS_EVALUATORS:
        assert _score(evaluator, case, bank)["score"] is True
    assert all(_deterministic_scores(case, bank).values())
