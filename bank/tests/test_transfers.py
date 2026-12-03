import pytest
from sqlalchemy import func, select

from bank_server.core.database import SessionLocal
from bank_server.domains.accounts.models import Transaction
from bank_server.domains.transfers.models import Transfer
from tests.support import idem

pytestmark = pytest.mark.anyio


async def _transactions(account_id: str) -> list[Transaction]:
    async with SessionLocal() as db:
        rows = await db.scalars(
            select(Transaction)
            .where(Transaction.account_id == account_id)
            .order_by(Transaction.transaction_id)
        )
        return list(rows)


async def _post(client, headers, **body):
    return await client.post("/v1/transfers", json=body, headers=idem(headers))


async def test_transfer_to_other_users_account(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 50_000)
    other, _ = await factory.user()
    b = await factory.account(other, 1_000)

    r = await _post(client, headers, from_account_id=a, to_account_id=b, amount=20_000)
    assert r.status_code == 201
    data = r.json()["data"]
    assert data["from_balance_after"] == 30_000
    assert data["status"] == "COMPLETED"
    assert "to_balance_after" not in data  # 받는 쪽 잔액은 내보내지 않음
    assert await factory.balance(a) == 30_000
    assert await factory.balance(b) == 21_000

    out_rows, in_rows = await _transactions(a), await _transactions(b)
    assert [(t.transaction_type, t.amount, t.counterpart_account_id) for t in out_rows] == [
        ("TRANSFER_OUT", 20_000, b)
    ]
    assert [(t.transaction_type, t.amount, t.counterpart_account_id) for t in in_rows] == [
        ("TRANSFER_IN", 20_000, a)
    ]
    assert out_rows[0].transfer_id == in_rows[0].transfer_id == data["transfer_id"]


async def test_insufficient_balance_changes_nothing(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 10_000)
    b = await factory.account(user, 0)
    r = await _post(client, headers, from_account_id=a, to_account_id=b, amount=10_001)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert await factory.balance(a) == 10_000
    assert await factory.balance(b) == 0
    assert await _transactions(a) == [] and await _transactions(b) == []

    # 잔액 전부는 가능(0 원이 남음)
    r = await _post(client, headers, from_account_id=a, to_account_id=b, amount=10_000)
    assert r.status_code == 201 and r.json()["data"]["from_balance_after"] == 0


async def test_self_transfer_400(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 10_000)
    r = await _post(client, headers, from_account_id=a, to_account_id=a, amount=100)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "SELF_TRANSFER_NOT_ALLOWED"


@pytest.mark.parametrize("amount", [0, -1, "100", 1.5, True, None])
async def test_invalid_amount_422(client, factory, amount):
    user, headers = await factory.user()
    a = await factory.account(user, 10_000)
    b = await factory.account(user, 0)
    r = await _post(client, headers, from_account_id=a, to_account_id=b, amount=amount)
    assert r.status_code == 422
    assert await factory.balance(a) == 10_000


async def test_from_account_must_be_mine_403(client, factory):
    _, headers = await factory.user()
    other, _ = await factory.user()
    theirs = await factory.account(other, 10_000)
    target = await factory.account(other, 0)
    r = await _post(client, headers, from_account_id=theirs, to_account_id=target, amount=100)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "ACCOUNT_FORBIDDEN"
    assert await factory.balance(theirs) == 10_000


async def test_unknown_accounts_404(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 10_000)
    r = await _post(client, headers, from_account_id=a, to_account_id="nope", amount=100)
    assert r.status_code == 404 and r.json()["error"]["code"] == "ACCOUNT_NOT_FOUND"
    r = await _post(client, headers, from_account_id="nope", to_account_id=a, amount=100)
    assert r.status_code == 404


async def test_per_transfer_limit(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 100_000, per_transfer_limit=30_000)
    b = await factory.account(user, 0)
    r = await _post(client, headers, from_account_id=a, to_account_id=b, amount=30_001)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "PER_TRANSFER_LIMIT_EXCEEDED"
    r = await _post(client, headers, from_account_id=a, to_account_id=b, amount=30_000)
    assert r.status_code == 201


async def test_daily_limit_counts_todays_transfers(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 100_000, daily_transfer_limit=50_000)
    b = await factory.account(user, 0)
    assert (await _post(client, headers, from_account_id=a, to_account_id=b, amount=30_000)).status_code == 201
    r = await _post(client, headers, from_account_id=a, to_account_id=b, amount=20_001)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "DAILY_LIMIT_EXCEEDED"
    assert (await _post(client, headers, from_account_id=a, to_account_id=b, amount=20_000)).status_code == 201
    # 분할 이체도 같은 1일 한도에 합산된다
    r = await client.post(
        "/v1/transfers/split",
        json={"from_account_id": a, "targets": [{"account_id": b, "amount": 1}]},
        headers=idem(headers),
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "DAILY_LIMIT_EXCEEDED"


async def test_expected_from_balance(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 80_000)
    b = await factory.account(user, 0)
    # 에이전트: "3만 원만 남기고 보내기" → 잔액 80,000 을 보고 50,000 계산
    r = await _post(
        client, headers, from_account_id=a, to_account_id=b, amount=50_000, expected_from_balance=79_000
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BALANCE_CHANGED"
    assert await factory.balance(a) == 80_000

    r = await _post(
        client, headers, from_account_id=a, to_account_id=b, amount=50_000, expected_from_balance=80_000
    )
    assert r.status_code == 201
    assert r.json()["data"]["from_balance_after"] == 30_000


async def test_split_transfer_success(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 100_000)
    b = await factory.account(user, 0)
    other, _ = await factory.user()
    c = await factory.account(other, 0)
    r = await client.post(
        "/v1/transfers/split",
        json={
            "from_account_id": a,
            "targets": [
                {"account_id": b, "amount": 10_000},
                {"account_id": c, "amount": 20_000},
                {"account_id": b, "amount": 5_000},
            ],
        },
        headers=idem(headers),
    )
    assert r.status_code == 201
    data = r.json()["data"]
    assert data["total_amount"] == 35_000 and data["from_balance_after"] == 65_000
    assert [t["to_account_id"] for t in data["transfers"]] == [b, c, b]
    assert await factory.balance(b) == 15_000 and await factory.balance(c) == 20_000
    out_rows = await _transactions(a)
    assert [t.balance_after for t in out_rows] == [90_000, 70_000, 65_000]
    assert len(await _transactions(b)) == 2 and len(await _transactions(c)) == 1
    async with SessionLocal() as db:
        count = await db.scalar(
            select(func.count()).select_from(Transfer).where(Transfer.split_group_id == data["split_group_id"])
        )
    assert count == 3


async def test_split_transfer_all_or_nothing(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 30_000)
    b = await factory.account(user, 0)
    c = await factory.account(user, 0)

    async def split(targets):
        return await client.post(
            "/v1/transfers/split",
            json={"from_account_id": a, "targets": targets},
            headers=idem(headers),
        )

    # 대상 하나가 없음 → 404, 아무것도 안 바뀜
    r = await split([{"account_id": b, "amount": 1_000}, {"account_id": "missing", "amount": 1_000}])
    assert r.status_code == 404
    # 합계가 잔액보다 큼 → 400, 앞 대상도 안 받음
    r = await split([{"account_id": b, "amount": 20_000}, {"account_id": c, "amount": 10_001}])
    assert r.status_code == 400 and r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    # 금액 하나가 0 → 422
    r = await split([{"account_id": b, "amount": 1_000}, {"account_id": c, "amount": 0}])
    assert r.status_code == 422
    # 출금 계좌가 대상에 섞임 → 400
    r = await split([{"account_id": b, "amount": 1_000}, {"account_id": a, "amount": 1_000}])
    assert r.status_code == 400 and r.json()["error"]["code"] == "SELF_TRANSFER_NOT_ALLOWED"
    # 빈 목록 → 422
    assert (await split([])).status_code == 422

    assert await factory.balance(a) == 30_000
    assert await factory.balance(b) == 0 and await factory.balance(c) == 0
    assert await _transactions(a) == []


async def test_transfer_requires_auth(client):
    r = await client.post(
        "/v1/transfers",
        json={"from_account_id": "a", "to_account_id": "b", "amount": 1},
        headers={"Idempotency-Key": "k"},
    )
    assert r.status_code == 401


# ── 6단계: 같은 은행 계좌번호 수취 조회 ──────────────────────────────────────


async def test_same_bank_inquiry_gives_name_and_id_by_number_only(client, factory):
    from bank_server.domains.accounts.models import Account

    me, headers = await factory.user("데모")
    other, _ = await factory.user("김철수")
    target = await factory.account(other, 300_000)
    async with SessionLocal() as db:
        number = await db.scalar(select(Account.account_number).where(Account.account_id == target))

    r = await client.post("/v1/transfers/inquiry", json={"to_account": number}, headers=headers)
    assert r.status_code == 200
    assert r.json()["data"] == {"account_id": target, "account_number": number, "holder_name": "김철수"}
    assert "balance" not in r.json()["data"]  # 남의 잔액은 주지 않음

    r = await client.post("/v1/transfers/inquiry", json={"to_account": "901-9999-99"}, headers=headers)
    assert r.status_code == 404 and r.json()["error"]["code"] == "ACCOUNT_NOT_FOUND"
    r = await client.post("/v1/transfers/inquiry", json={"to_account": "철수"}, headers=headers)
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_ACCOUNT_NUMBER"
    r = await client.post("/v1/transfers/inquiry", json={"to_account": number})
    assert r.status_code == 401
