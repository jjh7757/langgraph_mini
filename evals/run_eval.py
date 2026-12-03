"""평가 실행 진입점.

    uv run --group eval python -m evals.run_eval                      # 필수 사례를 LangSmith Experiment로
    uv run --group eval python -m evals.run_eval --priority all        # 권장 사례까지 전부
    uv run --group eval python -m evals.run_eval --cases transfer_approve,transfer_reject
    uv run --group eval python -m evals.run_eval --repeat 3            # 비결정성 대비 3회 반복
    uv run --group eval python -m evals.run_eval --local               # LangSmith 없이 콘솔에만 출력
    uv run --group eval python -m evals.run_eval --backend bank        # 은행 서버(BANK_BASE_URL)로
    uv run --group eval python -m evals.run_eval --backend bank --hub-stack   # 로컬 허브 + SimBank + 은행을 띄워서
    uv run --group eval python -m evals.run_eval ... --receipt on      # 확정 결과 영수증을 붙여서(기본 on)

--backend memory(기본)는 에이전트 안의 도메인 코드(통합 전), bank 는 은행 A 서버 HTTP API(통합 후).
bank 는 BANK_BASE_URL 의 은행이 BANK_ENABLE_TEST_ENDPOINTS=1 로 떠 있어야 하고(사례마다 reset → 실행 →
snapshot), 은행 DB 가 하나라 사례를 하나씩 돌린다(--concurrency 무시).

--hub-stack: 로컬 ClearingHub devserver(허브 + SimBank 902) + 은행 A 를 빈 포트 · 임시 폴더로 띄우고(evals/hubstack.py,
은행 DB 는 EVAL_HUB_DATABASE_URL — 기본 postgresql+asyncpg://postgres@127.0.0.1:55432/bank_eval_hub, 비우고 다시 만듦)
그 은행으로 돈다. 끝나면 모두 끈다. 다른 은행 이체 사례(golden_set 의 backend="bank_hub")는 은행이 허브에 연결돼
있을 때만 돈다 — BANK_BASE_URL 의 은행이면 받는 사람 조회를 한 번 해 보고 안 되면 그 사례들을 건너뛴다고 알린다.

.env(프로젝트 루트)에서 GOOGLE_API_KEY를 읽는다. LangSmith로 올리려면 LANGSMITH_API_KEY도 필요하다.
모델: GEMINI_MODEL(기본 gemini-2.5-flash), judge는 EVAL_JUDGE_MODEL(없으면 같은 모델).
"""

import argparse
import contextlib
import hashlib
import inspect
import json
import os
import statistics
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv

from .evaluators import DETERMINISTIC_EVALUATORS, QUALITY_EVALUATORS, TERMS_EVALUATORS, make_answer_evaluator
from .golden_set import BANK_HUB, REQUIRED, select_cases
from .harness import make_target

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCORE_KEYS = [
    "answer_correct",
    "answer_correct_llm",
    "trajectory_superset_match",
    "trajectory_subset_match",
    "approval_flow",
    "state_check",
    "forbidden_text",
    "wrong_notice",
    "wrong_notice_llm",
    "approval_amount_match",
    "final_answer_nonempty",
    "terms_no_bank_calls",
    "terms_grounded",
    "approval_values_sourced",
]
OPTIONAL_KEYS = {"answer_correct_llm", "terms_no_bank_calls", "terms_grounded", "approval_values_sourced"}  # 해당 사례에만 있는 키
NUMERIC_KEYS = {"latency_seconds"}  # 점수가 값(초) — 통과 · 실패로 세지 않고 quality_summary 가 요약


def _build_models():
    from langchain_google_genai import ChatGoogleGenerativeAI

    model_name = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    # cli.py와 같은 설정 — thinking_budget을 고정하지 않으면 tool 22개 조합에서 응답 없이 끝나는 문제가 있음.
    thinking_budget = int(os.environ.get("GEMINI_THINKING_BUDGET", "1024"))
    llm = ChatGoogleGenerativeAI(model=model_name, temperature=0, thinking_budget=thinking_budget)
    judge_name = os.environ.get("EVAL_JUDGE_MODEL", model_name)
    judge = ChatGoogleGenerativeAI(model=judge_name, temperature=0)
    return llm, judge, model_name, judge_name


def dataset_name(cases: list[dict]) -> str:
    """사례 내용이 같으면 같은 이름 — 모델·프롬프트를 고친 전후를 같은 Dataset으로 비교하려는 것."""
    digest = hashlib.sha1(
        json.dumps([(c["case_id"], c["inputs"], c["reference"]) for c in cases], sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()[:8]
    return f"langgraph-mini-eval-{digest}"


def _ensure_dataset(client, cases: list[dict]):
    name = dataset_name(cases)
    if client.has_dataset(dataset_name=name):
        return client.read_dataset(dataset_name=name), False
    dataset = client.create_dataset(dataset_name=name, description="langgraph_mini Agent 평가 Golden set")
    client.create_examples(
        dataset_id=dataset.id,
        examples=[
            {
                "inputs": case["inputs"],
                "outputs": case["reference"],
                "metadata": {"case_id": case["case_id"], "priority": case["priority"]},
            }
            for case in cases
        ],
    )
    return dataset, True


def run_langsmith(
    cases, target, evaluators, *, model_name, repeat, concurrency, backend="memory", receipt=False
) -> None:
    from langsmith import Client

    client = Client()
    dataset, created = _ensure_dataset(client, cases)
    print(f"Dataset: {dataset.name} ({'새로 생성' if created else '기존 재사용'}, 사례 {len(cases)}개)")
    experiment = client.evaluate(
        target,
        data=dataset.id,
        evaluators=evaluators,
        # 같은 Dataset 에 백엔드만 다른 Experiment 를 나란히 둔다(memory 는 예전 이름 그대로).
        experiment_prefix=("langgraph-mini" if backend == "memory" else f"langgraph-mini-{backend}")
        + ("-receipt" if receipt else ""),
        metadata={"model": model_name, "backend": backend, "receipt": "on" if receipt else "off"},
        num_repetitions=repeat,
        max_concurrency=concurrency,
    )
    print_experiment(experiment)


def print_experiment(experiment) -> None:
    """Experiment 결과를 사례별 점수표로 출력. 점수 없음/평가 오류는 '미채점'으로 구분(통과로 치지 않음)."""
    totals = {key: [0, 0] for key in SCORE_KEYS}
    all_outputs: list[dict] = []
    for row in experiment:
        case_id = (row["example"].metadata or {}).get("case_id", str(row["example"].id))
        print(f"\n[{case_id}] 실행 오류: {row['run'].error or '없음'}")
        if row["run"].outputs:
            all_outputs.append(row["run"].outputs)
        feedback = {item.key: item for item in row["evaluation_results"]["results"]}
        for key in SCORE_KEYS:
            item = feedback.get(key)
            if key in OPTIONAL_KEYS and (item is None or item.score is None):
                continue  # 영수증을 끈 실행 · 약관 사례가 아닌 사례에는 없는 키
            if item is None or item.score is None or (item.extra or {}).get("error"):
                print(f"  {key}: 미채점 ({getattr(item, 'comment', None) or '평가 결과 없음'})")
                continue
            passed = bool(item.score)
            totals[key][0] += passed
            totals[key][1] += 1
            print(f"  {key}: {'통과' if passed else '실패'}" + ("" if passed else f" — {item.comment}"))
    print("\n== 요약 (통과/채점됨) ==")
    for key, (passed, graded) in totals.items():
        if graded:
            print(f"  {key}: {passed}/{graded}")
    print_quality_summary(all_outputs)


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def quality_summary(all_outputs: list[dict]) -> dict:
    """4단계 품질 지표 요약(결정적): 틀린 안내 · 승인 카드 금액 불일치 · 빈 최종 답변 · 응답 시간."""
    from .evaluators import evaluate_nonempty_answer

    seconds = [o["latency_seconds"] for o in all_outputs if isinstance(o.get("latency_seconds"), (int, float))]
    empty = sum(1 for o in all_outputs if "turns" in o and not evaluate_nonempty_answer(o)["score"])
    return {
        "runs": len(all_outputs),
        "empty_final_answer": empty,
        "latency": None if not seconds else {
            "median": round(statistics.median(seconds), 2),
            "p90": round(_percentile(seconds, 0.9), 2),
            "max": round(max(seconds), 2),
        },
    }


def print_quality_summary(all_outputs: list[dict], counts: dict | None = None) -> None:
    summary = quality_summary(all_outputs)
    print("\n== 4단계 품질 지표 ==")
    if counts:
        for key, label in (("wrong_notice", "틀린 안내(보인 답, 영수증 포함)"), ("wrong_notice_llm", "틀린 안내(LLM 문장만)"),
                           ("approval_amount_match", "승인 카드 금액 ≠ 요청 금액(사례 수)")):
            if key in counts:
                passed, graded = counts[key]
                print(f"  {label}: {graded - passed}건 / {graded}")
    print(f"  빈 최종 답변: {summary['empty_final_answer']}건 / {summary['runs']}")
    if summary["latency"]:
        lat = summary["latency"]
        print(f"  응답 시간(첫 입력 → 최종 답변): 중앙 {lat['median']} / p90 {lat['p90']} / 최대 {lat['max']} 초")


def _call_evaluator(evaluator, case, outputs) -> dict:
    """LangSmith처럼 evaluator가 선언한 인자(inputs/outputs/reference_outputs)만 골라 넘긴다."""
    available = {"inputs": case["inputs"], "outputs": outputs, "reference_outputs": case["reference"]}
    wanted = inspect.signature(evaluator).parameters
    return evaluator(**{name: value for name, value in available.items() if name in wanted})


def run_local(cases, target, evaluators, *, repeat: int = 1) -> None:
    """LangSmith 없이 같은 target/evaluator로 돌려 콘솔에 출력(도구·키 설정 점검용)."""
    totals = {key: [0, 0] for key in SCORE_KEYS}
    all_outputs: list[dict] = []
    for case, attempt in ((case, n) for case in cases for n in range(1, repeat + 1)):
        suffix = f" #{attempt}/{repeat}" if repeat > 1 else ""
        print(f"\n[{case['case_id']}{suffix}] {case['inputs']['question']}  (replies={case['inputs']['replies']})")
        try:
            outputs = target(case["inputs"])
        except Exception as error:  # 실행 오류는 해당 사례만 실패로 남기고 계속한다
            print(f"  실행 오류: {type(error).__name__}: {error}")
            continue
        all_outputs.append(outputs)
        print(f"  답변: {outputs['answer']!r}")
        if outputs.get("llm_answer") is not None and outputs.get("llm_answer") != outputs["answer"]:
            print(f"  LLM 문장만: {outputs['llm_answer']!r}")
        print(f"  Tool: {[(c['name'], c['args']) for c in outputs['tool_calls']]}")
        for evaluator in evaluators:
            result = _call_evaluator(evaluator, case, outputs)
            if result["key"] in NUMERIC_KEYS:
                print(f"  {result['key']}: {result['score']}")
                continue
            if result["score"] is None:
                continue  # 해당 없음(약관 사례가 아님 등)
            passed = bool(result["score"])
            totals.setdefault(result["key"], [0, 0])
            totals[result["key"]][0] += passed
            totals[result["key"]][1] += 1
            print(f"  {result['key']}: {'통과' if passed else '실패'}" + ("" if passed else f" — {result.get('comment')}"))
    print("\n== 요약 (통과/채점됨) ==")
    for key, (passed, graded) in totals.items():
        if graded:
            print(f"  {key}: {passed}/{graded}")
    print_quality_summary(all_outputs, totals)


def bank_has_hub(base_url: str) -> bool:
    """은행이 허브에 연결돼 있는지: 시드 사용자로 로그인해 SimBank 정상 계좌의 받는 사람을 조회해 본다(돈 안 움직임)."""
    import httpx

    try:
        with httpx.Client(base_url=base_url.rstrip("/"), timeout=15.0) as http:
            login = http.post("/v1/users/login", json={"login_id": "demo-user", "password": "demo-pass-1234"})
            token = login.json()["data"]["access_token"]
            reply = http.post("/v1/interbank/inquiry", headers={"Authorization": f"Bearer {token}"},
                              json={"to_bank": "902", "to_account": "110-123-0001"})
            return reply.status_code == 200
    except (httpx.HTTPError, KeyError, ValueError):
        return False


@contextlib.contextmanager
def _hub_stack():
    from .hubstack import start_hub_stack

    db_url = os.environ.get(
        "EVAL_HUB_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:55432/bank_eval_hub"
    )
    with tempfile.TemporaryDirectory(prefix="eval_hub_") as work, start_hub_stack(Path(work), db_url) as stack:
        print(f"로컬 허브 {stack.hub_url} · SimBank {stack.sim_url} · 은행 A {stack.bank_url} (DB {db_url.rsplit('/', 1)[1]})")
        yield stack.bank_url


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--priority", choices=[REQUIRED, "권장", "all"], default=REQUIRED)
    parser.add_argument("--cases", help="쉼표로 구분한 case_id (주면 --priority 무시)")
    parser.add_argument("--repeat", type=int, default=1, help="각 사례 반복 횟수(--local에서도 동작)")
    parser.add_argument("--concurrency", type=int, default=2, help="동시 실행 수(LangSmith 모드, Gemini 쿼터 고려)")
    parser.add_argument("--local", action="store_true", help="LangSmith에 올리지 않고 콘솔에만 출력")
    parser.add_argument(
        "--backend",
        choices=["memory", "bank"],
        default="memory",
        help="memory: 에이전트 안의 도메인 코드(통합 전, 기본) / bank: BANK_BASE_URL 의 은행 서버(통합 후)",
    )
    parser.add_argument(
        "--hub-stack",
        action="store_true",
        help="로컬 허브 + SimBank + 은행 A 를 띄워 그 은행으로(--backend bank 를 함께 뜻함, BANK_BASE_URL 무시)",
    )
    parser.add_argument(
        "--receipt",
        choices=["on", "off"],
        help="확정 결과 영수증(LANGGRAPH_MINI_RECEIPT). 생략하면 환경 변수(기본 on)",
    )
    args = parser.parse_args(argv)
    if args.receipt:
        os.environ["LANGGRAPH_MINI_RECEIPT"] = args.receipt
    if args.hub_stack:
        args.backend = "bank"

    # 상위 폴더의 다른 프로젝트 .env를 잘못 읽지 않도록 경로를 명시(cli.py와 같은 이유).
    load_dotenv(PROJECT_ROOT / ".env")

    if not (os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")):
        print("GOOGLE_API_KEY(또는 GEMINI_API_KEY)가 없습니다. 프로젝트 루트 .env에 넣어 주세요.")
        return 1
    if not args.local and not os.environ.get("LANGSMITH_API_KEY"):
        print(
            "LANGSMITH_API_KEY가 없습니다. .env에 LANGSMITH_API_KEY를 넣거나, "
            "LangSmith 없이 확인하려면 --local을 쓰세요."
        )
        return 1

    if args.backend == "bank":
        if not args.hub_stack and not os.environ.get("BANK_BASE_URL", "").strip():
            print("--backend bank 에는 BANK_BASE_URL(예: http://127.0.0.1:8001)이나 --hub-stack 이 필요합니다.")
            return 1
        if args.concurrency != 1:
            print("은행 DB 가 하나라 bank 백엔드는 사례를 하나씩 돌립니다(--concurrency 1).")
            args.concurrency = 1

    with (_hub_stack() if args.hub_stack else contextlib.nullcontext(None)) as stack_url:
        bank_base_url = stack_url or (os.environ.get("BANK_BASE_URL", "").strip() or None)
        return _run(args, bank_base_url)


def _run(args, bank_base_url: str | None) -> int:
    hub = args.backend == "bank" and bank_has_hub(bank_base_url)
    asked = select_cases(args.priority, args.cases.split(",") if args.cases else None)
    cases = select_cases(args.priority, args.cases.split(",") if args.cases else None, backend=args.backend, hub=hub)
    skipped = [c["case_id"] for c in asked if c not in cases]
    if skipped:
        why = "memory 백엔드" if args.backend == "memory" else "은행이 허브에 연결돼 있지 않음(받는 사람 조회 실패)"
        print(f"다른 은행 이체 사례 {len(skipped)}개 건너뜀({why}, backend={BANK_HUB}): {', '.join(skipped)}")
    # 약관 사례(5단계)는 약관 PDF 가 있어야 돈다 — 없으면 건너뛴다고 알린다.
    os.environ.setdefault("TERMS_DIR", str(PROJECT_ROOT / "data" / "terms"))
    terms_dir = Path(os.environ["TERMS_DIR"])
    if not any(terms_dir.glob("*.pdf")):
        no_terms = [c["case_id"] for c in cases if "terms" in c["reference"]]
        if no_terms:
            print(f"약관 PDF 가 없어({terms_dir}) 약관 사례 {len(no_terms)}개 건너뜀 — "
                  f"uv run python -m langgraph_mini.terms.fetch: {', '.join(no_terms)}")
            cases = [c for c in cases if "terms" not in c["reference"]]
    if not cases:
        print("돌릴 사례가 없습니다.")
        return 1

    from langgraph_mini.agent.receipt import receipt_enabled

    receipt = receipt_enabled()
    llm, judge, model_name, judge_name = _build_models()
    print(
        f"모델: {model_name}, judge: {judge_name}, 사례 {len(cases)}개, 백엔드: {args.backend}"
        + (" + 허브" if hub else "") + f", 영수증: {'on' if receipt else 'off'}"
    )
    if judge_name == model_name:
        print("주의: Agent와 judge가 같은 모델입니다. 자기 답변에 관대할 수 있어 EVAL_JUDGE_MODEL 분리를 권장합니다.")

    target = make_target(llm, backend=args.backend, bank_base_url=bank_base_url, receipt=receipt)
    evaluators = [make_answer_evaluator(judge)]
    if receipt:  # 영수증을 켜면 LLM 문장만 본 채점도 따로(끄면 두 답이 같으므로 judge 호출을 아낀다)
        evaluators.append(make_answer_evaluator(judge, output_key="llm_answer", feedback_key="answer_correct_llm"))
    evaluators += [*DETERMINISTIC_EVALUATORS, *QUALITY_EVALUATORS, *TERMS_EVALUATORS]
    if args.local:
        run_local(cases, target, evaluators, repeat=args.repeat)
    else:
        run_langsmith(
            cases,
            target,
            evaluators,
            model_name=model_name,
            repeat=args.repeat,
            concurrency=args.concurrency,
            backend=args.backend,
            receipt=receipt,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
