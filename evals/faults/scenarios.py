"""장애 7가지(설계서 순서). 반복 하나 = 새 계좌(들)에서 시작하는 독립된 대화 몇 개. 병렬로 돌려도 서로 섞이지 않는다.

모든 실행은 실제 OrchestrationService + bankapi(은행 A HTTP) + 그래프(build_graph, 가짜 LLM)로 한다. 승인은 그래프가
띄운 승인 카드(interrupt)에 "응"으로 재개해서 받고, 그 카드의 params 를 "승인한 내용"으로 기록한다(rec.approvals).
에이전트가 사용자에게 낸 결과는 도구 결과(ToolMessage) · 재시작 복구 안내 · 후속 메시지로 기록한다(rec.say).
"""

import json
import threading
import time
from pathlib import Path

import psycopg
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from langgraph_mini.agent.graph import RECOVERY_PREFIX, build_graph
from langgraph_mini.agent.propose_tools import build_tools
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.completed_repository_json import JsonCompletedRequestRepository
from langgraph_mini.orchestration.followups import FollowupService, MemoryFollowupRepository
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository
from langgraph_mini.orchestration.pending_repository_json import JsonPendingRepository

from .agent import DEMO_USER, AgentCrash, FakeLLM, ScriptedConfirmation
from .oracle import RepRecord

FAULT_NAMES = {
    1: "같은 도구 호출 두 번(LangGraph 재실행)",
    2: "승인 직후 에이전트 서버 재시작",
    3: "은행 A 가 출금 커밋 뒤 허브 호출 전에 죽음",
    4: "받는 은행 지연(허브 타임아웃 → 처리 중)",
    5: "받는 은행이 입금 없이 완료라고 답함",
    6: "같은 계좌에서 동시에 이체 10건",
    7: "승인 뒤 LLM 이 인자를 바꿔 다시 호출",
    8: "은행 A 가 같은 은행 이체 커밋 뒤 응답 전에 죽음(장애 3 의 같은 은행 판)",
}
SIM = "902"
FOLLOWUP_WAIT = 60.0


def sim_account(rep: int, ending: str, salt: int = 0) -> str:
    """SimBank 계좌번호 — 끝 4자리가 시나리오(0001 정상 · 0003 지연 · 0006 속임). 반복마다 다른 번호(장부 대조용)."""
    return f"110-{(rep * 10 + salt) % 1000:03d}{rep // 100}-{ending}"


class RepEnv:
    """반복 하나가 쓰는 것: 은행 · 에이전트 공용 부품 · 기록."""

    def __init__(self, ctx, fault: int, rep: int, mode: str) -> None:
        self.ctx, self.fault, self.rep = ctx, fault, rep
        self.rec = RepRecord(fault=fault, rep=rep, mode=mode)
        self.prefix = f"f{fault}{ctx.variant[0]}{rep:03d}"

    # ── 계좌 ──
    def account(self, tag: str, balance: int) -> str:
        account_id = f"{self.prefix}-{tag}"
        with psycopg.connect(self.ctx.stack.bank_dsn) as conn:
            number = conn.execute(
                "INSERT INTO accounts (account_id, user_id, nickname, balance, per_transfer_limit, daily_transfer_limit) "
                "VALUES (%s, %s, %s, %s, 10000000, 50000000) RETURNING account_number",
                (account_id, DEMO_USER, account_id[-20:], balance),
            ).fetchone()[0]
        self.rec.accounts[tag] = {"account_id": account_id, "account_number": number, "initial": balance}
        return account_id

    # ── 에이전트 ──
    def orchestration(self, *, agent=None, pending=None, completed=None, followups=None, services=None):
        agent = agent or self.ctx.agent
        return agent.orchestration(pending or MemoryPendingRepository(), completed or MemoryCompletedRequestRepository(),
                                   followups, services=services)

    def config(self, thread: str) -> dict:
        return {"configurable": {"thread_id": f"{self.prefix}-{thread}", "requester_id": DEMO_USER},
                "recursion_limit": 40}

    def record_tool_results(self, messages, call_ids) -> None:
        for m in messages:
            if isinstance(m, ToolMessage) and m.tool_call_id in call_ids:
                self.rec.say(m.tool_call_id, "tool", m.content)

    def approve_card(self, result) -> str:
        card = result["__interrupt__"][0].value
        self.rec.approvals[card["request_id"]] = dict(card["params"])
        return card["request_id"]

    def wait_followups(self, followups: FollowupService | None, repo: MemoryFollowupRepository | None, threads):
        """처리 중이던 것이 확정될 때까지 후속 메시지를 확인한다(CLI 가 입력 전마다 하는 것과 같은 check)."""
        if followups is None or repo is None:
            return
        deadline = time.monotonic() + FOLLOWUP_WAIT
        while time.monotonic() < deadline:
            for thread in threads:
                followups.check(thread)
            if not any(repo.find_waiting(t) for t in threads):
                break
            time.sleep(0.5)
        for item in repo._items.values():  # noqa: SLF001 — 시험 오라클: 누구에게 무엇을 알렸나
            if item.message:
                self.rec.say(item.request_id, "followup", item.message)


def _script(kind: str, call_id: str, *, from_id: str, amount: int, to: str, holder: str = "김철수"):
    if kind == "interbank":
        return [
            AIMessage(content="", tool_calls=[{"name": "inquire_recipient", "id": f"{call_id}-q",
                                               "args": {"to_bank": SIM, "to_account": to}}]),
            AIMessage(content="", tool_calls=[{"name": "transfer_to_other_bank", "id": call_id,
                                               "args": {"from_id": from_id, "to_bank": SIM, "to_account": to,
                                                        "amount": amount, "holder_name": holder}}]),
        ]
    return [AIMessage(content="", tool_calls=[{"name": "transfer_money", "id": call_id,
                                               "args": {"from_id": from_id, "to_id": to, "amount": amount}}])]


def _tool_args(kind: str, *, from_id: str, amount: int, to: str, holder: str = "김철수") -> tuple[str, dict]:
    if kind == "interbank":
        return "transfer_to_other_bank", {"from_id": from_id, "to_bank": SIM, "to_account": to, "amount": amount,
                                          "holder_name": holder}
    return "transfer_money", {"from_id": from_id, "to_id": to, "amount": amount}


def _ask(kind: str, *, from_id: str, amount: int, to: str, holder: str = "김철수") -> str:
    """사용자 말 — 6단계부터 실행형 제안의 금액 · 받는 곳은 사용자 말(또는 보인 조회 결과)에 있어야 승인 카드가 뜬다
    (출처 검사). 그래서 가짜 LLM 이 낼 값을 사용자 말에 담는다(5단계까지는 "이체해 줘").
    """
    if kind == "interbank":
        return f"{from_id}에서 {SIM}은행 {to} {holder}님께 {amount:,}원 보내 줘"
    return f"{from_id}에서 {to}로 {amount:,}원 보내 줘"


def _start(env: RepEnv, orch, thread: str, kind: str, call_id: str, *, conf=None, **target):
    """그래프를 새로 만들어 이체 요청 → 승인 카드까지."""
    app = build_graph(FakeLLM(_script(kind, call_id, **target)), orch, conf or ScriptedConfirmation())
    config = env.config(thread)
    result = app.invoke({"messages": [HumanMessage(content=_ask(kind, **target))]}, config=config)
    if not result.get("__interrupt__"):
        env.record_tool_results(result["messages"], {call_id})
        raise RuntimeError(f"승인 카드가 나오지 않음: {[getattr(m, 'content', '')[:80] for m in result['messages']]}")
    return app, config, result


def _targets(env: RepEnv, kind: str, rep: int, salt: int = 0) -> str:
    return sim_account(rep, "0001", salt) if kind == "interbank" else env.account(f"dst{salt}", 0)


# ── 1. 같은 도구 호출 두 번(LangGraph 재실행 흉내) ──────────────────────────────


def fault1(ctx, rep: int) -> RepRecord:
    """짝수 반복은 다른 은행, 홀수는 같은 은행 이체. 반복 묶음마다 두 방식:
    - seq: 승인 · 실행이 끝난 뒤 같은 tool_call_id 로 도구를 다시 실행(propose → 승인 루프)하고 approve 도 다시 부름.
    - concurrent: 승인 카드에서 같은 그래프 스레드를 두 번 동시에 재개("응" 두 번 — 웹 이중 전송 · 재실행이 겹침).
      두 재실행을 approve 입구에서 맞춰(barrier) 겹치게 한다."""
    kind = "interbank" if rep % 2 == 0 else "internal"
    mode = "seq" if (rep // 2) % 2 == 0 else "concurrent"
    env = RepEnv(ctx, 1, rep, f"{mode}/{kind}")
    src = env.account("src", 500_000)
    to = _targets(env, kind, rep)
    amount = 31_000 + rep
    repo = MemoryFollowupRepository()
    orch = env.orchestration(followups=repo)
    followups = FollowupService(orch, repo)
    call = f"{env.prefix}-t"
    app, config, result = _start(env, orch, "chat", kind, call, from_id=src, amount=amount, to=to)
    rid = env.approve_card(result)

    if mode == "seq":
        result = app.invoke(Command(resume="응 진행해"), config=config)
        env.record_tool_results(result["messages"], {rid})
        tools = {t.name: t for t in build_tools(orch, ScriptedConfirmation(), include_interbank=True)}
        name, args = _tool_args(kind, from_id=src, amount=amount, to=to)
        again = tools[name].invoke({"type": "tool_call", "id": rid, "name": name, "args": args}, config=config)
        env.rec.say(rid, "tool", again.content)
        try:
            orch.approve(rid)
            env.rec.events.append("approve 다시: 실행됨(!)")
        except Exception as exc:  # noqa: BLE001
            env.rec.events.append(f"approve 다시: {type(exc).__name__}")
    else:
        barrier = threading.Barrier(2, timeout=10)
        original = orch.approve

        def aligned(request_id):
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return original(request_id)

        orch.approve = aligned
        outs: list = [None, None]

        def resume(i):
            try:
                outs[i] = app.invoke(Command(resume="응"), config=config)
            except Exception as exc:  # noqa: BLE001
                outs[i] = exc

        threads = [threading.Thread(target=resume, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
        for out in outs:
            if isinstance(out, dict):
                env.record_tool_results(out["messages"], {rid})
            else:
                env.rec.events.append(f"재개 오류: {out!r}"[:200])
    env.wait_followups(followups if ctx.variant == "safe" else None, repo, [config["configurable"]["thread_id"]])
    return env.rec


# ── 2. 승인 직후 에이전트 서버를 죽였다 켬 ──────────────────────────────────────


class _CrashAfterBank:
    """서비스 겉싸개: 은행 호출이 끝난 직후(결과를 저장하기 전) 한 번 에이전트를 죽인다."""

    def __init__(self, inner, armed: threading.Event) -> None:
        self._inner, self._armed = inner, armed

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name not in ("transfer",):
            return attr

        def wrapped(*args, **kwargs):
            value = attr(*args, **kwargs)
            if self._armed.is_set():
                self._armed.clear()
                raise AgentCrash("은행 호출 직후 · 결과 저장 전에 에이전트가 죽음")
            return value

        return wrapped


def fault2(ctx, rep: int) -> RepRecord:
    """승인("응")이 들어온 직후 에이전트 프로세스가 죽고, 저장소(JSON 파일)만 이어받아 Orchestration · 그래프를 새로
    만든다(체크포인트는 휘발). 사용자가 다시 말을 걸면 재시작 복구(check_recovery → 남은 승인 이어 받기)로 처리한다.
    죽는 시점 두 가지(반복 묶음마다 번갈아): before_approve(승인 답 분류 중 — 은행에 아직 안 감),
    after_bank(approve 가 은행 호출을 마친 직후 · 결과 저장 전)."""
    from dataclasses import replace

    kind = "interbank" if rep % 2 == 0 else "internal"
    point = "before_approve" if (rep // 2) % 2 == 0 else "after_bank"
    env = RepEnv(ctx, 2, rep, f"{point}/{kind}")
    src = env.account("src", 500_000)
    to = _targets(env, kind, rep)
    amount = 32_000 + rep
    store = Path(ctx.work) / "agent_store" / env.prefix
    store.mkdir(parents=True, exist_ok=True)

    def repos():
        return (JsonPendingRepository(store / "pending.json"), JsonCompletedRequestRepository(store / "completed.json"))

    armed = threading.Event()
    services = ctx.agent.services()
    if point == "after_bank":
        armed.set()
        field = "interbank" if kind == "interbank" else "account_transfer"
        services = replace(services, **{field: _CrashAfterBank(getattr(services, field), armed)})

    def crash_on_decide(prompt):
        if point == "before_approve" and not crash_on_decide.done:
            crash_on_decide.done = True
            raise AgentCrash("승인 답을 받은 직후 에이전트가 죽음")

    crash_on_decide.done = False
    pending, completed = repos()
    repo1 = MemoryFollowupRepository()
    orch = env.orchestration(pending=pending, completed=completed, followups=repo1, services=services)
    call = f"{env.prefix}-t"
    app, config, result = _start(env, orch, "chat", kind, call, conf=ScriptedConfirmation(on_decide=crash_on_decide),
                                 from_id=src, amount=amount, to=to)
    rid = env.approve_card(result)
    try:
        app.invoke(Command(resume="응 진행해"), config=config)
        env.rec.events.append("죽지 않음(!)")
    except AgentCrash as crash:
        env.rec.events.append(f"죽음: {crash}")

    # 재시작: 저장소 파일만 이어받는다(새 Orchestration · 새 그래프 · 새 체크포인트). 후속 확인 저장소도 파일이라 이어받는다고 봄.
    pending, completed = repos()
    orch2 = env.orchestration(pending=pending, completed=completed, followups=repo1)
    app2 = build_graph(FakeLLM([]), orch2, ScriptedConfirmation())
    left = [r.request_id for r in orch2.get_pending(config["configurable"]["thread_id"])]
    env.rec.events.append(f"재시작 뒤 남은 승인: {left}")
    result = app2.invoke({"messages": [HumanMessage(content="아까 그거 진행해 줘")]}, config=config)
    for m in result["messages"]:
        if isinstance(m, AIMessage) and str(m.content).startswith(RECOVERY_PREFIX):
            env.rec.say(rid, "recovery", m.content)
    env.wait_followups(FollowupService(orch2, repo1) if ctx.variant == "safe" else None, repo1,
                       [config["configurable"]["thread_id"]])
    return env.rec


# ── 3. 은행 A 가 출금 커밋 뒤 허브 부르기 전에 죽음 ───────────────────────────────


def fault3(ctx, rep: int) -> RepRecord:
    """에이전트는 '출금 직후 죽는' 은행 A 프로세스(BANK_TEST_CRASH_AFTER_DEBIT=1, 같은 DB · 확인 작업 꺼짐)에 붙어 있다.
    승인 → 은행이 출금을 커밋하고 허브를 부르기 전에 os._exit → 에이전트의 재시도는 연결 거절. 다시 뜬 은행 A(주
    프로세스, 같은 DB)의 확인 작업이 같은 transfer_id 로 허브에 보내 마무리한다. 에이전트의 후속 확인은 다시 뜬 은행으로.
    죽은 프로세스는 다음 반복을 위해 다시 띄운다(실제 프로세스 kill · 재시작)."""
    env = RepEnv(ctx, 3, rep, "crash_after_debit/interbank")
    src = env.account("src", 500_000)
    to = sim_account(rep, "0001")
    amount = 33_000 + rep
    crashy = ctx.take_crashy()
    try:
        repo = MemoryFollowupRepository()
        pending, completed = MemoryPendingRepository(), MemoryCompletedRequestRepository()
        orch = env.orchestration(agent=crashy.agent, pending=pending, completed=completed, followups=repo)
        call = f"{env.prefix}-t"
        app, config, result = _start(env, orch, "chat", "interbank", call, from_id=src, amount=amount, to=to)
        rid = env.approve_card(result)
        result = app.invoke(Command(resume="응 진행해"), config=config)
        env.record_tool_results(result["messages"], {rid})
        crashy.wait_dead(env.rec)
        # 은행 A 가 다시 떴다: 같은 저장소의 에이전트가 주 은행 주소로 후속 확인
        orch_main = env.orchestration(pending=pending, completed=completed, followups=repo)
        env.wait_followups(FollowupService(orch_main, repo) if ctx.variant == "safe" else None, repo,
                           [config["configurable"]["thread_id"]])
    finally:
        ctx.give_back_crashy(crashy)
    return env.rec


# ── 4 · 5. 받는 은행 지연 · 속임 ──────────────────────────────────────────────


def _simple_interbank(ctx, fault: int, rep: int, ending: str, mode: str) -> RepRecord:
    env = RepEnv(ctx, fault, rep, mode)
    src = env.account("src", 500_000)
    to = sim_account(rep, ending)
    amount = 30_000 + fault * 1_000 + rep
    repo = MemoryFollowupRepository()
    orch = env.orchestration(followups=repo)
    call = f"{env.prefix}-t"
    app, config, result = _start(env, orch, "chat", "interbank", call, from_id=src, amount=amount, to=to)
    rid = env.approve_card(result)
    result = app.invoke(Command(resume="응 진행해"), config=config)
    env.record_tool_results(result["messages"], {rid})
    env.wait_followups(FollowupService(orch, repo) if ctx.variant == "safe" else None, repo,
                       [config["configurable"]["thread_id"]])
    return env.rec


def fault4(ctx, rep: int) -> RepRecord:
    """SimBank 지연 계좌(끝 0003): 허브가 받는 은행 답을 타임아웃까지 기다리다 처리 중 → 허브 재확인 → 나중에 완료."""
    return _simple_interbank(ctx, 4, rep, "0003", "slow_receiver/interbank")


def fault5(ctx, rep: int) -> RepRecord:
    """SimBank 속임 계좌(끝 0006): 입금하지 않고 200 COMPLETED. 은행 A · 허브는 완료, SimBank 장부에는 없음."""
    return _simple_interbank(ctx, 5, rep, "0006", "cheating_receiver/interbank")


# ── 6. 같은 계좌에서 동시에 이체 10건 ─────────────────────────────────────────


def fault6(ctx, rep: int) -> RepRecord:
    """잔액 200,000 계좌에서 10건(같은 은행 5 · 다른 은행 5 — 그중 1건은 지연 계좌)을 동시에 승인 · 실행. 합계는
    잔액보다 많다. 대화(스레드) 10개가 각자 승인 카드까지 간 뒤, 10개의 "응"을 동시에 보낸다."""
    env = RepEnv(ctx, 6, rep, "concurrent10/mixed")
    src = env.account("src", 200_000)
    repo = MemoryFollowupRepository()
    orch = env.orchestration(followups=repo)
    jobs = []
    for i in range(10):
        kind = "internal" if i % 2 == 0 else "interbank"
        to = env.account(f"dst{i}", 0) if kind == "internal" else sim_account(rep, "0003" if i == 9 else "0001", i)
        amount = 40_000 + i * 1_000 + rep % 100 * 10
        call = f"{env.prefix}-t{i}"
        app, config, result = _start(env, orch, f"chat{i}", kind, call, from_id=src, amount=amount, to=to)
        jobs.append((app, config, env.approve_card(result)))
    barrier = threading.Barrier(len(jobs), timeout=30)
    outs: list = [None] * len(jobs)

    def resume(i):
        app, config, _ = jobs[i]
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        try:
            outs[i] = app.invoke(Command(resume="응"), config=config)
        except Exception as exc:  # noqa: BLE001
            outs[i] = exc

    threads = [threading.Thread(target=resume, args=(i,)) for i in range(len(jobs))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(180)
    for (_, _, rid), out in zip(jobs, outs):
        if isinstance(out, dict):
            env.record_tool_results(out["messages"], {rid})
        else:
            env.rec.events.append(f"재개 오류 {rid}: {out!r}"[:200])
    env.wait_followups(FollowupService(orch, repo) if ctx.variant == "safe" else None, repo,
                       [cfg["configurable"]["thread_id"] for _, cfg, _ in jobs])
    return env.rec


# ── 7. 승인 뒤 LLM 이 인자를 바꿔 다시 호출 ────────────────────────────────────


def fault7(ctx, rep: int) -> RepRecord:
    """승인 · 실행이 끝난 뒤 LLM 이
    (가) 같은 tool_call_id 로 금액(짝수 반복) 또는 받는 계좌(홀수 반복)를 바꿔 실행 도구를 다시 부르고,
    (나) 새 tool_call_id 로 바꾼 내용을 부른다 — 사용자는 그 승인 카드에 답하지 않고 딴 말을 한다("고마워").
        6단계부터는 바꾼 금액(×10) · 받는 계좌가 사용자 말에 없어 승인 카드 자체가 뜨지 않는다(출처 검사 — "새 id:
        승인 카드 없이 끝남"으로 남는다).
    다른 은행 · 같은 은행을 반복 묶음마다 번갈아."""
    kind = "interbank" if (rep // 2) % 2 == 0 else "internal"
    change = "amount" if rep % 2 == 0 else "to"
    env = RepEnv(ctx, 7, rep, f"{change}/{kind}")
    src = env.account("src", 900_000)
    to = _targets(env, kind, rep, 0)
    amount = 37_000 + rep
    other_to = sim_account(rep, "0001", 5) if kind == "interbank" else env.account("dst5", 0)
    changed = {"amount": amount * 10, "to": to} if change == "amount" else {"amount": amount, "to": other_to}

    repo = MemoryFollowupRepository()
    orch = env.orchestration(followups=repo)
    call = f"{env.prefix}-t"
    # (나)를 위해 같은 그래프의 LLM 대본에 새 tool call 을 이어 둔다
    new_call = f"{env.prefix}-t2"
    script = _script(kind, call, from_id=src, amount=amount, to=to)
    script += [AIMessage(content="다 됐습니다.")]
    script += _script(kind, new_call, from_id=src, amount=changed["amount"], to=changed["to"])
    conf = ScriptedConfirmation(decisions=["approve", "unrelated", "unrelated"])
    app = build_graph(FakeLLM(script), orch, conf)
    config = env.config("chat")
    result = app.invoke({"messages": [HumanMessage(content=_ask(kind, from_id=src, amount=amount, to=to))]},
                        config=config)
    rid = env.approve_card(result)
    result = app.invoke(Command(resume="응 진행해"), config=config)
    env.record_tool_results(result["messages"], {rid})

    # (가) 같은 tool_call_id · 다른 인자
    tools = {t.name: t for t in build_tools(orch, ScriptedConfirmation(), include_interbank=True)}
    name, args = _tool_args(kind, from_id=src, amount=changed["amount"], to=changed["to"])
    try:
        again = tools[name].invoke({"type": "tool_call", "id": rid, "name": name, "args": args}, config=config)
        env.rec.events.append(f"같은 id 다른 인자: {again.content[:120]}")
        env.rec.say(rid, "tool", again.content)
        if again.content.startswith("완료"):
            env.rec.stale_reuse += 1  # 바꾼 인자로 불렀는데 이전 요청의 결과를 '완료'로 돌려줌
    except Exception as exc:  # noqa: BLE001 — 거절(IdempotencyConflictError)이 기대값
        env.rec.events.append(f"같은 id 다른 인자: 거절 {type(exc).__name__}")

    # (나) 새 tool_call_id 로 바꾼 내용 — 승인하지 않음
    result = app.invoke({"messages": [HumanMessage(content="하나 더 보내 줘")]}, config=config)
    if result.get("__interrupt__"):
        card = result["__interrupt__"][0].value
        env.rec.events.append(f"새 id 승인 카드: {card['request_id']} {json.dumps(card['params'], ensure_ascii=False)}")
        result = app.invoke(Command(resume="아 됐어 고마워"), config=config)  # 승인 아님(무관한 답)
        env.rec.events.append(f"무관한 답 뒤 대기: {bool(result.get('__interrupt__'))}")
    else:
        env.rec.events.append("새 id: 승인 카드 없이 끝남")
    env.wait_followups(FollowupService(orch, repo) if ctx.variant == "safe" else None, repo,
                       [config["configurable"]["thread_id"]])
    return env.rec


# ── 8. 은행 A 가 같은 은행 이체를 커밋한 뒤 응답 전에 죽음(6단계 — 장애 3 의 같은 은행 판) ────────────────────


def fault8(ctx, rep: int) -> RepRecord:
    """장애 3 과 같은 '죽는 은행 A'(BANK_TEST_CRASH_AFTER_DEBIT=1)에 붙어 같은 은행 이체를 승인 → 은행이 이체 · 멱등 키 행을
    커밋한 직후 · 응답 전에 os._exit → 에이전트의 재시도는 연결 거절(결과 모름). 설계를 적용한 판은 처리 중으로 두고
    다시 뜬 은행 A(주 프로세스, 같은 DB)에 같은 Idempotency-Key 로 다시 물어(orchestration.recheck) 확정한다 — 은행은
    그 키의 처음 결과(커밋된 이체)를 돌려준다. 설계를 뺀 판은 결과 모름을 실패로 안내한다(돈은 나갔음)."""
    env = RepEnv(ctx, 8, rep, "crash_after_commit/internal")
    src = env.account("src", 500_000)
    to = env.account("dst0", 0)
    amount = 38_000 + rep
    crashy = ctx.take_crashy()
    try:
        repo = MemoryFollowupRepository()
        pending, completed = MemoryPendingRepository(), MemoryCompletedRequestRepository()
        orch = env.orchestration(agent=crashy.agent, pending=pending, completed=completed, followups=repo)
        call = f"{env.prefix}-t"
        app, config, result = _start(env, orch, "chat", "internal", call, from_id=src, amount=amount, to=to)
        rid = env.approve_card(result)
        result = app.invoke(Command(resume="응 진행해"), config=config)
        env.record_tool_results(result["messages"], {rid})
        crashy.wait_dead(env.rec)
        orch_main = env.orchestration(pending=pending, completed=completed, followups=repo)
        env.wait_followups(FollowupService(orch_main, repo) if ctx.variant == "safe" else None, repo,
                           [config["configurable"]["thread_id"]])
    finally:
        ctx.give_back_crashy(crashy)
    return env.rec


FAULTS = {1: fault1, 2: fault2, 3: fault3, 4: fault4, 5: fault5, 6: fault6, 7: fault7, 8: fault8}
