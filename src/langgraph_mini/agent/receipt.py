"""확정 결과 영수증(4단계) — 실행형 도구가 끝나면(완료 · 실패 · 처리 중 · 취소) Orchestration 결과(ActionResult)에서
결정적으로 만든 문장을 사용자에게 보이는 응답에 붙인다.

왜: 2단계 평가에서 본 두 문제 — (1) LLM 이 실제 처리 금액과 다른 금액을 말함(55,000원을 보내 놓고 "5만 원"),
(2) 실행은 끝났는데 최종 답변이 빈 문자열 — 을 사례별로 덧대지 않고 구조 하나로 다룬다. 영수증의 원천은 은행 ·
Orchestration 이 돌려준 결과(끝난 요청 기록)이고 LLM 문장과 따로 만든다. LLM 답변이 비어도 영수증은 나간다.

설정: LANGGRAPH_MINI_RECEIPT=on|off(기본 on — 4단계 golden set 비교 뒤, 평가/metrics.md 2절). CLI(cli.py) · 웹(api/app.py) · 평가 하네스(evals/harness.py)가
모두 TurnReceipts 를 쓴다 — 한 "차례"(사용자 말 하나 → 승인 대기들을 거쳐 최종 답변까지)를 시작할 때 끝난 요청
목록을 기억해 두고, 최종 답변을 낼 때 그 사이 새로 끝난 요청마다 영수증 한 줄을 만든다.

내부 식별자(transfer_id · 요청 id 같은 UUID)는 넣지 않는다(시스템 프롬프트 규칙 5와 같은 이유).
6단계: 문장 함수(build_receipt 등)는 orchestration/sentences.py 로 옮겼다 — 승인 카드 · 복구 안내 · 후속 메시지가 같은 함수를 쓴다.
"""

import os

from ..orchestration.domain import PendingRequest
from ..orchestration.sentences import RECEIPT_PREFIX, STATUS_TEXT, build_receipt, describe, won  # noqa: F401 — 예전 이름

RECEIPT_ENV = "LANGGRAPH_MINI_RECEIPT"
_ON = {"on", "1", "true", "yes"}


def receipt_enabled(environ=None) -> bool:
    return (environ if environ is not None else os.environ).get(RECEIPT_ENV, "on").strip().lower() in _ON


def compose_reply(llm_text: str, receipts: list[str]) -> str:
    """LLM 답변 + 영수증. LLM 답변이 비었으면 영수증만."""
    llm_text = (llm_text or "").strip()
    if not receipts:
        return llm_text
    block = "\n".join(receipts)
    return f"{llm_text}\n\n{block}" if llm_text else block


def _sort_key(request: PendingRequest):
    return (request.resolved_at or request.created_at, request.created_at)


class TurnReceipts:
    """한 차례(사용자 말 → 최종 답변)의 영수증. 시작할 때 만들고, 최종 답변을 낼 때 reply() 로 붙인다.

    enabled 를 생략하면 LANGGRAPH_MINI_RECEIPT 를 따른다. 꺼져 있어도 collect() 는 영수증을 만든다(평가 기록용) —
    사용자에게 보이는 답(reply)에만 붙이지 않는다."""

    def __init__(self, orchestration, thread_id: str, *, enabled: bool | None = None) -> None:
        self._orchestration = orchestration
        self._thread_id = thread_id
        self.enabled = receipt_enabled() if enabled is None else enabled
        self._seen = {r.request_id for r in orchestration.get_history(thread_id)}

    def collect(self) -> list[str]:
        new = [r for r in self._orchestration.get_history(self._thread_id) if r.request_id not in self._seen]
        receipts = [text for r in sorted(new, key=_sort_key) if (text := build_receipt(r))]
        self._seen.update(r.request_id for r in new)
        return receipts

    def reply(self, llm_text: str, receipts: list[str] | None = None) -> str:
        receipts = self.collect() if receipts is None else receipts
        return compose_reply(llm_text, receipts) if self.enabled else (llm_text or "")

