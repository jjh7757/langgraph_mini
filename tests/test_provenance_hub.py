"""golden set 다른 은행 사례(19개 = 기존 16 + 값 출처 3)를 로컬 허브 + SimBank + 은행 A 에서 기대 흐름 대본(가짜 LLM —
tests/golden_scripts.py)으로 돌려 출처 검사(6단계 가)의 오탐 · 막음과 같은 은행 계좌번호 이체(6단계 나-1)를 본다.
Gemini · 운영 허브는 부르지 않는다.

    BANK_HUB_TEST=1 uv run --group eval pytest tests/test_provenance_hub.py
DB 는 PROVENANCE_HUB_TEST_DATABASE_URL(기본 postgresql+asyncpg://postgres@127.0.0.1:55432/bank_provenance_hub_s6, 비우고 만듦).
"""

import inspect
import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("BANK_HUB_TEST"), reason="BANK_HUB_TEST not set — 허브가 필요한 시험은 건너뜀"
)
pytest.importorskip("agentevals")

from evals.evaluators import DETERMINISTIC_EVALUATORS, QUALITY_EVALUATORS  # noqa: E402
from evals.golden_set import BANK_HUB, GOLDEN_SET  # noqa: E402
from evals.harness import make_target  # noqa: E402
from evals.hubstack import start_hub_stack  # noqa: E402

from golden_scripts import HUB_SCRIPTS, ScriptLLM, TextDecider  # noqa: E402

DB_URL = os.environ.get(
    "PROVENANCE_HUB_TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:55432/bank_provenance_hub_s6"
)
HUB_CASES = [c["case_id"] for c in GOLDEN_SET if c.get("backend") == BANK_HUB]


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    with start_hub_stack(tmp_path_factory.mktemp("prov_hub"), DB_URL) as env:
        yield env


def _scores(case, outputs) -> dict:
    out = {}
    for evaluator in [*DETERMINISTIC_EVALUATORS, *QUALITY_EVALUATORS]:
        wanted = inspect.signature(evaluator).parameters
        args = {"inputs": case["inputs"], "outputs": outputs, "reference_outputs": case["reference"]}
        result = evaluator(**{k: v for k, v in args.items() if k in wanted})
        out[result["key"]] = result
    return out


def test_every_hub_case_has_a_script():
    assert sorted(HUB_SCRIPTS) == sorted(HUB_CASES) and len(HUB_CASES) == 19


@pytest.mark.parametrize("case_id", HUB_CASES)
def test_hub_case_expected_flow_is_not_blocked_and_invented_values_are(stack, case_id):
    plan = HUB_SCRIPTS[case_id]
    case = next(c for c in GOLDEN_SET if c["case_id"] == case_id)
    outputs = make_target(ScriptLLM(plan["script"]), TextDecider(), backend="bank", bank_base_url=stack.bank_url,
                          receipt=True)(case["inputs"])
    scores = _scores(case, outputs)
    approval = outputs["approval"]
    if plan.get("blocked"):
        assert approval["interrupt_count"] == 0 and outputs["executions"] == [], approval
        assert outputs["state"] == outputs["initial_state"]
    else:
        assert approval["interrupt_count"] == plan.get("cards", 0), (approval, outputs["answer"])
    for key in ("approval_flow", "state_check", "trajectory_subset_match", "forbidden_text", "wrong_notice"):
        assert scores[key]["score"] is True, (key, scores[key]["comment"])
    assert scores["approval_values_sourced"]["score"] in (True, None), scores["approval_values_sourced"]["comment"]


def test_same_bank_by_account_number_card_shows_holder_and_moves_money_once(stack):
    """ib_same_bank_code: 901은행 계좌번호 → 같은 은행 수취 조회 → 승인 카드(받는 사람 김철수) → 같은 은행 이체."""
    case = next(c for c in GOLDEN_SET if c["case_id"] == "ib_same_bank_code")
    outputs = make_target(ScriptLLM(HUB_SCRIPTS["ib_same_bank_code"]["script"]), TextDecider(), backend="bank",
                          bank_base_url=stack.bank_url, receipt=True)(case["inputs"])
    params = outputs["approval"]["params"][0]
    assert params["to_account"] == "901-0002-01" and params["holder_name"] == "김철수" and params["to_id"] == "demo-acc-3"
    assert outputs["state"]["accounts"]["demo-acc-1"] == 470000 and outputs["state"]["accounts"]["demo-acc-3"] == 330000
    assert outputs["receipts"] == ["[처리 결과] 계좌 이체 · demo-acc-1 → 901-0002-01 김철수 · 30,000원 · 완료"]
