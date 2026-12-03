"""시험 전용 엔드포인트(/v1/_test/*) — 기본 앱에는 없고, 켠 앱에서만 시나리오 S0~S6 를 만든다.

시나리오 값은 langgraph_mini evals/harness.py 의 snapshot(build_env("Sx")) 와 같아야 한다.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from bank_server.core.database import engine
from bank_server.main import app as default_app
from bank_server.main import create_app

pytestmark = pytest.mark.anyio


@pytest.fixture
async def test_client(_database):
    transport = ASGITransport(app=create_app(enable_test_endpoints=True), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
        # 다른 시험이 시드 데이터를 기대할 수 있어 기본 상태로 돌려 둔다.
        await ac.post("/v1/_test/reset", json={"scenario": "S0"})
    await engine.dispose()


async def test_test_endpoints_are_off_by_default(client):
    assert all(not getattr(r, "path", "").startswith("/v1/_test") for r in default_app.routes)
    r = await client.post("/v1/_test/reset", json={"scenario": "S0"})
    assert r.status_code == 404
    r = await client.get("/v1/_test/snapshot")
    assert r.status_code == 404


async def _reset(client: AsyncClient, scenario: str) -> dict:
    r = await client.post("/v1/_test/reset", json={"scenario": scenario})
    assert r.status_code == 200, r.text
    r = await client.get("/v1/_test/snapshot")
    assert r.status_code == 200, r.text
    return r.json()["data"]


BASE_ACCOUNTS = {"demo-acc-1": 500_000, "demo-acc-2": 2_000_000, "demo-acc-3": 300_000, "demo-acc-4": 1_200_000}


async def test_reset_scenarios_match_agent_harness(test_client):
    s0 = await _reset(test_client, "S0")
    assert s0 == {
        "accounts": BASE_ACCOUNTS,
        "cards": {"demo-card-1": "사용가능"},
        "bills": {"demo-bill-1": "미납"},
        "reissue_by_card": {"demo-card-1": []},
    }
    assert (await _reset(test_client, "S1"))["cards"] == {"demo-card-1": "분실정지"}
    s2 = await _reset(test_client, "S2")
    assert s2["cards"] == {"demo-card-1": "분실정지"}
    assert s2["reissue_by_card"] == {
        "demo-card-1": [{"request_id": "reissue-1", "delivery_address": "집", "status": "접수"}]
    }
    assert (await _reset(test_client, "S3"))["accounts"] == {**BASE_ACCOUNTS, "demo-acc-5": 300_000}
    s4 = await _reset(test_client, "S4")
    assert s4["bills"] == {"demo-bill-1": "납부완료"} and s4["accounts"] == BASE_ACCOUNTS
    assert (await _reset(test_client, "S6"))["cards"] == {"demo-card-1": "일시잠금"}


async def test_reset_clears_previous_changes_and_s5_transactions(test_client):
    await _reset(test_client, "S3")
    login = await test_client.post(
        "/v1/users/login", json={"login_id": "demo-user", "password": "demo-pass-1234"}
    )
    headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}
    r = await test_client.post(
        "/v1/transfers",
        json={"from_account_id": "demo-acc-1", "to_account_id": "demo-acc-2", "amount": 1_000},
        headers={**headers, "Idempotency-Key": "k-1"},
    )
    assert r.status_code == 201

    s5 = await _reset(test_client, "S5")
    assert s5["accounts"] == BASE_ACCOUNTS  # 이체 · demo-acc-5 가 사라짐
    # 토큰은 reset 뒤에도 쓸 수 있다(같은 user_id 로 다시 만들어짐). 멱등 키도 지워져 새로 쓸 수 있다.
    r = await test_client.get("/v1/accounts/demo-acc-1/transactions", headers=headers)
    assert [(t["transaction_type"], t["amount"]) for t in r.json()["data"]] == [
        ("TRANSFER_OUT", 200_000),
        ("TRANSFER_OUT", 30_000),
    ]
    r = await test_client.post(
        "/v1/transfers",
        json={"from_account_id": "demo-acc-1", "to_account_id": "demo-acc-2", "amount": 2_000},
        headers={**headers, "Idempotency-Key": "k-1"},
    )
    assert r.status_code == 201 and r.headers.get("Idempotent-Replayed") is None


async def test_reset_rejects_unknown_scenario_and_snapshot_owner(test_client):
    r = await test_client.post("/v1/_test/reset", json={"scenario": "S9"})
    assert r.status_code == 422
    await _reset(test_client, "S0")
    r = await test_client.get("/v1/_test/snapshot", params={"bills_owner_id": "demo-user-2"})
    assert r.json()["data"]["bills"] == {}
