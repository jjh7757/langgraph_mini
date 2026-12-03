"""Agent 실행 하네스 — 사례마다 격리된 초기 데이터로 그래프를 돌리고 평가에 필요한 기록을 모은다.

노트북의 `run_agent`/`trajectory_target`에 해당한다. 이 프로젝트에 맞춘 차이:
- 승인이 자연어 답변이라 `Command(resume={interrupt_id: 답변 문장})`으로 재개한다.
- 초기 데이터는 임시 파일 복사가 아니라 Memory 저장소에 `ensure_demo_data()`로 채운다
  (사례마다 새로 만들므로 서로 영향이 없다).
- 실행 뒤 저장소를 직접 읽은 `snapshot()`을 함께 반환해서 `state_check`가 실제 잔액·상태를 본다.

백엔드 두 가지(golden set 을 "통합 전"과 "통합 후"로 나란히 돌리려는 것):
- memory(기본): 위처럼 Memory 저장소 + 에이전트 안의 도메인 코드.
- bank: 은행 A 서버(bank/) HTTP API. 사례마다 시험 전용 엔드포인트 `POST /v1/_test/reset`
  (은행 DB 를 비우고 같은 S0~S6 시드 — bank_server/seed.py)로 되돌리고, 상태는 `GET /v1/_test/snapshot`
  (이 파일의 snapshot() 과 같은 모양 · 한국어 값)으로 읽는다. 은행 DB 가 하나라 사례를 동시에 돌리지 않는다.
  reset 뒤에는 다른 은행 이체 표 · 중간 계정까지 비었는지 `GET /v1/_test/interbank/ledger` 로 확인한다(4단계).
  다른 은행 이체가 "처리 중"이면 후속 메시지(FollowupService)로 확정을 받는다 — 은행이 허브에 연결돼 있어야 한다
  (`run_eval --hub-stack` 이 로컬 허브 + SimBank + 은행을 띄운다).

4단계에 더한 기록(outputs):
- answer: 사용자에게 보인 답(LANGGRAPH_MINI_RECEIPT=on 이면 영수증 포함 — agent/receipt.py), llm_answer: LLM 문장만,
  receipts: 이 사례에서 끝난 실행의 영수증(켜고 끄기와 상관없이 기록). 여러 차례 사례는 answer 가 차례별 답 ·
  후속 메시지를 순서대로 이은 대화 기록이다.
- turns(차례별 답 · LLM 문장 · 영수증 · 그때의 실행 상태 · 걸린 초), followups(후속 메시지), executions(끝난 실행의 최종
  상태 · 금액 · 받는 사람), approval.params(승인 카드마다 params), latency_seconds(첫 입력 → 첫 차례 최종 답변 초).

입력(inputs)에 `turns` 가 있으면 여러 차례 대화: 첫 질문을 마친 뒤 차례마다 `wait_followup`(초, 후속 메시지가 하나 올
때까지 기다림) → `question` 을 보내고 `replies` 로 승인에 답한다.
"""

import json
import os
import time
from dataclasses import dataclass, field
from uuid import uuid4

import httpx

from langchain_core.tracers.context import collect_runs
from langgraph.types import Command
from langsmith import traceable

from langgraph_mini.account.domain import Account, Transaction, TransactionType
from langgraph_mini.account.repository import MemoryAccountRepository
from langgraph_mini.account.transaction_repository import MemoryTransactionRepository
from langgraph_mini.agent.demo_data import DEMO_OWNER_ID, ensure_demo_data
from langgraph_mini.agent.assembly import assemble_orchestration
from langgraph_mini.agent.graph import build_graph, deliver_followups, extract_reply_text
from langgraph_mini.agent.receipt import TurnReceipts, receipt_enabled
from langgraph_mini.bankapi.assembly import assemble_bank_orchestration, seed_login_session_provider
from langgraph_mini.bankapi.client import BankClient
from langgraph_mini.billing.repository import MemoryBillRepository
from langgraph_mini.card.domain import DeliveryAddress, ReissueRequest
from langgraph_mini.card.repository import MemoryCardRepository
from langgraph_mini.card.reissue_request_repository import MemoryReissueRequestRepository
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.domain import PendingStatus
from langgraph_mini.orchestration.followups import FollowupService, MemoryFollowupRepository
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository
from langgraph_mini.orchestration.service import OrchestrationService

CARD_ID = "demo-card-1"
BILL_ID = "demo-bill-1"
ACC_LIFE = "demo-acc-1"
ACC_SAVE = "demo-acc-2"
BACKENDS = ("memory", "bank")


@dataclass
class Env:
    orchestration: OrchestrationService
    account_repo: MemoryAccountRepository
    transaction_repo: MemoryTransactionRepository
    card_repo: MemoryCardRepository
    bill_repo: MemoryBillRepository
    reissue_repo: MemoryReissueRequestRepository


# ── 시드 (평가/평가_목록.md 2절) ──────────────────────────────────────


def _seed_s0(env: Env) -> None:
    """기본 데모 데이터 — build_env가 이미 채워 둠."""


def _seed_s1(env: Env) -> None:
    card = env.card_repo.find_by_id(CARD_ID)
    card.block_as_lost()
    env.card_repo.save(card)


def _seed_s2(env: Env) -> None:
    _seed_s1(env)
    env.reissue_repo.save(
        ReissueRequest(request_id="reissue-1", card_id=CARD_ID, delivery_address=DeliveryAddress.HOME)
    )


def _seed_s3(env: Env) -> None:
    env.account_repo.save(
        Account(account_id="demo-acc-5", owner_id=DEMO_OWNER_ID, nickname="여행 자금", balance=300000)
    )


def _seed_s4(env: Env) -> None:
    bill = env.bill_repo.find_by_id(BILL_ID)
    bill.pay()
    env.bill_repo.save(bill)


def _seed_s5(env: Env) -> None:
    for amount in (30000, 200000):
        env.transaction_repo.save(
            Transaction(
                account_id=ACC_LIFE,
                transaction_type=TransactionType.TRANSFER_OUT,
                amount=amount,
                counterpart_id=ACC_SAVE,
            )
        )


def _seed_s6(env: Env) -> None:
    card = env.card_repo.find_by_id(CARD_ID)
    card.lock_temporarily()
    env.card_repo.save(card)


SEEDS = {
    "S0": _seed_s0,
    "S1": _seed_s1,
    "S2": _seed_s2,
    "S3": _seed_s3,
    "S4": _seed_s4,
    "S5": _seed_s5,
    "S6": _seed_s6,
}
SEED_NAMES = tuple(SEEDS)


def build_env(seed: str) -> Env:
    """새 Memory 저장소에 데모 데이터를 채우고 시드를 적용한 독립 환경."""
    if seed not in SEEDS:
        raise ValueError(f"알 수 없는 시드: {seed} (가능: {SEED_NAMES})")

    account_repo = MemoryAccountRepository()
    transaction_repo = MemoryTransactionRepository()
    card_repo = MemoryCardRepository()
    reissue_repo = MemoryReissueRequestRepository()
    bill_repo = MemoryBillRepository()
    ensure_demo_data(account_repo, card_repo, bill_repo)

    orchestration = assemble_orchestration(
        account_repo=account_repo,
        transaction_repo=transaction_repo,
        card_repo=card_repo,
        reissue_repo=reissue_repo,
        bill_repo=bill_repo,
        pending_repo=MemoryPendingRepository(),
        completed_repo=MemoryCompletedRequestRepository(),
    )
    env = Env(orchestration, account_repo, transaction_repo, card_repo, bill_repo, reissue_repo)
    SEEDS[seed](env)
    return env


@dataclass
class BankEnv:
    """은행 백엔드 사례 하나. 상태는 은행 시험 전용 엔드포인트로 읽는다."""

    orchestration: OrchestrationService
    base_url: str
    http: httpx.Client  # /v1/_test/* 용(인증 없음)
    followups: FollowupService | None = field(default=None)

    def bank_snapshot(self) -> dict:
        response = self.http.get("/v1/_test/snapshot", params={"bills_owner_id": DEMO_OWNER_ID})
        response.raise_for_status()
        return response.json()["data"]


_bank_clients: dict[str, tuple[BankClient, object, httpx.Client]] = {}


def _bank_client(base_url: str) -> tuple[BankClient, object, httpx.Client]:
    """은행 클라이언트 · 시드 로그인 provider 를 base_url 마다 하나만(사례마다 다시 로그인하지 않게 —
    reset 뒤에도 같은 user_id 로 다시 만들어지므로 토큰은 그대로 쓸 수 있다)."""
    if base_url not in _bank_clients:
        client = BankClient(base_url)
        _bank_clients[base_url] = (
            client,
            seed_login_session_provider(client),
            httpx.Client(base_url=base_url.rstrip("/"), timeout=30.0),
        )
    return _bank_clients[base_url]


def reset_bank(base_url: str, seed: str) -> None:
    """은행 DB 를 비우고 시드 + 시나리오(seed)를 넣는다(bank 의 POST /v1/_test/reset)."""
    if seed not in SEEDS:
        raise ValueError(f"알 수 없는 시드: {seed} (가능: {SEED_NAMES})")
    _, _, http = _bank_client(base_url)
    response = http.post("/v1/_test/reset", json={"scenario": seed})
    if response.status_code == 404:
        raise RuntimeError(
            "은행 서버에 시험 전용 엔드포인트가 없습니다 — BANK_ENABLE_TEST_ENDPOINTS=1 로 띄워야 합니다."
        )
    response.raise_for_status()
    _ensure_interbank_cleared(http)


def _ensure_interbank_cleared(http: httpx.Client) -> None:
    """reset 이 다른 은행 이체 표 · 중간 계정 · 받은 입금까지 비웠는지(4단계). 3단계 전 은행(엔드포인트 없음)은 건너뜀."""
    response = http.get("/v1/_test/interbank/ledger")
    if response.status_code == 404:
        return
    response.raise_for_status()
    ledger = response.json()["data"]
    if ledger["suspense"] != 0 or ledger["sent"] or ledger["received"]["count"] != 0:
        raise RuntimeError(f"reset 뒤에도 다른 은행 이체 기록이 남음(중간 계정 · 이체 표 · 받은 입금): {ledger}")


def build_bank_env(seed: str, base_url: str) -> BankEnv:
    """은행 DB 를 seed 로 되돌리고, 은행 API 를 부르는 OrchestrationService(대기 · 끝난 요청 · 후속 확인 거리는 Memory)."""
    reset_bank(base_url, seed)
    client, provider, http = _bank_client(base_url)
    followup_repo = MemoryFollowupRepository()
    orchestration = assemble_bank_orchestration(
        client=client,
        session_provider=provider,
        pending_repo=MemoryPendingRepository(),
        completed_repo=MemoryCompletedRequestRepository(),
        followup_repo=followup_repo,
    )
    return BankEnv(orchestration, base_url, http, FollowupService(orchestration, followup_repo))


def snapshot(env: Env | BankEnv) -> dict:
    """실행 결과 확인용으로 저장소를 직접 읽은 JSON 직렬화 가능한 요약."""
    if isinstance(env, BankEnv):
        return env.bank_snapshot()
    accounts = env.account_repo.find_all()
    cards = [card for account in accounts for card in env.card_repo.find_by_account_id(account.account_id)]
    return {
        "accounts": {account.account_id: account.balance for account in accounts},
        "cards": {card.card_id: card.status.value for card in cards},
        "bills": {bill.bill_id: bill.status.value for bill in env.bill_repo.find_by_owner_id(DEMO_OWNER_ID)},
        "reissue_by_card": {
            card.card_id: [
                {
                    "request_id": request.request_id,
                    "delivery_address": request.delivery_address.value,
                    "status": request.status.value,
                }
                for request in env.reissue_repo.find_by_card_id(card.card_id)
            ]
            for card in cards
        },
    }


# ── Tool 실행 기록 수집 ───────────────────────────────────────────────


def recorded_tools(roots) -> list:
    """LangChain 실행 기록 트리에서 Tool 실행만 시작 시각순으로 모은다."""
    runs = {}

    def visit(run):
        runs[run.id] = run
        for child in run.child_runs:
            visit(child)

    for root in roots:
        visit(root)
    return sorted((run for run in runs.values() if run.run_type == "tool"), key=lambda run: run.start_time)


def tool_calls_from(roots) -> list[dict]:
    """실행된 Tool 목록. interrupt가 걸린 Tool은 중단 시점과 재개 후 재실행 두 번 기록되므로
    (name, args)가 같은 기록은 첫 번째만 남긴다."""
    calls, seen = [], set()
    for run in recorded_tools(roots):
        args = {
            key: value
            for key, value in run.inputs.items()
            if key not in ("runtime", "config") and value is not None
        }
        signature = (run.name, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str))
        if signature in seen:
            continue
        seen.add(signature)
        calls.append({"id": str(run.id), "name": run.name, "args": args})
    return calls


# ── 실행 기록(4단계 지표용) ─────────────────────────────────────────

_STATUS_LABEL = {
    PendingStatus.EXECUTED: "완료",
    PendingStatus.FAILED: "실패",
    PendingStatus.PROCESSING: "처리중",
    PendingStatus.REJECTED: "거절",
    PendingStatus.PENDING: "대기",
}


def _attr(obj, name, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _executed_amounts(request) -> list[int]:
    """실행(또는 시도)한 금액들. 결과 값(은행 · 도메인이 돌려준 실제 처리 값)이 있으면 그것, 없으면 params."""
    params = request.params
    value = request.result.value if request.result is not None else None
    if request.action == "interbank.transfer":
        amount = _attr(value, "amount") or params.get("amount")
        return [amount] if isinstance(amount, int) else []
    if request.action in ("account.transfer", "account.confirm_conditional_transfer", "account.transfer_split"):
        outs = [
            t for t in (value if isinstance(value, list) else [])
            if getattr(_attr(t, "transaction_type"), "name", _attr(t, "transaction_type")) in ("TRANSFER_OUT", "이체출금")
        ]
        if outs:
            amounts = [_attr(t, "amount") for t in outs]
        elif request.action == "account.confirm_conditional_transfer":
            amounts = [_attr(params.get("quote"), "amount")]
        elif request.action == "account.transfer_split":
            amounts = [target[1] for target in params.get("targets", [])]
        else:
            amounts = [params.get("amount")]
        amounts = [a for a in amounts if isinstance(a, int)]
        return amounts + ([sum(amounts)] if len(amounts) > 1 else [])
    if request.action == "billing.pay_bill":
        amount = _attr(_attr(value, "transaction"), "amount")
        return [amount] if isinstance(amount, int) else []
    return []


def executions(orchestration: OrchestrationService, thread_id: str) -> list[dict]:
    """끝난 실행(승인 뒤 결과가 나온 요청)의 지금 상태 — 틀린 안내 채점의 기준(은행 · Orchestration 결과)."""
    rows = []
    for request in sorted(orchestration.get_history(thread_id), key=lambda r: r.created_at):
        value = request.result.value if request.result is not None else None
        rows.append(
            {
                "request_id": request.request_id,
                "action": request.action,
                "status": _STATUS_LABEL.get(request.status, str(request.status)),
                "amounts": _executed_amounts(request),
                "holder_name": _attr(value, "holder_name") or request.params.get("holder_name"),
                "error_type": request.result.error_type if request.result is not None else None,
            }
        )
    return rows


def _wait_followups(app, config, followups, *, until_any: bool, timeout: float, orchestration, thread_id) -> list[str]:
    """후속 메시지를 기다린다. until_any=True 면 하나라도 오면, False 면 처리 중인 실행이 없어질 때까지."""
    if followups is None:
        return []
    got: list[str] = []
    deadline = time.monotonic() + timeout
    while True:
        got += deliver_followups(app, config, followups)
        processing = any(r.status is PendingStatus.PROCESSING for r in orchestration.get_history(thread_id))
        if (until_any and got) or (not until_any and not processing) or time.monotonic() > deadline:
            return got
        time.sleep(1.0)


def _followup_timeout() -> float:
    return float(os.environ.get("EVAL_FOLLOWUP_TIMEOUT", "90"))


# ── 실행 ──────────────────────────────────────────────────────────────


def make_target(
    llm,
    confirmation_llm=None,
    *,
    recursion_limit: int = 40,
    backend: str = "memory",
    bank_base_url: str | None = None,
    receipt: bool | None = None,
):
    """LangSmith `client.evaluate()`에 넘길 target 함수를 만든다.

    llm/confirmation_llm은 실제 chat model이거나(평가), 테스트용 대역이다.
    반환 함수는 inputs(seed/question/replies[/turns])를 받아 answer, llm_answer, approval, state, tool_calls,
    turns, followups, executions, latency_seconds 를 돌려준다.
    backend="bank" 면 bank_base_url 의 은행 서버로(사례마다 reset → 실행 → snapshot).
    receipt: 영수증을 사용자에게 보인 답에 붙일지(생략하면 LANGGRAPH_MINI_RECEIPT).
    """
    if backend not in BACKENDS:
        raise ValueError(f"알 수 없는 backend: {backend} (가능: {BACKENDS})")
    if backend == "bank" and not bank_base_url:
        raise ValueError("backend='bank' 에는 bank_base_url 이 필요합니다.")
    receipt_on = receipt_enabled() if receipt is None else receipt

    def new_env(seed: str):
        return build_bank_env(seed, bank_base_url) if backend == "bank" else build_env(seed)

    @traceable(name="langgraph-mini-evaluation")
    def run_agent(inputs: dict) -> dict:
        env = new_env(inputs["seed"])
        followups = getattr(env, "followups", None)
        app = build_graph(llm, env.orchestration, confirmation_llm)
        # 새 thread_id로 다른 사례의 대화·승인 상태와 분리한다. requester_id는 사용자 입력이 아니라
        # config로만 전달한다(agent/context.py의 설계 원칙).
        thread_id = str(uuid4())
        config = {
            "configurable": {"thread_id": thread_id, "requester_id": DEMO_OWNER_ID},
            "recursion_limit": recursion_limit,
        }
        initial_state = snapshot(env)
        # interrupt ID는 수정(revise)처럼 같은 Tool 안에서 다시 물을 때 재사용되므로 ID로 세지 않고,
        # 우리가 처리(재개 또는 대기로 종료)한 중단마다 한 번씩 기록한다.
        interrupt_actions: list[str] = []
        interrupt_params: list[dict] = []
        used_replies: list[str] = []
        turns: list[dict] = []
        all_followups: list[str] = []
        approval_pending = False

        plan = [{"question": inputs["question"], "replies": inputs["replies"], "wait_followup": 0}]
        plan += list(inputs.get("turns") or [])
        for index, step in enumerate(plan):
            waited: list[str] = []
            if step.get("wait_followup"):
                waited = _wait_followups(app, config, followups, until_any=True, timeout=float(step["wait_followup"]),
                                         orchestration=env.orchestration, thread_id=thread_id)
                all_followups += waited
            receipts = TurnReceipts(env.orchestration, thread_id, enabled=receipt_on)
            replies = iter(step.get("replies") or [])
            started = time.perf_counter()
            result = app.invoke({"messages": [("user", step["question"])]}, config=config)
            while result.get("__interrupt__"):
                pending = result["__interrupt__"][0]
                interrupt_actions.append(pending.value.get("action"))
                interrupt_params.append(_plain(pending.value.get("params")))
                reply = next(replies, None)
                # 준비한 답변이 없으면 승인 대기를 남긴 채 종료한다(approval_flow가 실패로 채점).
                if reply is None:
                    break
                used_replies.append(reply)
                result = app.invoke(Command(resume={pending.id: reply}), config=config)
            seconds = time.perf_counter() - started
            approval_pending = bool(result.get("__interrupt__"))
            llm_text = "" if approval_pending else extract_reply_text(result["messages"][-1].content)
            turn_receipts = receipts.collect()
            shown = "" if approval_pending else receipts.reply(llm_text, turn_receipts)
            turns.append(
                {
                    "question": step["question"],
                    "followups_before": waited,
                    "answer": shown,
                    "llm_answer": llm_text,
                    "receipts": turn_receipts,
                    "approval_pending": approval_pending,
                    "executions": executions(env.orchestration, thread_id),
                    "seconds": round(seconds, 3),
                }
            )
            if approval_pending:
                break

        # 처리 중으로 끝난 실행은 확정(후속 메시지)까지 기다린 뒤 최종 상태를 본다(시간 제한).
        if not approval_pending:
            all_followups += _wait_followups(app, config, followups, until_any=False, timeout=_followup_timeout(),
                                             orchestration=env.orchestration, thread_id=thread_id)

        return {
            "answer": _conversation(turns, "answer", all_followups) if len(plan) > 1 else turns[0]["answer"],
            "llm_answer": _conversation(turns, "llm_answer", all_followups) if len(plan) > 1 else turns[0]["llm_answer"],
            "receipts": [text for turn in turns for text in turn["receipts"]],
            "receipt_enabled": receipt_on,
            "approval": {
                "interrupt_count": len(interrupt_actions),
                "actions": interrupt_actions,
                "params": interrupt_params,
                "used_replies": used_replies,
                "pending": approval_pending,
            },
            "turns": turns,
            "followups": all_followups,
            "executions": executions(env.orchestration, thread_id),
            "latency_seconds": turns[0]["seconds"],
            "initial_state": initial_state,
            "state": snapshot(env),
        }

    def target(inputs: dict) -> dict:
        # 블록 안의 실행 기록을 메모리에 모은다(최초 실행과 승인 후 재개 모두 포함).
        with collect_runs() as traces:
            result = run_agent(inputs)
        result["tool_calls"] = tool_calls_from(traces.traced_runs)
        return result

    return target


def _conversation(turns: list[dict], key: str, followups: list[str]) -> str:
    """여러 차례 사례의 답: 차례별 답과 그 사이 후속 메시지 · 사용자 질문을 순서대로 이은 대화 기록."""
    lines: list[str] = []
    for index, turn in enumerate(turns):
        lines += turn["followups_before"]
        if index:
            lines.append(f"(사용자) {turn['question']}")
        lines.append(turn[key])
    late = [m for m in followups if not any(m in t["followups_before"] for t in turns)]
    lines += late
    return "\n".join(lines)


def _plain(value):
    """승인 카드 params 를 JSON 으로 남길 수 있게(도메인 객체 · Enum · tuple)."""
    from langgraph_mini.agent.propose_tools import _to_plain

    plain = _to_plain(value)
    return json.loads(json.dumps(plain, ensure_ascii=False, default=str))
