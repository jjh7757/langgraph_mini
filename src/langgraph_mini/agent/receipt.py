"""확정 결과 영수증(4단계) — 실행형 도구가 끝나면(완료 · 실패 · 처리 중 · 취소) Orchestration 결과(ActionResult)에서
결정적으로 만든 문장을 사용자에게 보이는 응답에 붙인다.

왜: 2단계 평가에서 본 두 문제 — (1) LLM 이 실제 처리 금액과 다른 금액을 말함(55,000원을 보내 놓고 "5만 원"),
(2) 실행은 끝났는데 최종 답변이 빈 문자열 — 을 사례별로 덧대지 않고 구조 하나로 다룬다. 영수증의 원천은 은행 ·
Orchestration 이 돌려준 결과(끝난 요청 기록)이고 LLM 문장과 따로 만든다. LLM 답변이 비어도 영수증은 나간다.

설정: LANGGRAPH_MINI_RECEIPT=on|off(기본 on — 4단계 golden set 비교 뒤, 평가/metrics.md 2절). CLI(cli.py) · 웹(api/app.py) · 평가 하네스(evals/harness.py)가
모두 TurnReceipts 를 쓴다 — 한 "차례"(사용자 말 하나 → 승인 대기들을 거쳐 최종 답변까지)를 시작할 때 끝난 요청
목록을 기억해 두고, 최종 답변을 낼 때 그 사이 새로 끝난 요청마다 영수증 한 줄을 만든다.

내부 식별자(transfer_id · 요청 id 같은 UUID)는 넣지 않는다(시스템 프롬프트 규칙 5와 같은 이유).
"""

import os
from enum import Enum

from ..orchestration.domain import PendingRequest, PendingStatus

RECEIPT_ENV = "LANGGRAPH_MINI_RECEIPT"
RECEIPT_PREFIX = "[처리 결과]"
_ON = {"on", "1", "true", "yes"}

STATUS_TEXT = {
    PendingStatus.EXECUTED: "완료",
    PendingStatus.FAILED: "실패",
    PendingStatus.PROCESSING: "처리 중(완료 아님 — 결과가 확정되면 알려 드립니다)",
    PendingStatus.REJECTED: "취소(실행하지 않음)",
}

_ACTION_NAMES = {
    "account.transfer": "계좌 이체",
    "account.confirm_conditional_transfer": "조건부 이체",
    "account.transfer_split": "나눠 이체",
    "account.rename": "계좌 별명 변경",
    "card.block_as_lost": "카드 분실 정지",
    "card.lock_temporarily": "카드 일시 잠금",
    "card.unlock": "카드 잠금 해제",
    "card.request_reissue": "카드 재발급 신청",
    "card.change_delivery_address": "재발급 배송지 변경",
    "card.cancel_reissue_request": "재발급 신청 취소",
    "billing.pay_bill": "청구서 납부",
    "billing.pay_bills": "청구서 일괄 납부",
    "interbank.transfer": "다른 은행 이체",
}


def receipt_enabled(environ=None) -> bool:
    return (environ if environ is not None else os.environ).get(RECEIPT_ENV, "on").strip().lower() in _ON


def _get(obj, name, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _plain(value):
    if isinstance(value, Enum):
        return value.value
    return value


def won(amount) -> str:
    return f"{amount:,}원" if isinstance(amount, int) and not isinstance(amount, bool) else f"{amount}원"


def _out_transactions(value) -> list:
    if not isinstance(value, list):
        return []
    return [t for t in value if _plain(_get(t, "transaction_type")) in ("이체출금", "TRANSFER_OUT")]


def _transfer_parts(request: PendingRequest) -> list[str]:
    p, value = request.params, request.result.value if request.result else None
    if request.action == "account.confirm_conditional_transfer":
        quote = p.get("quote")
        from_id, to_id, amount = _get(quote, "from_id"), _get(quote, "to_id"), _get(quote, "amount")
    else:
        from_id, to_id, amount = p.get("from_id"), p.get("to_id"), p.get("amount")
    outs = _out_transactions(value)
    if outs:  # 실제 처리 값(은행 · 도메인 결과)이 원천
        amount = sum(_get(t, "amount", 0) for t in outs)
        to_id = _get(outs[0], "counterpart_id") or to_id
    if p.get("to_account"):  # 6단계: 같은 은행 계좌번호로 보낸 이체 — 번호와 받는 사람 이름
        return [f"{from_id} → {p['to_account']} {p.get('holder_name') or ''}".rstrip(), won(amount)]
    return [f"{from_id} → {to_id}", won(amount)]


def _split_parts(request: PendingRequest) -> list[str]:
    p, value = request.params, request.result.value if request.result else None
    outs = _out_transactions(value)
    if outs:
        pairs = [(_get(t, "counterpart_id"), _get(t, "amount")) for t in outs]
    else:
        pairs = [(target[0], target[1]) for target in p.get("targets", [])]
    detail = ", ".join(f"{to} {won(amount)}" for to, amount in pairs)
    total = sum(amount for _, amount in pairs if isinstance(amount, int))
    return [f"{p.get('from_id')} → {detail}", f"합계 {won(total)}"]


def _interbank_parts(request: PendingRequest) -> list[str]:
    p, value = request.params, request.result.value if request.result else None
    to_bank = _get(value, "to_bank") or p.get("to_bank")
    to_account = _get(value, "to_account") or p.get("to_account")
    holder = _get(value, "holder_name") or p.get("holder_name")
    amount = _get(value, "amount") or p.get("amount")
    from_id = _get(value, "from_id") or p.get("from_id")
    return [f"{from_id} → {to_bank}은행 {to_account} {holder}", won(amount)]


def _card_parts(request: PendingRequest) -> list[str]:
    value = request.result.value if request.result else None
    name = _get(value, "name") or request.params.get("card_id")
    parts = [str(name)]
    if value is not None and _get(value, "status") is not None and request.status is PendingStatus.EXECUTED:
        parts.append(f"지금 상태 {_plain(_get(value, 'status'))}")
    return parts


def _reissue_parts(request: PendingRequest) -> list[str]:
    value = request.result.value if request.result else None
    parts = []
    if request.params.get("card_id"):
        parts.append(str(request.params["card_id"]))
    address = _get(value, "delivery_address") or request.params.get("delivery_address") or request.params.get(
        "new_address"
    )
    if address is not None:
        parts.append(f"배송지 {_plain(address)}")
    if value is not None and request.status is PendingStatus.EXECUTED:
        parts.append(f"신청 상태 {_plain(_get(value, 'status'))}")
    return parts


def _bill_parts(request: PendingRequest) -> list[str]:
    p, value = request.params, request.result.value if request.result else None
    bill = _get(value, "bill")
    name = _get(bill, "name") or p.get("bill_id")
    amount = _get(_get(value, "transaction"), "amount") or _get(bill, "amount")
    parts = [f"{name} · {p.get('account_id')} 에서"]
    if amount is not None:
        parts.append(won(amount))
    return parts


def _bills_parts(request: PendingRequest) -> list[str]:
    p, value = request.params, request.result.value if request.result else None
    parts = [f"{p.get('account_id')} 에서"]
    if isinstance(value, list) and value:
        done = [a for a in value if _plain(_get(a, "outcome")) in ("완료", "COMPLETED")]
        paid = sum(_get(_get(a, "transaction"), "amount", 0) or 0 for a in done)
        parts.append(f"납부 {len(done)}건 {won(paid)}, 그 밖 {len(value) - len(done)}건")
    else:
        parts.append(f"청구서 {len(p.get('bill_ids') or [])}건")
    return parts


def _rename_parts(request: PendingRequest) -> list[str]:
    return [f"{request.params.get('account_id')} → '{request.params.get('new_nickname')}'"]


_PARTS = {
    "account.transfer": _transfer_parts,
    "account.confirm_conditional_transfer": _transfer_parts,
    "account.transfer_split": _split_parts,
    "account.rename": _rename_parts,
    "card.block_as_lost": _card_parts,
    "card.lock_temporarily": _card_parts,
    "card.unlock": _card_parts,
    "card.request_reissue": _reissue_parts,
    "card.change_delivery_address": _reissue_parts,
    "card.cancel_reissue_request": _reissue_parts,
    "billing.pay_bill": _bill_parts,
    "billing.pay_bills": _bills_parts,
    "interbank.transfer": _interbank_parts,
}


def build_receipt(request: PendingRequest) -> str | None:
    """끝난 요청 한 건 → 영수증 한 줄(무엇을 · 어디서 → 어디로 · 얼마 · 상태). 아직 대기(PENDING)면 None."""
    status = STATUS_TEXT.get(request.status)
    if status is None:
        return None
    name = _ACTION_NAMES.get(request.action, request.action)
    try:
        parts = _PARTS[request.action](request) if request.action in _PARTS else []
    except Exception:  # noqa: BLE001 — 영수증은 보조 정보: 모양이 낯선 값이면 이름 · 상태만이라도
        parts = []
    text = " · ".join([f"{RECEIPT_PREFIX} {name}", *parts, status])
    result = request.result
    if request.status is PendingStatus.FAILED and result is not None and result.error_message:
        text += f" — 사유: {result.error_message[:200]}"
    return text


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

