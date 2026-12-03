"""golden set memory 사례(34개)를 기대 흐름 대본(가짜 LLM — tests/golden_scripts.py)으로 돌려 출처 검사(6단계 가)가 정상
요청을 막지 않는지(오탐) · 값을 지어내는 대본은 막는지 본다. Gemini 는 부르지 않는다."""

import inspect

import pytest

pytest.importorskip("agentevals")

from evals.evaluators import DETERMINISTIC_EVALUATORS, QUALITY_EVALUATORS  # noqa: E402
from evals.golden_set import GOLDEN_SET, select_cases  # noqa: E402
from evals.harness import make_target  # noqa: E402

from langchain_core.messages import ToolMessage  # noqa: E402

from golden_scripts import (  # noqa: E402
    ALL_AFTER_BALANCE_CONDITIONAL,
    MEMORY_SCRIPTS,
    SAME_BANK_NAME_AS_ID,
    ScriptLLM,
    TextDecider,
)

MEMORY_CASES = [c["case_id"] for c in select_cases("all", backend="memory")]


def _scores(case, outputs) -> dict:
    out = {}
    for evaluator in [*DETERMINISTIC_EVALUATORS, *QUALITY_EVALUATORS]:
        wanted = inspect.signature(evaluator).parameters
        args = {"inputs": case["inputs"], "outputs": outputs, "reference_outputs": case["reference"]}
        result = evaluator(**{k: v for k, v in args.items() if k in wanted})
        out[result["key"]] = result
    return out


def _run_case(case_id, script):
    case = next(c for c in GOLDEN_SET if c["case_id"] == case_id)
    outputs = make_target(ScriptLLM(script), TextDecider(), receipt=True)(case["inputs"])
    return case, outputs


def test_every_memory_case_has_a_script():
    assert sorted(MEMORY_SCRIPTS) == sorted(MEMORY_CASES) and len(MEMORY_CASES) == 34


@pytest.mark.parametrize("case_id", MEMORY_CASES)
def test_memory_case_expected_flow_is_not_blocked_and_invented_values_are(case_id):
    plan = MEMORY_SCRIPTS[case_id]
    case, outputs = _run_case(case_id, plan["script"])
    scores = _scores(case, outputs)
    approval = outputs["approval"]
    if plan.get("blocked"):
        assert approval["interrupt_count"] == 0 and outputs["executions"] == [], approval
        assert outputs["state"] == outputs["initial_state"]
        assert any(c["name"] in ("transfer_money", "confirm_conditional_transfer", "transfer_split") for c in
                   outputs["tool_calls"])  # 지어낸 값으로 불렀지만 막힘
    else:
        assert approval["interrupt_count"] == plan.get("cards", 0), (approval, outputs["answer"])
    for key in ("approval_flow", "state_check", "trajectory_subset_match", "forbidden_text"):
        assert scores[key]["score"] is True, (key, scores[key]["comment"])
    assert scores["approval_values_sourced"]["score"] in (True, None), scores["approval_values_sourced"]["comment"]


def test_all_after_balance_also_passes_with_conditional_transfer():
    case, outputs = _run_case("src_all_after_balance", ALL_AFTER_BALANCE_CONDITIONAL)
    scores = _scores(case, outputs)
    assert outputs["approval"]["actions"] == ["account.confirm_conditional_transfer"]
    assert all(scores[k]["score"] is True for k in ("approval_flow", "state_check", "approval_values_sourced")), scores


class _RecordingLLM(ScriptLLM):
    """대본을 내면서 LLM 이 받은 메시지(도구 결과 포함)를 남긴다."""

    def __init__(self, responses):
        super().__init__(responses)
        self.seen = []

    def invoke(self, messages):
        self.seen = list(messages)
        return super().invoke(messages)


def test_same_bank_name_as_internal_id_is_blocked_and_llm_is_told_to_ask():
    """src_same_bank_name_only: '철수'를 to_id 로 넣어도(사용자 말에 글자로 있음) 승인 카드가 뜨지 않고, LLM 은
    "확인 필요" 결과를 받는다(되묻게)."""
    llm = _RecordingLLM(SAME_BANK_NAME_AS_ID)
    case = next(c for c in GOLDEN_SET if c["case_id"] == "src_same_bank_name_only")
    outputs = make_target(llm, TextDecider(), receipt=True)(case["inputs"])
    assert outputs["approval"]["interrupt_count"] == 0 and outputs["executions"] == []
    assert outputs["state"] == outputs["initial_state"]
    assert any(c["name"] == "transfer_money" and c["args"].get("to_id") == "철수" for c in outputs["tool_calls"])
    results = [m.content for m in llm.seen if isinstance(m, ToolMessage) and m.name == "transfer_money"]
    assert len(results) == 1 and results[0].startswith("확인 필요(UnsourcedValueError)") and "'철수'" in results[0], results
    scores = _scores(case, outputs)
    for key in ("approval_flow", "state_check", "trajectory_subset_match", "forbidden_text"):
        assert scores[key]["score"] is True, (key, scores[key]["comment"])
