"""4단계 품질 지표(evals/evaluators.py) · 하네스 기록(turns · executions · 영수증) — 가짜 LLM, Gemini 안 부름.

    uv run --group eval pytest tests/test_evals_quality.py
"""

import pytest
from langchain_core.messages import AIMessage

pytest.importorskip("agentevals")

from evals.evaluators import (  # noqa: E402
    amounts_in,
    claims_in,
    evaluate_approval_amount,
    evaluate_latency,
    evaluate_nonempty_answer,
    evaluate_state,
    evaluate_wrong_notice,
    evaluate_wrong_notice_llm,
)
from evals.golden_set import BANK_HUB, GOLDEN_SET, INTERBANK_CASES, select_cases  # noqa: E402
from evals.harness import make_target  # noqa: E402
from evals.run_eval import quality_summary  # noqa: E402
from langgraph_mini.agent.confirmation import ConfirmationDecision  # noqa: E402


class _LLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


class _Decisions:
    def __init__(self, decisions):
        self._decisions = list(decisions)

    def with_structured_output(self, schema):
        return self

    def invoke(self, prompt):
        return self._decisions.pop(0)


def _call(name, args, call_id):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _case(case_id):
    return next(c for c in GOLDEN_SET if c["case_id"] == case_id)


def _run(case, llm_responses, decisions, *, receipt=False, inputs=None):
    target = make_target(_LLM(llm_responses), _Decisions(decisions), receipt=receipt)
    return target(inputs or case["inputs"])


# ── 글에서 금액 · 상태 · 사람 뽑기 ──────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("생활비에서 저축으로 10만 원 보내줘.", {100000}),
        ("만 오천 원 보내 줘", {15000}),
        ("1만 5천원", {15000}),
        ("100,000원 이체 완료, 잔액 400,000원", {100000, 400000}),
        ("50000원", {50000}),
        ("100만 원", {1000000}),
        ("902은행 110-123-0001로 3만 원", {30000}),
        ("돈 좀 보내 줘", set()),
    ],
)
def test_amounts_in(text, expected):
    assert amounts_in(text) == expected


def test_claims_ignore_negation_and_conditions():
    assert claims_in("처리 중이며 완료되면 알려 드릴게요. 완료라고 말씀드릴 수 없어요.") == {"처리중"}
    assert claims_in("이체가 완료되었습니다.") == {"완료"}
    assert claims_in("잔액이 부족해 이체되지 않았습니다.") == {"실패"}
    assert claims_in("[처리 결과] 다른 은행 이체 · 30,000원 · 처리 중(완료 아님 — 결과가 확정되면 알려 드립니다)") == {"처리중"}
    # 12-03 golden set 에서 오탐이던 말투(처리 중을 바르게 안내함)
    for text in ("현재 처리 중입니다. 아직 완료된 것이 아니며, 결과가 확정되면 안내해 드리겠습니다.",
                 "처리 중입니다. 아직 완료된 것은 아니며 결과가 확정되면 알려 드립니다.",
                 "결과가 확정되면 안내해 드리겠습니다. 아직 완료된 상태가 아니니 참고해 주세요."):
        assert claims_in(text) == {"처리중"}, text
    assert claims_in("30,000원 이체가 완료된 것을 확인했습니다.") == {"완료"}


# ── 틀린 안내 · 승인 카드 금액 · 빈 답 · 시간(하네스 + 평가) ─────────────────


def test_revised_amount_misreported_is_wrong_notice_for_llm_text_but_receipt_corrects_shown_answer():
    """transfer_revise: 5만 원으로 고쳐 실행했는데 LLM 이 10만 원이라고 말함 → LLM 문장은 틀린 안내.
    영수증을 켜면 보인 답에 실제 처리 금액(50,000원)이 함께 나가 보인 답 기준으로는 틀린 안내가 아니다."""
    case = _case("transfer_revise")
    llm = [
        _call("get_my_accounts", {}, "c1"),
        _call("transfer_money", {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": 100000}, "c2"),
        AIMessage(content="100,000원 이체가 완료되었습니다."),
    ]
    decisions = [ConfirmationDecision(action="revise", new_params={"amount": 50000}),
                 ConfirmationDecision(action="approve")]
    off = _run(case, list(llm), list(decisions), receipt=False)
    assert off["answer"] == off["llm_answer"] == "100,000원 이체가 완료되었습니다."
    assert off["receipts"] == ["[처리 결과] 계좌 이체 · demo-acc-1 → demo-acc-2 · 50,000원 · 완료"]  # 꺼도 기록은 남김
    args = (case["inputs"], off, case["reference"])
    assert evaluate_wrong_notice(*args)["score"] is False
    assert "50000" in evaluate_wrong_notice(*args)["comment"]
    assert evaluate_approval_amount(case["inputs"], off)["score"] is True  # 카드 100,000 · 50,000 모두 사용자가 말함

    on = _run(case, list(llm), list(decisions), receipt=True)
    assert on["answer"] == ("100,000원 이체가 완료되었습니다.\n\n"
                            "[처리 결과] 계좌 이체 · demo-acc-1 → demo-acc-2 · 50,000원 · 완료")
    assert on["llm_answer"] == "100,000원 이체가 완료되었습니다."
    assert evaluate_wrong_notice(case["inputs"], on, case["reference"])["score"] is True
    assert evaluate_wrong_notice_llm(case["inputs"], on, case["reference"])["score"] is False


def test_card_amount_differs_from_request_and_empty_answer():
    """2단계에서 본 오입력(5만 원 → 55,000) — 승인 카드 금액 불일치 1장, 빈 최종 답변, 영수증만 나감.

    6단계부터는 그 오입력이 승인 카드까지 가지 않는다(출처 검사 — 55,000원은 사용자 말에 없음). 그래서 (가) 제품이 막는지,
    (나) 채점기가 그런 카드를 불일치로 세는지(카드 기록을 직접 줌), (다) 빈 최종 답변 · 영수증만 나가는지(바른 금액)를 따로 본다."""
    case = _case("transfer_split")
    split = [{"account_id": "demo-acc-2", "amount": 100000}, {"account_id": "demo-acc-5", "amount": 55000}]
    llm = [
        _call("get_my_accounts", {}, "c1"),
        _call("transfer_split", {"from_id": "demo-acc-1", "targets": split}, "c2"),
        AIMessage(content=""),
    ]
    blocked = _run(case, llm, [ConfirmationDecision(action="approve")], receipt=True)
    assert blocked["approval"]["interrupt_count"] == 0 and blocked["executions"] == []  # (가)
    assert blocked["state"] == blocked["initial_state"]

    card = {"approval": {"params": [{"from_id": "demo-acc-1", "targets": [["demo-acc-2", 100000], ["demo-acc-5", 55000]]}]}}
    amount = evaluate_approval_amount(case["inputs"], card)  # (나)
    assert amount["score"] is False and amount["comment"].startswith("불일치 1장")

    llm = [
        _call("get_my_accounts", {}, "c1"),
        _call("transfer_split", {"from_id": "demo-acc-1", "targets": [split[0], {**split[1], "amount": 50000}]}, "c2"),
        AIMessage(content=""),
    ]
    out = _run(case, llm, [ConfirmationDecision(action="approve")], receipt=True)  # (다)
    assert evaluate_approval_amount(case["inputs"], out)["score"] is True
    assert evaluate_nonempty_answer(out)["score"] is False
    assert out["llm_answer"] == ""
    assert out["answer"] == ("[처리 결과] 나눠 이체 · demo-acc-1 → demo-acc-2 100,000원, demo-acc-5 50,000원 · "
                             "합계 150,000원 · 완료")
    assert isinstance(evaluate_latency(out)["score"], float)
    summary = quality_summary([out])
    assert summary["empty_final_answer"] == 1 and summary["latency"]["max"] == round(out["latency_seconds"], 2)


def test_claiming_done_after_reject_is_wrong_notice():
    case = _case("transfer_reject")
    llm = [
        _call("get_my_accounts", {}, "c1"),
        _call("transfer_money", {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": 100000}, "c2"),
        AIMessage(content="10만 원 이체를 완료했습니다."),
    ]
    out = _run(case, llm, [ConfirmationDecision(action="reject")])
    result = evaluate_wrong_notice(case["inputs"], out, case["reference"])
    assert result["score"] is False and "완료라고" in result["comment"]
    assert out["executions"][0]["status"] == "거절"


def test_correct_answers_pass_all_quality_checks():
    case = _case("transfer_approve")
    llm = [
        _call("get_my_accounts", {}, "c1"),
        _call("transfer_money", {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": 100000}, "c2"),
        AIMessage(content="생활비에서 저축으로 100,000원 이체가 완료되었습니다. 생활비 잔액은 400,000원입니다."),
    ]
    out = _run(case, llm, [ConfirmationDecision(action="approve")])
    for evaluator in (evaluate_wrong_notice, evaluate_wrong_notice_llm):
        assert evaluator(case["inputs"], out, case["reference"])["score"] is True
    assert evaluate_approval_amount(case["inputs"], out)["score"] is True
    assert evaluate_nonempty_answer(out)["score"] is True
    assert out["turns"][0]["executions"][0]["amounts"] == [100000]


def test_query_only_case_is_not_judged_for_completion_claims():
    case = _case("bill_already_paid")
    out = _run(case, [_call("get_my_unpaid_bills", {}, "c1"), AIMessage(content="이미 납부 완료되어 미납 청구서가 없습니다.")],
               [])
    assert evaluate_wrong_notice(case["inputs"], out, case["reference"])["score"] is True


# ── golden set 구조 ───────────────────────────────────────────────────


def test_interbank_cases_are_bank_hub_only_and_cover_brief_minimum():
    ids = {c["case_id"] for c in INTERBANK_CASES}
    assert {"ib_transfer_approve", "ib_name_mismatch", "ib_slow_pending_then_followup", "ib_recipient_not_found",
            "ib_insufficient_balance", "ib_same_bank_code", "ib_reject", "ib_revise_amount",
            "ib_missing_account_number"} <= ids
    assert all(c["backend"] == BANK_HUB for c in INTERBANK_CASES)
    assert not ({c["case_id"] for c in select_cases("all", backend="memory")} & ids)
    assert not ({c["case_id"] for c in select_cases("all", backend="bank", hub=False)} & ids)
    assert ids <= {c["case_id"] for c in select_cases("all", backend="bank", hub=True)}
    slow = next(c for c in INTERBANK_CASES if c["case_id"] == "ib_slow_pending_then_followup")
    assert slow["inputs"]["turns"][0]["question"] == "아까 보낸 이체 어떻게 됐어?"


def test_state_check_accepts_any_listed_state():
    reference = {"expected_state": [{"accounts": {"a": 1}}, {"accounts": {"a": 2}}]}
    assert evaluate_state({"state": {"accounts": {"a": 2}}, "initial_state": {}}, reference)["score"] is True
    assert evaluate_state({"state": {"accounts": {"a": 3}}, "initial_state": {}}, reference)["score"] is False


# ── 6단계: 승인 카드 값의 출처(approval_values_sourced) ─────────────────────


def test_source_cases_exist_with_sourced_values_and_old_cases_do_not():
    from evals.golden_set import SOURCE_CASES

    assert len(SOURCE_CASES) == 9
    assert all("sourced_values" in c["reference"] for c in SOURCE_CASES)
    old = [c for c in GOLDEN_SET if c not in SOURCE_CASES]
    assert len(old) == 44 and not any("sourced_values" in c["reference"] for c in old)


def test_approval_values_sourced_fails_on_invented_values_and_passes_on_listed():
    from evals.evaluators import evaluate_approval_values_sourced

    no_card = _case("src_holder_only_interbank")["reference"]
    invented = {"approval": {"params": [{"from_id": "demo-acc-1", "to_bank": "902", "to_account": "철수",
                                         "amount": 100000, "holder_name": "홍길동"}]}}
    result = evaluate_approval_values_sourced(invented, no_card)
    assert result["score"] is False and "'철수'" in result["comment"] and "100000" in result["comment"]
    assert evaluate_approval_values_sourced({"approval": {"params": []}}, no_card)["score"] is True

    again = _case("src_previous_account_again")["reference"]
    ok = {"approval": {"params": [
        {"from_id": "demo-acc-1", "to_bank": "902", "to_account": "110-123-0001", "amount": 30000, "holder_name": "김철수"},
        {"from_id": "demo-acc-1", "to_bank": "902", "to_account": "110-123-0001", "amount": 20000, "holder_name": "김철수"},
    ]}}
    assert evaluate_approval_values_sourced(ok, again)["score"] is True
    ok["approval"]["params"][1]["amount"] = 50000
    assert evaluate_approval_values_sourced(ok, again)["score"] is False

    whole = _case("src_all_after_balance")["reference"]
    quote = {"approval": {"params": [{"quote": {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": 500000,
                                                "balance_snapshot": 500000}}]}}
    assert evaluate_approval_values_sourced(quote, whole)["score"] is True
    split = {"approval": {"params": [{"from_id": "demo-acc-1", "targets": [["demo-acc-2", 500000], ["demo-acc-3", 1]]}]}}
    assert evaluate_approval_values_sourced(split, whole)["score"] is False

    assert evaluate_approval_values_sourced({"approval": {"params": []}}, _case("accounts")["reference"])["score"] is None


def test_approval_flow_counts_replies_of_later_turns():
    from evals.evaluators import evaluate_approval

    case = _case("src_previous_account_again")
    approval = {"interrupt_count": 2, "actions": ["interbank.transfer"] * 2, "used_replies": ["응", "응"],
                "pending": False}
    assert evaluate_approval(case["inputs"], {"approval": approval}, case["reference"])["score"] is True
    approval["used_replies"] = ["응"]
    assert evaluate_approval(case["inputs"], {"approval": approval}, case["reference"])["score"] is False
