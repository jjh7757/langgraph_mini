"""시드 데이터: langgraph_mini src/langgraph_mini/agent/demo_data.py 와 같은 id · 이름 · 잔액.

    uv run python -m bank_server.seed

이미 있는 행은 건드리지 않는다(ON CONFLICT DO NOTHING) — 여러 번 돌려도 된다.
비밀번호는 시험용 값(SEED_PASSWORD). 실제 서비스 비밀번호가 아니다.

평가 시나리오 S0~S6(`SCENARIOS`, `reset`)은 langgraph_mini `evals/harness.py` 의 `_seed_s0` …
`_seed_s6` 와 같은 상태를 만든다. 시험 전용 엔드포인트 `POST /v1/_test/reset` 이 쓴다.
"""

import asyncio
from datetime import timedelta

from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from bank_server.core.security import hash_password
from bank_server.core.timeutil import kst_today
import bank_server.models  # noqa: F401  reset 의 TRUNCATE 가 모든 테이블을 알도록 등록
from bank_server.core.database import Base
from bank_server.domains.accounts.models import Account, Transaction
from bank_server.domains.bills.models import Bill
from bank_server.domains.cards.models import Card, ReissueRequest
from bank_server.domains.interbank.models import SUSPENSE_CODE, SUSPENSE_NAME, InternalAccount
from bank_server.domains.users.models import User

SEED_PASSWORD = "demo-pass-1234"  # 시드 사용자 공통 시험용 비밀번호(README 에 적음)

# (user_id = login_id, 이름)
USERS = [
    ("demo-user", "데모 사용자"),
    ("demo-user-2", "김철수"),
    ("demo-user-3", "이영희"),
]
# demo_data.py: demo-acc-1 생활비 500,000 / demo-acc-2 저축 2,000,000 (demo-user)
#               demo-acc-3 김철수 300,000 (demo-user-2) / demo-acc-4 이영희 1,200,000 (demo-user-3)
ACCOUNTS = [
    ("demo-acc-1", "demo-user", "생활비", 500_000),
    ("demo-acc-2", "demo-user", "저축", 2_000_000),
    ("demo-acc-3", "demo-user-2", "김철수", 300_000),
    ("demo-acc-4", "demo-user-3", "이영희", 1_200_000),
]
# 계좌번호(허브 · 다른 은행이 쓰는 식별자, 3단계). alembic 0002 의 SEED_ACCOUNT_NUMBERS 와 같은 값.
ACCOUNT_NUMBERS = {
    "demo-acc-1": "901-0001-01",
    "demo-acc-2": "901-0001-02",
    "demo-acc-3": "901-0002-01",
    "demo-acc-4": "901-0003-01",
    "demo-acc-5": "901-0001-03",
}
CARDS = [("demo-card-1", "demo-acc-1", "생활비 체크카드", "CHECK")]
# 납기는 demo_data.py 처럼 "오늘 + 10일"(시드를 돌린 날 기준, 한국 날짜)
BILLS = [("demo-bill-1", "demo-user", "전기요금", 45_000, 10)]


async def seed(engine: AsyncEngine) -> None:
    hashed = hash_password(SEED_PASSWORD)
    today = kst_today()
    async with engine.begin() as conn:
        for user_id, name in USERS:
            await conn.execute(
                insert(User)
                .values(user_id=user_id, login_id=user_id, hashed_password=hashed, name=name)
                .on_conflict_do_nothing()
            )
        for account_id, user_id, nickname, balance in ACCOUNTS:
            await conn.execute(
                insert(Account)
                .values(
                    account_id=account_id,
                    account_number=ACCOUNT_NUMBERS[account_id],
                    user_id=user_id,
                    nickname=nickname,
                    balance=balance,
                )
                .on_conflict_do_nothing()
            )
        # 은행 내부 계정(사용자에게 안 보임): 타행 송금 중간 계정
        await conn.execute(
            insert(InternalAccount)
            .values(code=SUSPENSE_CODE, name=SUSPENSE_NAME, balance=0)
            .on_conflict_do_nothing()
        )
        for card_id, account_id, name, kind in CARDS:
            await conn.execute(
                insert(Card)
                .values(card_id=card_id, account_id=account_id, name=name, kind=kind, status="USABLE")
                .on_conflict_do_nothing()
            )
        for bill_id, user_id, name, amount, due_in_days in BILLS:
            await conn.execute(
                insert(Bill)
                .values(
                    bill_id=bill_id,
                    user_id=user_id,
                    name=name,
                    amount=amount,
                    due_date=today + timedelta(days=due_in_days),
                    status="UNPAID",
                )
                .on_conflict_do_nothing()
            )


# ── 평가 시나리오(langgraph_mini evals/harness.py 의 S0~S6 와 같은 상태) ──────────────

DEMO_USER = "demo-user"
DEMO_CARD = "demo-card-1"
DEMO_BILL = "demo-bill-1"
ACC_LIFE = "demo-acc-1"
ACC_SAVE = "demo-acc-2"


async def _s0(conn: AsyncConnection) -> None:
    """기본 데모 데이터 그대로."""


async def _s1(conn: AsyncConnection) -> None:
    """생활비 카드 분실정지."""
    await conn.execute(update(Card).where(Card.card_id == DEMO_CARD).values(status="LOST"))


async def _s2(conn: AsyncConnection) -> None:
    """S1 + 재발급 신청 reissue-1(집, 접수)."""
    await _s1(conn)
    await conn.execute(
        insert(ReissueRequest).values(
            request_id="reissue-1", card_id=DEMO_CARD, delivery_address="HOME", status="RECEIVED"
        )
    )


async def _s3(conn: AsyncConnection) -> None:
    """데모 사용자 세 번째 계좌 demo-acc-5 여행 자금 300,000."""
    await conn.execute(
        insert(Account).values(
            account_id="demo-acc-5",
            account_number=ACCOUNT_NUMBERS["demo-acc-5"],
            user_id=DEMO_USER,
            nickname="여행 자금",
            balance=300_000,
        )
    )


async def _s4(conn: AsyncConnection) -> None:
    """전기요금 납부완료(원본 시드처럼 잔액은 건드리지 않고 상태만)."""
    await conn.execute(
        update(Bill).where(Bill.bill_id == DEMO_BILL).values(status="PAID", paid_at=text("now()"))
    )


async def _s5(conn: AsyncConnection) -> None:
    """생활비 계좌 이체출금 내역 30,000 · 200,000(원본 시드처럼 잔액은 그대로, 내역만)."""
    for amount in (30_000, 200_000):
        await conn.execute(
            insert(Transaction).values(
                account_id=ACC_LIFE,
                transaction_type="TRANSFER_OUT",
                amount=amount,
                balance_after=500_000,
                counterpart_account_id=ACC_SAVE,
            )
        )


async def _s6(conn: AsyncConnection) -> None:
    """생활비 카드 일시잠금."""
    await conn.execute(update(Card).where(Card.card_id == DEMO_CARD).values(status="LOCKED"))


SCENARIOS = {"S0": _s0, "S1": _s1, "S2": _s2, "S3": _s3, "S4": _s4, "S5": _s5, "S6": _s6}


async def reset(engine: AsyncEngine, scenario: str) -> None:
    """모든 테이블을 비우고 시드 + 시나리오를 넣는다(시험 · 평가 전용 — 데이터가 전부 지워진다)."""
    if scenario not in SCENARIOS:
        raise ValueError(f"알 수 없는 시나리오: {scenario}")
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    await seed(engine)
    async with engine.begin() as conn:
        await SCENARIOS[scenario](conn)


async def _main() -> None:
    from bank_server.core.database import engine

    try:
        await seed(engine)
    finally:
        await engine.dispose()
    print("시드 완료:", ", ".join(a[0] for a in ACCOUNTS))


if __name__ == "__main__":
    asyncio.run(_main())
