import pytest

from bank_server.core.database import engine
from bank_server.seed import SEED_PASSWORD, seed

pytestmark = pytest.mark.anyio


async def test_seed_matches_langgraph_mini_demo_data(client):
    await seed(engine)
    await seed(engine)  # 두 번 돌려도 그대로

    r = await client.post("/v1/users/login", json={"login_id": "demo-user", "password": SEED_PASSWORD})
    assert r.status_code == 200
    headers = {"Authorization": f"Bearer {r.json()['data']['access_token']}"}

    accounts = (await client.get("/v1/accounts", headers=headers)).json()["data"]
    assert [(a["account_id"], a["nickname"], a["balance"]) for a in accounts["accounts"]] == [
        ("demo-acc-1", "생활비", 500_000),
        ("demo-acc-2", "저축", 2_000_000),
    ]
    cards = (await client.get("/v1/cards", headers=headers)).json()["data"]
    assert [(c["card_id"], c["account_id"], c["name"], c["kind"], c["status"]) for c in cards] == [
        ("demo-card-1", "demo-acc-1", "생활비 체크카드", "CHECK", "USABLE")
    ]
    bills = (await client.get("/v1/bills", params={"status": "unpaid"}, headers=headers)).json()["data"]
    assert [(b["bill_id"], b["name"], b["amount"]) for b in bills] == [("demo-bill-1", "전기요금", 45_000)]

    for login_id, account_id, nickname, balance in [
        ("demo-user-2", "demo-acc-3", "김철수", 300_000),
        ("demo-user-3", "demo-acc-4", "이영희", 1_200_000),
    ]:
        r = await client.post("/v1/users/login", json={"login_id": login_id, "password": SEED_PASSWORD})
        h = {"Authorization": f"Bearer {r.json()['data']['access_token']}"}
        got = (await client.get("/v1/accounts", headers=h)).json()["data"]["accounts"]
        assert [(a["account_id"], a["nickname"], a["balance"]) for a in got] == [
            (account_id, nickname, balance)
        ]
