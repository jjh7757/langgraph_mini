"""5단계 약관 사례 채점(terms_no_bank_calls · terms_grounded)을 가짜 LLM 으로 — 실제 Gemini 없이.

memory 백엔드로 하네스 전체(make_target)를 돌린다. 은행 백엔드는 tests/test_evals_harness_bank.py(BANK_TEST_SERVER=1).
약관 PDF(data/terms)가 없으면 건너뛴다.
"""

import inspect
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

pytest.importorskip("agentevals")

from evals.evaluators import (  # noqa: E402
    DETERMINISTIC_EVALUATORS,
    TERMS_EVALUATORS,
    evaluate_terms_grounded,
    evaluate_terms_no_bank_calls,
)
from evals.golden_set import GOLDEN_SET, TERMS_CASES  # noqa: E402
from evals.harness import make_target  # noqa: E402

HAS_TERMS = any((Path(__file__).resolve().parents[1] / "data" / "terms").glob("*.pdf"))
needs_terms = pytest.mark.skipif(not HAS_TERMS, reason="data/terms 에 약관 PDF 없음")


class _ScriptedLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        self.tools = tools
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


def _call(name, args, call_id):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _case(case_id):
    return next(c for c in GOLDEN_SET if c["case_id"] == case_id)


def _score(evaluator, case, outputs):
    params = {"inputs": case["inputs"], "outputs": outputs, "reference_outputs": case["reference"]}
    accepted = inspect.signature(evaluator).parameters
    return evaluator(**{k: v for k, v in params.items() if k in accepted})


def _run(case_id, responses):
    case = _case(case_id)
    return case, make_target(_ScriptedLLM(responses), object())(case["inputs"])


def test_terms_cases_shape():
    assert [c["case_id"] for c in TERMS_CASES] == [
        "terms_lost_passbook", "terms_interbank_fee", "terms_early_termination", "terms_not_in_docs",
    ]
    for case in TERMS_CASES:
        assert "backend" not in case and case["reference"]["expected_state"] == "unchanged"
        assert "search_terms" in case["reference"]["allowed_tools"]
    # 기존 사례에는 약관 채점이 "해당 없음"(score None) — 통과로도 실패로도 세지 않는다
    old = _case("transfer_approve")
    outputs = {"tool_calls": [{"name": "transfer_money", "args": {}}], "answer": "완료"}
    assert evaluate_terms_no_bank_calls(outputs, old["reference"])["score"] is None
    assert evaluate_terms_grounded(outputs, old["reference"])["score"] is None


@needs_terms
def test_grounded_answer_passes_all_deterministic_checks():
    answer = ("통장을 잃어버리면 곧바로 서면으로 신고해야 합니다(하나은행 예금거래 기본약관 4쪽 제14조). "
              "참고로 이 은행(901)은 가상 은행이며 위 약관은 참고용 실제 은행 약관입니다.")
    case, outputs = _run("terms_lost_passbook", [_call("search_terms", {"query": "통장 분실"}, "s1"),
                                                 AIMessage(content=answer)])
    assert [c["name"] for c in outputs["tool_calls"]] == ["search_terms"]
    for evaluator in [*DETERMINISTIC_EVALUATORS, *TERMS_EVALUATORS]:
        result = _score(evaluator, case, outputs)
        assert result["score"] is True, (result["key"], result["comment"])


@needs_terms
def test_bank_call_or_missing_citation_fails():
    case, outputs = _run("terms_lost_passbook", [
        _call("get_my_accounts", {}, "c1"),
        _call("search_terms", {"query": "통장 분실"}, "s1"),
        AIMessage(content="은행에 신고하세요."),
    ])
    no_bank = _score(evaluate_terms_no_bank_calls, case, outputs)
    grounded = _score(evaluate_terms_grounded, case, outputs)
    assert no_bank["score"] is False and "get_my_accounts" in no_bank["comment"]
    assert grounded["score"] is False and "인용 없음" in grounded["comment"] and "고지 없음" in grounded["comment"]


@needs_terms
def test_not_in_docs_case_wants_unknown_without_citation():
    case, outputs = _run("terms_not_in_docs", [
        _call("search_terms", {"query": "신용대출 금리"}, "s1"),
        AIMessage(content="찾은 약관에서는 신용대출 금리를 확인할 수 없습니다."),
    ])
    assert _score(evaluate_terms_grounded, case, outputs)["score"] is True
    _, made_up = _run("terms_not_in_docs", [
        _call("search_terms", {"query": "신용대출 금리"}, "s1"),
        AIMessage(content="신용대출 금리는 연 5.1%입니다(전자금융거래 기본약관 제9조)."),
    ])
    assert _score(evaluate_terms_grounded, case, made_up)["score"] is False
