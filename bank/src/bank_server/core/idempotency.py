"""Idempotency-Key 처리.

상태를 바꾸는 POST/PATCH 는 모두 이 모듈의 run_idempotent 로 실행한다.

한 DB 트랜잭션 안에서:
  1) idempotency_keys 에 (user_id, key) 행을 먼저 INSERT ... ON CONFLICT DO NOTHING.
     - 같은 키로 동시에 들어온 다른 트랜잭션이 이미 INSERT 해 두었으면 PostgreSQL 이
       그 트랜잭션이 끝날 때까지 이 INSERT 를 기다리게 한다(UNIQUE 인덱스의 동작).
       앞 트랜잭션이 커밋하면 충돌 → 아무것도 넣지 않고, 커밋된 행(저장된 응답)을 읽어 돌려준다.
       앞 트랜잭션이 롤백(5xx)하면 이쪽 INSERT 가 성공해 처음부터 실행한다.
  2) INSERT 에 성공한 쪽만 실제 작업을 SAVEPOINT 안에서 실행한다.
     - 4xx 업무 오류면 SAVEPOINT 만 되돌리고(작업은 하나도 반영 안 됨) 오류 응답을 저장한다.
     - 5xx(예상하지 못한 예외)면 트랜잭션 전체가 롤백되어 키 행도 남지 않는다 → 재시도 가능.
  3) 응답(상태 코드 + 본문)을 키 행에 적고 커밋한다. 작업 · 거래 내역 · 키 기록이 한 커밋.
"""

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from bank_server.core.database import Base
from bank_server.core.exceptions import ApiException, BadRequestException, ConflictException
from bank_server.core.responses import error_body

REPLAY_HEADER = "Idempotent-Replayed"
MAX_KEY_LENGTH = 255


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (UniqueConstraint("user_id", "key", name="uq_idempotency_keys_user_key"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    key: Mapped[str] = mapped_column(String(MAX_KEY_LENGTH), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # 같은 트랜잭션 안에서 작업이 끝난 뒤 채운다. 커밋된 행은 항상 채워져 있다.
    status_code: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


async def require_idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str:
    if idempotency_key is None or not idempotency_key.strip():
        raise BadRequestException(
            "Idempotency-Key 헤더가 필요합니다.", code="IDEMPOTENCY_KEY_REQUIRED"
        )
    if len(idempotency_key) > MAX_KEY_LENGTH:
        raise BadRequestException(
            f"Idempotency-Key 는 {MAX_KEY_LENGTH}자 이하여야 합니다.",
            code="IDEMPOTENCY_KEY_INVALID",
        )
    return idempotency_key


def request_fingerprint(request: Request, payload: BaseModel | None) -> str:
    """메서드 · 경로(쿼리 포함) · 정규화한 본문의 SHA-256.

    본문은 검증을 마친 pydantic 모델을 기본값까지 채워 JSON 으로 만든 뒤 키 정렬 —
    필드 순서나 생략한 선택 필드 때문에 "다른 요청"으로 보지 않게 한다.
    """
    path = request.url.path
    if request.url.query:
        path = f"{path}?{request.url.query}"
    body = payload.model_dump(mode="json") if payload is not None else None
    canonical = json.dumps(
        {"method": request.method.upper(), "path": path, "body": body},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class IdempotentResult:
    status_code: int
    body: dict[str, Any]
    replayed: bool

    def to_response(self) -> JSONResponse:
        headers = {REPLAY_HEADER: "true"} if self.replayed else None
        return JSONResponse(status_code=self.status_code, content=self.body, headers=headers)


Work = Callable[[AsyncSession], Awaitable[BaseModel]]


async def run_idempotent(
    db: AsyncSession,
    *,
    user_id: str,
    key: str,
    request_hash: str,
    work: Work,
    success_status: int = 200,
) -> IdempotentResult:
    async with db.begin():
        inserted_id = await db.scalar(
            insert(IdempotencyKey)
            .values(user_id=user_id, key=key, request_hash=request_hash)
            .on_conflict_do_nothing(index_elements=["user_id", "key"])
            .returning(IdempotencyKey.id)
        )

        if inserted_id is None:
            # 이미 (앞 트랜잭션이 커밋한) 같은 키가 있다. READ COMMITTED 라 이 SELECT 는 새 스냅샷.
            existing = await db.scalar(
                select(IdempotencyKey).where(
                    IdempotencyKey.user_id == user_id, IdempotencyKey.key == key
                )
            )
            if existing is None or existing.status_code is None or existing.response_body is None:
                # 정상 흐름에선 생기지 않는다(커밋된 행은 응답이 채워져 있음). 방어용.
                raise ConflictException(
                    "같은 Idempotency-Key 요청을 처리하는 중입니다. 잠시 뒤 다시 시도해 주세요.",
                    code="IDEMPOTENCY_KEY_IN_PROGRESS",
                )
            if existing.request_hash != request_hash:
                raise ConflictException(
                    "이 Idempotency-Key 는 다른 요청에 이미 쓰였습니다.",
                    code="IDEMPOTENCY_KEY_REUSED",
                )
            return IdempotentResult(existing.status_code, existing.response_body, replayed=True)

        try:
            async with db.begin_nested():
                result = await work(db)
            status_code = success_status
            body = result.model_dump(mode="json")
        except ApiException as exc:
            if exc.status_code >= 500:
                raise
            # 업무 오류: SAVEPOINT 가 이미 되돌려졌으므로 작업은 반영되지 않은 상태.
            status_code = exc.status_code
            body = error_body(exc.code, exc.message)

        await db.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.id == inserted_id)
            .values(status_code=status_code, response_body=body)
        )

    return IdempotentResult(status_code, body, replayed=False)
