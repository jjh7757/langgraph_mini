import pytest

from tests.support import idem

pytestmark = pytest.mark.anyio


async def test_my_accounts_and_total(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 1000)
    b = await factory.account(user, 2500)
    other, _ = await factory.user()
    await factory.account(other, 9999)

    r = await client.get("/v1/accounts", headers=headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert sorted(x["account_id"] for x in data["accounts"]) == sorted([a, b])
    assert data["total_balance"] == 3500


async def test_get_account_owner_only(client, factory):
    user, headers = await factory.user()
    mine = await factory.account(user, 1000)
    other, _ = await factory.user()
    theirs = await factory.account(other, 1000)

    r = await client.get(f"/v1/accounts/{mine}", headers=headers)
    assert r.status_code == 200 and r.json()["data"]["balance"] == 1000

    r = await client.get(f"/v1/accounts/{theirs}", headers=headers)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "ACCOUNT_FORBIDDEN"

    r = await client.get(f"/v1/accounts/{theirs}/transactions", headers=headers)
    assert r.status_code == 403

    r = await client.get("/v1/accounts/no-such-account", headers=headers)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "ACCOUNT_NOT_FOUND"


async def test_accounts_require_auth(client):
    assert (await client.get("/v1/accounts")).status_code == 401


async def test_transactions_filter_and_order(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 100_000)
    b = await factory.account(user, 0)
    for amount in (1_000, 5_000, 20_000):
        r = await client.post(
            "/v1/transfers",
            json={"from_account_id": a, "to_account_id": b, "amount": amount},
            headers=idem(headers),
        )
        assert r.status_code == 201

    r = await client.get(f"/v1/accounts/{a}/transactions", headers=headers)
    rows = r.json()["data"]
    assert [x["amount"] for x in rows] == [20_000, 5_000, 1_000]  # 최근 순
    assert all(x["transaction_type"] == "TRANSFER_OUT" for x in rows)
    assert rows[0]["transaction_type_label"] == "이체출금"
    assert rows[0]["balance_after"] == 74_000

    r = await client.get(
        f"/v1/accounts/{a}/transactions",
        params={"min_amount": 2_000, "max_amount": 10_000},
        headers=headers,
    )
    assert [x["amount"] for x in r.json()["data"]] == [5_000]

    r = await client.get(
        f"/v1/accounts/{b}/transactions", params={"transaction_type": "TRANSFER_OUT"}, headers=headers
    )
    assert r.json()["data"] == []
    r = await client.get(
        f"/v1/accounts/{b}/transactions",
        params={"transaction_type": "TRANSFER_IN", "start_date": "2000-01-01", "end_date": "2999-12-31"},
        headers=headers,
    )
    assert len(r.json()["data"]) == 3
    r = await client.get(
        f"/v1/accounts/{b}/transactions", params={"end_date": "2000-01-01"}, headers=headers
    )
    assert r.json()["data"] == []


async def test_rename_account(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 0, nickname="생활비")
    await factory.account(user, 0, nickname="저축")

    r = await client.patch(f"/v1/accounts/{a}", json={"nickname": "  여행  "}, headers=idem(headers))
    assert r.status_code == 200
    assert r.json()["data"]["nickname"] == "여행"

    r = await client.patch(f"/v1/accounts/{a}", json={"nickname": "저축"}, headers=idem(headers))
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "DUPLICATE_NICKNAME"

    # 자기 자신과 같은 별명은 중복이 아님
    r = await client.patch(f"/v1/accounts/{a}", json={"nickname": "여행"}, headers=idem(headers))
    assert r.status_code == 200

    r = await client.patch(f"/v1/accounts/{a}", json={"nickname": "   "}, headers=idem(headers))
    assert r.status_code == 422
    r = await client.patch(f"/v1/accounts/{a}", json={"nickname": "가" * 21}, headers=idem(headers))
    assert r.status_code == 422


async def test_rename_other_users_account_403(client, factory):
    _, headers = await factory.user()
    other, _ = await factory.user()
    theirs = await factory.account(other, 0)
    r = await client.patch(f"/v1/accounts/{theirs}", json={"nickname": "내꺼"}, headers=idem(headers))
    assert r.status_code == 403


async def test_rename_requires_idempotency_key(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 0)
    r = await client.patch(f"/v1/accounts/{a}", json={"nickname": "새이름"}, headers=headers)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
