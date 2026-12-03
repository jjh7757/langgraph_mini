from datetime import date

import pytest

from tests.support import idem

pytestmark = pytest.mark.anyio


async def test_list_unpaid_bills_sorted_by_due_date(client, factory):
    user, headers = await factory.user()
    late = await factory.bill(user, 1_000, date(2030, 3, 1))
    early = await factory.bill(user, 2_000, date(2030, 1, 1))
    await factory.bill(user, 3_000, date(2029, 1, 1), status="PAID")
    other, _ = await factory.user()
    await factory.bill(other, 4_000, date(2030, 1, 1))

    r = await client.get("/v1/bills", params={"status": "unpaid"}, headers=headers)
    assert r.status_code == 200
    assert [b["bill_id"] for b in r.json()["data"]] == [early, late]
    assert r.json()["data"][0]["status_label"] == "미납"
    r = await client.get("/v1/bills", headers=headers)
    assert len(r.json()["data"]) == 3
    r = await client.get("/v1/bills", params={"status": "weird"}, headers=headers)
    assert r.status_code == 422


async def test_pay_bill_and_no_double_payment(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 100_000)
    bill = await factory.bill(user, 45_000, date(2030, 1, 1), name="전기요금")

    r = await client.post(f"/v1/bills/{bill}/pay", json={"account_id": a}, headers=idem(headers))
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["bill"]["status"] == "PAID" and data["balance_after"] == 55_000
    assert data["bill"]["paid_account_id"] == a

    r = await client.post(f"/v1/bills/{bill}/pay", json={"account_id": a}, headers=idem(headers))
    assert r.status_code == 409 and r.json()["error"]["code"] == "BILL_ALREADY_PAID"
    assert await factory.balance(a) == 55_000

    rows = (await client.get(f"/v1/accounts/{a}/transactions", headers=headers)).json()["data"]
    assert [(t["transaction_type"], t["amount"], t["bill_id"]) for t in rows] == [
        ("BILL_PAYMENT", 45_000, bill)
    ]


async def test_pay_bill_insufficient_balance_keeps_unpaid(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 10_000)
    bill = await factory.bill(user, 45_000, date(2030, 1, 1))
    r = await client.post(f"/v1/bills/{bill}/pay", json={"account_id": a}, headers=idem(headers))
    assert r.status_code == 400 and r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    unpaid = (await client.get("/v1/bills", params={"status": "unpaid"}, headers=headers)).json()["data"]
    assert [b["bill_id"] for b in unpaid] == [bill]
    assert await factory.balance(a) == 10_000


async def test_pay_bill_ownership(client, factory):
    user, headers = await factory.user()
    mine = await factory.account(user, 100_000)
    other, _ = await factory.user()
    their_account = await factory.account(other, 100_000)
    their_bill = await factory.bill(other, 1_000, date(2030, 1, 1))
    my_bill = await factory.bill(user, 1_000, date(2030, 1, 1))

    r = await client.post(f"/v1/bills/{their_bill}/pay", json={"account_id": mine}, headers=idem(headers))
    assert r.status_code == 403 and r.json()["error"]["code"] == "BILL_FORBIDDEN"
    r = await client.post(
        f"/v1/bills/{my_bill}/pay", json={"account_id": their_account}, headers=idem(headers)
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "ACCOUNT_FORBIDDEN"
    r = await client.post("/v1/bills/nope/pay", json={"account_id": mine}, headers=idem(headers))
    assert r.status_code == 404 and r.json()["error"]["code"] == "BILL_NOT_FOUND"
    assert await factory.balance(mine) == 100_000 and await factory.balance(their_account) == 100_000


async def test_pay_all_due_date_order_and_skip_insufficient(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 100_000)
    a_bill = await factory.bill(user, 70_000, date(2030, 1, 3))
    b_bill = await factory.bill(user, 50_000, date(2030, 1, 1))
    c_bill = await factory.bill(user, 20_000, date(2030, 1, 5))
    paid = await factory.bill(user, 9_999, date(2029, 12, 1), status="PAID")

    r = await client.post(
        "/v1/bills/pay-all",
        json={"account_id": a, "bill_ids": [a_bill, b_bill, c_bill, paid]},
        headers=idem(headers),
    )
    assert r.status_code == 200
    data = r.json()["data"]
    assert [(x["bill_id"], x["outcome"], x["already_paid"]) for x in data["attempts"]] == [
        (paid, "COMPLETED", True),  # 납기 가장 빠름, 이미 낸 건은 다시 처리하지 않음
        (b_bill, "COMPLETED", False),  # 50,000 → 잔액 50,000
        (a_bill, "FAILED", False),  # 70,000 > 50,000 → 건너뜀
        (c_bill, "COMPLETED", False),  # 20,000 → 잔액 30,000
    ]
    assert data["balance_after"] == 30_000
    assert data["completed_count"] == 3 and data["failed_count"] == 1
    assert await factory.balance(a) == 30_000
    unpaid = (await client.get("/v1/bills", params={"status": "unpaid"}, headers=headers)).json()["data"]
    assert [b["bill_id"] for b in unpaid] == [a_bill]
    rows = (await client.get(f"/v1/accounts/{a}/transactions", headers=headers)).json()["data"]
    assert sorted(t["amount"] for t in rows) == [20_000, 50_000]  # 이미 낸 건 · 실패 건은 기록 없음


async def test_pay_all_without_ids_pays_my_unpaid(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 100_000)
    await factory.bill(user, 10_000, date(2030, 1, 2))
    await factory.bill(user, 20_000, date(2030, 1, 1))
    r = await client.post("/v1/bills/pay-all", json={"account_id": a}, headers=idem(headers))
    assert r.status_code == 200
    assert [x["amount"] for x in r.json()["data"]["attempts"]] == [20_000, 10_000]
    assert await factory.balance(a) == 70_000


async def test_pay_all_validates_everything_first(client, factory):
    user, headers = await factory.user()
    a = await factory.account(user, 100_000)
    mine = await factory.bill(user, 10_000, date(2030, 1, 1))
    other, _ = await factory.user()
    theirs = await factory.bill(other, 10_000, date(2030, 1, 1))
    r = await client.post(
        "/v1/bills/pay-all", json={"account_id": a, "bill_ids": [mine, theirs]}, headers=idem(headers)
    )
    assert r.status_code == 403
    r = await client.post(
        "/v1/bills/pay-all", json={"account_id": a, "bill_ids": [mine, "missing"]}, headers=idem(headers)
    )
    assert r.status_code == 404
    assert await factory.balance(a) == 100_000


async def test_get_bill_detail_owner_only(client, factory):
    """GET /bills/{id} — 2단계 에이전트의 승인 전 소유권 확인용(없음 404 · 남의 것 403)."""
    user, headers = await factory.user()
    mine = await factory.bill(user, 1_000, date(2030, 1, 1))
    other, _ = await factory.user()
    theirs = await factory.bill(other, 2_000, date(2030, 1, 1))

    r = await client.get(f"/v1/bills/{mine}", headers=headers)
    assert r.status_code == 200
    assert (r.json()["data"]["bill_id"], r.json()["data"]["amount"], r.json()["data"]["status"]) == (
        mine,
        1_000,
        "UNPAID",
    )
    r = await client.get(f"/v1/bills/{theirs}", headers=headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "BILL_FORBIDDEN"
    r = await client.get("/v1/bills/nope", headers=headers)
    assert r.status_code == 404 and r.json()["error"]["code"] == "BILL_NOT_FOUND"
    r = await client.get(f"/v1/bills/{mine}")
    assert r.status_code == 401
