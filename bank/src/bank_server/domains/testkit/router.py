"""시험 전용 엔드포인트(/v1/_test/*). main.create_app 이 BANK_ENABLE_TEST_ENDPOINTS=1 일 때만 붙인다.

인증 없이 DB 전체를 지우므로 운영에서는 절대 켜지 않는다(bank/README.md "시험 전용 엔드포인트").
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.database import get_db
from bank_server.core.responses import SuccessResponse, error_responses
from bank_server.domains.testkit.schemas import ResetRequest, SnapshotResponse
from bank_server.domains.testkit.service import testkit_service

router = APIRouter(prefix="/_test", tags=["test-only"], responses=error_responses(422))


@router.post("/reset", response_model=SuccessResponse[dict[str, str]])
async def reset(data: ResetRequest):
    await testkit_service.reset(data.scenario)
    return SuccessResponse[dict[str, str]](
        data={"scenario": data.scenario}, message="시험 데이터를 초기화했습니다."
    )


@router.get("/snapshot", response_model=SuccessResponse[SnapshotResponse])
async def snapshot(
    db: Annotated[AsyncSession, Depends(get_db)],
    bills_owner_id: Annotated[str, Query(min_length=1, max_length=64)] = "demo-user",
):
    return SuccessResponse[SnapshotResponse](
        data=await testkit_service.snapshot(db, bills_owner_id)
    )


# ── 3단계: 다른 은행 이체 확인 작업 조종 · 장부 요약(시험 전용) ─────────────────────


class WorkerToggle(BaseModel):
    enabled: bool


@router.post("/interbank/worker", response_model=SuccessResponse[dict[str, bool]])
async def toggle_interbank_worker(data: WorkerToggle):
    """확인 작업을 멈추거나(enabled=false) 다시 켠다. 시험이 PENDING 상태를 붙잡아 두고 볼 때."""
    from bank_server.domains.interbank.worker import interbank_worker

    if data.enabled:
        interbank_worker.start()
    else:
        interbank_worker.pause()
    return SuccessResponse[dict[str, bool]](data={"running": interbank_worker.running})


@router.post("/interbank/run-once", response_model=SuccessResponse[dict[str, int]])
async def run_interbank_worker_once(include_all_sending: bool = False):
    """확인 작업 한 바퀴를 지금 바로(처리한 이체 수)."""
    from bank_server.domains.interbank.worker import interbank_worker

    done = await interbank_worker.run_once(include_all_sending=include_all_sending)
    return SuccessResponse[dict[str, int]](data={"processed": done})


@router.get("/interbank/ledger", response_model=SuccessResponse[dict])
async def interbank_ledger(db: Annotated[AsyncSession, Depends(get_db)]):
    """돈의 합 확인용: 사용자 계좌 합 · 중간 계정 · 보낸 이체(상태별 건수 · 합) · 받은 입금 합."""
    from sqlalchemy import func, select

    from bank_server.domains.accounts.models import Account
    from bank_server.domains.interbank.models import (
        SUSPENSE_CODE,
        InterbankReceived,
        InterbankTransfer,
        InternalAccount,
    )

    user_total = await db.scalar(select(func.coalesce(func.sum(Account.balance), 0)))
    suspense = await db.scalar(select(InternalAccount.balance).where(InternalAccount.code == SUSPENSE_CODE))
    sent_rows = await db.execute(
        select(InterbankTransfer.status, func.count(), func.coalesce(func.sum(InterbankTransfer.amount), 0)).group_by(
            InterbankTransfer.status
        )
    )
    received = await db.execute(
        select(func.count(), func.coalesce(func.sum(InterbankReceived.amount), 0)).select_from(InterbankReceived)
    )
    received_count, received_total = received.one()
    return SuccessResponse[dict](
        data={
            "user_total": int(user_total or 0),
            "suspense": int(suspense or 0),
            "sent": {status: {"count": int(count), "amount": int(amount)} for status, count, amount in sent_rows},
            "received": {"count": int(received_count), "amount": int(received_total)},
        }
    )
