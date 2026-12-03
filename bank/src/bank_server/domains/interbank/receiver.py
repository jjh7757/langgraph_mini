"""허브 → 은행 A API(SPEC 4절, 참가 은행이면 필수). base_url = `{은행 주소}/interbank`.

  POST /interbank/inquiry              수취 조회(4.1)  {account_num} → {holder_name} | 404 ACCOUNT_NOT_FOUND
  POST /interbank/receive              입금(4.2)       transfer_id UNIQUE 로 멱등, 입금과 기록을 한 트랜잭션
  GET  /interbank/receive/{transfer_id} 입금 확인(4.3) 200 COMPLETED | 404 TRANSFER_NOT_FOUND

- 허브 서명(X-Bank-Code 000, 허브 공개키, PATH 는 base_url 뒤 부분)을 **원본 바이트로 입금보다 먼저** 검증한다.
- 응답(2xx · 4xx, 서명 검증 실패 401 포함)에는 InterbankResponseSigner 미들웨어가 이 은행 개인키로 응답 서명을 붙인다.
- 오류 본문은 이 은행 API 의 {"error": {...}} 꼴이 아니라 SPEC 5절 꼴 {"error": "CODE", "message": ...}.
- 입금을 끝내지 않았으면 2xx 로 답하지 않는다(거절 4xx, 일시 장애 5xx). 4xx 를 준 거래는 저장하지 않는다(그래야 4.3 이 404).
"""

import json
import logging
from datetime import UTC
from typing import Annotated, Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from bank_server.core.config import get_settings
from bank_server.core.database import SessionLocal
from bank_server.domains.accounts.models import Account, Transaction, TransactionType
from bank_server.domains.interbank import signing
from bank_server.domains.interbank.models import InterbankReceived
from bank_server.domains.users.models import User

logger = logging.getLogger(__name__)

PREFIX = "/interbank"
router = APIRouter(prefix=PREFIX, tags=["interbank (허브 → 은행, SPEC 4절)"])


def spec_error(status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, "message": message, **extra})


class _Rejected(Exception):
    def __init__(self, response: JSONResponse) -> None:
        self.response = response


async def _verified_body(request: Request) -> bytes:
    """허브 서명 검증(SPEC 2.2). 실패면 _Rejected(401). 설정이 없으면 503(허브는 5xx 를 재시도한다)."""
    settings = get_settings()
    if not (settings.signing_key and settings.hub_public_key):
        raise _Rejected(spec_error(503, "INTERNAL_ERROR", "허브 연결 설정이 없습니다"))
    body = await request.body()
    h = request.headers
    if (h.get("x-signature-alg") or signing.ALG).strip().lower() != signing.ALG:
        raise _Rejected(spec_error(401, "SIGNATURE_INVALID", "서명 방식이 ed25519 가 아닙니다"))
    if h.get("x-bank-code") != "000" or not h.get("x-timestamp") or not h.get("x-signature"):
        raise _Rejected(spec_error(401, "UNAUTHORIZED", "허브 서명 헤더가 없습니다"))
    if not signing.fresh(h.get("x-timestamp")):
        raise _Rejected(spec_error(401, "SIGNATURE_EXPIRED", "서명 시각이 5분 넘게 차이 납니다"))
    path = request.url.path.partition(PREFIX)[2]  # /interbank/receive → /receive
    if not signing.verify_request(
        settings.hub_public_key, h.get("x-timestamp"), request.method, path, body, h.get("x-signature")
    ):
        raise _Rejected(spec_error(401, "SIGNATURE_INVALID", "서명이 맞지 않습니다"))
    return body


def _json(body: bytes) -> dict:
    try:
        data = json.loads(body) if body else {}
    except ValueError:
        raise _Rejected(spec_error(422, "VALIDATION_ERROR", "본문이 JSON 이 아닙니다")) from None
    if not isinstance(data, dict):
        raise _Rejected(spec_error(422, "VALIDATION_ERROR", "본문이 JSON 객체가 아닙니다"))
    return data


def _fields(exc: ValidationError) -> str:
    return ", ".join(".".join(str(x) for x in e["loc"]) or "body" for e in exc.errors())


async def _holder_of(account_number: str) -> tuple[Account, str] | None:
    async with SessionLocal() as db:
        row = (
            await db.execute(
                select(Account, User.name).join(User, User.user_id == Account.user_id).where(
                    Account.account_number == account_number
                )
            )
        ).first()
        return None if row is None else (row[0], row[1])


class InquiryBody(BaseModel):
    account_num: Annotated[str, Field(min_length=1, max_length=50)]


class ReceiveBody(BaseModel):
    transfer_id: Annotated[str, Field(min_length=1, max_length=64)]
    from_bank: Annotated[str, Field(pattern=r"^\d{3}$")]
    from_bank_name: Annotated[str, Field(max_length=50)] = ""
    from_account: Annotated[str, Field(min_length=1, max_length=50)]
    to_account: Annotated[str, Field(min_length=1, max_length=50)]
    amount: Annotated[int, Field(strict=True, gt=0)]
    sender_name: Annotated[str, Field(min_length=1, max_length=50)]
    memo: Annotated[str, Field(max_length=100)] = ""


def _received_view(row: InterbankReceived) -> dict:
    received_at = row.received_at.astimezone(UTC) if row.received_at.tzinfo else row.received_at
    return {
        "transfer_id": row.transfer_id,
        "status": "COMPLETED",
        "holder_name": row.holder_name,
        "received_at": received_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


@router.post("/inquiry")
async def inquiry(request: Request):
    try:
        data = _json(await _verified_body(request))
        try:
            body = InquiryBody.model_validate(data)
        except ValidationError as exc:
            return spec_error(422, "VALIDATION_ERROR", f"형식이 맞지 않습니다: {_fields(exc)}")
    except _Rejected as rejected:
        return rejected.response
    found = await _holder_of(body.account_num)
    if found is None:
        return spec_error(404, "ACCOUNT_NOT_FOUND", "받는 계좌를 찾을 수 없습니다")
    return {"holder_name": found[1]}


class _AlreadyReceived(Exception):
    pass


@router.post("/receive")
async def receive(request: Request):
    try:
        data = _json(await _verified_body(request))  # 서명 검증이 입금보다 먼저(4.2 규칙 3)
        try:
            body = ReceiveBody.model_validate(data)
        except ValidationError as exc:
            tid = data.get("transfer_id") if isinstance(data.get("transfer_id"), str) else None
            extra = {"transfer_id": tid} if tid else {}
            return spec_error(422, "VALIDATION_ERROR", f"형식이 맞지 않습니다: {_fields(exc)}", **extra)
    except _Rejected as rejected:
        return rejected.response

    async with SessionLocal() as db:
        stored = await db.get(InterbankReceived, body.transfer_id)
        if stored is not None:  # 같은 ID 가 다시 옴: 입금하지 않고 같은 답(4.2 규칙 1)
            return _received_view(stored)

    found = await _holder_of(body.to_account)
    if found is None:  # 거절은 4xx, 기록하지 않는다(4.2 규칙 5)
        return spec_error(404, "ACCOUNT_NOT_FOUND", "받는 계좌를 찾을 수 없습니다", transfer_id=body.transfer_id)
    account_id, holder_name = found[0].account_id, found[1]

    try:
        async with SessionLocal() as db:
            async with db.begin():
                # ① 입금 기록을 먼저 넣는다 — 같은 ID 가 동시에 오면 늦은 쪽은 앞 트랜잭션이 끝날 때까지 기다렸다가
                #    아무것도 넣지 않는다(UNIQUE). ② 그때만 계좌를 잠그고 잔액 증가 + 거래 내역. 한 커밋.
                inserted = await db.scalar(
                    insert(InterbankReceived)
                    .values(
                        transfer_id=body.transfer_id,
                        account_id=account_id,
                        to_account=body.to_account,
                        amount=body.amount,
                        from_bank=body.from_bank,
                        from_bank_name=body.from_bank_name,
                        from_account=body.from_account,
                        sender_name=body.sender_name,
                        memo=body.memo,
                        holder_name=holder_name,
                    )
                    .on_conflict_do_nothing(index_elements=["transfer_id"])
                    .returning(InterbankReceived.transfer_id)
                )
                if inserted is None:
                    raise _AlreadyReceived()
                account = await db.scalar(
                    select(Account)
                    .where(Account.account_id == account_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                account.balance += body.amount
                db.add(
                    Transaction(
                        account_id=account.account_id,
                        transaction_type=TransactionType.TRANSFER_IN.name,
                        amount=body.amount,
                        balance_after=account.balance,
                        counterpart_account_id=f"{body.from_bank}:{body.from_account}"[:64],
                        interbank_transfer_id=body.transfer_id[:36],
                    )
                )
    except _AlreadyReceived:
        pass  # 다른 요청이 이미 입금함(롤백됨) — 저장된 결과로 200, 못 읽으면 5xx. 절대 4xx 로 답하지 않는다(4.2 규칙 2)
    async with SessionLocal() as db:
        stored = await db.get(InterbankReceived, body.transfer_id)
    if stored is None:
        return spec_error(503, "INTERNAL_ERROR", "잠시 뒤 다시 시도해 주세요")
    logger.info("다른 은행에서 입금 %s %s원 → %s", body.transfer_id, body.amount, body.to_account)
    return _received_view(stored)


@router.get("/receive/{transfer_id}")
async def receive_status(transfer_id: str, request: Request):
    try:
        await _verified_body(request)
    except _Rejected as rejected:
        return rejected.response
    async with SessionLocal() as db:
        stored = await db.get(InterbankReceived, transfer_id)
    if stored is None:  # 입금하지 않은 거래는 모두 404(4.3)
        return spec_error(404, "TRANSFER_NOT_FOUND", "그 거래 ID로 입금한 적이 없습니다", transfer_id=transfer_id)
    return _received_view(stored)


class InterbankResponseSigner:
    """순수 ASGI 미들웨어: `/interbank/*` 의 2xx · 4xx 응답 본문 바이트에 응답 서명(SPEC 2.5).
    서명 검증 실패 401 에도 붙도록 라우터(검증)보다 바깥에 둔다. 5xx 는 붙이지 않는다(SPEC 2.5 허용)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not (scope["path"] == PREFIX or scope["path"].startswith(PREFIX + "/")):
            return await self.app(scope, receive, send)
        key = get_settings().signing_key
        request_signature = dict(scope["headers"]).get(b"x-signature", b"").decode("latin-1")
        start: dict = {}
        chunks: list[bytes] = []

        async def send_signed(message):
            if message["type"] == "http.response.start":
                start.update(message)  # 본문을 다 볼 때까지 미룬다
                return
            if message["type"] == "http.response.body" and start:
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body = b"".join(chunks)
                headers = [(k, v) for k, v in start.get("headers", []) if k.lower() != b"content-length"]
                headers.append((b"content-length", str(len(body)).encode()))
                if key is not None and start["status"] < 500:
                    signed = signing.sign_response(key.get_secret_value(), start["status"], request_signature, body)
                    headers += [(k.lower().encode(), v.encode()) for k, v in signed.items()]
                await send({**start, "headers": headers})
                await send({"type": "http.response.body", "body": body})
                start.clear()
                return
            await send(message)

        await self.app(scope, receive, send_signed)
