"""카드 서비스. 원본 규칙: langgraph_mini card/domain.py · card/services/{status,reissue}.py.

상태 전이(원본 Card 메서드와 같음):
  lock        USABLE → LOCKED            (LOCKED · LOST 면 409 CARD_NOT_USABLE)
  unlock      LOCKED → USABLE            (USABLE · LOST 면 409 CARD_NOT_LOCKED)
  report-lost USABLE · LOCKED → LOST     (이미 LOST 면 409 CARD_ALREADY_LOST)
  reissue     LOST 에서만, 취소 안 된 신청이 없을 때만(409 CARD_NOT_LOST / REISSUE_REQUEST_ALREADY_EXISTS)
재발급 신청의 배송지 변경 · 취소는 RECEIVED 일 때만(409 REISSUE_REQUEST_NOT_MODIFIABLE).
상태가 바뀌는 메서드는 대상 행을 FOR UPDATE 로 잠근 뒤 검사한다.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.exceptions import ConflictException, ForbiddenException, NotFoundException
from bank_server.core.responses import SuccessResponse
from bank_server.domains.cards.models import Card, CardStatus, ReissueRequest, ReissueStatus
from bank_server.domains.cards.repository import card_repository, reissue_request_repository
from bank_server.domains.cards.schemas import (
    CardResponse,
    ReissueCreate,
    ReissueRequestResponse,
    ReissueUpdate,
)


async def _ensure_card_owner(db: AsyncSession, card: Card | None, card_id: str, user_id: str) -> Card:
    if card is None:
        raise NotFoundException(f"카드를 찾을 수 없습니다: {card_id}", code="CARD_NOT_FOUND")
    if await card_repository.owner_of(db, card) != user_id:
        raise ForbiddenException(f"본인 카드가 아닙니다: {card_id}", code="CARD_FORBIDDEN")
    return card


async def _ensure_request_owner(
    db: AsyncSession, request: ReissueRequest | None, request_id: str, user_id: str
) -> ReissueRequest:
    if request is None:
        raise NotFoundException(
            f"재발급 신청을 찾을 수 없습니다: {request_id}", code="REISSUE_REQUEST_NOT_FOUND"
        )
    card = await card_repository.find_by_id(db, request.card_id)
    if card is None or await card_repository.owner_of(db, card) != user_id:
        raise ForbiddenException(
            f"본인 카드의 재발급 신청이 아닙니다: {request_id}", code="REISSUE_REQUEST_FORBIDDEN"
        )
    return request


def _not_modifiable(request: ReissueRequest) -> ConflictException:
    return ConflictException(
        f"카드 제작이 시작됐거나 끝난(또는 취소된) 신청이라 바꿀 수 없습니다. "
        f"(상태: {ReissueStatus[request.status].value})",
        code="REISSUE_REQUEST_NOT_MODIFIABLE",
    )


class CardService:
    # ── 조회 ──
    async def get_my_cards(self, db: AsyncSession, user_id: str) -> list[CardResponse]:
        return [CardResponse.from_model(c) for c in await card_repository.find_by_user_id(db, user_id)]

    async def get_card(self, db: AsyncSession, card_id: str, user_id: str) -> CardResponse:
        card = await _ensure_card_owner(
            db, await card_repository.find_by_id(db, card_id), card_id, user_id
        )
        return CardResponse.from_model(card)

    async def get_reissue_requests_by_card(
        self, db: AsyncSession, card_id: str, user_id: str
    ) -> list[ReissueRequestResponse]:
        await _ensure_card_owner(db, await card_repository.find_by_id(db, card_id), card_id, user_id)
        rows = await reissue_request_repository.find_by_card_id(db, card_id)
        return [ReissueRequestResponse.from_model(r) for r in rows]

    async def get_reissue_request(
        self, db: AsyncSession, request_id: str, user_id: str
    ) -> ReissueRequestResponse:
        request = await _ensure_request_owner(
            db, await reissue_request_repository.find_by_id(db, request_id), request_id, user_id
        )
        return ReissueRequestResponse.from_model(request)

    # ── 상태 변경(트랜잭션 안에서 불림) ──
    async def lock(self, db: AsyncSession, card_id: str, user_id: str) -> SuccessResponse[CardResponse]:
        card = await self._lock_owned(db, card_id, user_id)
        if card.status != CardStatus.USABLE.name:
            raise ConflictException(
                f"사용가능 상태의 카드만 일시 잠글 수 있습니다. (현재: {CardStatus[card.status].value})",
                code="CARD_NOT_USABLE",
            )
        return await self._set_status(db, card, CardStatus.LOCKED, "카드를 일시 잠갔습니다.")

    async def unlock(self, db: AsyncSession, card_id: str, user_id: str) -> SuccessResponse[CardResponse]:
        card = await self._lock_owned(db, card_id, user_id)
        if card.status != CardStatus.LOCKED.name:
            raise ConflictException(
                "일시잠금 상태의 카드만 잠금 해제할 수 있습니다. 분실정지 카드는 재발급을 신청해야 합니다. "
                f"(현재: {CardStatus[card.status].value})",
                code="CARD_NOT_LOCKED",
            )
        return await self._set_status(db, card, CardStatus.USABLE, "카드 잠금을 해제했습니다.")

    async def report_lost(
        self, db: AsyncSession, card_id: str, user_id: str
    ) -> SuccessResponse[CardResponse]:
        card = await self._lock_owned(db, card_id, user_id)
        if card.status == CardStatus.LOST.name:
            raise ConflictException("이미 분실정지된 카드입니다.", code="CARD_ALREADY_LOST")
        return await self._set_status(db, card, CardStatus.LOST, "카드를 분실정지했습니다.")

    async def request_reissue(
        self, db: AsyncSession, card_id: str, user_id: str, data: ReissueCreate
    ) -> SuccessResponse[ReissueRequestResponse]:
        """원본 request_reissue: LOST 카드만, 취소 안 된 신청이 이미 있으면 거절. 카드 상태는 그대로."""
        card = await self._lock_owned(db, card_id, user_id)
        if card.status != CardStatus.LOST.name:
            raise ConflictException(
                f"분실정지된 카드만 재발급을 신청할 수 있습니다. (현재: {CardStatus[card.status].value})",
                code="CARD_NOT_LOST",
            )
        existing = await reissue_request_repository.find_active_by_card_id(db, card_id)
        if existing is not None:
            raise ConflictException(
                f"이미 재발급 신청이 있습니다: {existing.request_id} "
                f"(상태: {ReissueStatus[existing.status].value})",
                code="REISSUE_REQUEST_ALREADY_EXISTS",
            )
        request = await reissue_request_repository.save(
            db,
            ReissueRequest(
                request_id=f"reissue-{uuid.uuid4().hex}",
                card_id=card_id,
                delivery_address=data.delivery_address,
                status=ReissueStatus.RECEIVED.name,
            ),
        )
        return SuccessResponse[ReissueRequestResponse](
            data=ReissueRequestResponse.from_model(request), message="재발급을 신청했습니다."
        )

    async def change_delivery_address(
        self, db: AsyncSession, request_id: str, user_id: str, data: ReissueUpdate
    ) -> SuccessResponse[ReissueRequestResponse]:
        request = await self._lock_owned_request(db, request_id, user_id)
        if request.status != ReissueStatus.RECEIVED.name:
            raise _not_modifiable(request)
        request.delivery_address = data.delivery_address
        await db.flush()
        await db.refresh(request)
        return SuccessResponse[ReissueRequestResponse](
            data=ReissueRequestResponse.from_model(request), message="배송지를 바꿨습니다."
        )

    async def cancel_reissue_request(
        self, db: AsyncSession, request_id: str, user_id: str
    ) -> SuccessResponse[ReissueRequestResponse]:
        request = await self._lock_owned_request(db, request_id, user_id)
        if request.status != ReissueStatus.RECEIVED.name:
            raise _not_modifiable(request)
        request.status = ReissueStatus.CANCELLED.name
        await db.flush()
        await db.refresh(request)
        return SuccessResponse[ReissueRequestResponse](
            data=ReissueRequestResponse.from_model(request), message="재발급 신청을 취소했습니다."
        )

    # ── 내부 ──
    async def _lock_owned(self, db: AsyncSession, card_id: str, user_id: str) -> Card:
        return await _ensure_card_owner(db, await card_repository.lock(db, card_id), card_id, user_id)

    async def _lock_owned_request(
        self, db: AsyncSession, request_id: str, user_id: str
    ) -> ReissueRequest:
        return await _ensure_request_owner(
            db, await reissue_request_repository.lock(db, request_id), request_id, user_id
        )

    async def _set_status(
        self, db: AsyncSession, card: Card, status: CardStatus, message: str
    ) -> SuccessResponse[CardResponse]:
        card.status = status.name
        await db.flush()
        return SuccessResponse[CardResponse](data=CardResponse.from_model(card), message=message)


card_service = CardService()
