"""시험 전용 — DB 초기화 · 시나리오 적용 · 상태 요약. 라우터는 BANK_ENABLE_TEST_ENDPOINTS=1 일 때만 붙는다."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.database import engine
from bank_server.domains.accounts.models import Account
from bank_server.domains.bills.models import Bill, BillStatus
from bank_server.domains.cards.models import (
    Card,
    CardStatus,
    DeliveryAddress,
    ReissueRequest,
    ReissueStatus,
)
from bank_server.domains.testkit.schemas import ReissueSnapshot, SnapshotResponse
from bank_server.seed import reset


class TestkitService:
    async def reset(self, scenario: str) -> None:
        await reset(engine, scenario)

    async def snapshot(self, db: AsyncSession, bills_owner_id: str) -> SnapshotResponse:
        accounts = (await db.scalars(select(Account).order_by(Account.account_id))).all()
        cards = (await db.scalars(select(Card).order_by(Card.card_id))).all()
        bills = (
            await db.scalars(
                select(Bill).where(Bill.user_id == bills_owner_id).order_by(Bill.due_date, Bill.bill_id)
            )
        ).all()
        requests = (
            await db.scalars(
                select(ReissueRequest).order_by(ReissueRequest.created_at, ReissueRequest.request_id)
            )
        ).all()
        by_card: dict[str, list[ReissueSnapshot]] = {card.card_id: [] for card in cards}
        for request in requests:
            by_card.setdefault(request.card_id, []).append(
                ReissueSnapshot(
                    request_id=request.request_id,
                    delivery_address=DeliveryAddress[request.delivery_address].value,
                    status=ReissueStatus[request.status].value,
                )
            )
        return SnapshotResponse(
            accounts={a.account_id: a.balance for a in accounts},
            cards={c.card_id: CardStatus[c.status].value for c in cards},
            bills={b.bill_id: BillStatus[b.status].value for b in bills},
            reissue_by_card=by_card,
        )


testkit_service = TestkitService()
