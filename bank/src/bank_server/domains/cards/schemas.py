from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from bank_server.domains.cards.models import (
    Card,
    CardKind,
    CardStatus,
    DeliveryAddress,
    ReissueRequest,
    ReissueStatus,
)

DeliveryAddressName = Literal["HOME", "WORK"]


class CardResponse(BaseModel):
    card_id: str
    account_id: str
    name: str
    kind: Literal["CREDIT", "CHECK"]
    kind_label: str
    status: Literal["USABLE", "LOCKED", "LOST"]
    status_label: str

    @classmethod
    def from_model(cls, card: Card) -> "CardResponse":
        return cls(
            card_id=card.card_id,
            account_id=card.account_id,
            name=card.name,
            kind=card.kind,
            kind_label=CardKind[card.kind].value,
            status=card.status,
            status_label=CardStatus[card.status].value,
        )


class ReissueCreate(BaseModel):
    """POST /cards/{id}/reissue. 배송지 HOME(집) · WORK(회사)."""

    delivery_address: DeliveryAddressName


class ReissueUpdate(BaseModel):
    """PATCH /reissue-requests/{id} — 배송지 변경(접수 상태일 때만)."""

    delivery_address: DeliveryAddressName


class ReissueRequestResponse(BaseModel):
    request_id: str
    card_id: str
    delivery_address: DeliveryAddressName
    delivery_address_label: str
    status: Literal["RECEIVED", "IN_PRODUCTION", "COMPLETED", "CANCELLED"]
    status_label: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, request: ReissueRequest) -> "ReissueRequestResponse":
        return cls(
            request_id=request.request_id,
            card_id=request.card_id,
            delivery_address=request.delivery_address,
            delivery_address_label=DeliveryAddress[request.delivery_address].value,
            status=request.status,
            status_label=ReissueStatus[request.status].value,
            created_at=request.created_at,
            updated_at=request.updated_at,
        )
