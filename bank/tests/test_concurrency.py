"""끝 조건 시험: 실제 앱(ASGITransport)에 asyncio.gather 로 동시에 보낸다.

DB 는 앱이 쓰는 실제 asyncpg 연결 풀 그대로다(요청마다 다른 연결 · 다른 트랜잭션).
각 시험을 BANK_CONCURRENCY_REPEAT 번(기본 20) 되풀이한다 — 매번 새 계좌로.
"""

import asyncio
import os
import random
from collections import Counter

import pytest
from sqlalchemy import func, select

from bank_server.core.database import SessionLocal
from bank_server.core.idempotency import IdempotencyKey
from bank_server.domains.accounts.models import Account, Transaction
from bank_server.domains.transfers.models import Transfer
from tests.support import idem

pytestmark = pytest.mark.anyio

REPEAT = int(os.environ.get("BANK_CONCURRENCY_REPEAT", "20"))
ITERATIONS = pytest.mark.parametrize("iteration", range(REPEAT))
TIMEOUT = 60  # 교착이면 여기서 끊긴다(PostgreSQL 교착 감지는 500 으로 드러남)


async def _gather(*coros):
    return await asyncio.wait_for(asyncio.gather(*coros), timeout=TIMEOUT)


async def _transactions(account_ids: list[str]) -> list[Transaction]:
    async with SessionLocal() as db:
        rows = await db.scalars(
            select(Transaction)
            .where(Transaction.account_id.in_(account_ids))
            .order_by(Transaction.transaction_id)
        )
        return list(rows)


async def _balances(account_ids: list[str]) -> dict[str, int]:
    async with SessionLocal() as db:
        rows = await db.execute(
            select(Account.account_id, Account.balance).where(Account.account_id.in_(account_ids))
        )
        return dict(rows.all())


def _codes(responses) -> Counter:
    return Counter(
        (r.status_code, r.json().get("error", {}).get("code")) for r in responses
    )


@ITERATIONS
async def test_a_concurrent_overdraft(client, factory, iteration):
    """A: 잔액 100,000 에서 서로 다른 키로 15,000 원 10건 동시 → 6 성공 · 4 잔액 부족."""
    user, headers = await factory.user()
    src = await factory.account(user, 100_000)
    dst = await factory.account(user, 0)

    # 요청이 도는 동안 출금 계좌 잔액을 계속 읽어 음수가 보이는지 감시
    observed: list[int] = []
    done = asyncio.Event()

    async def watch():
        while not done.is_set():
            observed.append((await _balances([src]))[src])
            await asyncio.sleep(0)

    watcher = asyncio.create_task(watch())

    async def send():
        return await client.post(
            "/v1/transfers",
            json={"from_account_id": src, "to_account_id": dst, "amount": 15_000},
            headers=idem(headers),
        )

    try:
        responses = await _gather(*(send() for _ in range(10)))
    finally:
        done.set()
        await watcher

    codes = _codes(responses)
    assert codes == Counter({(201, None): 6, (400, "INSUFFICIENT_BALANCE"): 4}), codes
    balances = await _balances([src, dst])
    assert balances[src] == 10_000
    assert balances[dst] == 90_000  # 받는 쪽 합계 +90,000

    txs = await _transactions([src, dst])
    assert len(txs) == 12
    outs = [t for t in txs if t.account_id == src]
    ins = [t for t in txs if t.account_id == dst]
    assert {t.transaction_type for t in outs} == {"TRANSFER_OUT"} and len(outs) == 6
    assert {t.transaction_type for t in ins} == {"TRANSFER_IN"} and len(ins) == 6
    # 어떤 순간에도 음수 없음: 거래마다 남긴 직후 잔액이 정확히 15,000 씩 줄어든 한 줄 순서
    assert sorted((t.balance_after for t in outs), reverse=True) == [
        85_000, 70_000, 55_000, 40_000, 25_000, 10_000
    ]
    assert sorted(t.balance_after for t in ins) == [15_000, 30_000, 45_000, 60_000, 75_000, 90_000]
    assert observed and min(observed) >= 0
    # 응답의 from_balance_after 도 서로 다른 6개
    after = sorted(r.json()["data"]["from_balance_after"] for r in responses if r.status_code == 201)
    assert after == [10_000, 25_000, 40_000, 55_000, 70_000, 85_000]


@ITERATIONS
async def test_b_same_key_runs_once(client, factory, iteration):
    """B: 같은 키로 같은 이체 10건 동시 → 출금 1번, 응답 10개가 모두 같은 내용."""
    user, headers = await factory.user()
    src = await factory.account(user, 100_000)
    dst = await factory.account(user, 0)
    h = idem(headers, f"same-key-{iteration}")
    body = {"from_account_id": src, "to_account_id": dst, "amount": 15_000}

    responses = await _gather(*(client.post("/v1/transfers", json=body, headers=h) for _ in range(10)))

    assert [r.status_code for r in responses] == [201] * 10
    first = responses[0].json()
    assert all(r.json() == first for r in responses)
    replayed = [r.headers.get("Idempotent-Replayed") for r in responses]
    assert replayed.count("true") == 9 and replayed.count(None) == 1

    balances = await _balances([src, dst])
    assert balances == {src: 85_000, dst: 15_000}
    txs = await _transactions([src, dst])
    assert sorted(t.transaction_type for t in txs) == ["TRANSFER_IN", "TRANSFER_OUT"]
    async with SessionLocal() as db:
        transfers = await db.scalar(
            select(func.count()).select_from(Transfer).where(Transfer.from_account_id == src)
        )
        keys = await db.scalar(
            select(func.count()).select_from(IdempotencyKey).where(IdempotencyKey.user_id == user)
        )
    assert transfers == 1 and keys == 1


@ITERATIONS
async def test_c_opposite_directions_no_deadlock(client, factory, iteration):
    """C: 두 계좌 사이 반대 방향 이체 10건씩 동시 → 교착 없이 끝남, 잔액 합 보존."""
    user, headers = await factory.user()
    x = await factory.account(user, 1_000_000)
    y = await factory.account(user, 1_000_000)

    def send(src, dst, amount):
        return client.post(
            "/v1/transfers",
            json={"from_account_id": src, "to_account_id": dst, "amount": amount},
            headers=idem(headers),
        )

    coros = [send(x, y, 1_000) for _ in range(10)] + [send(y, x, 700) for _ in range(10)]
    random.Random(iteration).shuffle(coros)
    responses = await _gather(*coros)

    codes = _codes(responses)
    assert codes == Counter({(201, None): 20}), codes  # 500(교착 감지) 없음
    balances = await _balances([x, y])
    assert balances[x] + balances[y] == 2_000_000
    assert balances == {x: 1_000_000 - 10_000 + 7_000, y: 1_000_000 + 10_000 - 7_000}
    assert len(await _transactions([x, y])) == 40


@ITERATIONS
async def test_d_split_and_single_mixed_conserve_money(client, factory, iteration):
    """D: 분할 이체와 단건 이체를 섞어 동시에 → 돈의 총합 보존, 분할은 전부 아니면 전무."""
    rng = random.Random(1000 + iteration)
    user, headers = await factory.user()
    initial = 50_000
    accounts = [await factory.account(user, initial) for _ in range(4)]
    p, q, r_, s = accounts

    requests: list[tuple[str, dict]] = []
    # 분할: 잔액을 다투도록 넉넉히 큰 금액
    for _ in range(4):
        requests.append(("split", {"from_account_id": p, "targets": [
            {"account_id": q, "amount": rng.randint(5, 15) * 1_000},
            {"account_id": r_, "amount": rng.randint(5, 15) * 1_000},
        ]}))
    for _ in range(3):
        requests.append(("split", {"from_account_id": q, "targets": [
            {"account_id": r_, "amount": rng.randint(3, 10) * 1_000},
            {"account_id": s, "amount": rng.randint(3, 10) * 1_000},
            {"account_id": p, "amount": rng.randint(3, 10) * 1_000},
        ]}))
    # 단건: 무작위 방향
    for _ in range(13):
        src, dst = rng.sample(accounts, 2)
        requests.append(("single", {
            "from_account_id": src, "to_account_id": dst, "amount": rng.randint(3, 20) * 1_000,
        }))
    rng.shuffle(requests)

    def send(kind, body):
        path = "/v1/transfers/split" if kind == "split" else "/v1/transfers"
        return client.post(path, json=body, headers=idem(headers))

    responses = await _gather(*(send(kind, body) for kind, body in requests))

    codes = _codes(responses)
    assert set(codes) <= {(201, None), (400, "INSUFFICIENT_BALANCE")}, codes
    assert codes[(201, None)] > 0

    balances = await _balances(accounts)
    assert sum(balances.values()) == initial * 4  # 총합 보존
    assert min(balances.values()) >= 0

    txs = await _transactions(accounts)
    assert all(t.balance_after >= 0 for t in txs)
    # 계좌마다: 처음 + 들어온 합 - 나간 합 == 지금 잔액
    for account_id in accounts:
        inflow = sum(t.amount for t in txs if t.account_id == account_id and t.transaction_type == "TRANSFER_IN")
        outflow = sum(t.amount for t in txs if t.account_id == account_id and t.transaction_type == "TRANSFER_OUT")
        assert initial + inflow - outflow == balances[account_id]

    # 성공한 요청만, 정확히 그만큼 기록됐다
    expected_transfers = 0
    async with SessionLocal() as db:
        for (kind, body), resp in zip(requests, responses):
            if resp.status_code != 201:
                continue
            if kind == "split":
                expected_transfers += len(body["targets"])
                group = resp.json()["data"]["split_group_id"]
                rows = list(await db.scalars(select(Transfer).where(Transfer.split_group_id == group)))
                assert sorted((t.to_account_id, t.amount) for t in rows) == sorted(
                    (x["account_id"], x["amount"]) for x in body["targets"]
                )
            else:
                expected_transfers += 1
        total_transfers = await db.scalar(
            select(func.count()).select_from(Transfer).where(Transfer.from_account_id.in_(accounts))
        )
    assert total_transfers == expected_transfers
    assert len(txs) == expected_transfers * 2
