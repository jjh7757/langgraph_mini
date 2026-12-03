"""다른 은행으로 보내기(SPEC 6절) — 가짜 허브(httpx MockTransport)로 상태 넘어감 · 되돌림 규칙 · 멱등 · 동시성.

실제 로컬 허브 + SimBank 와 붙는 시험은 langgraph_mini 루트의 tests/test_bank_hub.py(BANK_HUB_TEST=1).
"""

import asyncio
import json
import uuid

import httpx
import pytest
from sqlalchemy import select

from bank_server.core.database import SessionLocal
from bank_server.domains.accounts.models import Account
from bank_server.domains.interbank import signing
from bank_server.domains.interbank.hub_client import hub
from bank_server.domains.interbank.models import SUSPENSE_CODE, InterbankTransfer, InternalAccount
from bank_server.domains.interbank.service import interbank_service
from tests.support import idem

BANK_KEY, BANK_PUB = "D7frsUqSl9ZuC+7EpHfY1+w6+dAlWqg8vuHVtZfdpg4=", "gxCDPKbN/rIXKDJgn4GZh5JY7I65Cwbk3A/mJjTtPzY="
HUB_KEY, HUB_PUB = "cycR/h4ydSTPkBGuRFO340cDtdAdwrXQjKC4N1GPgtQ=", "yZdBWoR7swp/3CQvh4c58oahhbjxVeaxWWtqmqwDXdo="

pytestmark = pytest.mark.anyio


class FakeHub:
    """허브 3.2 · 3.3 · 3.4 흉내. 받는 계좌 끝자리: 0001 완료, 0002 계좌 없음(FAILED), 0003 지연(202 PENDING).
    faults: 다음 POST /v1/transfers 에 줄 장애 — "503_before"(처리 안 하고 503), "503_after"(처리하고 503)."""

    def __init__(self) -> None:
        self.transfers: dict[str, dict] = {}
        self.deposits: dict[str, int] = {}
        self.posts: list[str] = []
        self.inquiries: list[str] = []  # 6단계: 받는 사람 조회로 허브에 물은 계좌번호
        self.faults: list[str] = []
        self.holder = "김철수"

    def resolve(self, tid: str, status: str = "COMPLETED") -> None:
        self.transfers[tid]["status"] = status
        if status == "COMPLETED":
            self.deposits[tid] = 1

    def _signed(self, request: httpx.Request, status: int, payload: dict) -> httpx.Response:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json",
                   **signing.sign_response(HUB_KEY, status, request.headers.get("x-signature", ""), body)}
        return httpx.Response(status, content=body, headers=headers)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert signing.verify_request(BANK_PUB, request.headers["x-timestamp"], request.method, path,
                                      request.content, request.headers["x-signature"]), "은행 요청 서명이 틀림"
        assert request.headers["x-bank-code"] == "901" and request.headers["x-api-key"] == "chk_test"
        if path == "/v1/inquiry":
            data = json.loads(request.content)
            self.inquiries.append(data["to_account"])
            if data["to_account"].endswith("0002"):
                return self._signed(request, 404, {"error": "ACCOUNT_NOT_FOUND", "message": "받는 계좌를 찾을 수 없습니다"})
            return self._signed(request, 200, {**data, "holder_name": self.holder})
        if path == "/v1/transfers" and request.method == "POST":
            data = json.loads(request.content)
            tid = data["transfer_id"]
            self.posts.append(tid)
            fault = self.faults.pop(0) if self.faults else None
            if fault == "503_before":
                return httpx.Response(503, text="<html>bad gateway</html>")
            if tid not in self.transfers:  # 처음: 받는 은행 동작
                suffix = data["to_account"][-4:]
                if suffix == "0002":
                    return self._signed(request, 404, {"error": "ACCOUNT_NOT_FOUND", "message": "받는 계좌를 찾을 수 없습니다",
                                                       "transfer_id": tid, "status": "FAILED"})
                status = "PENDING" if suffix == "0003" else "COMPLETED"
                self.transfers[tid] = {**data, "status": status}
                if status == "COMPLETED":
                    self.deposits[tid] = self.deposits.get(tid, 0) + 1
            if fault == "503_after":
                return httpx.Response(503, text="")
            return self._reply(request, tid)
        if path.startswith("/v1/transfers/") and request.method == "GET":
            tid = path.rsplit("/", 1)[1]
            if tid not in self.transfers:
                return self._signed(request, 404, {"error": "TRANSFER_NOT_FOUND", "message": "없음", "transfer_id": tid})
            t = self.transfers[tid]
            return self._signed(request, 200, {"transfer_id": tid, "status": t["status"], "holder_name": self.holder,
                                               "to_bank": t["to_bank"], "amount": t["amount"],
                                               "fail_code": None, "fail_message": None})
        return self._signed(request, 404, {"error": "NOT_FOUND", "message": path})

    def _reply(self, request, tid):
        t = self.transfers[tid]
        if t["status"] == "COMPLETED":
            return self._signed(request, 200, {"transfer_id": tid, "status": "COMPLETED", "holder_name": self.holder,
                                               "finished_at": "2026-12-03T00:00:00Z"})
        return self._signed(request, 202, {"transfer_id": tid, "status": "PENDING"})


@pytest.fixture
def fake_hub():
    fake = FakeHub()
    hub.override(url="http://hub.test", api_key="chk_test", signing_key=BANK_KEY, hub_public_key=HUB_PUB,
                 bank_code="901", timeout=5.0, transport=httpx.MockTransport(fake.handler))
    yield fake
    hub.reset()


async def suspense_balance() -> int:
    async with SessionLocal() as db:
        return await db.scalar(select(InternalAccount.balance).where(InternalAccount.code == SUSPENSE_CODE))


async def transfer_row(tid: str) -> InterbankTransfer:
    async with SessionLocal() as db:
        return await db.get(InterbankTransfer, tid)


def body(account_id: str, to_account: str = "110-123-0001", amount: int = 50_000, holder: str = "김철수") -> dict:
    return {"from_account_id": account_id, "to_bank": "902", "to_account": to_account, "amount": amount,
            "expected_holder_name": holder, "memo": "생활비"}


async def test_inquiry_and_same_bank(client, factory, fake_hub):
    _, headers = await factory.user()
    r = await client.post("/v1/interbank/inquiry", json={"to_bank": "902", "to_account": "110-123-0001"}, headers=headers)
    assert r.status_code == 200 and r.json()["data"]["holder_name"] == "김철수"
    r = await client.post("/v1/interbank/inquiry", json={"to_bank": "902", "to_account": "110-123-0002"}, headers=headers)
    assert r.status_code == 404 and r.json()["error"]["code"] == "RECIPIENT_NOT_FOUND"
    r = await client.post("/v1/interbank/inquiry", json={"to_bank": "901", "to_account": "x"}, headers=headers)
    assert r.status_code == 400 and r.json()["error"]["code"] == "SAME_BANK"


async def test_inquiry_rejects_malformed_account_before_asking_hub(client, factory, fake_hub):
    """6단계: 계좌번호 형식이 틀리면 422 — 허브 · 받는 은행에 묻지 않는다(가짜 은행이 아무 번호에나 이름을 주는 것에
    기대지 않음). 보내기도 같은 조회를 거치므로 같은 422, 돈은 안 움직인다."""
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    for bad in ("철수", "12345", "110--123-0001", "abc-123-4567", "1" * 21):
        r = await client.post("/v1/interbank/inquiry", json={"to_bank": "902", "to_account": bad}, headers=headers)
        assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_ACCOUNT_NUMBER", bad
    r = await client.post("/v1/interbank/transfers", json=body(account, to_account="철수"), headers=idem(headers))
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_ACCOUNT_NUMBER"
    assert fake_hub.posts == [] and fake_hub.inquiries == [] and await factory.balance(account) == 100_000
    r = await client.post("/v1/interbank/inquiry", json={"to_bank": "902", "to_account": "110 123 0001"}, headers=headers)
    assert r.status_code == 200


async def test_completed_moves_money_out_once(client, factory, fake_hub):
    user_id, headers = await factory.user("홍길동")
    account = await factory.account(user_id, 100_000)
    before = await suspense_balance()
    r = await client.post("/v1/interbank/transfers", json=body(account), headers=idem(headers))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "COMPLETED" and data["holder_name"] == "김철수" and data["refunded"] is False
    assert uuid.UUID(data["transfer_id"]).version == 4 and data["transfer_id"] == data["transfer_id"].lower()
    assert await factory.balance(account) == 50_000
    assert await suspense_balance() == before
    assert fake_hub.deposits == {data["transfer_id"]: 1}
    sent = fake_hub.transfers[data["transfer_id"]]
    assert sent["sender_name"] == "홍길동" and sent["from_account"].startswith("901-")

    r = await client.get(f"/v1/interbank/transfers/{data['transfer_id']}", headers=headers)
    assert r.status_code == 200 and r.json()["data"]["status"] == "COMPLETED"
    _, other = await factory.user()
    r = await client.get(f"/v1/interbank/transfers/{data['transfer_id']}", headers=other)
    assert r.status_code == 403


async def test_failed_refunds_and_says_why(client, factory, fake_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    before = await suspense_balance()
    r = await client.post("/v1/interbank/transfers", json=body(account, "110-123-0002"), headers=idem(headers))
    # 수취 조회에서 이미 404 → 돈은 안 움직임
    assert r.status_code == 404 and r.json()["error"]["code"] == "RECIPIENT_NOT_FOUND"
    assert await factory.balance(account) == 100_000

    # 조회는 통과했는데 보낼 때 받는 은행이 거절한 경우(허브 본문 status FAILED) → 되돌림
    fake_hub.holder = "김철수"
    orig = fake_hub.handler

    def inquiry_ok(request):
        if request.url.path == "/v1/inquiry":
            data = json.loads(request.content)
            return fake_hub._signed(request, 200, {**data, "holder_name": "김철수"})
        return orig(request)

    hub._transport = httpx.MockTransport(inquiry_ok)
    r = await client.post("/v1/interbank/transfers", json=body(account, "110-123-0002"), headers=idem(headers))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "FAILED" and data["refunded"] is True and data["fail_code"] == "ACCOUNT_NOT_FOUND"
    assert await factory.balance(account) == 100_000
    assert await suspense_balance() == before
    r = await client.get(f"/v1/accounts/{account}/transactions", headers=headers)
    kinds = sorted(t["transaction_type"] for t in r.json()["data"])
    assert kinds == ["TRANSFER_IN", "TRANSFER_OUT"]  # 출금 + 되돌림


async def test_pending_is_not_refunded_and_worker_finishes_it(client, factory, fake_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    before = await suspense_balance()
    r = await client.post("/v1/interbank/transfers", json=body(account, "110-123-0003"), headers=idem(headers))
    assert r.status_code == 202, r.text
    data = r.json()["data"]
    assert data["status"] == "PENDING" and data["status_label"] == "처리 중" and data["refunded"] is False
    tid = data["transfer_id"]
    assert await factory.balance(account) == 50_000 and await suspense_balance() == before + 50_000

    await interbank_service.check(tid)  # 허브도 아직 PENDING → 그대로
    assert (await transfer_row(tid)).status == "PENDING"
    fake_hub.resolve(tid)
    await interbank_service.check(tid)
    row = await transfer_row(tid)
    assert row.status == "COMPLETED" and row.holder_name == "김철수"
    assert await factory.balance(account) == 50_000 and await suspense_balance() == before


async def test_hub_5xx_is_not_refunded_and_resent_with_same_id(client, factory, fake_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    fake_hub.faults = ["503_after"]  # 허브가 처리했는데 응답이 5xx 로 사라짐
    r = await client.post("/v1/interbank/transfers", json=body(account), headers=idem(headers))
    assert r.status_code == 200 and r.json()["data"]["status"] == "COMPLETED"
    tid = r.json()["data"]["transfer_id"]
    assert fake_hub.posts == [tid, tid] and fake_hub.deposits == {tid: 1}
    assert (await transfer_row(tid)).hub_attempts == 2

    # 다시 보내기도 계속 5xx → 되돌리지 않고 PENDING, 확인 작업의 3.4 로 마무리
    fake_hub.faults = ["503_before"] * 3
    r = await client.post("/v1/interbank/transfers", json=body(account), headers=idem(headers))
    assert r.status_code == 202 and r.json()["data"]["status"] == "PENDING"
    tid2 = r.json()["data"]["transfer_id"]
    assert await factory.balance(account) == 0
    await interbank_service.check(tid2)  # 3.4 → 404 TRANSFER_NOT_FOUND → 같은 transfer_id 로 다시 POST
    assert (await transfer_row(tid2)).status == "COMPLETED"
    assert fake_hub.deposits[tid2] == 1 and fake_hub.posts.count(tid2) == 4


async def test_same_key_twice_is_one_transfer(client, factory, fake_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    h = idem(headers)
    first = await client.post("/v1/interbank/transfers", json=body(account, "110-123-0003"), headers=h)
    second = await client.post("/v1/interbank/transfers", json=body(account, "110-123-0003"), headers=h)
    assert first.json()["data"]["transfer_id"] == second.json()["data"]["transfer_id"]
    assert second.headers.get("Idempotent-Replayed") == "true"
    fake_hub.resolve(first.json()["data"]["transfer_id"])
    await interbank_service.check(first.json()["data"]["transfer_id"])
    third = await client.post("/v1/interbank/transfers", json=body(account, "110-123-0003"), headers=h)
    assert third.status_code == 200 and third.json()["data"]["status"] == "COMPLETED"  # 저장된 응답이 아니라 지금 상태
    assert await factory.balance(account) == 50_000 and len(fake_hub.deposits) == 1
    other = await client.post("/v1/interbank/transfers", json=body(account, amount=1), headers=h)
    assert other.status_code == 409 and other.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_sending_left_by_crash_is_resent_with_same_id(client, factory, fake_hub):
    """출금 커밋 뒤 허브를 부르기 전에 죽은 흉내: SENDING 행만 남김 → 같은 키 재요청 · 확인 작업 모두 같은 transfer_id."""
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    original = interbank_service.deliver

    async def crash(_tid):
        return None

    interbank_service.deliver = crash
    try:
        h = idem(headers)
        r = await client.post("/v1/interbank/transfers", json=body(account), headers=h)
    finally:
        interbank_service.deliver = original
    tid = r.json()["data"]["transfer_id"]
    assert r.json()["data"]["status"] == "SENDING" and fake_hub.posts == []
    assert await interbank_service.run_once(include_all_sending=True) == 1
    assert (await transfer_row(tid)).status == "COMPLETED" and fake_hub.posts == [tid]
    r = await client.post("/v1/interbank/transfers", json=body(account), headers=h)
    assert r.json()["data"]["transfer_id"] == tid and r.json()["data"]["status"] == "COMPLETED"
    assert fake_hub.deposits == {tid: 1} and await factory.balance(account) == 50_000


async def test_holder_changed_moves_no_money(client, factory, fake_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    r = await client.post("/v1/interbank/transfers", json=body(account, holder="이영희"), headers=idem(headers))
    assert r.status_code == 409 and r.json()["error"]["code"] == "HOLDER_CHANGED"
    assert await factory.balance(account) == 100_000 and fake_hub.posts == []


async def test_insufficient_balance_is_replayed_as_error(client, factory, fake_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 10_000)
    h = idem(headers)
    for _ in range(2):
        r = await client.post("/v1/interbank/transfers", json=body(account), headers=h)
        assert r.status_code == 400 and r.json()["error"]["code"] == "INSUFFICIENT_BALANCE"
    assert fake_hub.posts == []


async def test_mixed_internal_and_interbank_concurrently_never_negative(client, factory, fake_hub):
    """같은 계좌에서 은행 안 이체 · 다른 은행 이체가 섞여 동시에 와도 잔액 음수 없음, 돈의 합 보존."""
    for _ in range(5):
        user_id, headers = await factory.user()
        account = await factory.account(user_id, 100_000)
        other = await factory.account(user_id, 0)
        before_suspense = await suspense_balance()
        calls = []
        for i in range(12):
            if i % 2:
                calls.append(client.post("/v1/transfers", json={"from_account_id": account, "to_account_id": other,
                                                                "amount": 15_000}, headers=idem(headers)))
            else:
                calls.append(client.post("/v1/interbank/transfers", json=body(account, amount=15_000),
                                         headers=idem(headers)))
        responses = await asyncio.gather(*calls)
        ok = [r for r in responses if r.status_code in (200, 201)]
        assert all(r.status_code in (200, 201, 400) for r in responses), [r.status_code for r in responses]
        assert len(ok) == 6  # 100,000 / 15,000
        balance = await factory.balance(account)
        assert balance == 10_000 and balance >= 0
        sent_out = sum(1 for r in ok if "transfer_id" in r.json()["data"] and r.json()["data"].get("to_bank"))
        assert await factory.balance(other) == (6 - sent_out) * 15_000
        assert await suspense_balance() == before_suspense  # 모두 COMPLETED → 중간 계정은 제자리
        async with SessionLocal() as db:
            negative = await db.scalar(select(Account).where(Account.balance < 0))
        assert negative is None
