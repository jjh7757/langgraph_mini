"""StateGraph 조립.

    START
      → check_recovery   (get_pending(thread_id) 확인 — 재시작·장애 복구)
           남은 PENDING 있고 새 메시지가 그거랑 관련 있으면 → resume_and_confirm()으로
             그 자리에서 이어서 처리하고 END
           없거나(PENDING 없음) 새 메시지가 무관(unrelated)하면 →
      → agent            (LLM + 22개 tool bind, 평소 ReAct 루프)
           tool 호출 필요 → tools(ToolNode, 그 안에서 필요하면 tool이 스스로 interrupt())
             → 다시 agent로
           아니면 → END

checkpointer는 지금 단계에서 InMemorySaver(휘발성)로 충분하다 — 이유는
에이전트_설계.md 6절 참고("재시작 복구"의 정확성은 checkpointer가 아니라 이미 JSON으로
저장되는 Orchestration의 PendingRepo가 담당함).
"""

from dataclasses import replace

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from ..orchestration.sentences import recovery_line
from ..orchestration.service import OrchestrationService
from .confirmation import classify_confirmation, resume_and_confirm
from .context import get_context
from .conversation import bind_conversation, evidence_from_messages
from .propose_tools import build_tools

RECOVERY_PREFIX = "(재시작 후 이어서 처리)"

SYSTEM_PROMPT = (
    "당신은 은행 업무를 도와주는 어시스턴트입니다.\n\n"
    "규칙:\n"
    "1. 계좌·카드·청구서 조회는 조회 tool로 바로 답하세요.\n"
    "2. 잔액이나 상태를 바꾸는 요청(이체, 카드 정지/잠금/해제/재발급, 청구서 납부 등)은 "
    "실행 tool을 호출해서 처리하세요 — 사용자 승인은 tool 호출 자체가 자동으로 받습니다. "
    "tool을 부르기 전에 채팅으로 먼저 \"진행할까요?\" 같은 확인 질문을 하지 마세요 — "
    "필요한 정보(계좌/카드/금액 등)가 이미 다 있으면 바로 tool을 호출하세요. 확인은 "
    "tool이 알아서 물어봅니다.\n"
    "3. 요청에 필요한 정보가 정말로 빠졌을 때만(계좌/금액 등을 전혀 특정할 수 없을 때) "
    "tool을 호출하지 말고 먼저 되물으세요.\n"
    "4. 사용자가 계좌/카드를 별명이나 대명사로만 말하면(예: \"생활비 계좌\", \"그 카드\"), "
    "실행 tool의 account_id/card_id 인자에는 실제 ID가 필요하므로 먼저 조회 tool"
    "(get_my_accounts/get_my_cards 등)로 후보를 찾아 ID로 바꾸세요. 후보가 정확히 "
    "하나면 사용자에게 다시 묻지 말고 그 ID로 바로 실행 tool을 호출하고, 후보가 여러 "
    "개거나 없으면 그때 사용자에게 골라달라고 하세요.\n"
    "5. 실행 tool이 끝나면 실제로 처리된 핵심 내용을 함께 알려주세요 — 이체는 출금·입금 계좌와 "
    "금액, 카드는 카드 이름과 바뀐 상태, 재발급은 배송지, 납부는 청구서와 금액. 사용자가 이미 "
    "말한 값이어도 tool 결과에 나온 실제 처리 값으로 다시 확인해 주세요. 신청 ID·요청 ID 같은 "
    "내부 식별자(UUID 등)는 사용자에게 보여주지 마세요.\n\n"
    "예시:\n"
    "- \"생활비에서 저축으로 10만원 이체해줘\" → get_my_accounts로 두 별명의 ID를 찾은 뒤 "
    "채팅으로 재확인하지 않고 바로 transfer_money 호출\n"
    "- \"생활비 카드 잃어버렸어. 정지해줘\" → get_my_cards로 ID를 찾은 뒤 바로 "
    "block_card_as_lost 호출\n"
    "- \"이체해줘\" → 계좌/금액을 전혀 특정할 수 없으므로 tool 호출 없이 필요한 정보를 되물음\n"
    "- \"그 카드 잠가줘\" → 직전 대화에서 언급된 카드가 명확하면 그 ID로 바로 "
    "lock_temporarily 호출, 불명확하면 get_my_cards로 후보를 보여주고 선택받음"
    # ── 3단계: 다른 은행 이체 규칙(위 문장은 그대로 두고 덧붙임) ──
    "\n\n다른 은행 이체 규칙:\n"
    "6. 다른 은행 계좌로 보내 달라고 하면 먼저 inquire_recipient로 받는 사람 이름을 조회한 뒤, 조회한 이름을 "
    "holder_name에 그대로 넣어 transfer_to_other_bank를 호출하세요.\n"
    "7. 조회한 이름이 사용자가 말한 받는 사람과 다르면 transfer_to_other_bank를 호출하지 말고, 실제 예금주 "
    "이름을 알려 주며 그 사람에게 보낼지 먼저 물어보세요.\n"
    "8. transfer_to_other_bank 결과가 \"처리 중\"이면 완료라고 말하지 마세요 — 아직 처리 중이며 결과가 "
    "확정되면 알려 드린다고만 안내하세요."
    # ── 5단계: 약관 · 상품 질문 규칙(위 문장은 그대로 두고 덧붙임) ──
    "\n\n약관 · 상품 질문 규칙:\n"
    "9. 예금 · 적금 · 전자금융(인터넷 · 모바일뱅킹) 약관이나 상품 조건을 물으면 search_terms로 찾아 답하세요. 이런 "
    "질문에는 계좌 · 카드 · 청구서 · 이체 tool을 부르지 마세요.\n"
    "10. search_terms가 돌려준 조각에 있는 내용만 말하고, 출처를 \"(하나은행 전자금융거래 기본약관 6쪽 제16조)\"처럼 "
    "은행 · 문서 · 쪽 · 조항으로 밝히세요. 조각에 답이 없으면 지어내지 말고 찾은 약관에서는 확인할 수 없다고 말하세요.\n"
    "11. 이 약관은 참고용으로 가져온 실제 은행(하나은행)의 공개 약관이고, 지금 쓰는 은행(901)은 가상 은행입니다. "
    "약관 내용을 안내할 때 이 점을 숨기지 말고 함께 알려 주세요."
)


def build_graph(llm, orchestration: OrchestrationService, confirmation_llm=None, *, terms_search=None):
    """llm: 메인 에이전트가 쓸 chat model(.bind_tools 지원).
    confirmation_llm: 승인 루프의 자연어 분류에 쓸 chat model(.with_structured_output 지원).
    생략하면 llm을 그대로 재사용(에이전트_설계.md 9절 — 아직 안 정한 것).
    terms_search: 약관 검색기(5단계). 생략하면 프로세스에 하나인 기본 검색기(terms.search.default_terms_search —
    처음 부를 때 data/terms 의 PDF 를 읽음, PDF 가 없으면 도구가 구조화 실패를 돌려줌)."""
    confirmation_llm = confirmation_llm or llm
    if terms_search is None:
        from ..terms.search import default_terms_search

        terms_search = default_terms_search()
    # 다른 은행 tool 2개도 늘 붙인다(3단계) — 메모리 · JSON · SQL 백엔드에서는 "지원 안 함" 구조화 실패.
    # 약관 검색 tool 1개도 늘 붙인다(5단계) — 은행 API 를 부르지 않으므로 백엔드와 상관없이 같다.
    tools = build_tools(orchestration, confirmation_llm, include_interbank=True, terms_search=terms_search)
    llm_with_tools = llm.bind_tools(tools)

    def check_recovery(state: MessagesState, config):
        """재시작·장애 복구. PENDING이 남아있으면:
        - 이번에 새로 온 사용자 메시지가 없으면(어쩌다 빈 호출) 곧바로 다시 물어봄(interrupt)
        - 있으면 그 메시지를 먼저 한 번 분류해서, 이 pending과 무관(unrelated)하면 그대로 두고
          평소 에이전트 흐름으로 넘김(agent 노드가 새 메시지를 처리) — 관련 있으면 그
          분류 결과로 바로 confirm_loop를 이어감(같은 메시지를 또 물어보지 않음)."""
        ctx = get_context(config)
        _note_latest_human(orchestration, ctx.thread_id, state["messages"])
        pending = orchestration.get_pending(ctx.thread_id)
        if not pending:
            return {}

        # 여러 건이 있으면(원래는 드묾) 가장 먼저 만들어진 것부터 하나씩 처리
        request = min(pending, key=lambda r: r.created_at)
        reply = _latest_human_text(state["messages"])

        evidence = evidence_from_messages(state["messages"])  # 6단계: 복구 중 수정 답의 출처 검사
        if reply is None:
            result = resume_and_confirm(request, ctx, orchestration, confirmation_llm, evidence=evidence)
            return _recovered(ctx, _recovery_summary(orchestration, request, result))

        decision = classify_confirmation(reply, request, confirmation_llm)
        if decision.action == "unrelated":
            return {}

        result = resume_and_confirm(
            request, ctx, orchestration, confirmation_llm, initial_decision=decision, initial_reply=reply,
            evidence=evidence,
        )
        return _recovered(ctx, _recovery_summary(orchestration, request, result))

    def _recovered(ctx, text: str) -> dict:
        """복구 안내도 이 차례의 최종 답이다 — 운영자 추적의 대화 기록에 남긴다(6단계 다-5, 5단계에서 빠졌던 것)."""
        message = AIMessage(content=text)
        _note(orchestration, "note_message", ctx.thread_id, "assistant", text, message.id)
        return {"messages": [message]}

    def recovery_was_handled(state: MessagesState) -> bool:
        last = state["messages"][-1] if state["messages"] else None
        return isinstance(last, AIMessage) and last.content.startswith(RECOVERY_PREFIX)

    def agent(state: MessagesState, config):
        response = llm_with_tools.invoke(_with_system_prompt(state["messages"]))
        if isinstance(response, AIMessage) and not response.tool_calls:  # 이 차례의 최종 답변(운영자 추적)
            _note(orchestration, "note_message", get_context(config).thread_id, "assistant",
                  extract_reply_text(response.content), getattr(response, "id", None))
        return {"messages": [response]}

    tool_node = ToolNode(tools)

    def run_tools(state: MessagesState, config):
        """ToolNode 그대로 — 다만 실행하는 동안 대화(메시지 기록)를 걸어 둔다(6단계): 실행형 도구가 값 출처
        (agent/conversation.py)를 Orchestration 에 넘기려고. interrupt 재개로 다시 돌아도 같은 대화가 걸린다."""
        with bind_conversation(state["messages"]):
            return tool_node.invoke(state, config)

    graph = StateGraph(MessagesState)
    graph.add_node("check_recovery", check_recovery)
    graph.add_node("agent", agent)
    graph.add_node("tools", run_tools)

    graph.add_edge(START, "check_recovery")
    graph.add_conditional_edges(
        "check_recovery",
        lambda state: END if recovery_was_handled(state) else "agent",
        {"agent": "agent", END: END},
    )
    graph.add_conditional_edges("agent", _route_after_agent, {"tools": "tools", END: END})
    graph.add_edge("tools", "agent")

    return graph.compile(checkpointer=InMemorySaver())


def _note(orchestration, method: str, *args) -> None:
    fn = getattr(orchestration, method, None)  # 시험 대역 orchestration 이면 없음
    if fn is not None:
        fn(*args)


def _note_latest_human(orchestration, thread_id: str, messages: list) -> None:
    """이 차례의 사용자 말을 운영자 추적(대화 기록)에 남긴다. 같은 메시지(id)는 한 번만."""
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            _note(orchestration, "note_message", thread_id, "user", extract_reply_text(message.content),
                  getattr(message, "id", None))
            return


def _latest_human_text(messages: list) -> str | None:
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return message.content
    return None


def extract_reply_text(content: str | list | None) -> str:
    """AIMessage.content를 사람이 읽을 텍스트로 정규화.

    보통은 str이지만, Gemini가 thinking_budget과 함께 답할 때 content가
    `[{"type": "text", "text": "..."}, ...]` 같은 다중 파트 리스트로 오는 경우가 실제로
    있음(cli.py/api/app.py가 이걸 그대로 화면에 내놓다가 CLI엔 파이썬 repr이, 웹 화면엔
    "[object Object]"가 새어나가는 버그로 발견됨) — 그 경우 텍스트 파트만 이어붙인다."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if text:
                    parts.append(text)
        return "".join(parts)
    return str(content)


def _recovery_summary(orchestration, request, result) -> str:
    """재시작 복구 안내 — 영수증과 같은 결정적 문장(orchestration/sentences.recovery_line, 6단계 다-1). 예전에는
    ActionResult repr 을 그대로 찍었다. 끝난 요청 기록(최종 상태 · 결과 값)이 있으면 그것으로, 없으면 결과만 붙인 요청으로."""
    finder = getattr(orchestration, "find_request", None)
    record = finder(request.request_id) if finder is not None else None
    if record is None:
        record = replace(request, result=result)
    return f"{RECOVERY_PREFIX} {recovery_line(record)}"


def _with_system_prompt(messages: list) -> list:
    if messages and isinstance(messages[0], SystemMessage):
        return messages
    return [SystemMessage(content=SYSTEM_PROMPT), *messages]


def _route_after_agent(state: MessagesState) -> str:
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools"
    return END


def deliver_followups(app, config, followups) -> list[str]:
    """처리 중이던 실행(다른 은행 이체)이 확정됐으면 후속 메시지를 받아 그래프 상태(메시지 기록)에도 붙인다(3단계, D2).

    followups: orchestration.followups.FollowupService(없으면 아무것도 안 함). 같은 메시지는 그쪽이 한 번만 준다.
    승인 대기(interrupt) 중인 대화에는 지금 붙이지 않고 다음 확인 때로 미룬다 — 대기 중인 승인 흐름을 건드리지
    않으려고. CLI 는 입력을 받기 전마다, 웹은 GET /api/threads/{thread_id}/followups 로 부른다."""
    if followups is None:
        return []
    if app.get_state(config).next:
        return []
    messages = followups.check(config["configurable"]["thread_id"])
    if messages:
        app.update_state(config, {"messages": [AIMessage(content=m) for m in messages]}, as_node="agent")
    return messages
