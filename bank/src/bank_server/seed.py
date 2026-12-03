"""시드 데이터: langgraph_mini src/langgraph_mini/agent/demo_data.py 와 같은 id · 이름 · 잔액.

    uv run python -m bank_server.seed

이미 있는 행은 건드리지 않는다(ON CONFLICT DO NOTHING) — 여러 번 돌려도 된다.
비밀번호는 시험용 값(SEED_PASSWORD). 실제 서비스 비밀번호가 아니다.
"""

import asyncio
from datetime import timedelta

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from bank_server.core.security import hash_password
from bank_server.core.timeutil import kst_today
from bank_server.domains.accounts.models import Account
from bank_server.domains.bills.models import Bill
from bank_server.domains.cards.models import Card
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
                .values(account_id=account_id, user_id=user_id, nickname=nickname, balance=balance)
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


async def _main() -> None:
    from bank_server.core.database import engine

    try:
        await seed(engine)
    finally:
        await engine.dispose()
    print("시드 완료:", ", ".join(a[0] for a in ACCOUNTS))


if __name__ == "__main__":
    asyncio.run(_main())
