"""다른 은행으로 보내기(SPEC 6절 순서) · 받는 사람 조회 · 확인 작업이 쓰는 마무리.

보내기 한 건의 흐름(POST /v1/interbank/transfers):
  0) 같은 Idempotency-Key 가 이미 있으면: 그 이체(transfer_id)의 **지금 상태**를 돌려준다. 아직 SENDING 이면
     같은 transfer_id 로 허브에 다시 보낸 뒤 돌려준다. 새 transfer_id 는 "새 키"일 때만 생긴다(D1).
  1) [트랜잭션 밖] 허브 수취 조회로 예금주를 다시 확인 — 승인 카드에 보인 이름(expected_holder_name)과 다르면
     409 HOLDER_CHANGED, 돈은 안 움직인다(D3).
  2) [한 트랜잭션] 사용자 계좌 → 중간 계정 잠금(이 순서) → 한도 · 잔액 검사 → 출금 · 중간 계정 입금 ·
     interbank_transfers(SENDING, 새 소문자 UUID v4) · 거래 내역 · 멱등 키 행 → 커밋. 허브 호출을 감싸지 않는다.
  3) 허브 POST /v1/transfers(서명). 200 COMPLETED → 중간 계정 차감, 4xx + 본문 status FAILED → 되돌림,
     그 밖(202 · status 없는 4xx · 5xx · 타임아웃 · 연결 오류 · 서명 틀림) → 되돌리지 않고 PENDING.
     5xx · 연결 오류면 같은 transfer_id 로 바로 몇 번 다시 보낸다(hub_post_retries).
  4) 응답은 그 이체의 지금 상태(COMPLETED · FAILED(되돌림 완료) · PENDING) + transfer_id · 금액 · 받는 사람.

마무리(complete · fail)는 행을 잠그고 status 가 아직 SENDING · PENDING 일 때만 바꾼다 — 요청과 워커가 겹쳐
불려도 차감 · 되돌림은 한 번이다. 잠금 순서는 언제나 사용자 계좌 → 중간 계정 → 이체 행.
"""

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.config import get_settings
from bank_server.core.database import SessionLocal
from bank_server.core.exceptions import (
    ApiException,
    BadRequestException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
)
from bank_server.core.idempotency import (
    REPLAY_HEADER,
    IdempotencyKey,
    IdempotentResult,
    request_fingerprint,
    run_idempotent,
)
from bank_server.core.responses import SuccessResponse
from bank_server.domains.accounts.models import Account, Transaction, TransactionType
from bank_server.domains.accounts.repository import account_repository
from bank_server.domains.accounts.service import ensure_owner
from bank_server.domains.interbank.hub_client import HubNotConfigured, HubReply, hub, transfer_outcome
from bank_server.domains.interbank.models import (
    OPEN_STATUSES,
    SUSPENSE_CODE,
    InterbankHubExchange,
    InterbankStatus,
    InterbankStatusEvent,
    InterbankTransfer,
    InternalAccount,
)
from bank_server.domains.interbank.schemas import (
    ACCOUNT_DIGITS_MAX,
    ACCOUNT_DIGITS_MIN,
    InquiryResponse,
    InterbankTransferCreate,
    InterbankTransferResponse,
    is_account_number,
)
from bank_server.domains.transfers.service import transfer_service
from bank_server.domains.users.models import User

logger = logging.getLogger(__name__)

# 바로 다시 보내도 되는 "모르는" 응답: 5xx · 연결이 안 됨. 타임아웃(허브가 처리 중일 수 있음)은 워커에 맡긴다.
_RETRY_NOW_ERRORS = {"ConnectError", "RemoteProtocolError"}


class ServiceUnavailableException(ApiException):
    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(status_code=503, code=code, message=message)


class BadGatewayException(ApiException):
    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(status_code=502, code=code, message=message)


def _event(transfer_id: str, before: str | None, after: InterbankStatus, reason: str) -> InterbankStatusEvent:
    """상태 변화 한 줄(운영자 추적). 상태를 바꾸는 같은 트랜잭션에 넣는다."""
    return InterbankStatusEvent(transfer_id=transfer_id, from_status=before, to_status=after.name, reason=reason[:300])


def _now() -> datetime:
    return datetime.now(UTC)


def _not_configured() -> ServiceUnavailableException:
    return ServiceUnavailableException(
        "허브 연결 설정(BANK_HUB_URL · BANK_HUB_API_KEY · BANK_SIGNING_KEY · BANK_HUB_PUBLIC_KEY)이 없습니다.",
        code="INTERBANK_NOT_CONFIGURED",
    )


def _same_bank() -> BadRequestException:
    return BadRequestException(
        "같은 은행 계좌로는 다른 은행 이체를 쓸 수 없습니다. 은행 안 이체(POST /v1/transfers)를 쓰세요.",
        code="SAME_BANK",
    )


def invalid_account_number(value: str) -> ApiException:
    return ApiException(
        status_code=422,
        code="INVALID_ACCOUNT_NUMBER",
        message=f"계좌번호 형식이 아닙니다('{value[:30]}') — 숫자와 하이픈으로 된 숫자 "
        f"{ACCOUNT_DIGITS_MIN}~{ACCOUNT_DIGITS_MAX}자리여야 합니다.",
    )


def same_name(a: str | None, b: str | None) -> bool:
    """예금주 이름 비교: 앞뒤 공백 · 사이 공백만 무시한다(가린 이름 김*수 같은 것은 같다고 보지 않음)."""
    if a is None or b is None:
        return False
    return "".join(a.split()) == "".join(b.split())


def _inquiry_failure(reply: HubReply) -> ApiException:
    """허브 3.2 실패 → 이 은행 API 오류. 허브 오류 코드 · 메시지를 그대로 담는다."""
    code, message = reply.body.get("error"), reply.body.get("message") or ""
    if reply.status is None:
        return BadGatewayException(f"허브에 연결하지 못했습니다({reply.error}).", code="HUB_UNAVAILABLE")
    if not reply.verified:
        return BadGatewayException("허브 응답 서명이 맞지 않아 결과를 믿을 수 없습니다.", code="HUB_UNAVAILABLE")
    if reply.status >= 500:  # 502 RECEIVER_ERROR · 504 RECEIVER_TIMEOUT 등 — 허브는 수취 조회를 재시도하지 않는다
        return BadGatewayException(
            f"받는 은행이 지금 응답하지 않습니다. 잠시 뒤 다시 시도해 주세요. ({code or reply.status})",
            code="RECEIVER_UNAVAILABLE",
        )
    if code == "ACCOUNT_NOT_FOUND":
        return NotFoundException("받는 은행에 그 계좌가 없습니다.", code="RECIPIENT_NOT_FOUND")
    if code == "BANK_NOT_FOUND":
        return NotFoundException("허브에 없는 은행 코드입니다.", code="BANK_NOT_FOUND")
    if code == "ACCOUNT_INACTIVE":
        return BadRequestException("받는 계좌가 해지 · 정지 상태입니다.", code="RECIPIENT_INACTIVE")
    return BadGatewayException(f"허브가 요청을 거절했습니다: {code} {message}".strip(), code="HUB_REJECTED")


def view(t: InterbankTransfer) -> InterbankTransferResponse:
    status = InterbankStatus[t.status]
    return InterbankTransferResponse(
        transfer_id=t.transfer_id,
        status=t.status,
        status_label=status.value,
        from_account_id=t.from_account_id,
        to_bank=t.to_bank,
        to_account=t.to_account,
        amount=t.amount,
        holder_name=t.holder_name or t.expected_holder_name,
        expected_holder_name=t.expected_holder_name,
        memo=t.memo,
        fail_code=t.fail_code,
        fail_message=t.fail_message,
        refunded=status is InterbankStatus.FAILED,
        needs_review=t.needs_review,
        created_at=t.created_at,
        finished_at=t.finished_at,
    )


_MESSAGES = {
    InterbankStatus.COMPLETED: "다른 은행으로 이체했습니다.",
    InterbankStatus.FAILED: "받는 은행 쪽에서 이체가 거절되어 출금을 되돌렸습니다.",
    InterbankStatus.PENDING: "처리 중입니다 — 받는 은행 결과를 기다리고 있습니다(완료 아님). 확정되면 상태가 바뀝니다.",
    InterbankStatus.SENDING: "처리 중입니다 — 허브에 보내는 중입니다(완료 아님).",
}


def state_response(t: InterbankTransfer, *, replayed: bool = False) -> JSONResponse:
    """이체의 지금 상태. 확정(COMPLETED · FAILED)은 200, 처리 중(PENDING · SENDING)은 202."""
    status = InterbankStatus[t.status]
    body = SuccessResponse[InterbankTransferResponse](data=view(t), message=_MESSAGES[status])
    headers = {REPLAY_HEADER: "true"} if replayed else None
    return JSONResponse(
        status_code=202 if status.is_open else 200, content=body.model_dump(mode="json"), headers=headers
    )


class InterbankService:
    # ── 받는 사람 조회(허브 3.2) ──────────────────────────────────────────────
    async def inquiry(self, to_bank: str, to_account: str) -> InquiryResponse:
        if to_bank == get_settings().bank_code:
            raise _same_bank()
        if not is_account_number(to_account):  # 6단계: 허브 · 받는 은행에 묻기 전에
            raise invalid_account_number(to_account)
        try:
            reply = await hub.call("POST", "/v1/inquiry", {"to_bank": to_bank, "to_account": to_account})
        except HubNotConfigured:
            raise _not_configured() from None
        if reply.trusted and reply.status == 200 and reply.body.get("holder_name"):
            return InquiryResponse(to_bank=to_bank, to_account=to_account, holder_name=reply.body["holder_name"])
        raise _inquiry_failure(reply)

    # ── 보내기 ────────────────────────────────────────────────────────────────
    async def create_transfer(
        self, db: AsyncSession, data: InterbankTransferCreate, request: Request, user_id: str, key: str
    ) -> JSONResponse:
        request_hash = request_fingerprint(request, data)

        # 0) 같은 키가 이미 끝까지 처리됐으면(커밋됨) 그 이체의 지금 상태
        async with db.begin():
            existing = await db.scalar(
                select(IdempotencyKey).where(IdempotencyKey.user_id == user_id, IdempotencyKey.key == key)
            )
            stored = None
            if existing is not None and existing.status_code is not None and existing.response_body is not None:
                if existing.request_hash != request_hash:
                    raise ConflictException(
                        "이 Idempotency-Key 는 다른 요청에 이미 쓰였습니다.", code="IDEMPOTENCY_KEY_REUSED"
                    )
                stored = IdempotentResult(existing.status_code, existing.response_body, replayed=True)
        if stored is not None:
            return await self._resume_or_replay(stored)

        if data.to_bank == get_settings().bank_code:
            raise _same_bank()
        if not hub.configured():
            raise _not_configured()

        # 1) [트랜잭션 밖] 예금주 다시 확인(D3)
        holder = (await self.inquiry(data.to_bank, data.to_account)).holder_name
        if not same_name(holder, data.expected_holder_name):
            raise ConflictException(
                f"받는 사람 이름이 승인 때와 다릅니다(승인: {data.expected_holder_name}, 지금: {holder}). "
                "다시 확인해 승인받아 주세요.",
                code="HOLDER_CHANGED",
            )

        # 2) [한 트랜잭션] 출금 → 중간 계정, SENDING 기록, 멱등 키 행
        result = await run_idempotent(
            db,
            user_id=user_id,
            key=key,
            request_hash=request_hash,
            work=lambda s: self._debit(s, data, user_id, key),
            success_status=202,
        )
        settings = get_settings()
        if not result.replayed and settings.enable_test_endpoints and settings.test_crash_after_debit:
            logger.error("시험: 출금 커밋 직후 · 허브 호출 전에 프로세스를 끝낸다(BANK_TEST_CRASH_AFTER_DEBIT)")
            os._exit(17)
        return await self._resume_or_replay(result)

    async def _resume_or_replay(self, result: IdempotentResult) -> JSONResponse:
        """멱등 키 결과 → 이체가 만들어졌으면 그 transfer_id 의 지금 상태(SENDING 이면 허브에 보낸 뒤),
        업무 오류(잔액 부족 등)였으면 저장된 응답 그대로."""
        transfer_id = (result.body.get("data") or {}).get("transfer_id") if result.status_code < 400 else None
        if transfer_id is None:
            return result.to_response()
        transfer = await self.load(transfer_id)
        if transfer is not None and transfer.status == InterbankStatus.SENDING.name:
            await self.deliver(transfer_id)
            transfer = await self.load(transfer_id)
        return state_response(transfer, replayed=result.replayed)

    async def _debit(
        self, db: AsyncSession, data: InterbankTransferCreate, user_id: str, key: str
    ) -> SuccessResponse[InterbankTransferResponse]:
        locked = await account_repository.lock_many(db, [data.from_account_id])  # ① 사용자 계좌
        account = ensure_owner(locked.get(data.from_account_id), data.from_account_id, user_id)
        await transfer_service._check_limits(db, account, [data.amount])  # 1일 한도는 은행 안 + 다른 은행 합
        transfer_service._check_balance(account, data.amount)
        suspense = await self._lock_suspense(db)  # ② 중간 계정
        sender = await db.get(User, user_id)

        account.balance -= data.amount
        suspense.balance += data.amount
        transfer = InterbankTransfer(
            transfer_id=str(uuid.uuid4()),  # 소문자 UUID v4 (SPEC 1절)
            user_id=user_id,
            idempotency_key=key,
            from_account_id=account.account_id,
            from_account_number=account.account_number,
            sender_name=sender.name if sender else user_id,
            to_bank=data.to_bank,
            to_account=data.to_account,
            amount=data.amount,
            memo=data.memo,
            expected_holder_name=data.expected_holder_name,
            status=InterbankStatus.SENDING.name,
            hub_attempts=0,
            needs_review=False,
        )
        db.add(transfer)
        db.add(_event(transfer.transfer_id, None, InterbankStatus.SENDING, "출금 커밋(사용자 계좌 → 중간 계정), 허브에 보내기 전"))
        db.add(
            Transaction(
                account_id=account.account_id,
                transaction_type=TransactionType.TRANSFER_OUT.name,
                amount=data.amount,
                balance_after=account.balance,
                counterpart_account_id=f"{data.to_bank}:{data.to_account}",
                interbank_transfer_id=transfer.transfer_id,
            )
        )
        await db.flush()
        await db.refresh(transfer)
        return SuccessResponse[InterbankTransferResponse](data=view(transfer), message=_MESSAGES[InterbankStatus.SENDING])

    @staticmethod
    async def _lock_suspense(db: AsyncSession) -> InternalAccount:
        suspense = await db.scalar(
            select(InternalAccount)
            .where(InternalAccount.code == SUSPENSE_CODE)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if suspense is None:  # 마이그레이션 · 시드가 만든다. 없으면 설정 오류
            raise RuntimeError("타행 송금 중간 계정(internal_accounts.INTERBANK_SUSPENSE)이 없습니다.")
        return suspense

    @staticmethod
    async def _lock_transfer(db: AsyncSession, transfer_id: str) -> InterbankTransfer | None:
        return await db.scalar(
            select(InterbankTransfer)
            .where(InterbankTransfer.transfer_id == transfer_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def load(self, transfer_id: str) -> InterbankTransfer | None:
        async with SessionLocal() as db:
            return await db.get(InterbankTransfer, transfer_id)

    # ── 허브에 보내기 · 마무리 ─────────────────────────────────────────────────
    @staticmethod
    def _payload(t: InterbankTransfer) -> dict:
        """3.3 본문. 다시 보낼 때도 같은 행에서 만든다(같은 transfer_id, 같은 내용)."""
        return {
            "transfer_id": t.transfer_id,
            "to_bank": t.to_bank,
            "to_account": t.to_account,
            "from_account": t.from_account_number,
            "amount": t.amount,
            "sender_name": t.sender_name,
            "memo": t.memo,
        }

    async def deliver(self, transfer_id: str) -> None:
        """허브 POST /v1/transfers(같은 transfer_id). 확정이면 마무리, 모르면 PENDING(되돌리지 않음)."""
        transfer = await self.load(transfer_id)
        if transfer is None or not InterbankStatus[transfer.status].is_open:
            return
        settings = get_settings()
        payload = self._payload(transfer)
        reply = HubReply(None, error="NotSent")
        for attempt in range(settings.hub_post_retries + 1):
            if attempt:
                await asyncio.sleep(settings.hub_retry_backoff_seconds * attempt)
            await self._count_attempt(transfer_id)
            try:
                reply = await hub.call("POST", "/v1/transfers", payload)
            except HubNotConfigured:
                reply = HubReply(None, error="HubNotConfigured")
                break
            await self.record_exchange(transfer_id, reply)
            if await self._settle(transfer_id, reply):
                return
            retry_now = (reply.status is not None and reply.status >= 500) or (
                reply.status is None and reply.error in _RETRY_NOW_ERRORS
            )
            if not retry_now:
                break
        await self.mark_unknown(transfer_id, reply)

    async def _settle(self, transfer_id: str, reply: HubReply) -> bool:
        """3.3 · 3.4 응답으로 확정되면 마무리하고 True. 모르면 False."""
        status, holder_name, fail_code, fail_message = transfer_outcome(reply)
        if status == "COMPLETED":
            await self.complete(transfer_id, holder_name)
            return True
        if status == "FAILED":
            await self.fail(transfer_id, fail_code or "FAILED", fail_message or "")
            return True
        return False

    async def record_exchange(self, transfer_id: str, reply: HubReply) -> None:
        """허브 호출 원문 보관(5단계 운영자 추적). 기록에 실패해도 이체 처리는 계속한다(로그만)."""
        ex = reply.exchange
        if not ex:
            return
        try:
            async with SessionLocal() as db, db.begin():
                db.add(
                    InterbankHubExchange(
                        transfer_id=transfer_id,
                        method=ex["method"],
                        path=ex["path"],
                        request_headers=ex.get("request_headers") or {},
                        request_body=ex.get("request_body") or "",
                        response_status=ex.get("response_status"),
                        response_headers=ex.get("response_headers") or {},
                        response_body=ex.get("response_body") or "",
                        verified=ex.get("verified"),
                        error=(ex.get("error") or None),
                        elapsed_ms=ex.get("elapsed_ms"),
                    )
                )
        except Exception:  # noqa: BLE001 — 보관 실패가 돈 처리를 막지 않게
            logger.exception("허브 호출 원문 보관 실패 %s", transfer_id)

    async def _count_attempt(self, transfer_id: str) -> None:
        async with SessionLocal() as db, db.begin():
            await db.execute(
                update(InterbankTransfer)
                .where(InterbankTransfer.transfer_id == transfer_id)
                .values(hub_attempts=InterbankTransfer.hub_attempts + 1)
            )

    async def complete(self, transfer_id: str, holder_name: str | None) -> None:
        """허브 COMPLETED: [트랜잭션] 중간 계정 차감, COMPLETED, 예금주 저장."""
        async with SessionLocal() as db, db.begin():
            suspense = await self._lock_suspense(db)
            transfer = await self._lock_transfer(db, transfer_id)
            if transfer is None or not InterbankStatus[transfer.status].is_open:
                return  # 이미 마무리됨(요청 · 워커가 겹침) — 두 번 차감하지 않는다
            suspense.balance -= transfer.amount
            db.add(_event(transfer_id, transfer.status, InterbankStatus.COMPLETED,
                          f"허브 COMPLETED(예금주 {holder_name or '-'}) — 중간 계정 차감"))
            transfer.status = InterbankStatus.COMPLETED.name
            transfer.holder_name = holder_name or transfer.holder_name
            transfer.finished_at = _now()
            transfer.next_check_at = None
        logger.info("다른 은행 이체 완료 %s", transfer_id)

    async def fail(self, transfer_id: str, fail_code: str, fail_message: str) -> None:
        """허브 본문 status FAILED: [트랜잭션] 중간 계정 → 사용자 계좌 되돌림, FAILED + 사유."""
        transfer = await self.load(transfer_id)
        if transfer is None:
            return
        async with SessionLocal() as db, db.begin():
            locked = await account_repository.lock_many(db, [transfer.from_account_id])  # ① 사용자 계좌
            account: Account = locked[transfer.from_account_id]
            suspense = await self._lock_suspense(db)  # ② 중간 계정
            row = await self._lock_transfer(db, transfer_id)  # ③ 이체 행
            if row is None or not InterbankStatus[row.status].is_open:
                return  # 이미 마무리됨 — 두 번 되돌리지 않는다
            suspense.balance -= row.amount
            account.balance += row.amount
            db.add(_event(transfer_id, row.status, InterbankStatus.FAILED,
                          f"허브 FAILED {fail_code}: {fail_message} — 중간 계정 → 사용자 계좌 되돌림"))
            row.status = InterbankStatus.FAILED.name
            row.fail_code = fail_code[:40]
            row.fail_message = fail_message[:300]
            row.finished_at = _now()
            row.next_check_at = None
            db.add(
                Transaction(
                    account_id=account.account_id,
                    transaction_type=TransactionType.TRANSFER_IN.name,  # 되돌림(같은 금액이 다시 들어옴)
                    amount=row.amount,
                    balance_after=account.balance,
                    counterpart_account_id=f"{row.to_bank}:{row.to_account}",
                    interbank_transfer_id=row.transfer_id,
                )
            )
        logger.info("다른 은행 이체 실패 · 되돌림 %s (%s)", transfer_id, fail_code)

    async def mark_unknown(self, transfer_id: str, reply: HubReply) -> None:
        """결과를 모름 → 되돌리지 않고 PENDING, 다음 확인 시각을 정한다(30분 넘으면 확인 필요 · 10분 간격)."""
        settings = get_settings()
        now = _now()
        async with SessionLocal() as db, db.begin():
            row = await self._lock_transfer(db, transfer_id)
            if row is None or not InterbankStatus[row.status].is_open:
                return
            if row.status != InterbankStatus.PENDING.name:
                why = reply.body.get("status") or reply.body.get("error") or reply.error or ""
                db.add(_event(transfer_id, row.status, InterbankStatus.PENDING,
                              f"결과 모름 — 허브 응답 {reply.status if reply.status is not None else '없음'} {why}".strip()))
            row.status = InterbankStatus.PENDING.name
            created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
            if now - created > timedelta(seconds=settings.interbank_review_after_seconds):
                if not row.needs_review:
                    logger.warning("다른 은행 이체 %s: 30분 넘게 결과를 모름 — 허브 관리자 확인 필요", transfer_id)
                row.needs_review = True
                row.next_check_at = now + timedelta(seconds=settings.interbank_slow_interval_seconds)
            else:
                row.next_check_at = now + timedelta(seconds=settings.interbank_worker_interval_seconds)
        logger.info(
            "다른 은행 이체 %s 처리 중(PENDING) 유지 — 허브 응답 %s %s",
            transfer_id,
            reply.status,
            reply.body.get("status") or reply.body.get("error") or reply.error,
        )

    async def check(self, transfer_id: str) -> None:
        """PENDING 확인(SPEC 6절 4-1): 허브 3.4 결과 조회. 404 TRANSFER_NOT_FOUND 면 되돌리지 않고 같은 transfer_id 로
        3.3 을 다시 보낸다(3.4). ACCEPTED · DELIVERING · PENDING · UNKNOWN 이면 그대로 두고 다음에 다시."""
        try:
            reply = await hub.call("GET", f"/v1/transfers/{transfer_id}")
        except HubNotConfigured:
            return
        await self.record_exchange(transfer_id, reply)
        if await self._settle(transfer_id, reply):
            return
        if reply.trusted and reply.status == 404 and reply.body.get("error") == "TRANSFER_NOT_FOUND":
            await self.deliver(transfer_id)
            return
        await self.mark_unknown(transfer_id, reply)

    async def due_transfer_ids(self, *, include_all_sending: bool = False) -> list[tuple[str, str]]:
        """확인할 이체: 시각이 된 PENDING + 오래된 SENDING(시작 때는 SENDING 전부 — 이 프로세스에서 보내는 중인 것이 없다)."""
        settings = get_settings()
        now = _now()
        sending_before = now - timedelta(seconds=settings.interbank_sending_grace_seconds)
        sending_cond = InterbankTransfer.status == InterbankStatus.SENDING.name
        if not include_all_sending:
            sending_cond = sending_cond & (InterbankTransfer.updated_at <= sending_before)
        pending_cond = (InterbankTransfer.status == InterbankStatus.PENDING.name) & or_(
            InterbankTransfer.next_check_at.is_(None), InterbankTransfer.next_check_at <= now
        )
        async with SessionLocal() as db:
            rows = await db.execute(
                select(InterbankTransfer.transfer_id, InterbankTransfer.status)
                .where(InterbankTransfer.status.in_(OPEN_STATUSES))
                .where(or_(sending_cond, pending_cond))
                .order_by(InterbankTransfer.created_at)
            )
            return [(r.transfer_id, r.status) for r in rows]

    async def run_once(self, *, include_all_sending: bool = False) -> int:
        """확인 한 바퀴. 처리한 이체 수."""
        if not hub.configured():
            return 0
        due = await self.due_transfer_ids(include_all_sending=include_all_sending)
        for transfer_id, status in due:
            try:
                if status == InterbankStatus.SENDING.name:
                    await self.deliver(transfer_id)  # 허브에 갔는지 모름 → 같은 transfer_id 로 보낸다
                else:
                    await self.check(transfer_id)
            except Exception:  # 한 건이 실패해도 다음 건은 본다
                logger.exception("다른 은행 이체 확인 실패 %s", transfer_id)
        return len(due)

    # ── 조회 ──────────────────────────────────────────────────────────────────
    async def get_for_user(self, db: AsyncSession, transfer_id: str, user_id: str) -> InterbankTransferResponse:
        transfer = await db.get(InterbankTransfer, transfer_id)
        if transfer is None:
            raise NotFoundException(
                f"다른 은행 이체를 찾을 수 없습니다: {transfer_id}", code="INTERBANK_TRANSFER_NOT_FOUND"
            )
        if transfer.user_id != user_id:
            raise ForbiddenException(
                f"본인 이체가 아닙니다: {transfer_id}", code="INTERBANK_TRANSFER_FORBIDDEN"
            )
        return view(transfer)


interbank_service = InterbankService()
