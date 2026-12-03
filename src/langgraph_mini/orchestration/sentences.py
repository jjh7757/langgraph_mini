"""결정적 문장(6단계 라) — 끝난 요청 · 승인 대기 요청을 사람이 읽는 한 줄로. 영수증(agent/receipt.py) · 승인 카드 요약
(agent/confirmation.py) · 재시작 복구 안내(agent/graph.py) · 후속 메시지(followups.py — 같은 은행 이체 등의 "결과 모름 →
확정") · 틀린 안내 채점(evals/evaluators.py 의 시험)이 모두 이 함수들을 쓴다 — 따로따로 문장을 만들지 않는다.

원천은 Orchestration 이 가진 값(params · 결과 값 · 상태)이고 LLM 문장과 따로 만든다. 내부 식별자(transfer_id · 요청 id 같은
UUID)는 넣지 않는다(시스템 프롬프트 규칙 5와 같은 이유). 4단계 agent/receipt.py 에서 옮겨 왔다(영수증 꼴은 그대로).
"""

from enum import Enum

from .domain import ActionResult, PendingRequest, PendingStatus

RECEIPT_PREFIX = "[처리 결과]"

STATUS_TEXT = {
    PendingStatus.EXECUTED: "완료",
    PendingStatus.FAILED: "실패",
    PendingStatus.PROCESSING: "처리 중(완료 아님 — 결과가 확정되면 알려 드립니다)",
    PendingStatus.REJECTED: "취소(실행하지 않음)",
}

ACTION_NAMES = {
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


def action_name(action: str) -> str:
    return ACTION_NAMES.get(action, action)


def describe(request: PendingRequest) -> str:
    """무엇을 · 어디서 → 어디로 · 얼마 — "계좌 이체 · demo-acc-1 → demo-acc-2 · 100,000원"(상태 없음).
    결과 값이 있으면(끝난 요청) 실제 처리 값(은행 · 도메인 결과), 없으면 params."""
    try:
        parts = _PARTS[request.action](request) if request.action in _PARTS else []
    except Exception:  # noqa: BLE001 — 보조 정보: 모양이 낯선 값이면 이름만이라도
        parts = []
    return " · ".join([action_name(request.action), *parts])


def build_receipt(request: PendingRequest) -> str | None:
    """끝난 요청 한 건 → 영수증 한 줄(무엇을 · 어디서 → 어디로 · 얼마 · 상태). 아직 대기(PENDING)면 None."""
    status = STATUS_TEXT.get(request.status)
    if status is None:
        return None
    text = f"{RECEIPT_PREFIX} {describe(request)} · {status}"
    result = request.result
    if request.status is PendingStatus.FAILED and result is not None and result.error_message:
        text += f" — 사유: {result.error_message[:200]}"
    return text


def followup_line(request: PendingRequest, result: ActionResult) -> str:
    """처리 중이던 요청이 확정됐을 때의 후속 메시지 본문(FOLLOWUP_PREFIX 는 followups 가 붙임)."""
    what = describe(request)
    if result.success:
        return f"앞서 처리 중이던 요청({what})이 완료되었습니다."
    reason = (result.error_message or result.error_type or "은행 거절")[:200]
    return f"앞서 처리 중이던 요청({what})이 실패했습니다({reason}). 실행되지 않았습니다."
