"""운영자 추적 API(5단계, D5) — 관리자 토큰(X-Admin-Token, BANK_ADMIN_TOKEN)으로만. 사용자 JWT 와 따로다.

    GET /v1/admin/trace/{idempotency_key}

추적 ID = D1 의 키(에이전트 request_id = tool_call_id = 은행 Idempotency-Key → 허브 transfer_id). 한 키로
은행 A 가 가진 것을 모두 돌려준다: 멱등 키 기록(요청 해시 · 저장된 응답), 그 응답이 가리키는 같은 은행 이체 행 ·
거래 내역, 그 키로 만든 다른 은행 이체 행 · 상태 변화 · 허브 호출 원문(서명된 요청 · 응답), 중간 계정 지금 잔액.
토큰 없음 401, 틀리거나 서버에 토큰이 설정되지 않음 403. 읽기만 한다.
"""

import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.config import get_settings
from bank_server.core.database import get_db
from bank_server.core.exceptions import ForbiddenException, NotFoundException, UnauthorizedException
from bank_server.core.idempotency import IdempotencyKey
from bank_server.domains.accounts.models import Transaction
from bank_server.domains.interbank.models import (
    SUSPENSE_CODE,
    InterbankHubExchange,
    InterbankStatus,
    InterbankStatusEvent,
    InterbankTransfer,
    InternalAccount,
)
from bank_server.domains.transfers.models import Transfer


async def require_admin(x_admin_token: Annotated[str | None, Header()] = None) -> None:
    if not x_admin_token:
        raise UnauthorizedException("관리자 토큰(X-Admin-Token)이 필요합니다.", code="ADMIN_TOKEN_REQUIRED")
    configured = get_settings().admin_token
    if configured is None or not secrets.compare_digest(
        x_admin_token.encode(), configured.get_secret_value().encode()
    ):
        raise ForbiddenException("관리자 토큰이 맞지 않습니다.", code="ADMIN_TOKEN_INVALID")


router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])
Db = Annotated[AsyncSession, Depends(get_db)]


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _transfer_ids(body: Any) -> set[str]:
    """저장된 응답 본문에서 transfer_id 값을 모두 찾는다(이체 · 나눠 이체)."""
    found: set[str] = set()
    if isinstance(body, dict):
        for key, value in body.items():
            if key == "transfer_id" and isinstance(value, str):
                found.add(value)
            else:
                found |= _transfer_ids(value)
    elif isinstance(body, list):
        for item in body:
            found |= _transfer_ids(item)
    return found


def _tx(t: Transaction) -> dict:
    return {
        "transaction_id": t.transaction_id,
        "account_id": t.account_id,
        "type": t.transaction_type,
        "amount": t.amount,
        "balance_after": t.balance_after,
        "counterpart": t.counterpart_account_id,
        "transfer_id": t.transfer_id,
        "interbank_transfer_id": t.interbank_transfer_id,
        "created_at": _iso(t.created_at),
    }


@router.get("/trace/{idempotency_key}")
async def trace(idempotency_key: str, db: Db) -> dict:
    keys = (
        await db.scalars(
            select(IdempotencyKey).where(IdempotencyKey.key == idempotency_key).order_by(IdempotencyKey.id)
        )
    ).all()
    interbank = (
        await db.scalars(
            select(InterbankTransfer)
            .where(InterbankTransfer.idempotency_key == idempotency_key)
            .order_by(InterbankTransfer.created_at)
        )
    ).all()
    if not keys and not interbank:
        raise NotFoundException("이 키로 은행 A 에 남은 기록이 없습니다.", code="TRACE_NOT_FOUND")

    internal_ids: set[str] = set()
    for row in keys:
        internal_ids |= _transfer_ids(row.response_body)
    internal_ids -= {t.transfer_id for t in interbank}
    transfers = (
        (await db.scalars(select(Transfer).where(Transfer.transfer_id.in_(internal_ids)))).all() if internal_ids else []
    )
    ib_ids = [t.transfer_id for t in interbank]
    conditions = []
    if transfers:
        conditions.append(Transaction.transfer_id.in_([t.transfer_id for t in transfers]))
    if ib_ids:
        conditions.append(Transaction.interbank_transfer_id.in_(ib_ids))
    transactions = (
        (await db.scalars(select(Transaction).where(or_(*conditions)).order_by(Transaction.transaction_id))).all()
        if conditions
        else []
    )
    events = (
        (
            await db.scalars(
                select(InterbankStatusEvent)
                .where(InterbankStatusEvent.transfer_id.in_(ib_ids))
                .order_by(InterbankStatusEvent.event_id)
            )
        ).all()
        if ib_ids
        else []
    )
    exchanges = (
        (
            await db.scalars(
                select(InterbankHubExchange)
                .where(InterbankHubExchange.transfer_id.in_(ib_ids))
                .order_by(InterbankHubExchange.exchange_id)
            )
        ).all()
        if ib_ids
        else []
    )
    suspense = await db.get(InternalAccount, SUSPENSE_CODE)

    return {
        "bank_code": get_settings().bank_code,
        "idempotency_key": idempotency_key,
        "idempotency": [
            {
                "user_id": k.user_id,
                "request_hash": k.request_hash,
                "status_code": k.status_code,
                "response_body": k.response_body,
                "created_at": _iso(k.created_at),
            }
            for k in keys
        ],
        "transfers": [
            {
                "transfer_id": t.transfer_id,
                "kind": t.kind,
                "status": t.status,
                "from_account_id": t.from_account_id,
                "to_account_id": t.to_account_id,
                "amount": t.amount,
                "split_group_id": t.split_group_id,
                "created_at": _iso(t.created_at),
            }
            for t in transfers
        ],
        "interbank_transfers": [
            {
                "transfer_id": t.transfer_id,
                "status": t.status,
                "status_label": InterbankStatus[t.status].value,
                "from_account_id": t.from_account_id,
                "from_account_number": t.from_account_number,
                "to_bank": t.to_bank,
                "to_account": t.to_account,
                "amount": t.amount,
                "expected_holder_name": t.expected_holder_name,
                "holder_name": t.holder_name,
                "fail_code": t.fail_code,
                "fail_message": t.fail_message,
                "hub_attempts": t.hub_attempts,
                "needs_review": t.needs_review,
                "created_at": _iso(t.created_at),
                "finished_at": _iso(t.finished_at),
                "status_events": [
                    {"from": e.from_status, "to": e.to_status, "reason": e.reason, "at": _iso(e.created_at)}
                    for e in events
                    if e.transfer_id == t.transfer_id
                ],
                "hub_exchanges": [
                    {
                        "method": x.method,
                        "path": x.path,
                        "request_headers": x.request_headers,
                        "request_body": x.request_body,
                        "response_status": x.response_status,
                        "response_headers": x.response_headers,
                        "response_body": x.response_body,
                        "verified": x.verified,
                        "error": x.error,
                        "elapsed_ms": x.elapsed_ms,
                        "at": _iso(x.created_at),
                    }
                    for x in exchanges
                    if x.transfer_id == t.transfer_id
                ],
            }
            for t in interbank
        ],
        "transactions": [_tx(t) for t in transactions],
        "suspense_account": {"code": SUSPENSE_CODE, "balance": suspense.balance if suspense else None},
    }
