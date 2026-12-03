from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.domains.accounts.models import Account
from bank_server.domains.cards.models import Card, ReissueRequest, ReissueStatus


class CardRepository:
    async def find_by_id(self, db: AsyncSession, card_id: str) -> Card | None:
        return await db.get(Card, card_id)

    async def lock(self, db: AsyncSession, card_id: str) -> Card | None:
        return await db.scalar(
            select(Card)
            .where(Card.card_id == card_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def find_by_user_id(self, db: AsyncSession, user_id: str) -> list[Card]:
        rows = await db.scalars(
            select(Card)
            .join(Account, Account.account_id == Card.account_id)
            .where(Account.user_id == user_id)
            .order_by(Card.card_id)
        )
        return list(rows)

    async def owner_of(self, db: AsyncSession, card: Card) -> str | None:
        return await db.scalar(select(Account.user_id).where(Account.account_id == card.account_id))


class ReissueRequestRepository:
    async def save(self, db: AsyncSession, request: ReissueRequest) -> ReissueRequest:
        db.add(request)
        await db.flush()
        await db.refresh(request)
        return request

    async def find_by_id(self, db: AsyncSession, request_id: str) -> ReissueRequest | None:
        return await db.get(ReissueRequest, request_id)

    async def lock(self, db: AsyncSession, request_id: str) -> ReissueRequest | None:
        return await db.scalar(
            select(ReissueRequest)
            .where(ReissueRequest.request_id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def find_by_card_id(self, db: AsyncSession, card_id: str) -> list[ReissueRequest]:
        rows = await db.scalars(
            select(ReissueRequest)
            .where(ReissueRequest.card_id == card_id)
            .order_by(ReissueRequest.created_at, ReissueRequest.request_id)
        )
        return list(rows)

    async def find_active_by_card_id(self, db: AsyncSession, card_id: str) -> ReissueRequest | None:
        return await db.scalar(
            select(ReissueRequest).where(
                ReissueRequest.card_id == card_id,
                ReissueRequest.status != ReissueStatus.CANCELLED.name,
            )
        )


card_repository = CardRepository()
reissue_request_repository = ReissueRequestRepository()
