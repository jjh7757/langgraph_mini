"""허브 대사(bank_server.reconcile) — 가짜 허브(MockTransport)의 대사 파일과 은행 A 장부를 맞춰 본다.

은행 시험 DB 는 시험끼리 공유되므로(세션 시작 때만 비움), 가짜 허브의 대사 파일은 지금 DB 의 완료 거래 · 받은 입금으로
만들고 거기에 어긋남 셋(허브에만 있는 보낸 거래 · 금액 다름 · 은행에만 있는 완료 거래)을 일부러 넣는다.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from bank_server.core.database import SessionLocal
from bank_server.domains.interbank.hub_client import hub
from bank_server.domains.interbank.models import InterbankReceived, InterbankTransfer
from bank_server.reconcile import reconcile
from tests.support import idem
from tests.test_interbank_send import BANK_KEY, HUB_PUB, FakeHub, body

pytestmark = pytest.mark.anyio


class FakeSettlementHub(FakeHub):
    def __init__(self) -> None:
        super().__init__()
        self.file: list[dict] = []
        self.results: list[tuple[str, dict]] = []
        self.cutoff = (datetime.now(UTC) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/settlements":
            return self._signed(request, 200, {"settlements": [{"run_id": 7, "status": "DRAFT"}]})
        if path == "/v1/settlements/7":
            return self._signed(request, 200, {"run_id": 7, "settle_date": "2026-12-03", "cutoff_at": self.cutoff,
                                               "status": "DRAFT", "settled_at": None, "position": {},
                                               "transfers": self.file, "my_ack": None})
        if path.startswith("/v1/settlements/7/"):
            self.results.append((path.rsplit("/", 1)[1], json.loads(request.content or b"{}")))
            return self._signed(request, 200, {"run_id": 7, "status": "DRAFT", "settled_at": None, "my_ack": "ACK"})
        return super().handler(request)


@pytest.fixture
def settlement_hub():
    fake = FakeSettlementHub()
    hub.override(url="http://hub.test", api_key="chk_test", signing_key=BANK_KEY, hub_public_key=HUB_PUB,
                 bank_code="901", timeout=5.0, transport=httpx.MockTransport(fake.handler))
    yield fake
    hub.reset()


async def _file_from_bank() -> list[dict]:
    """지금 은행 A 장부와 꼭 맞는 대사 파일(완료로 보낸 것 + 받은 것)."""
    async with SessionLocal() as db:
        sent = (await db.scalars(select(InterbankTransfer).where(InterbankTransfer.status == "COMPLETED"))).all()
        received = (await db.scalars(select(InterbankReceived))).all()
    rows = [{"transfer_id": t.transfer_id, "direction": "SENT", "counterparty_bank": t.to_bank, "amount": t.amount,
             "finished_at": "2026-12-03T00:00:00Z"} for t in sent]
    rows += [{"transfer_id": r.transfer_id, "direction": "RECEIVED", "counterparty_bank": r.from_bank,
              "amount": r.amount, "finished_at": "2026-12-03T00:00:00Z"} for r in received]
    return rows


async def test_matching_file_is_acked(client, factory, settlement_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    r = await client.post("/v1/interbank/transfers", json=body(account, amount=10_000), headers=idem(headers))
    assert r.json()["data"]["status"] == "COMPLETED"
    settlement_hub.file = await _file_from_bank()

    report = await reconcile(7, send_result=True)
    assert report.ok, report.mismatches
    assert report.matched == len(settlement_hub.file)
    assert report.sent_result == "ACK" and settlement_hub.results == [("ack", {})]


async def test_three_kinds_of_mismatch_are_found_and_disputed(client, factory, settlement_hub):
    user_id, headers = await factory.user()
    account = await factory.account(user_id, 100_000)
    tids = []
    for amount in (11_000, 12_000):
        r = await client.post("/v1/interbank/transfers", json=body(account, amount=amount), headers=idem(headers))
        tids.append(r.json()["data"]["transfer_id"])
    file = await _file_from_bank()
    ghost = str(uuid.uuid4())
    file.append({"transfer_id": ghost, "direction": "SENT", "counterparty_bank": "902", "amount": 11_000,
                 "finished_at": "2026-12-03T00:00:00Z"})  # 다른 id 로 다시 보낸 것(허브에만 있음)
    for row in file:
        if row["transfer_id"] == tids[0]:
            row["amount"] = 110_000  # 금액 다름
    settlement_hub.file = [row for row in file if row["transfer_id"] != tids[1]]  # 은행에만 있는 완료 거래

    report = await reconcile(7, send_result=True)
    kinds = {(m.kind, m.transfer_id) for m in report.mismatches}
    assert kinds == {("HUB_ONLY_SENT", ghost), ("AMOUNT_MISMATCH", tids[0]), ("BANK_ONLY_SENT", tids[1])}
    assert report.sent_result == "DISPUTE"
    action, payload = settlement_hub.results[-1]
    assert action == "dispute" and sorted(payload["transfer_ids"]) == sorted([ghost, *tids])
