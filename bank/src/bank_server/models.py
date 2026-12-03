"""모든 테이블을 Base.metadata 에 등록한다(alembic · 시험에서 import)."""

from bank_server.core.database import Base
from bank_server.core.idempotency import IdempotencyKey
from bank_server.domains.accounts.models import Account, Transaction
from bank_server.domains.bills.models import Bill
from bank_server.domains.cards.models import Card, ReissueRequest
from bank_server.domains.interbank.models import (
    InterbankHubExchange,
    InterbankReceived,
    InterbankStatusEvent,
    InterbankTransfer,
    InternalAccount,
)
from bank_server.domains.transfers.models import Transfer
from bank_server.domains.users.models import User

__all__ = [
    "Base",
    "Account",
    "Bill",
    "Card",
    "IdempotencyKey",
    "InterbankHubExchange",
    "InterbankReceived",
    "InterbankStatusEvent",
    "InterbankTransfer",
    "InternalAccount",
    "ReissueRequest",
    "Transaction",
    "Transfer",
    "User",
]
