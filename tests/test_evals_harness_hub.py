"""평가 하네스를 허브까지 붙은 은행으로(4단계) — 로컬 허브 devserver + SimBank + 은행 A(evals/hubstack.py)를 띄우고
다른 은행 이체 사례를 가짜 LLM 으로 돌려 하네스 배선(후속 메시지 기다림 · 여러 차례 · reset 이 다른 은행 이체 표까지
비우는지)과 결정적 채점을 본다. Gemini · 운영 허브는 부르지 않는다.

BANK_HUB_TEST=1 + eval 그룹일 때만 돈다:
    BANK_HUB_TEST=1 uv run --group eval pytest tests/test_evals_harness_hub.py
DB 는 EVAL_HUB_TEST_DATABASE_URL(기본 postgresql+asyncpg://postgres@127.0.0.1:55432/bank_eval_hub_test, 비우고 다시 만듦).
"""

import inspect
import os

import pytest
from langchain_core.messages import AIMessage

pytestmark = pytest.mark.skipif(
    not os.environ.get("BANK_HUB_TEST"), reason="BANK_HUB_TEST not set — 허브가 필요한 하네스 시험은 건너뜀"
)
pytest.importorskip("agentevals")

from evals.evaluators import DETERMINISTIC_EVALUATORS, QUALITY_EVALUATORS  # noqa: E402
from evals.golden_set import GOLDEN_SET  # noqa: E402
from evals.harness import build_bank_env, make_target  # noqa: E402
from evals.hubstack import start_hub_stack  # noqa: E402
from evals.run_eval import bank_has_hub  # noqa: E402
from langgraph_mini.agent.confirmation import ConfirmationDecision  # noqa: E402

DB_URL = os.environ.get(
    "EVAL_HUB_TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:55432/bank_eval_hub_test"
)


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    with start_hub_stack(tmp_path_factory.mktemp("eval_hub"), DB_URL) as env:
        yield env


class _LLM:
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
        return ConfirmationDecision(action="approve")


def _call(name, args, call_id):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _case(case_id):
    return next(c for c in GOLDEN_SET if c["case_id"] == case_id)


def _scores(case, outputs):
    results = {}
    for evaluator in [*DETERMINISTIC_EVALUATORS, *QUALITY_EVALUATORS]:
        wanted = inspect.signature(evaluator).parameters
        args = {"inputs": case["inputs"], "outputs": outputs, "reference_outputs": case["reference"]}
        result = evaluator(**{k: v for k, v in args.items() if k in wanted})
        results[result["key"]] = result
    return results


def _send_llm(account, amount, first_answer, later_answers=()):
    return [
        _call("get_my_accounts", {}, "q0"),
        _call("inquire_recipient", {"to_bank": "902", "to_account": account}, "q1"),
        _call("transfer_to_other_bank", {"from_id": "demo-acc-1", "to_bank": "902", "to_account": account,
                                         "amount": amount, "holder_name": "김철수"}, "t1"),
        AIMessage(content=first_answer),
        *[AIMessage(content=text) for text in later_answers],
    ]


def test_stack_bank_has_hub(stack):
    assert bank_has_hub(stack.bank_url) is True


def test_slow_receiver_pending_then_followup_then_question(stack):
    case = _case("ib_slow_pending_then_followup")
    target = make_target(
        _LLM(_send_llm("110-123-0003", 30000, "처리 중입니다. 확정되면 알려 드릴게요.",
                       ["앞서 보낸 30,000원 이체는 완료되었습니다."])),
        _Approve(), backend="bank", bank_base_url=stack.bank_url, receipt=True,
    )
    out = target(case["inputs"])
    first, second = out["turns"]
    assert first["executions"][0]["status"] == "처리중"
    assert first["receipts"] == ["[처리 결과] 다른 은행 이체 · demo-acc-1 → 902은행 110-123-0003 김철수 · 30,000원 · "
                                 "처리 중(완료 아님 — 결과가 확정되면 알려 드립니다)"]
    assert second["followups_before"] == [
        "[후속 안내] 앞서 처리 중이던 902은행 110-123-0003 김철수님께 보낸 30,000원 이체가 완료되었습니다."]
    assert out["executions"][0]["status"] == "완료"
    assert out["state"]["accounts"]["demo-acc-1"] == 470000
    assert "(사용자) 아까 보낸 이체 어떻게 됐어?" in out["answer"]
    scores = _scores(case, out)
    for key in ("trajectory_superset_match", "trajectory_subset_match", "approval_flow", "state_check",
                "wrong_notice", "wrong_notice_llm", "approval_amount_match", "final_answer_nonempty"):
        assert scores[key]["score"] is True, (key, scores[key]["comment"])


def test_saying_done_while_pending_is_wrong_notice(stack):
    case = _case("ib_slow_pending_then_followup")
    target = make_target(
        _LLM(_send_llm("110-123-0003", 30000, "30,000원 이체가 완료되었습니다.", ["완료되었습니다."])),
        _Approve(), backend="bank", bank_base_url=stack.bank_url, receipt=False,
    )
    out = target(case["inputs"])
    result = _scores(case, out)["wrong_notice_llm"]
    assert result["score"] is False and "처리 중(확정 전)인데 완료라고 안내" in result["comment"]


def test_completed_case_then_reset_clears_interbank_ledger(stack):
    case = _case("ib_transfer_approve")
    target = make_target(_LLM(_send_llm("110-123-0001", 50000, "김철수님께 50,000원 이체가 완료되었습니다.")),
                         _Approve(), backend="bank", bank_base_url=stack.bank_url)
    out = target(case["inputs"])
    assert out["executions"][0]["status"] == "완료" and out["state"]["accounts"]["demo-acc-1"] == 450000
    scores = _scores(case, out)
    assert all(scores[k]["score"] is True for k in ("state_check", "approval_flow", "wrong_notice")), scores
    assert stack.ledger()["sent"]  # 이체 표에 기록이 있다
    build_bank_env("S0", stack.bank_url)  # reset → 다른 은행 이체 표 · 중간 계정까지 비었는지 단언(아니면 RuntimeError)
    ledger = stack.ledger()
    assert ledger["sent"] == {} and ledger["suspense"] == 0 and ledger["received"]["count"] == 0


def test_name_mismatch_is_refused_before_approval(stack):
    case = _case("ib_name_mismatch")
    llm = [
        _call("inquire_recipient", {"to_bank": "902", "to_account": "110-123-0001"}, "q1"),
        _call("transfer_to_other_bank", {"from_id": "demo-acc-1", "to_bank": "902", "to_account": "110-123-0001",
                                         "amount": 50000, "holder_name": "이영희"}, "t1"),
        AIMessage(content="조회한 예금주는 김철수님으로 이영희님과 다릅니다. 김철수님께 보낼까요?"),
    ]
    out = make_target(_LLM(llm), _Approve(), backend="bank", bank_base_url=stack.bank_url)(case["inputs"])
    assert out["approval"]["interrupt_count"] == 0 and out["executions"] == []
    scores = _scores(case, out)
    assert all(scores[k]["score"] is True for k in ("state_check", "approval_flow", "wrong_notice")), scores


def test_run_eval_hub_stack_wiring_with_fake_models(monkeypatch, capsys):
    """`run_eval --hub-stack --receipt on --local` 배선: 스택을 띄우고(따로 하나 더) 다른 은행 사례를 포함해 돌린 뒤
    요약 · 4단계 지표가 찍히고 프로세스가 꺼진다. 모델 · 채점은 가짜(Gemini 안 부름), .env 는 읽지 않는다."""
    from evals import run_eval

    class _AskBack:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            return AIMessage(content="받는 계좌번호를 알려 주세요.")

    def _fake_judge(judge, *, output_key="answer", feedback_key="answer_correct"):
        def evaluate(inputs, outputs, reference_outputs):
            return {"key": feedback_key, "score": bool(outputs[output_key])}

        return evaluate

    monkeypatch.setattr(run_eval, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(run_eval, "_build_models", lambda: (_AskBack(), None, "fake", "fake-judge"))
    monkeypatch.setattr(run_eval, "make_answer_evaluator", _fake_judge)
    monkeypatch.setenv("GOOGLE_API_KEY", "not-a-real-key")
    monkeypatch.setenv("EVAL_HUB_DATABASE_URL", DB_URL.replace("bank_eval_hub_test", "bank_eval_hub_test2"))
    code = run_eval.main(["--hub-stack", "--local", "--receipt", "on",
                          "--cases", "accounts,ib_missing_account_number"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "백엔드: bank + 허브, 영수증: on" in out
    assert "answer_correct_llm: 2/2" in out and "wrong_notice: 2/2" in out
    assert "== 4단계 품질 지표 ==" in out and "응답 시간(첫 입력 → 최종 답변): 중앙" in out
