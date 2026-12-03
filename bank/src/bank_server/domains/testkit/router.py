"""시험 전용 엔드포인트(/v1/_test/*). main.create_app 이 BANK_ENABLE_TEST_ENDPOINTS=1 일 때만 붙인다.

인증 없이 DB 전체를 지우므로 운영에서는 절대 켜지 않는다(bank/README.md "시험 전용 엔드포인트").
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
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
