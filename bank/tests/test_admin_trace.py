"""운영자 추적 API(5단계, D5) — GET /v1/admin/trace/{idempotency_key}, 관리자 토큰(X-Admin-Token).

같은 은행 이체(멱등 기록 → 이체 행 → 거래 내역 두 줄), 다른 은행 이체(완료 · 처리 중 → 완료: 상태 변화 ·
허브 호출 원문 · 서명 헤더, API 키는 가림), 토큰 없음 401 · 틀림 403 · 설정 없음 403.
"""

import pytest
from pydantic import SecretStr

from bank_server.core.config import get_settings
from bank_server.domains.interbank import signing
from bank_server.domains.interbank.service import interbank_service
from tests.support import idem
from tests.test_interbank_send import BANK_PUB, HUB_PUB, body, fake_hub  # noqa: F401  (fake_hub 픽스처)

pytestmark = pytest.mark.anyio
TOKEN = "admin-token-for-tests-" + "x" * 16


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_token", SecretStr(TOKEN))
    return {"X-Admin-Token": TOKEN}


async def test_token_required_and_checked(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_token", None)
    r = await client.get("/v1/admin/trace/k1")
    assert r.status_code == 401 and r.json()["error"]["code"] == "ADMIN_TOKEN_REQUIRED"
    r = await client.get("/v1/admin/trace/k1", headers={"X-Admin-Token": "anything"})
    assert r.status_code == 403  # 서버에 토큰이 없으면 꺼짐
    monkeypatch.setattr(get_settings(), "admin_token", SecretStr(TOKEN))
    r = await client.get("/v1/admin/trace/k1", headers={"X-Admin-Token": "wrong"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "ADMIN_TOKEN_INVALID"
    r = await client.get("/v1/admin/trace/k1", headers={"X-Admin-Token": TOKEN})
    assert r.status_code == 404 and r.json()["error"]["code"] == "TRACE_NOT_FOUND"


async def test_user_jwt_is_not_admin(client, factory, admin):
    _, headers = await factory.user()
    r = await client.get("/v1/admin/trace/k1", headers=headers)
    assert r.status_code == 401


async def test_internal_transfer_trace(client, factory, admin):
    user_id, headers = await factory.user()
    a = await factory.account(user_id, 100_000)
    b = await factory.account(user_id, 0)
    key = "call_internal_1"
    r = await client.post("/v1/transfers", json={"from_account_id": a, "to_account_id": b, "amount": 30_000},
                          headers=idem(headers, key))
    assert r.status_code in (200, 201), r.text
    trace = (await client.get(f"/v1/admin/trace/{key}", headers=admin)).json()
    assert trace["idempotency_key"] == key and len(trace["idempotency"]) == 1
    row = trace["idempotency"][0]
    assert row["user_id"] == user_id and row["status_code"] == r.status_code and len(row["request_hash"]) == 64
    assert [t["amount"] for t in trace["transfers"]] == [30_000] and trace["interbank_transfers"] == []
    assert sorted((t["account_id"], t["type"]) for t in trace["transactions"]) == sorted(
        [(a, "TRANSFER_OUT"), (b, "TRANSFER_IN")]
    )


async def test_interbank_completed_trace_has_signed_raw_exchange(client, factory, admin, fake_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    key = "call_interbank_ok"
    r = await client.post("/v1/interbank/transfers", json=body(account), headers=idem(headers, key))
    assert r.status_code == 200, r.text
    tid = r.json()["data"]["transfer_id"]
    trace = (await client.get(f"/v1/admin/trace/{key}", headers=admin)).json()
    [ib] = trace["interbank_transfers"]
    assert ib["transfer_id"] == tid and ib["status"] == "COMPLETED" and ib["holder_name"] == "김철수"
    assert [(e["from"], e["to"]) for e in ib["status_events"]] == [(None, "SENDING"), ("SENDING", "COMPLETED")]
    [ex] = ib["hub_exchanges"]
    assert ex["method"] == "POST" and ex["path"] == "/v1/transfers" and ex["response_status"] == 200
    assert ex["verified"] is True and tid in ex["request_body"] and '"COMPLETED"' in ex["response_body"]
    assert ex["request_headers"]["X-Api-Key"] != "chk_test" and "가림" in ex["request_headers"]["X-Api-Key"]
    # 남긴 원문으로 서명을 다시 검증할 수 있다(요청 · 응답 모두)
    rh, sh = ex["request_headers"], ex["response_headers"]
    assert signing.verify_request(BANK_PUB, rh["X-Timestamp"], "POST", "/v1/transfers",
                                  ex["request_body"].encode(), rh["X-Signature"])
    assert signing.verify_response(HUB_PUB, sh["x-response-timestamp"], 200, rh["X-Signature"],
                                   ex["response_body"].encode(), sh["x-response-signature"])
    assert [t["type"] for t in trace["transactions"]] == ["TRANSFER_OUT"]
    assert trace["suspense_account"]["code"] == "INTERBANK_SUSPENSE"


async def test_interbank_pending_then_completed_trace(client, factory, admin, fake_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    key = "call_interbank_slow"
    r = await client.post("/v1/interbank/transfers", json=body(account, "110-123-0003"), headers=idem(headers, key))
    assert r.status_code == 202
    tid = r.json()["data"]["transfer_id"]
    fake_hub.resolve(tid)
    await interbank_service.check(tid)
    [ib] = (await client.get(f"/v1/admin/trace/{key}", headers=admin)).json()["interbank_transfers"]
    assert [(e["from"], e["to"]) for e in ib["status_events"]] == [
        (None, "SENDING"), ("SENDING", "PENDING"), ("PENDING", "COMPLETED"),
    ]
    assert [(x["method"], x["response_status"]) for x in ib["hub_exchanges"]] == [("POST", 202), ("GET", 200)]
