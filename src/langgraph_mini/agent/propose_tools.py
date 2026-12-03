"""LLM에게 노출하는 Tool 22개 (실행형 12 + 조회형 10) — orchestration/actions.py의
ACTIONS(23개) 중 챗봇에 노출할 22개와 대응한다(`account.list_recipients`는 REST API
전용 조회라 tool로는 안 둠 — 웹 UI의 "받는사람 목록"에서만 씀). 실행형은
propose_and_confirm(승인 루프)을 거치고, 조회형은 orchestration.query()로 바로 실행한다.

`build_tools(orchestration, confirmation_llm)`이 팩토리 — 모듈 임포트 시점에 실제
OrchestrationService를 만들지 않고, 호출하는 쪽(graph.py 또는 테스트)이 원하는
orchestration/llm으로 tool들을 조립한다(account/card/billing의 Default*Service가
생성자로 repo를 주입받는 것과 같은 이유 — 테스트에서 Memory 구현체를 넣을 수 있게).
"""

import json
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from enum import Enum
from typing import Annotated, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolCallId, tool
from pydantic import BaseModel

from ..account.domain import (
    AccountNotFoundError,
    TransactionFilter,
    TransactionType,
    TransferCondition,
)
from ..account.services.transfer import ConditionalTransferNotNeededError
from ..billing.domain import BillNotFoundError
from ..bankapi.errors import BankApiError
from ..card.domain import CardNotFoundError, DeliveryAddress, ReissueRequestNotFoundError
from ..interbank.domain import (
    InterbankNotSupportedError,
    InterbankSameBankError,
    InvalidAccountNumberError,
    RecipientNameMismatchError,
    RecipientNotFoundError,
)
from ..orchestration.domain import ActionResult, NotOwnerError
from ..orchestration.provenance import UnsourcedValueError, is_account_number
from ..orchestration.service import OrchestrationService
from .confirmation import propose_and_confirm
from .context import get_context
from .conversation import current_evidence, current_labels


class TransferTarget(BaseModel):
    account_id: str
    amount: int


def _to_plain(value):
    """dataclass/Enum/date/datetime을 LLM이 읽기 좋은 순수 dict/list/primitive로 변환.

    json_codec.encode()와 달리 타입 태그(__dataclass__ 등)를 안 남김 — 이건 되돌릴
    필요 없는 "보여주기 전용" 변환이라 최대한 깔끔한 형태가 우선.
    """
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, list):
        return [_to_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _to_plain(item) for key, item in value.items()}
    return value


def _format_value(value) -> str:
    return json.dumps(_to_plain(value), ensure_ascii=False)


# 조회 tool이 사용자 입력(남의 id, 없는 id 등)만으로 낼 수 있는 "예상된" 실패 — 예외를 그대로 올리면
# 그래프 실행이 중단돼서(웹은 403/404 JSON, CLI는 대화 루프 종료) 에이전트가 사용자에게 이유를 설명할 수
# 없다. 그래서 실행형 tool(_format_result)처럼 "실패(...)" 문구로 돌려줘 LLM이 안내하게 한다.
# MissingParamsError/ActionNotRegisteredError 같은 프로그래밍 오류는 일부러 여기 넣지 않는다 —
# 숨기면 버그가 가려지므로 그대로 터뜨린다.
_QUERY_ERROR_MESSAGES: dict[type[Exception], str] = {
    NotOwnerError: "본인 소유가 아니어서 조회할 수 없습니다.",
    AccountNotFoundError: "계좌를 찾을 수 없습니다.",
    CardNotFoundError: "카드를 찾을 수 없습니다.",
    BillNotFoundError: "청구서를 찾을 수 없습니다.",
    ReissueRequestNotFoundError: "재발급 신청 내역을 찾을 수 없습니다.",
    ConditionalTransferNotNeededError: "조건에 맞는 이체 금액이 없습니다(남길 금액이 현재 잔액 이상).",
}
_QUERY_ERRORS = tuple(_QUERY_ERROR_MESSAGES)


def _format_query_error(exc: Exception) -> str:
    return f"실패({type(exc).__name__}): {_QUERY_ERROR_MESSAGES[type(exc)]}"


# 승인 루프가 실행 없이 끝난 경우 — 실행된 params가 없으므로 수정 안내를 붙이지 않는다.
_NOT_EXECUTED_ERRORS = ("Rejected", "TooManyRevisions")


def _revision_note(requested: dict, executed: dict) -> str | None:
    """사용자가 승인 전에 내용을 수정했으면(예: "아니 5만 원으로") 처음 요청 값과 실제 실행 값을 알려주는 문구.

    LLM이 보는 tool 호출 인자(amount=100000)는 수정 전 값 그대로라, 결과에 실제 실행 값이 있어도
    최종 답변에서 처음 요청 값을 말하는 경우가 실제로 있었다(평가 transfer_revise에서 재현). 그래서
    바뀐 항목만 골라 명시적으로 알려준다. 수정이 없으면 None."""
    requested, executed = _to_plain(requested), _to_plain(executed)
    changed = [key for key, value in executed.items() if requested.get(key) != value]
    if not changed:
        return None
    before = ", ".join(f"{key}={_format_value(requested.get(key))}" for key in changed)
    after = ", ".join(f"{key}={_format_value(executed[key])}" for key in changed)
    return (
        f"사용자가 승인 전에 내용을 수정함 — 처음 요청 {before}, 실제 실행 {after}. "
        "사용자에게 안내할 때는 실제 실행된 값을 쓸 것"
    )


# 다른 은행 tool(3단계)이 조회 단계에서 낼 수 있는 "예상된" 실패. 은행 연결 · 허브 장애(BankApiError)는
# 은행 문구를 그대로 보여 준다(잠시 뒤 다시 시도 등).
_INTERBANK_QUERY_ERRORS = (
    InterbankNotSupportedError,
    InterbankSameBankError,
    InvalidAccountNumberError,
    RecipientNotFoundError,
    NotOwnerError,
    AccountNotFoundError,
    BankApiError,
)
_INTERBANK_ERROR_MESSAGES: dict[type[Exception], str] = {
    # 6단계: 같은 은행 길로 안내 — transfer_money 가 계좌번호를 받아 같은 은행 수취 조회 → 승인 카드(이름)까지 간다.
    InterbankSameBankError: "받는 은행이 내 은행(같은 은행)입니다 — 다른 은행 이체가 아니라 같은 은행 이체입니다. "
    "transfer_money 의 to_id 에 사용자가 말한 계좌번호를 그대로 넣으면 받는 사람 이름을 확인해 승인 카드를 띄웁니다.",
    InvalidAccountNumberError: "계좌번호 형식이 아닙니다(숫자와 하이픈). 사용자에게 받는 계좌번호를 물어보세요.",
    RecipientNotFoundError: "받는 은행에 그 계좌가 없습니다. 은행 코드와 계좌번호를 확인하세요.",
    NotOwnerError: "본인 소유가 아니어서 처리할 수 없습니다.",
    AccountNotFoundError: "계좌를 찾을 수 없습니다.",
}

# 출처 없는 값으로 실행형 도구를 불렀을 때(6단계) — 승인 카드 없음. 실패와 구별해 "확인 필요"로 시작한다.
NEEDS_CONFIRMATION = "확인 필요"

# "처리 중"(D2) 결과를 LLM 에게 줄 때의 문구 — 완료가 아니라는 것을 분명히.
PENDING_NOTICE = (
    "처리 중 — 완료 아님. 은행(다른 은행 이체면 받는 은행)의 최종 결과를 아직 모릅니다. 확정되면 이 대화에 알림이 붙습니다. "
    "사용자에게 '완료'라고 말하지 말고 '처리 중이며 확정되면 알려 드린다'고만 안내할 것"
)


def _format_interbank_error(exc: Exception) -> str:
    message = _INTERBANK_ERROR_MESSAGES.get(type(exc)) or str(exc) or type(exc).__name__
    if isinstance(exc, BankApiError):
        message = exc.message
    return f"실패({type(exc).__name__}): {message}"


def _format_result(result: ActionResult, revision_note: str | None = None) -> str:
    note = f"({revision_note})" if revision_note else ""
    if result.pending:
        return f"{PENDING_NOTICE}{note}: {_format_value(result.value)}"
    if result.success:
        return f"완료{note}: {_format_value(result.value)}"
    return f"실패({result.error_type}){note}: {result.error_message}"


TERMS_NOTICE = (
    "참고: 아래는 실제 은행(하나은행)의 공개 약관 · 상품설명서에서 찾은 조각입니다. 지금 쓰는 은행(901)은 가상 "
    "은행이며 이 문서는 참고용입니다 — 사용자에게 그 점을 함께 밝힐 것. 조각에 있는 내용만 말하고 출처(은행 · 문서 · "
    "쪽 · 조항)를 밝힐 것. 조각에 답이 없으면 모른다고 할 것"
)


def format_terms_hits(hits) -> str:
    """search_terms 결과 문구 — 안내 한 줄 + 조각 목록(JSON). bm25 점수 0(겹치는 낱말 없음) 조각은 뺀다."""
    shown = [hit.as_dict() for hit in hits if hit.score > 0]
    if not shown:
        return "찾은 조각 없음 — 약관 · 상품설명서에서 이 질문과 관련된 내용을 찾지 못했습니다. 모른다고 안내할 것"
    return f"{TERMS_NOTICE}\n{json.dumps(shown, ensure_ascii=False)}"


def build_tools(
    orchestration: OrchestrationService,
    confirmation_llm,
    *,
    include_interbank: bool = False,
    terms_search=None,
) -> list:
    """include_interbank: 다른 은행 tool 2개(inquire_recipient · transfer_to_other_bank, 3단계)를 더한다.
    그래프(build_graph)는 모든 백엔드에서 켠다 — 메모리 · JSON · SQL 백엔드에서는 "지원 안 함" 구조화 실패를
    돌려준다. 생략하면 예전 22개 그대로.
    terms_search: 약관 검색기(terms.search.TermsSearch, 5단계). 주면 search_terms 도구를 더한다(조회형 — 승인 없음,
    은행 API 안 부름). 그래프는 늘 켠다."""
    def _propose(action: str, params: dict, tool_call_id: str, config: RunnableConfig) -> str:
        ctx = get_context(config)
        # 6단계: 이 대화(그래프 tools 노드가 걸어 둔 메시지 기록)의 값 출처 — 돈 · 받는 곳 값의 출처가 없으면
        # Orchestration 이 승인 카드를 만들지 않는다(UnsourcedValueError → "확인 필요", LLM 이 사용자에게 되묻게).
        try:
            result = propose_and_confirm(
                action, params, ctx, tool_call_id, orchestration, confirmation_llm,
                evidence=current_evidence(), labels=current_labels(),
            )
        except UnsourcedValueError as exc:
            return f"{NEEDS_CONFIRMATION}(UnsourcedValueError): {exc.message}"
        return _format_result(result, _revision_note_for(result, params, tool_call_id, ctx.thread_id))

    def _revision_note_for(
        result: ActionResult, requested: dict, request_id: str, thread_id: str
    ) -> str | None:
        if result.error_type in _NOT_EXECUTED_ERRORS:
            return None
        # 종결된 요청은 completed 저장소에 최종(수정 반영) params와 함께 남아 있다.
        for request in orchestration.get_history(thread_id):
            if request.request_id == request_id:
                return _revision_note(requested, request.params)
        return None

    def _query(action: str, params: dict, config: RunnableConfig) -> str:
        ctx = get_context(config)
        try:
            value = orchestration.query(action, params, ctx.requester_id)
        except _QUERY_ERRORS as exc:
            return _format_query_error(exc)
        return _format_value(value)

    # ── 실행형 12개 ──────────────────────────────────────────────

    @tool
    def rename_account(
        account_id: str,
        new_nickname: str,
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """계좌 별명을 바꿉니다. 실행 전 사용자 승인이 필요합니다."""
        return _propose(
            "account.rename",
            {"account_id": account_id, "new_nickname": new_nickname},
            tool_call_id,
            config,
        )

    @tool
    def transfer_money(
        from_id: str,
        to_id: str,
        amount: int,
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """한 계좌에서 같은 은행의 다른 계좌로 정해진 금액을 이체합니다. to_id 에는 계좌 id(내 계좌는 get_my_accounts 로
        찾은 id) 또는 사용자가 말한 같은 은행 계좌번호(예: 901-0002-01)를 넣습니다 — 계좌번호면 받는 사람 이름을 확인해
        승인 카드에 보여 줍니다. 실행 전 사용자 승인이 필요합니다."""
        params = {"from_id": from_id, "to_id": to_id, "amount": amount}
        if is_account_number(to_id):
            # 6단계(나-1): 같은 은행 계좌번호 → 수취 조회(이름 · 계좌 id). 승인 카드에 이름, 실행은 계좌 id 로.
            # interrupt 재개로 다시 실행되면 같은 번호를 다시 조회한다(같은 번호 → 같은 id · 이름 → 같은 제안).
            ctx = get_context(config)
            try:
                found = orchestration.query("interbank.inquire_same_bank", {"to_account": to_id}, ctx.requester_id)
            except AccountNotFoundError:
                return "실패(AccountNotFoundError): 이 은행에 그 계좌번호가 없습니다. 사용자에게 계좌번호를 확인하세요."
            except _INTERBANK_QUERY_ERRORS as exc:
                return _format_interbank_error(exc)
            params = {"from_id": from_id, "to_id": found.account_id, "amount": amount,
                      "to_account": found.to_account, "holder_name": found.holder_name}
        return _propose("account.transfer", params, tool_call_id, config)

    @tool
    def confirm_conditional_transfer(
        from_id: str,
        to_id: str,
        remaining_balance: int,
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """출금 계좌에 remaining_balance만 남기고 나머지 전부를 이체합니다(조건부 이체 실행).
        실행 전 사용자 승인이 필요합니다. 이체액은 이 tool이 실행 시점에 다시 계산합니다."""
        ctx = get_context(config)
        # interrupt 재개로 이 tool 이 다시 실행되면(같은 tool_call_id) 이체액을 다시 계산하지 않고
        # 처음 제안(사용자에게 보여 준 quote)을 그대로 쓴다 — 그 사이 잔액이 바뀌었으면 approve 가
        # StaleConditionalTransferError 로 알린다. 다시 계산하면 같은 request_id 에 다른 params 가 되어
        # propose() 가 IdempotencyConflictError 를 낸다.
        existing = orchestration.find_request(tool_call_id)
        if existing is not None and "quote" in existing.params:
            return _propose(
                "account.confirm_conditional_transfer",
                {"quote": existing.params["quote"]},
                tool_call_id,
                config,
            )
        condition = TransferCondition(remaining_balance=remaining_balance)
        try:
            quote = orchestration.query(
                "account.calculate_conditional_transfer",
                {"from_id": from_id, "to_id": to_id, "condition": condition},
                ctx.requester_id,
            )
        except _QUERY_ERRORS as exc:
            return _format_query_error(exc)
        return _propose(
            "account.confirm_conditional_transfer", {"quote": quote}, tool_call_id, config
        )

    @tool
    def transfer_split(
        from_id: str,
        targets: list[TransferTarget],
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """한 계좌에서 여러 계좌로 나눠 이체합니다. 실행 전 사용자 승인이 필요합니다."""
        tuples = [(t.account_id, t.amount) for t in targets]
        return _propose(
            "account.transfer_split", {"from_id": from_id, "targets": tuples}, tool_call_id, config
        )

    @tool
    def block_card_as_lost(
        card_id: str, tool_call_id: Annotated[str, InjectedToolCallId], config: RunnableConfig
    ) -> str:
        """카드를 분실 정지합니다. 실행 전 사용자 승인이 필요합니다."""
        return _propose("card.block_as_lost", {"card_id": card_id}, tool_call_id, config)

    @tool
    def lock_card_temporarily(
        card_id: str, tool_call_id: Annotated[str, InjectedToolCallId], config: RunnableConfig
    ) -> str:
        """카드를 일시 잠금합니다(분실 정지와 다름 — 나중에 잠금 해제 가능).
        실행 전 사용자 승인이 필요합니다."""
        return _propose("card.lock_temporarily", {"card_id": card_id}, tool_call_id, config)

    @tool
    def unlock_card(
        card_id: str, tool_call_id: Annotated[str, InjectedToolCallId], config: RunnableConfig
    ) -> str:
        """일시 잠긴 카드를 잠금 해제합니다(분실 정지된 카드는 해제할 수 없음).
        실행 전 사용자 승인이 필요합니다."""
        return _propose("card.unlock", {"card_id": card_id}, tool_call_id, config)

    @tool
    def request_card_reissue(
        card_id: str,
        delivery_address: Literal["집", "회사"],
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """분실 정지된 카드의 재발급을 신청합니다. 배송지는 집 또는 회사 중 하나입니다.
        실행 전 사용자 승인이 필요합니다."""
        return _propose(
            "card.request_reissue",
            {
                "card_id": card_id,
                "delivery_address": DeliveryAddress(delivery_address),
                "request_id": tool_call_id,
            },
            tool_call_id,
            config,
        )

    @tool
    def change_reissue_delivery_address(
        reissue_request_id: str,
        new_address: Literal["집", "회사"],
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """접수된 재발급 신청의 배송지를 바꿉니다(카드 제작이 시작되기 전까지만 가능).
        실행 전 사용자 승인이 필요합니다."""
        return _propose(
            "card.change_delivery_address",
            {"request_id": reissue_request_id, "new_address": DeliveryAddress(new_address)},
            tool_call_id,
            config,
        )

    @tool
    def cancel_card_reissue_request(
        reissue_request_id: str,
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """접수된 재발급 신청을 취소합니다(카드 제작이 시작되기 전까지만 가능).
        실행 전 사용자 승인이 필요합니다."""
        return _propose(
            "card.cancel_reissue_request", {"request_id": reissue_request_id}, tool_call_id, config
        )

    @tool
    def pay_bill(
        bill_id: str,
        account_id: str,
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """청구서 한 건을 지정한 계좌에서 전액 납부합니다. 기한이 지났어도 연체료 없이
        납부됩니다. 실행 전 사용자 승인이 필요합니다."""
        return _propose(
            "billing.pay_bill", {"bill_id": bill_id, "account_id": account_id}, tool_call_id, config
        )

    @tool
    def pay_bills(
        account_id: str,
        bill_ids: list[str],
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """여러 청구서를 한 계좌에서 일괄 납부합니다(납기일이 빠른 청구서부터 처리하고,
        잔액이 부족한 건은 건너뛰고 계속 진행합니다). 실행 전 사용자 승인이 필요합니다."""
        return _propose(
            "billing.pay_bills", {"account_id": account_id, "bill_ids": bill_ids}, tool_call_id, config
        )

    # ── 조회형 10개 ──────────────────────────────────────────────

    @tool
    def calculate_conditional_transfer(
        from_id: str, to_id: str, remaining_balance: int, config: RunnableConfig
    ) -> str:
        """출금 계좌에 remaining_balance만 남기고 이체하면 이체액이 얼마가 되는지
        미리 계산만 해서 보여줍니다(승인/실행 없음 — 실제 이체는
        confirm_conditional_transfer를 부르세요)."""
        condition = TransferCondition(remaining_balance=remaining_balance)
        return _query(
            "account.calculate_conditional_transfer",
            {"from_id": from_id, "to_id": to_id, "condition": condition},
            config,
        )

    @tool
    def get_account(account_id: str, config: RunnableConfig) -> str:
        """계좌 정보(별명·잔액 등)를 조회합니다."""
        return _query("account.get_account", {"account_id": account_id}, config)

    @tool
    def get_my_accounts(config: RunnableConfig) -> str:
        """내 계좌 목록을 조회합니다."""
        ctx = get_context(config)
        return _query("account.get_accounts", {"owner_id": ctx.requester_id}, config)

    @tool
    def get_my_total_balance(config: RunnableConfig) -> str:
        """내 모든 계좌의 잔액 합계를 조회합니다."""
        ctx = get_context(config)
        return _query("account.get_total_balance", {"owner_id": ctx.requester_id}, config)

    @tool
    def get_transactions(
        account_id: str,
        config: RunnableConfig,
        start_date: str | None = None,
        end_date: str | None = None,
        min_amount: int | None = None,
        max_amount: int | None = None,
        transaction_type: Literal["이체출금", "이체입금", "카드결제", "청구서납부"] | None = None,
    ) -> str:
        """계좌의 거래 내역을 조회합니다. 필터는 전부 선택 사항입니다(날짜는 YYYY-MM-DD)."""
        filter_ = None
        if any([start_date, end_date, min_amount, max_amount, transaction_type]):
            try:
                start = date.fromisoformat(start_date) if start_date else None
                end = date.fromisoformat(end_date) if end_date else None
            except ValueError:
                return "실패(ValueError): 날짜는 YYYY-MM-DD 형식이어야 합니다(예: 2026-09-01)."
            filter_ = TransactionFilter(
                start_date=start,
                end_date=end,
                min_amount=min_amount,
                max_amount=max_amount,
                transaction_type=TransactionType(transaction_type) if transaction_type else None,
            )
        return _query(
            "account.get_transactions", {"account_id": account_id, "filter": filter_}, config
        )

    @tool
    def get_card(card_id: str, config: RunnableConfig) -> str:
        """카드 정보(이름·종류·상태)를 조회합니다."""
        return _query("card.get_card", {"card_id": card_id}, config)

    @tool
    def get_my_cards(config: RunnableConfig) -> str:
        """내 카드 목록과 각 카드의 상태를 조회합니다."""
        ctx = get_context(config)
        return _query("card.get_cards", {"owner_id": ctx.requester_id}, config)

    @tool
    def get_reissue_request(reissue_request_id: str, config: RunnableConfig) -> str:
        """재발급 신청 한 건의 배송지·처리 상태를 조회합니다."""
        return _query("card.get_reissue_request", {"request_id": reissue_request_id}, config)

    @tool
    def get_reissue_requests_by_card(card_id: str, config: RunnableConfig) -> str:
        """특정 카드의 재발급 신청 내역을 전부 조회합니다."""
        return _query("card.get_reissue_requests_by_card", {"card_id": card_id}, config)

    @tool
    def get_my_unpaid_bills(config: RunnableConfig) -> str:
        """아직 납부하지 않은 내 청구서 목록과 금액을 조회합니다(납기일이 빠른 순)."""
        ctx = get_context(config)
        return _query("billing.get_unpaid_bills", {"owner_id": ctx.requester_id}, config)

    # ── 다른 은행(3단계) 2개 ──────────────────────────────────────────

    def _inquire(to_bank: str, to_account: str, requester_id: str):
        return orchestration.query(
            "interbank.inquire_recipient", {"to_bank": to_bank, "to_account": to_account}, requester_id
        )

    @tool
    def inquire_recipient(to_bank: str, to_account: str, config: RunnableConfig) -> str:
        """다른 은행 계좌의 받는 사람(예금주) 이름을 조회합니다. to_bank는 은행 코드 숫자 3자리(예: 902),
        to_account는 계좌번호입니다. 돈은 움직이지 않습니다(승인 없음). 다른 은행으로 보내기 전에 먼저 부르세요."""
        ctx = get_context(config)
        try:
            info = _inquire(to_bank, to_account, ctx.requester_id)
        except _INTERBANK_QUERY_ERRORS as exc:
            return _format_interbank_error(exc)
        return _format_value(info)

    @tool
    def transfer_to_other_bank(
        from_id: str,
        to_bank: str,
        to_account: str,
        amount: int,
        holder_name: str,
        tool_call_id: Annotated[str, InjectedToolCallId],
        config: RunnableConfig,
    ) -> str:
        """다른 은행 계좌로 이체합니다(은행 간 중계 허브 경유). holder_name에는 inquire_recipient로 조회한
        받는 사람 이름을 그대로 넣으세요. 실행 전 사용자 승인이 필요합니다(승인 카드에 은행 · 계좌 · 받는 사람
        이름 · 금액이 보임). 결과가 "처리 중"이면 아직 완료가 아닙니다."""
        ctx = get_context(config)
        params = {
            "from_id": from_id,
            "to_bank": to_bank,
            "to_account": to_account,
            "amount": amount,
            "holder_name": holder_name,
        }
        # interrupt 재개로 다시 실행되면(같은 tool_call_id) 이미 만든 제안을 그대로 이어간다 — 이름을 다시
        # 조회하지 않는다(최종 확인은 은행이 보내기 직전에 한다: 다르면 RecipientHolderChangedError).
        if orchestration.find_request(tool_call_id) is None:
            try:
                info = _inquire(to_bank, to_account, ctx.requester_id)
            except _INTERBANK_QUERY_ERRORS as exc:
                return _format_interbank_error(exc)
            if "".join(info.holder_name.split()) != "".join(holder_name.split()):
                return (
                    f"실패({RecipientNameMismatchError.__name__}): 조회한 예금주는 '{info.holder_name}'로, "
                    f"요청한 받는 사람 '{holder_name}'과 다릅니다. 실행하지 않았습니다 — 사용자에게 실제 예금주 "
                    "이름을 알리고 계속할지 확인하세요."
                )
        return _propose("interbank.transfer", params, tool_call_id, config)

    interbank_tools = [inquire_recipient, transfer_to_other_bank] if include_interbank else []

    # ── 약관 검색(5단계) 1개 ──────────────────────────────────────────

    @tool
    def search_terms(query: str) -> str:
        """예금 · 적금 · 전자금융거래(인터넷 · 모바일뱅킹) 약관과 정기적금 상품설명서에서 질문과 관련된 조각을 찾습니다.
        문서는 참고용 실제 은행(하나은행)의 공개 약관입니다. 계좌 · 카드 · 청구서는 조회하지 않습니다(승인 없음).
        결과 조각의 문서 · 판 · 쪽 · 조항으로 출처를 밝히세요."""
        from ..terms.search import TermsUnavailableError

        try:
            hits = terms_search.search(query)
        except TermsUnavailableError as exc:
            return f"실패(TermsUnavailableError): {exc}"
        return format_terms_hits(hits)

    terms_tools = [search_terms] if terms_search is not None else []

    return [
        rename_account,
        transfer_money,
        confirm_conditional_transfer,
        transfer_split,
        block_card_as_lost,
        lock_card_temporarily,
        unlock_card,
        request_card_reissue,
        change_reissue_delivery_address,
        cancel_card_reissue_request,
        pay_bill,
        pay_bills,
        calculate_conditional_transfer,
        get_account,
        get_my_accounts,
        get_my_total_balance,
        get_transactions,
        get_card,
        get_my_cards,
        get_reissue_request,
        get_reissue_requests_by_card,
        get_my_unpaid_bills,
        *terms_tools,
        *interbank_tools,
    ]
