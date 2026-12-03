"""이체 서비스. 원본 규칙: langgraph_mini account/services/transfer.py.

모든 메서드는 이미 열린 트랜잭션(run_idempotent) 안에서 불린다. 순서:
  1) 요청만 보고 할 수 있는 검증(자기 자신 이체) — 아무것도 안 건드림
  2) 관련 계좌를 account_id 정렬 순서로 FOR UPDATE 잠금
  3) 잠근 뒤에 존재 · 소유권 · 조건부 잔액 · 한도 · 잔액 검사 — 하나라도 실패하면 아직 아무것도 안 바뀜
  4) 그제서야 잔액 변경 + transfers + 거래 내역(계좌별 OUT/IN) 기록
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from bank_server.core.exceptions import BadRequestException, ConflictException
from bank_server.core.responses import SuccessResponse
from bank_server.core.timeutil import kst_day_start, kst_today
from bank_server.domains.accounts.models import Account, Transaction, TransactionType
from bank_server.domains.accounts.repository import account_repository
from bank_server.domains.accounts.service import account_not_found, ensure_owner
from bank_server.domains.transfers.models import Transfer, TransferKind, TransferStatus
from bank_server.domains.transfers.repository import transfer_repository
from bank_server.domains.transfers.schemas import (
    SplitTransferCreate,
    SplitTransferItem,
    SplitTransferResponse,
    TransferCreate,
    TransferResponse,
)


def _self_transfer() -> BadRequestException:
    return BadRequestException(
        "출금 계좌와 같은 계좌로는 이체할 수 없습니다.", code="SELF_TRANSFER_NOT_ALLOWED"
    )


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


class TransferService:
    async def transfer(
        self, db: AsyncSession, data: TransferCreate, user_id: str
    ) -> SuccessResponse[TransferResponse]:
        if data.from_account_id == data.to_account_id:
            raise _self_transfer()

        locked = await account_repository.lock_many(db, [data.from_account_id, data.to_account_id])
        from_account = ensure_owner(
            locked.get(data.from_account_id), data.from_account_id, user_id
        )
        to_account = locked.get(data.to_account_id)
        if to_account is None:
            raise account_not_found(data.to_account_id)

        if (
            data.expected_from_balance is not None
            and data.expected_from_balance != from_account.balance
        ):
            raise ConflictException(
                "계산한 뒤로 출금 계좌 잔액이 바뀌었습니다. 다시 계산해 승인받아 주세요.",
                code="BALANCE_CHANGED",
            )

        await self._check_limits(db, from_account, [data.amount])
        self._check_balance(from_account, data.amount)

        transfer = await self._move(db, user_id, from_account, to_account, data.amount, None)
        return SuccessResponse[TransferResponse](
            data=TransferResponse(
                transfer_id=transfer.transfer_id,
                from_account_id=from_account.account_id,
                to_account_id=to_account.account_id,
                amount=transfer.amount,
                status=transfer.status,
                from_balance_after=from_account.balance,
                created_at=transfer.created_at,
            ),
            message="이체가 완료되었습니다.",
        )

    async def transfer_split(
        self, db: AsyncSession, data: SplitTransferCreate, user_id: str
    ) -> SuccessResponse[SplitTransferResponse]:
        """원본 transfer_split: 검증을 전부 끝낸 뒤, 하나도 안 건드린 상태에서 실행.
        받는 계좌가 겹치면 원본처럼 대상마다 한 쌍씩 따로 기록한다."""
        target_ids = [t.account_id for t in data.targets]
        if data.from_account_id in target_ids:
            raise _self_transfer()

        locked = await account_repository.lock_many(db, [data.from_account_id, *target_ids])
        from_account = ensure_owner(
            locked.get(data.from_account_id), data.from_account_id, user_id
        )
        for target_id in target_ids:
            if target_id not in locked:
                raise account_not_found(target_id)

        amounts = [t.amount for t in data.targets]
        total = sum(amounts)
        await self._check_limits(db, from_account, amounts)
        self._check_balance(from_account, total)

        group_id = _new_id("split")
        items: list[SplitTransferItem] = []
        created_at = None
        for target in data.targets:
            transfer = await self._move(
                db, user_id, from_account, locked[target.account_id], target.amount, group_id
            )
            created_at = transfer.created_at
            items.append(
                SplitTransferItem(
                    transfer_id=transfer.transfer_id,
                    to_account_id=target.account_id,
                    amount=target.amount,
                    status=transfer.status,
                )
            )
        return SuccessResponse[SplitTransferResponse](
            data=SplitTransferResponse(
                split_group_id=group_id,
                from_account_id=from_account.account_id,
                total_amount=total,
                from_balance_after=from_account.balance,
                transfers=items,
                created_at=created_at,
            ),
            message=f"{len(items)}개 계좌로 나눠 이체했습니다.",
        )

    async def _check_limits(self, db: AsyncSession, account: Account, amounts: list[int]) -> None:
        """1회 한도는 이체 한 건(분할이면 대상 하나)마다, 1일 한도는 오늘(KST) 보낸 합 + 이번 합."""
        for amount in amounts:
            if amount > account.per_transfer_limit:
                raise BadRequestException(
                    f"1회 이체 한도({account.per_transfer_limit:,}원)를 넘습니다.",
                    code="PER_TRANSFER_LIMIT_EXCEEDED",
                )
        sent_today = await transfer_repository.sum_sent_since(
            db, account.account_id, kst_day_start(kst_today())
        )
        if sent_today + sum(amounts) > account.daily_transfer_limit:
            raise BadRequestException(
                f"1일 이체 한도({account.daily_transfer_limit:,}원)를 넘습니다. "
                f"오늘 이미 {sent_today:,}원을 보냈습니다.",
                code="DAILY_LIMIT_EXCEEDED",
            )

    @staticmethod
    def _check_balance(account: Account, amount: int) -> None:
        if amount > account.balance:
            raise BadRequestException(
                f"잔액이 부족합니다. (잔액 {account.balance:,}원, 필요 {amount:,}원)",
                code="INSUFFICIENT_BALANCE",
            )

    async def _move(
        self,
        db: AsyncSession,
        user_id: str,
        from_account: Account,
        to_account: Account,
        amount: int,
        split_group_id: str | None,
    ) -> Transfer:
        """잠금 · 검증이 끝난 두 계좌 사이에서 돈을 옮기고 기록한다."""
        from_account.balance -= amount
        to_account.balance += amount
        transfer = await transfer_repository.save(
            db,
            Transfer(
                transfer_id=_new_id("tr"),
                user_id=user_id,
                kind=TransferKind.INTERNAL.value,
                status=TransferStatus.COMPLETED.value,
                from_account_id=from_account.account_id,
                to_account_id=to_account.account_id,
                amount=amount,
                split_group_id=split_group_id,
            ),
        )
        account_repository.add_transaction(
            db,
            Transaction(
                account_id=from_account.account_id,
                transaction_type=TransactionType.TRANSFER_OUT.name,
                amount=amount,
                balance_after=from_account.balance,
                counterpart_account_id=to_account.account_id,
                transfer_id=transfer.transfer_id,
            ),
        )
        account_repository.add_transaction(
            db,
            Transaction(
                account_id=to_account.account_id,
                transaction_type=TransactionType.TRANSFER_IN.name,
                amount=amount,
                balance_after=to_account.balance,
                counterpart_account_id=from_account.account_id,
                transfer_id=transfer.transfer_id,
            ),
        )
        await db.flush()
        await db.refresh(transfer, ["created_at"])
        return transfer


transfer_service = TransferService()
