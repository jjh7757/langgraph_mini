"""허브 → 은행 A API(SPEC 4절): 허브 서명 검증 · 응답 서명 · 입금 멱등(같은 ID 동시 요청 포함).

허브 키는 SPEC 2.3 의 예시 키(검증 전용 공개 값)를 시험 설정에만 넣는다(SPEC 7절 7 "동시 중복 요청" 시험 방법).
"""

import asyncio
import json
import uuid

import pytest

from bank_server.core.config import get_settings
from bank_server.domains.interbank import signing
from tests.support import new_id

BANK_KEY, BANK_PUB = "D7frsUqSl9ZuC+7EpHfY1+w6+dAlWqg8vuHVtZfdpg4=", "gxCDPKbN/rIXKDJgn4GZh5JY7I65Cwbk3A/mJjTtPzY="
HUB_KEY, HUB_PUB = "cycR/h4ydSTPkBGuRFO340cDtdAdwrXQjKC4N1GPgtQ=", "yZdBWoR7swp/3CQvh4c58oahhbjxVeaxWWtqmqwDXdo="

pytestmark = pytest.mark.anyio


@pytest.fixture
def hub_keys(monkeypatch):
    from pydantic import SecretStr

    settings = get_settings()
    monkeypatch.setattr(settings, "signing_key", SecretStr(BANK_KEY))
    monkeypatch.setattr(settings, "hub_public_key", HUB_PUB)


def hub_request(method: str, path: str, payload: dict | None = None, *, key: str = HUB_KEY, bank_code: str = "000"):
    """허브가 부르는 것처럼: PATH 는 base_url 뒤 부분(/receive 등), 본문은 보내는 바이트 그대로."""
    body = signing.dumps(payload) if payload is not None else b""
    headers = {"X-Bank-Code": bank_code, "Content-Type": "application/json",
               **signing.sign_request(key, method, path, body)}
    return {"method": method, "url": "/interbank" + path, "content": body, "headers": headers}


async def send(client, req):
    res = await client.request(req["method"], req["url"], content=req["content"], headers=req["headers"])
    return res


def assert_signed(res, req):
    assert signing.verify_response(
        BANK_PUB, res.headers.get("x-response-timestamp"), res.status_code, req["headers"]["X-Signature"],
        res.content, res.headers.get("x-response-signature"),
    ), "응답 서명이 맞지 않음"


async def _account(factory, balance=0, name="받는사람"):
    user_id, _ = await factory.user(name)
    account_id = await factory.account(user_id, balance)
    from sqlalchemy import select

    from bank_server.core.database import SessionLocal
    from bank_server.domains.accounts.models import Account

    async with SessionLocal() as db:
        number = await db.scalar(select(Account.account_number).where(Account.account_id == account_id))
    return account_id, number


def receive_body(tid: str, to_account: str, amount: int = 1000) -> dict:
    return {"transfer_id": tid, "from_bank": "902", "from_bank_name": "SimBank", "from_account": "902-TEST-0001",
            "to_account": to_account, "amount": amount, "sender_name": "ClearingHub 시험", "memo": "셀프 시험"}


async def test_inquiry_returns_holder_and_signs_response(client, factory, hub_keys):
    _, number = await _account(factory, name="김영희")
    req = hub_request("POST", "/inquiry", {"account_num": number})
    res = await send(client, req)
    assert res.status_code == 200 and res.json() == {"holder_name": "김영희"}
    assert_signed(res, req)

    req = hub_request("POST", "/inquiry", {"account_num": "000-000-000000"})  # 허브 ping 과 같은 요청
    res = await send(client, req)
    assert res.status_code == 404 and res.json()["error"] == "ACCOUNT_NOT_FOUND"
    assert_signed(res, req)


async def test_bad_hub_signature_is_401_and_still_signed(client, factory, hub_keys):
    _, number = await _account(factory)
    req = hub_request("POST", "/receive", receive_body(str(uuid.uuid4()), number), key=BANK_KEY)  # 허브 키가 아님
    res = await send(client, req)
    assert res.status_code == 401 and res.json()["error"] == "SIGNATURE_INVALID"
    assert_signed(res, req)
    req = hub_request("POST", "/inquiry", {"account_num": number}, bank_code="902")
    res = await send(client, req)
    assert res.status_code == 401 and res.json()["error"] == "UNAUTHORIZED"
    assert_signed(res, req)


async def test_receive_once_then_same_id_does_not_deposit_again(client, factory, hub_keys):
    account_id, number = await _account(factory, balance=500)
    tid = str(uuid.uuid4())
    for _ in range(3):  # 처음 + 재전송 두 번
        req = hub_request("POST", "/receive", receive_body(tid, number, 7000))
        res = await send(client, req)
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "COMPLETED" and res.json()["transfer_id"] == tid
        assert res.json()["holder_name"] == "받는사람"
        assert_signed(res, req)
    assert await factory.balance(account_id) == 7500

    req = hub_request("GET", f"/receive/{tid}")
    res = await send(client, req)
    assert res.status_code == 200 and res.json()["status"] == "COMPLETED" and res.json()["received_at"].endswith("Z")
    assert_signed(res, req)


async def test_receive_unknown_account_is_404_and_not_stored(client, hub_keys):
    tid = str(uuid.uuid4())
    req = hub_request("POST", "/receive", receive_body(tid, "999-999-999999"))
    res = await send(client, req)
    assert res.status_code == 404 and res.json() == {
        "error": "ACCOUNT_NOT_FOUND", "message": "받는 계좌를 찾을 수 없습니다", "transfer_id": tid}
    assert_signed(res, req)
    req = hub_request("GET", f"/receive/{tid}")
    res = await send(client, req)
    assert res.status_code == 404 and res.json()["error"] == "TRANSFER_NOT_FOUND"


async def test_receive_validation_error_is_422_spec_format(client, factory, hub_keys):
    _, number = await _account(factory)
    body = receive_body(str(uuid.uuid4()), number)
    body["amount"] = "1000"  # 문자열 금액
    req = hub_request("POST", "/receive", body)
    res = await send(client, req)
    assert res.status_code == 422 and res.json()["error"] == "VALIDATION_ERROR"
    assert_signed(res, req)


async def test_same_id_concurrently_deposits_once_and_never_4xx(client, factory, hub_keys):
    """SPEC 7절 7: 같은 transfer_id 를 동시에 보내도 입금 1번, 응답은 200 또는 5xx(4xx 없음)."""
    for _ in range(5):
        account_id, number = await _account(factory, balance=0)
        tid = str(uuid.uuid4())
        reqs = [hub_request("POST", "/receive", receive_body(tid, number, 1000)) for _ in range(10)]
        responses = await asyncio.gather(*(send(client, r) for r in reqs))
        codes = [r.status_code for r in responses]
        assert all(c == 200 or c >= 500 for c in codes), codes
        assert await factory.balance(account_id) == 1000


async def test_not_configured_is_503(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "signing_key", None)
    res = await client.post("/interbank/inquiry", content=json.dumps({"account_num": new_id("x")}))
    assert res.status_code == 503
