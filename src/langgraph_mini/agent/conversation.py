"""대화(그래프 메시지 기록) → 값 출처(Evidence) · 이름표(labels) — 6단계.

Orchestration 은 LangChain 메시지를 모른다. 그래서 여기서 대화를 출처(orchestration/provenance.Evidence)로 바꿔
실행형 제안(propose_and_confirm)에 넘긴다.

- 사용자 말: HumanMessage 전부.
- 도구 결과: ToolMessage 마다 그 도구 호출(AIMessage.tool_calls)의 입력을 찾아 "되돌려 준 입력값"을 뺀다
  (provenance.observe_tool_result). 마지막 사용자 말보다 앞이면 "보인 결과", 뒤면 "이번 차례 결과".

도구는 그래프 상태를 인자로 받지 않으므로, 그래프의 tools 노드가 실행하는 동안 이 모듈의 contextvar 에 대화를
걸어 둔다(agent/graph.py — bind_conversation). 그래프 밖에서 도구를 바로 부르면(시험 · 장애 실험의 재실행) 대화가
없으므로 출처도 비어 있다 — 새 제안은 막히고(안전한 쪽), 이미 있는 요청의 재실행은 Orchestration 이 처음 것을
돌려주므로 검사하지 않는다.
"""

import contextlib
import json
from contextvars import ContextVar

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ..orchestration.provenance import Evidence, observe_tool_result

_current: ContextVar[tuple | None] = ContextVar("_current_conversation", default=None)


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(item if isinstance(item, str) else str(item.get("text") or "") for item in content
                       if isinstance(item, (str, dict)))
    return "" if content is None else str(content)


def evidence_from_messages(messages) -> Evidence:
    messages = list(messages or [])
    last_human = max((i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=-1)
    args_of: dict[str, dict] = {}
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls or []:
                args_of[call.get("id")] = call.get("args") or {}
    users, seen, turn = [], [], []
    for index, message in enumerate(messages):
        if isinstance(message, HumanMessage):
            users.append(_text(message.content))
        elif isinstance(message, ToolMessage):
            observed = observe_tool_result(_text(message.content), args_of.get(message.tool_call_id))
            (seen if index < last_human else turn).append(observed)
    return Evidence(tuple(users), tuple(seen), tuple(turn))


def _labels_in(value, out: dict[str, str]) -> None:
    if isinstance(value, dict):
        if isinstance(value.get("account_id"), str) and isinstance(value.get("nickname"), str):
            out.setdefault(value["account_id"], value["nickname"])
        for item in value.values():
            _labels_in(item, out)
    elif isinstance(value, list):
        for item in value:
            _labels_in(item, out)


def labels_from_messages(messages) -> dict[str, str]:
    """도구 결과(계좌 목록 · 계좌 조회)에 나온 계좌 id → 별명. 승인 카드 · 영수증에 id 대신 보일 이름표."""
    labels: dict[str, str] = {}
    for message in messages or []:
        if isinstance(message, ToolMessage):
            text = _text(message.content)
            start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
            if start < 0:
                continue
            try:
                _labels_in(json.loads(text[start:]), labels)
            except ValueError:
                continue
    return labels


@contextlib.contextmanager
def bind_conversation(messages):
    token = _current.set(tuple(messages or ()))
    try:
        yield
    finally:
        _current.reset(token)


def current_evidence() -> Evidence:
    """지금 tools 노드가 걸어 둔 대화의 출처. 그래프 밖이면 빈 출처."""
    messages = _current.get()
    return evidence_from_messages(messages) if messages is not None else Evidence()


def current_labels() -> dict[str, str]:
    messages = _current.get()
    return labels_from_messages(messages) if messages is not None else {}
