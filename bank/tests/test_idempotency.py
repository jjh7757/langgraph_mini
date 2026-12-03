import pytest
from sqlalchemy import func, select

from bank_server.core.database import SessionLocal
from bank_server.core.idempotency import IdempotencyKey
from bank_server.domains.transfers.service import transfer_service
from tests.support import idem

pytestmark = pytest.mark.anyio


async def _key_rows(user_id: str) -> int:
    async with SessionLocal() as db:
        return await db.scalar(
            select(func.count()).select_from(IdempotencyKey).where(IdempotencyKey.user_id == user_id)
        )


async def test_missing_key_400(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 10_000)
    b = await factory.account(user, 0)
    body = {"from_account_id": a, "to_account_id": b, "amount": 100}
    r = await client.post("/v1/transfers", json=body, headers=headers)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    r = await client.post("/v1/transfers", json=body, headers={**headers, "Idempotency-Key": "  "})
    assert r.status_code == 400
    assert await factory.balance(a) == 10_000


async def test_replay_returns_first_response_without_reexecuting(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 10_000)
    b = await factory.account(user, 0)
    h = idem(headers, "replay-key")
    body = {"from_account_id": a, "to_account_id": b, "amount": 1_000}

    first = await client.post("/v1/transfers", json=body, headers=h)
    assert first.status_code == 201
    assert "Idempotent-Replayed" not in first.headers
    # 필드 순서를 바꾸고 기본값(None)을 적어도 같은 요청으로 본다
    second = await client.post(
        "/v1/transfers",
        json={"amount": 1_000, "to_account_id": b, "from_account_id": a, "expected_from_balance": None},
        headers=h,
    )
    assert second.status_code == 201
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json() == first.json()
    assert await factory.balance(a) == 9_000  # 한 번만 출금


async def test_same_key_different_request_409(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 10_000)
    b = await factory.account(user, 0)
    h = idem(headers, "reuse-key")
    await client.post("/v1/transfers", json={"from_account_id": a, "to_account_id": b, "amount": 1_000}, headers=h)
    r = await client.post(
        "/v1/transfers", json={"from_account_id": a, "to_account_id": b, "amount": 2_000}, headers=h
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    # 다른 경로(분할 이체)에 같은 키 → 역시 다른 요청
    r = await client.post(
        "/v1/transfers/split",
        json={"from_account_id": a, "targets": [{"account_id": b, "amount": 1_000}]},
        headers=h,
    )
    assert r.status_code == 409
    assert await factory.balance(a) == 9_000


async def test_business_error_is_stored_and_replayed(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 1_000)
    b = await factory.account(user, 0)
    h = idem(headers, "fail-key")
    body = {"from_account_id": a, "to_account_id": b, "amount": 5_000}
    first = await client.post("/v1/transfers", json=body, headers=h)
    assert first.status_code == 400 and first.json()["error"]["code"] == "INSUFFICIENT_BALANCE"

    # 그 사이 잔액이 충분해져도 같은 키는 처음 응답(실패)을 그대로 돌려줌 — 다시 실행하지 않는다
    c = await factory.account(user, 10_000)
    r = await client.post(
        "/v1/transfers", json={"from_account_id": c, "to_account_id": a, "amount": 9_000}, headers=idem(headers)
    )
    assert r.status_code == 201
    again = await client.post("/v1/transfers", json=body, headers=h)
    assert again.status_code == 400
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json() == first.json()
    assert await factory.balance(a) == 10_000


async def test_server_error_is_not_stored(client, factory, monkeypatch):
    user, headers = await factory.user()
    a = await factory.account(user, 10_000)
    b = await factory.account(user, 0)
    h = idem(headers, "boom-key")
    body = {"from_account_id": a, "to_account_id": b, "amount": 1_000}

    original = transfer_service._move
    calls = {"n": 0}

    async def flaky_move(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            await original(*args, **kwargs)  # 돈을 옮긴 뒤 터짐 → 전부 롤백돼야 함
            raise RuntimeError("boom")
        return await original(*args, **kwargs)

    monkeypatch.setattr(transfer_service, "_move", flaky_move)
    r = await client.post("/v1/transfers", json=body, headers=h)
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert await factory.balance(a) == 10_000 and await factory.balance(b) == 0
    assert await _key_rows(user) == 0  # 키도 롤백 → 재시도 가능

    r = await client.post("/v1/transfers", json=body, headers=h)
    assert r.status_code == 201
    assert "Idempotent-Replayed" not in r.headers
    assert await factory.balance(a) == 9_000


async def test_keys_are_scoped_per_user(client, factory):
    u1, h1 = await factory.user()
    u2, h2 = await factory.user()
    a1 = await factory.account(u1, 10_000)
    a2 = await factory.account(u2, 10_000)
    sink = await factory.account(u1, 0)
    r1 = await client.post(
        "/v1/transfers", json={"from_account_id": a1, "to_account_id": sink, "amount": 100}, headers=idem(h1, "shared")
    )
    r2 = await client.post(
        "/v1/transfers", json={"from_account_id": a2, "to_account_id": sink, "amount": 200}, headers=idem(h2, "shared")
    )
    assert r1.status_code == r2.status_code == 201
    assert "Idempotent-Replayed" not in r2.headers
    assert await factory.balance(sink) == 300


async def test_card_and_bill_mutations_are_idempotent(client, factory):
    from datetime import date

    user, headers = await factory.user()
    a = await factory.account(user, 100_000)
    card = await factory.card(a)
    h = idem(headers, "lock-once")
    r1 = await client.post(f"/v1/cards/{card}/lock", headers=h)
    r2 = await client.post(f"/v1/cards/{card}/lock", headers=h)
    assert r1.status_code == r2.status_code == 200  # 두 번째는 409 CARD_NOT_USABLE 이 아니라 재생
    assert r2.headers["Idempotent-Replayed"] == "true" and r2.json() == r1.json()

    bill = await factory.bill(user, 10_000, date(2030, 1, 1))
    h = idem(headers, "pay-once")
    r1 = await client.post(f"/v1/bills/{bill}/pay", json={"account_id": a}, headers=h)
    r2 = await client.post(f"/v1/bills/{bill}/pay", json={"account_id": a}, headers=h)
    assert r1.status_code == r2.status_code == 200
    assert r2.json() == r1.json()
    assert await factory.balance(a) == 90_000
