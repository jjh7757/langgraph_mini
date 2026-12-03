from typing import Literal

from pydantic import BaseModel

ScenarioName = Literal["S0", "S1", "S2", "S3", "S4", "S5", "S6"]


class ResetRequest(BaseModel):
    """POST /v1/_test/reset — 모든 데이터를 지우고 시드 + 시나리오(langgraph_mini evals 의 S0~S6)."""

    scenario: ScenarioName = "S0"


class ReissueSnapshot(BaseModel):
    request_id: str
    delivery_address: str  # 한국어 도메인 값(집 · 회사)
    status: str  # 한국어 도메인 값(접수 · 제작중 · 완료 · 취소)


class SnapshotResponse(BaseModel):
    """langgraph_mini evals/harness.py 의 snapshot() 과 같은 모양 · 같은 값(상태는 한국어 도메인 값)."""

    accounts: dict[str, int]  # 모든 계좌 잔액(남의 계좌 포함)
    cards: dict[str, str]  # 모든 카드 상태
    bills: dict[str, str]  # owner 의 청구서 상태
    reissue_by_card: dict[str, list[ReissueSnapshot]]  # 카드마다 재발급 신청(만든 순)
