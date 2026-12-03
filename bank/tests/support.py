"""시험 공용 픽스처 · 도우미(conftest.py 가 불러 씀). 시험은 실제 PostgreSQL 로 돈다.

TEST_DATABASE_URL(기본: 이 컴퓨터의 시험 전용 클러스터 127.0.0.1:55432/bank_test)에 붙지 못하면
이 폴더의 시험은 전부 건너뛴다(langgraph_mini 루트 시험과 같은 방식).
세션 시작 때 public 스키마를 비우고 alembic upgrade head 로 만든다 — 마이그레이션도 같이 검증.
"""

import asyncio
import os
import uuid
from datetime import date
from pathlib import Path

import pytest

DEFAULT_TEST_DATABASE_URL = "postgresql+asyncpg://postgres@127.0.0.1:55432/bank_test"
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)

# 앱을 import 하기 전에 설정을 넣는다.
os.environ["BANK_DATABASE_URL"] = TEST_DATABASE_URL
os.environ.setdefault("BANK_JWT_SECRET_KEY", "test-secret-key-test-secret-key-0000")

import asyncpg  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import insert  # noqa: E402

from bank_server.core.database import SessionLocal, engine  # noqa: E402
from bank_server.core.security import create_access_token  # noqa: E402
from bank_server.domains.accounts.models import Account  # noqa: E402
from bank_server.domains.bills.models import Bill  # noqa: E402
from bank_server.domains.cards.models import Card  # noqa: E402
from bank_server.domains.users.models import User  # noqa: E402
from bank_server.main import app  # noqa: E402

BANK_DIR = Path(__file__).resolve().parents[1]


def _plain_dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


async def _prepare_database() -> str | None:
    """bank_test 가 없으면 만들고 public 스키마를 비운다. 붙지 못하면 이유를 돌려준다."""
    dsn = _plain_dsn(TEST_DATABASE_URL)
    db_name = dsn.rsplit("/", 1)[1].split("?", 1)[0]
    admin_dsn = dsn.rsplit("/", 1)[0] + "/postgres"
    try:
        admin = await asyncpg.connect(admin_dsn, timeout=5)
    except (OSError, asyncpg.PostgresError) as exc:
        return f"{TEST_DATABASE_URL} 에 붙지 못함: {exc!r}"
    try:
        if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", db_name):
            await admin.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await admin.close()
    conn = await asyncpg.connect(dsn, timeout=5)
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    finally:
        await conn.close()
    return None


@pytest.fixture(scope="session")
def _database():
    reason = asyncio.run(_prepare_database())
    if reason:
        pytest.skip(reason)
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(BANK_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BANK_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    cfg.attributes["configure_logging"] = False
    command.upgrade(cfg, "head")
    yield


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client(_database):
    # raise_app_exceptions=False: 5xx 도 예외 대신 응답으로 받아 상태 코드를 검사한다.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    # 시험마다 이벤트 루프가 다를 수 있어 풀의 연결을 닫아 둔다.
    await engine.dispose()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def idem(headers: dict[str, str], key: str | None = None) -> dict[str, str]:
    return {**headers, "Idempotency-Key": key or uuid.uuid4().hex}


class Factory:
    """시험 데이터를 DB 에 바로 넣는다(API 로 만들 수 없는 계좌 · 카드 · 청구서)."""

    async def user(self, name: str = "시험 사용자") -> tuple[str, dict[str, str]]:
        user_id = new_id("u")
        async with SessionLocal() as db, db.begin():
            await db.execute(
                insert(User).values(
                    user_id=user_id, login_id=user_id, hashed_password="x", name=name
                )
            )
        return user_id, {"Authorization": f"Bearer {create_access_token(user_id)}"}

    async def account(self, user_id: str, balance: int, **extra) -> str:
        account_id = new_id("acc")
        async with SessionLocal() as db, db.begin():
            await db.execute(
                insert(Account).values(
                    account_id=account_id,
                    user_id=user_id,
                    nickname=extra.pop("nickname", account_id[-12:]),
                    balance=balance,
                    **extra,
                )
            )
        return account_id

    async def card(self, account_id: str, status: str = "USABLE") -> str:
        card_id = new_id("card")
        async with SessionLocal() as db, db.begin():
            await db.execute(
                insert(Card).values(
                    card_id=card_id, account_id=account_id, name="시험 카드", kind="CHECK", status=status
                )
            )
        return card_id

    async def bill(
        self, user_id: str, amount: int, due_date: date, status: str = "UNPAID", name: str = "청구"
    ) -> str:
        bill_id = new_id("bill")
        async with SessionLocal() as db, db.begin():
            await db.execute(
                insert(Bill).values(
                    bill_id=bill_id,
                    user_id=user_id,
                    name=name,
                    amount=amount,
                    due_date=due_date,
                    status=status,
                )
            )
        return bill_id

    async def balance(self, account_id: str) -> int:
        async with SessionLocal() as db:
            account = await db.get(Account, account_id)
            return account.balance


@pytest.fixture
def factory(client) -> Factory:
    return Factory()
